#!/usr/bin/env python3
"""
A full worker for DFT calculations.

The master issues a ready task geometry: coordinates and atom species come
in the task. The worker generates and changes nothing (this matters:
otherwise closeness to a template/seed would be unprovable).

The worker:
    1. computes the ISSUED structure in CP2K until the SCF converges;
    2. sends the master the state file (-RESTART.wfn), the geometry and
          telemetry (E/gap/mag) - the master does not take worker numbers as truth.

The master compares the submitted geometry with the issued one (cheap, no
CP2K), then computes E/forces/gap/mag itself from the submitted density (see
src/master/main.py, verify_state_payload) and accepts the result only if the
SCF converges within RESTART_VERIFY_SCF steps.
"""

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time

import numpy as np
import requests

from ..core import identity
from ..core.paths import project_root
from ..protocol import consensus
from ..wallet import store as wallet_store
from . import cp2k as cp2k_runner

# _MASTER_STATE is the same dict object masters.py uses: tests clear it to
# reset liveness, and they reach it through this module (historical name).
from .masters import (  # noqa: F401
    _MASTER_STATE,
    PEER_REFRESH_SEC,
    _masters_list,
    alive_masters,
    refresh_masters,
)

RETRY_DELAY = 5  # seconds between connection attempts to the server

# Encrypted master client. None - plain requests (offline tests).
CLIENT = None


def _http():
    """Client for master requests: encrypted when configured."""
    return CLIENT if CLIENT is not None else requests
HEARTBEAT_SEC = 30       # how often to tell the master "I am alive" (also during a run)

# Project root is found by a marker file (repo and sandbox layouts).
_HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = project_root(_HERE)


def _config_defaults() -> dict:
    """Values from config.json (format {"value": ..., "help": ...}).

    Two places are searched: `<project>/src/config.json` (normal layout) and
    `config.json` next to the module - so the worker runs both from the test
    sandbox and from a directory where only src/*.py was copied.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(PROJECT_ROOT, "src", "config.json"),
                 os.path.join(PROJECT_ROOT, "config.json"),
                 os.path.join(here, "config.json")):
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:  # noqa: BLE001
            continue
        return {k: (v.get("value") if isinstance(v, dict) and "value" in v else v)
                for k, v in raw.items()}
    return {}


def setup_logger(worker_id: str, log_dir: str):
    """Logging setup to console and file."""
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, f"{worker_id}.log")

    logger = logging.getLogger(worker_id)
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s')

    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(formatter)
    logger.addHandler(fh)

    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(formatter)
    logger.addHandler(ch)

    return logger


# What the master must NOT be able to set for the worker: the executable,
# timeouts and directories. Otherwise the master (or a spoofed master address)
# sends cp2k_cmd = "sh -c id" and gets command execution on the worker machine.
LOCAL_CP2K_CMD = os.environ.get("CP2K_CMD") or "cp2k"
LOCAL_CP2K_TIMEOUT = int(os.environ.get("WORKER_CP2K_TIMEOUT") or 86400)
_SYMBOL_RE = re.compile(r"^[A-Z][a-z]?$")


def _local_cfg(task_cfg: dict, project_root: str, results_root: str,
               verbose: bool | None = None) -> dict:
    """
    CP2K task config: physics from the master, execution local.

    Only what defines the calculation is taken from the master: element/system,
    pseudopotential (checked against the catalogue), composition, charge,
    multiplicity, grid profile and E_iso. Everything about launching processes
    and paths is set locally.
    """

    cfg = dict(task_cfg or {})
    element = str(cfg.get("element") or "")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]{0,63}", element):
        raise ValueError(f"invalid system name: {element!r}")

    # Pseudopotential: catalogue only. A single element carries the name
    # ("GTH-PBE-q11"); a composite system carries the master's display string
    # ("Al:GTH-PBE-q3, O:GTH-PBE-q6"), and each piece must be a catalogue
    # potential. The CP2K input is written per species from the catalogue
    # anyway, so this is a check, not a value that reaches the file.
    potential = str(cfg.get("potential") or "")
    known = set(cp2k_runner.PSEUDOPOTENTIALS.values())
    pieces = [p.strip() for p in potential.split(",") if p.strip()]
    if not pieces or not all(
            (p.split(":", 1)[1] if ":" in p else p).strip() in known
            for p in pieces):
        raise ValueError(f"unknown pseudopotential: {potential!r}")

    # atom species: only chemical symbols from the catalogue
    species = cfg.get("species")
    if isinstance(species, list):
        for sym in species:
            if not isinstance(sym, str) or not _SYMBOL_RE.match(sym) \
                    or sym not in cp2k_runner.PSEUDOPOTENTIALS:
                raise ValueError(f"invalid atom species in the task: {sym!r}")

    comp = cfg.get("composition")
    if isinstance(comp, dict):
        for sym, cnt in comp.items():
            if not isinstance(sym, str) or not _SYMBOL_RE.match(sym) \
                    or sym not in cp2k_runner.PSEUDOPOTENTIALS:
                raise ValueError(f"invalid composition element: {sym!r}")
            if type(cnt) is not int or cnt < 1:
                raise ValueError(f"invalid count of {sym}: {cnt!r}")

    # local execution: command, timeout, directories are ours
    out_dir = os.path.join(results_root, element)
    cfg["cp2k_cmd"] = LOCAL_CP2K_CMD
    cfg["cp2k_timeout_sec"] = LOCAL_CP2K_TIMEOUT

    # Execution, not physics: mpi_ranks/omp_threads/print_level define how to
    # compute on THIS node. They are not part of consensus (protocol v8), so they
    # come from the worker owner's config.json -> cluster -> execution even if the
    # master sent a profile: env beats the file.
    local = _config_defaults()
    cluster = local.get("cluster") if isinstance(local.get("cluster"), dict) else {}
    execution = cluster.get("execution") if isinstance(cluster.get("execution"), dict) else {}
    for key, env_name in (("mpi_ranks", "WORKER_MPI_RANKS"),
                          ("omp_threads", "WORKER_OMP_THREADS"),
                          ("print_level", "WORKER_PRINT_LEVEL")):
        raw = os.environ.get(env_name)
        value = raw if raw not in (None, "") else execution.get(key)
        if value is None:
            continue
        try:
            cfg[key] = str(value) if key == "print_level" else int(value)
        except (TypeError, ValueError):
            print(f"[Worker] ! cluster.execution.{key}={value!r} - skipping")
    cfg["output_dir"] = out_dir
    cfg["failed_ids_file"] = os.path.join(out_dir, f"{element}_failed_ids.txt")
    if verbose is not None:
        cfg["verbose_cp2k"] = bool(verbose)
    return cfg


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _upload_state(base_url: str, session: str, worker_id: str,
                  struct_id: str, path: str | None, logger,
                  timeout: int = 1800) -> str | None:
    """
    Uploads -RESTART.wfn to the master as a STREAM (requests reads the file in chunks).

    The state is not put into JSON: on a cluster that is gigabytes of base64 in
    memory on both sides. The master returns sha256, and that is passed to /submit-result.
    """
    if not path or not os.path.exists(path):
        logger.warning("no state file - nothing to upload")
        return None
    try:
        with open(path, "rb") as f:
            if CLIENT is not None:
                # session/ticket travel in an encrypted request, the file goes in the clear
                r = CLIENT.upload_state(
                    base_url + "/submit-state",
                    {"worker_id": worker_id, "session": session,
                     "struct_id": struct_id},
                    f, timeout=timeout)
            else:
                r = requests.post(
                    base_url + "/submit-state",
                    params={"worker_id": worker_id, "session": session,
                            "struct_id": struct_id},
                    data=f,
                    headers={"Content-Type": "application/octet-stream"},
                    timeout=timeout)
        if r.status_code != 200:
            logger.warning(f"master did not accept the state: HTTP {r.status_code} "
                           f"{r.text[:200]}")
            return None
        sha = str((r.json() or {}).get("sha256") or "")
        return sha or None
    except Exception as e:  # noqa: BLE001
        logger.warning(f"state upload error: {e}")
        return None


def _register_once(reg_url: str, name: str, pubkey_hash: str, public_key: str,
                   wallet=None) -> dict | None:
    """
    One registration attempt with proof of key.

    The master issues a one-time nonce, the worker signs it with the private key
    and gets worker_id + session. The session is the only credential: worker_id
    itself is public (/queue-status), tasks are not issued by it.
    Returns {"worker_id", "session", ...} or None.
    """
    payload = {"name": name, "pubkey_hash": pubkey_hash, "public_key": public_key}
    http = _http()
    if wallet is not None:
        # the one-time nonce also goes through the encrypted channel (it is the proof)
        challenge_url = reg_url.replace("/register-worker", "/register-challenge")
        ch = http.post(challenge_url, timeout=10) if CLIENT is not None \
            else http.get(challenge_url, timeout=10)
        ch.raise_for_status()
        nonce = str((ch.json() or {}).get("nonce") or "")
        if not nonce:
            return None
        payload["nonce"] = nonce
        payload["signature"] = wallet.sign(
            pubkey_hash, b"cp2k-mace-register:" + bytes.fromhex(nonce)).hex()
    reg_resp = http.post(reg_url, json=payload, timeout=10)
    reg_resp.raise_for_status()
    reg_data = reg_resp.json() or {}
    if reg_data.get("worker_id") and reg_data.get("session"):
        return reg_data
    return None


def register_with_retry(reg_urls, name: str, pubkey_hash: str, public_key: str,
                        wallet=None, retry_delay: int = RETRY_DELAY):
    """Registers until SOME master from the list issues a session.

    The list order is a hint, not a requirement: the worker used to block on
    master #1, and if it was down the other addresses were useless. Now it
    cycles through the list. Returns (reg, url) - where it registered.
    """
    urls = ([reg_urls] if isinstance(reg_urls, str) else list(reg_urls or []))
    while True:
        for base in urls:
            reg_url = str(base).rstrip("/") + "/register-worker"
            print(f"Registering on server {reg_url} "
                  f"(name={name}, pubkey={pubkey_hash[:12]}...)")
            try:
                reg = _register_once(reg_url, name, pubkey_hash, public_key, wallet)
                if reg:
                    return reg, str(base).rstrip("/")
                print("WARN server did not issue worker_id/session - trying the next one")
            except KeyboardInterrupt:
                print("\nWorker stopped by the user before registration.")
                sys.exit(0)
            except Exception as e:  # noqa: BLE001
                print(f"FAIL registration on {reg_url} did not succeed: {e}")

        print(f"No master from the list accepted the registration. "
              f"Retry in {retry_delay} s...")
        try:
            time.sleep(retry_delay)
        except KeyboardInterrupt:
            print("\nWorker stopped by the user before registration.")
            sys.exit(0)


def _worker_password(arg: str | None) -> str | None:
    if arg:
        return arg
    if os.environ.get("WORKER_PASSWORD"):
        return os.environ["WORKER_PASSWORD"]
    try:
        if sys.stdin.isatty():
            import getpass
            return getpass.getpass("Worker password: ")
    except Exception:  # noqa: BLE001
        pass
    return None


def _failure_kind(res: dict) -> str:
    """
    Whose failure this is: "system" - the machine, "cp2k"/"scf" - the calculation.

    The master does not penalise a task for system failures: a worker with 2 GB
    of RAM failing on OOM would otherwise burn the shared attempt budget, and a
    correct task would be blacklisted for the whole network (audit 18, A18-H1).
    """
    if res.get("timeout"):
        # A timeout is a property of the machine and worker settings, not the geometry.
        return "system"
    rc = res.get("rc")
    try:
        rc = int(rc)
    except (TypeError, ValueError):
        return "cp2k"
    if rc < 0 and not res.get("is_cp2k_error"):
        return "system"
    return "cp2k"


def compute_isolated_atoms(spec: list | None, cfg: dict, logger
                           ) -> tuple[dict[str, float] | None,
                                    tuple[str, str] | None]:
    """One CP2K run per element of the composite block-1 task.

    Returns (map, problem): problem is None on success or (kind, text).
    The master compares the numbers with its own start-up runs, so a
    failed isolated atom is a refusal, not a silent gap in the dataset.
    """
    items = list(spec or [])
    if not items:
        return None, None
    out = {}
    for item in items:
        sym = str((item or {}).get("element") or "")
        if not _SYMBOL_RE.match(sym):
            return None, ("task", f"invalid isolated atom element: {sym!r}")
        piece = dict(cfg)
        piece["element"] = sym
        piece["species"] = [sym]
        piece["potential"] = str((item or {}).get("potential") or "")
        piece["isolated_atom_energy_file"] = os.path.join(
            cfg["output_dir"], f"{sym}_isolated_atom_energy.txt")
        value = cp2k_runner.calculate_isolated_atom_energy(piece)
        if value is None:
            return None, ("system", f"isolated atom {sym} did not converge")
        out[sym] = float(value)
        logger.info(f"Isolated atom {sym}: {out[sym]:.6f} eV")
    return out, None


def run_task(task: dict, cfg: dict, logger, verbose: bool | None = None):
    """
    Computes the geometry ISSUED by the master and assembles the payload.

    The worker neither creates nor changes the structure: coordinates and atom
    species come in the task. The master compares the submitted geometry with the
    issued one (cheap, no CP2K) and only then runs its DFT steps from the submitted -RESTART.wfn.

    Returns (success, data). On error data contains "message".
    """
    struct_id = task.get("struct_id", "?")
    geometry = task.get("geometry")
    if not geometry:
        return False, {"error": True, "reason_kind": "task",
                       "message": "master did not pass a geometry in the task"}

    coords = np.asarray(geometry, dtype=np.float64)
    n_atoms = int(task.get("n_atoms") or len(coords))
    dim = int(task.get("dim", 3))
    used_seed = task.get("seed")

    raw_species = task.get("species")
    species = [str(s) for s in (raw_species or [])]
    if raw_species and len(species) != n_atoms:
        # Silently computing "one element for all" is impossible: that is already a
        # different system, and the master would reject the result anyway. A clear
        # reason is better - the task goes back to the queue.
        return False, {"error": True, "reason_kind": "task",
                       "message": f"atom species {len(species)}, but atoms {n_atoms}"}
    if not species:
        # No species at all - old compatibility: a single-element system.
        species = [cfg["element"]] * n_atoms

    cfg = dict(cfg)
    # The panel flag overrides verbose from the task (it is a setting of this
    # particular worker run, not of the master).
    if verbose is not None:
        cfg["verbose_cp2k"] = bool(verbose)
    cfg["progress"] = logger.info
    cfg["species"] = species

    # v17: block 1 is a composite task - one isolated atom per element.
    iso_map, iso_problem = compute_isolated_atoms(
        task.get("isolated_atoms"), cfg, logger)
    if iso_problem:
        kind, message = iso_problem
        return False, {"error": True, "reason_kind": kind,
                       "message": message}

    e_iso = cfg.get("e_isolated_atom")
    if e_iso is None and not iso_map:
        logger.warning("Master did not pass E_iso - E_binding/atom will be missing in the log")

    logger.info(f"Computing the structure issued by the master {struct_id}: n={n_atoms}, "
                f"dim={dim}, seed={used_seed}, element {cfg['element']}")
    t0 = time.time()
    try:
        res = cp2k_runner.run_dft_for_single_structure(
            coords=coords,
            n_atoms=n_atoms,
            dim=dim,
            struct_id=struct_id,
            cfg=cfg,
            save_wfn=True,
        )
    except Exception as ex:  # noqa: BLE001
        logger.exception(f"Error while running {struct_id}")
        return False, {"error": True, "reason_kind": "system",
                       "message": f"{type(ex).__name__}: {ex}"}
    elapsed = time.time() - t0

    if res.get("error"):
        kind = _failure_kind(res)
        logger.error(f"Run {struct_id} failed: rc={res.get('rc')}, "
                     f"reason {kind}")
        return False, {"error": True, "reason_kind": kind,
                       "rc": res.get("rc"),
                       "timeout": bool(res.get("timeout")),
                       "message": f"CP2K error (rc={res.get('rc')})"}

    if not res.get("scf_converged", False):
        msg = (f"SCF did not converge ({res.get('scf_steps')} steps)"
               if res.get("scf_steps") else "SCF did not converge")
        logger.warning(f"Run {struct_id}: {msg} - the master will issue a new geometry")
        return False, {"error": True, "reason_kind": "scf",
                       "scf_steps": res.get("scf_steps"), "message": msg}

    wfn_path = res.get("wfn_path")
    if not wfn_path or not os.path.exists(wfn_path):
        logger.error("CP2K did not create a state file (-RESTART.wfn)")
        # No file is a property of the machine/disk, not proven guilt of the
        # geometry: count it as a soft refusal with a cap.
        return False, {"error": True, "reason_kind": "system",
                       "message": "CP2K did not create a state file (-RESTART.wfn)"}
    # The file is not read into memory: size and hash are streamed, and the
    # worker uploads the file to the master in a separate request (/submit-state).
    wfn_size = os.path.getsize(wfn_path)
    wfn_sha256 = _sha256_file(wfn_path)

    data = {
        "geometry": coords.tolist(),
        "species": species,
        "n_atoms": n_atoms,
        "dim": dim,
        "seed": used_seed,
        "cell_size": cp2k_runner.resolve_cell_size(coords, cfg),
        "element": cfg["element"],
        "potential": cfg.get("potential"),
        "scf_converged": True,
        "scf_steps": res.get("scf_steps"),
        "elapsed": res.get("elapsed", elapsed),
        "hash": res.get("hash"),
        "wfn_name": os.path.basename(wfn_path),
        "wfn_path": wfn_path,          # local path: goes as a stream, not in JSON
        "wfn_sha256": wfn_sha256,
        "wfn_size": wfn_size,
        # below is telemetry only, the master rechecks it itself
        "energy_ev": res["energy_ev"],
        "gap": res.get("gap"),
        "mag": res.get("mag"),
        "e_isolated_atom_ev": e_iso,
        "e_isolated_atom": iso_map,
        "e_binding_per_atom": (
            (e_iso * n_atoms - res["energy_ev"]) / n_atoms
            if e_iso is not None else None
        ),
    }

    e_bind = data["e_binding_per_atom"]
    parts = [f"E = {res['energy_ev']:.6f} eV"]
    if e_bind is not None:
        parts.append(f"E_binding/atom = {e_bind:.6f} eV")
    else:
        parts.append(f"E/atom = {res['energy_ev'] / n_atoms:.6f} eV")
    if res.get("gap") is not None:
        parts.append(f"Gap = {res['gap']:.4f} eV")
    if res.get("mag") is not None:
        parts.append(f"MagMom = {res['mag']:.4f} uB")
    if res.get("ip_koopmans_ev") is not None:
        parts.append(f"IP(Koopmans) = {res['ip_koopmans_ev']:.3f} eV")
    if res.get("dipole_total_debye") is not None:
        parts.append(f"|mu| = {res['dipole_total_debye']:.2e} D")
    logger.info(
        f"Run {struct_id} CONVERGED in {elapsed:.1f} s: " + ", ".join(parts)
        + f", state {wfn_size} bytes - sending to the master"
    )
    return True, data


def _check_reward_in_chain(url: str, height, address: str, logger):
    """How many coins of block height actually went to the worker address.

    The master answer (`reward_paid`) is a hint, not proof: a dishonest master
    would say "yes". The worker reads the block by height itself (audit 16, M-01).
    Returns int (may be 0) or None if it could not be verified.
    """
    if not height:
        return None
    try:
        # Public chain data goes in the CLEAR: the secure client speaks JSON
        # envelopes and cannot carry the zip (it read a JSON error instead of
        # the block - "File is not a zip file"). Integrity is the block hash.
        r = requests.get(f"{url}/chain/block/{int(height)}", timeout=30)
        if r.status_code != 200:
            return None
        import io as _io
        import zipfile
        with zipfile.ZipFile(_io.BytesIO(r.content)) as z:
            for name in z.namelist():
                if not (name.startswith("tx-") and name.endswith(".json")):
                    continue
                tx = json.loads(z.read(name).decode("utf-8"))
                if tx.get("type") != "coinbase":
                    continue
                total = 0
                for out in tx.get("outputs") or []:
                    if str(out.get("address")) == str(address):
                        try:
                            total += int(out.get("value") or 0)
                        except (TypeError, ValueError):
                            pass
                return total
    except Exception as e:  # noqa: BLE001
        logger.warning(f"could not verify the payout in block {height}: {e}")
    return None


def deliver_result(masters: list[str], primary: str, element: str, name: str,
                   pubkey_hash: str, struct_id: str, data: dict, logger,
                   attempts: int = 30, delay: int = 10,
                   wallet=None, public_key: str | None = None,
                   task: dict | None = None, state_path: str | None = None):
    """
    Looks for a master that will take a ready result (ready):
    GET /work/height (does it support the element) -> POST /register-worker with
    a nonce signature (worker_id + session) -> POST /submit-result ready.

    The ready request carries prev_id and nonce from the task: the work is bound
    to the chain head, and only a master with the same head can verify the frame
    (geometry == Generate(seed(prev_id, nonce))) and put it into a block.
    Registration is per master: another master's worker_id proves nothing, and
    without a key signature nobody accepts a ready result.
    """
    order = [primary] + [m for m in masters if m != primary]
    for attempt in range(1, attempts + 1):
        for url in order:
            try:
                r = _http().get(url + "/work/height",
                                params={"element": element}, timeout=10)
                if r.status_code != 200:
                    continue
                info = r.json()
                if info.get("status") != "ok":
                    logger.info(f"{url}: {info.get('status')} - skipping")
                    continue
                reg = _register_once(url + "/register-worker", name, pubkey_hash,
                                     public_key, wallet)
                if not reg:
                    logger.warning(f"{url}: registration with signature failed")
                    continue
                ready_data = dict(data or {})
                ready_data.pop("wfn_path", None)
                if state_path:
                    # another master - its own upload: its state is its own
                    sha = _upload_state(url, reg["session"], reg["worker_id"],
                                        struct_id, state_path, logger)
                    if not sha:
                        logger.warning(f"{url}: state was not uploaded")
                        continue
                    ready_data["state_sha256"] = sha
                if task:
                    # Binding to the head: (prev_id, nonce) is exactly the work the first
                    # master issued. Without it the new master can neither verify the frame
                    # nor put it into a block.
                    for field in ("prev_id", "nonce"):
                        if task.get(field) is not None:
                            ready_data[field] = task[field]
                sub = _http().post(url + "/submit-result", json={
                    "worker_id": reg["worker_id"],
                    "session": reg["session"],
                    "struct_id": struct_id,
                    "success": True,
                    "data": ready_data,
                    "ready": True,
                    "masters": alive_masters(masters),
                }, timeout=180)
                if sub.status_code != 200:
                    logger.warning(f"{url}: HTTP {sub.status_code}")
                    continue
                res = sub.json()
                if res.get("status") == "accepted":
                    got = _check_reward_in_chain(url, res.get("height"),
                                                 pubkey_hash, logger)
                    if got is not None and got <= 0:
                        logger.warning(
                            f"Master {url} accepted {struct_id}, but block "
                            f"{res.get('height')} has no output to my address - "
                            f"the reward was not paid.")
                    elif res.get("reward_paid") is not True and got is None:
                        logger.warning(
                            f"Master {url} accepted {struct_id}, but there is no payout "
                            f"confirmation (reward_paid={res.get('reward_paid')}, "
                            f"block {res.get('height')}).")
                    return url, res
                logger.warning(f"{url}: {res.get('status')} {res.get('reason', '')}")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"{url}: {e}")
        if attempt < attempts:
            logger.info(f"All masters are busy (attempt {attempt}/{attempts}), "
                        f"waiting {delay} s and retrying")
            time.sleep(delay)
    return None, None


def start_heartbeat(sessions: dict, lock: threading.Lock, logger,
                    interval: int = HEARTBEAT_SEC) -> threading.Thread:
    """Background heartbeat to EVERY master with a session.

    While CP2K runs (minutes to hours) the master must see that the task is not
    abandoned: without a heartbeat it hands it to another one only after the
    task_timeout_sec (hours/days).

    The worker talks to several masters, so the session is per master
    (another master's worker_id/session proves nothing) - and the heartbeat
    goes to each of them.
    """
    def loop():
        while True:
            with lock:
                items = list(sessions.items())
            for url, rec in items:
                try:
                    r = _http().get(url + "/heartbeat",
                                    params={"worker_id": rec["worker_id"],
                                            "session": rec["session"]},
                                    timeout=5)
                    if r.status_code in (400, 403):
                        # the master restarted and forgot the session: reset,
                        # the task loop will re-register on the next poll
                        with lock:
                            if sessions.get(url) is rec:
                                sessions.pop(url, None)
                        logger.warning(f"{url}: session is invalid - "
                                       f"will re-register on the next request")
                except Exception:  # noqa: BLE001
                    pass          # network gone - stay quiet, the task must not die
            time.sleep(interval)

    th = threading.Thread(target=loop, daemon=True, name="heartbeat")
    th.start()
    return th


def _session_for(url: str, name: str, pubkey_hash: str, public_key: str,
                 wallet, sessions: dict, lock: threading.Lock, logger):
    """Session at a master: its own registration, one per address.

    Without registration at a specific master its `/get-task` and
    `/submit-result` answer 400/403 - one master's worker_id proves nothing to another.
    """
    with lock:
        rec = sessions.get(url)
    if rec:
        return rec
    try:
        reg = _register_once(url.rstrip("/") + "/register-worker", name,
                             pubkey_hash, public_key, wallet)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"{url}: registration failed ({e})")
        return None
    if not reg:
        logger.warning(f"{url}: registration with signature failed")
        return None
    rec = {"worker_id": reg["worker_id"], "session": reg["session"]}
    with lock:
        sessions[url] = rec
    logger.info(f"Registered at {url}: {rec['worker_id']}")
    return rec


def _fetch_task(masters: list[str], name: str, pubkey_hash: str,
                public_key: str, wallet, sessions: dict,
                lock: threading.Lock, logger, start_index: int = 0):
    """Polls masters in a circle until someone gives a task.

    The worker is independent: it takes work from any master in the list, not
    only the first. Returns (url, rec, task, statuses) or
    (None, None, None, statuses) - statuses are for the log.
    """
    statuses = []
    n = max(1, len(masters))
    for k in range(n):
        url = masters[(start_index + k) % n]
        rec = _session_for(url, name, pubkey_hash, public_key, wallet,
                           sessions, lock, logger)
        if rec is None:
            statuses.append(f"{url}: no session")
            continue
        try:
            r = _http().get(url + "/get-task",
                            params={"worker_id": rec["worker_id"],
                                    "session": rec["session"]},
                            timeout=10)
            if r.status_code in (400, 403):
                with lock:
                    sessions.pop(url, None)
                statuses.append(f"{url}: session is invalid")
                continue
            r.raise_for_status()
            data = r.json()
        except Exception as e:  # noqa: BLE001
            statuses.append(f"{url}: {type(e).__name__}")
            continue
        status = data.get("status")
        if status == "ok" and data.get("task"):
            return url, rec, data["task"], statuses
        statuses.append(f"{url}: {status}")
    return None, None, None, statuses


def main():
    # Read environment variables passed through Docker (or fall back to defaults)
    cfg_defaults = _config_defaults()
    default_server = os.environ.get("MASTER_HOST", "host.docker.internal")
    # The worker is a client and does not listen on a port; this is the default
    # MASTER port. For a CLI without --master: MASTER_PORT or 8000. In the panel
    # the master address is set in full (host:port), so a separate key is not needed.
    default_port = int(os.environ.get("MASTER_PORT") or 8000)

    parser = argparse.ArgumentParser(description="Start the CP2K worker")
    parser.add_argument("--port", type=int, default=default_port, help="main.py server port")
    parser.add_argument("--server", type=str, default=default_server, help="main.py server host")
    parser.add_argument("--retry-delay", type=int, default=RETRY_DELAY, help="pause between connection attempts (s)")
    parser.add_argument("--name", type=str, default=None,
                        help="process label for logs and the panel")
    parser.add_argument("--wallet", type=str, default=None,
                        help="wallet name (otherwise WORKER_WALLET); wallets are created "
                             "explicitly: wallet.py create --name NAME")
    parser.add_argument("--password", type=str, default=None,
                        help="worker wallet password (otherwise WORKER_PASSWORD or a prompt)")
    parser.add_argument("--master", action="append", default=None,
                        help="master URL (several allowed); the first one is the main")
    parser.add_argument("--verbose", dest="verbose", action="store_true", default=None,
                        help="verbose CP2K log (by default - as sent by the master)")
    parser.add_argument("--no-verbose", dest="verbose", action="store_false",
                        help="do not print SCF steps")
    args = parser.parse_args()

    # CP2K build fingerprint: computing with a foreign build is pointless - the
    # master will drop the state anyway (different arithmetic/format) while the
    # hours are already spent. The worker only prepares the initial state: the
    # master runs the SCF from the submitted .wfn itself and takes E/forces ONLY
    # from its own run. So a foreign build at the worker is a warning, not a
    # refusal to start: otherwise a cluster worker would never join the network.
    build = cp2k_runner.cp2k_build(cfg_defaults)
    if cp2k_runner.cp2k_build_allowed(build):
        print(f"CP2K build: {build}")
    elif cp2k_runner.cp2k_build_identified(build):
        print(f"WARN CP2K {build} is not in the network build list.")
        print("  Computing is allowed: the master will repeat the SCF with its own build.")
        print(f"  Standard builds: {', '.join(cp2k_runner.CP2K_BUILD_EXPECTED)}")
        print("  Own network build: CP2K_ALLOW_BUILD=<digest>")
    else:
        print("WARN CP2K_BUILD is not set - the build was not checked (old image or run outside it)")

    base_url = f"http://{args.server}:{args.port}"
    masters = _masters_list(base_url, args.master)

    # PROJECT_ROOT is computed above taking src/<role>/ into account: after moving
    # the worker into src/worker/ a local dirname(dirname(__file__)) pointed at
    # src, and the worker would look for the wallet in src/results (caught in review).
    project_root = PROJECT_ROOT
    results_root = os.path.join(project_root, "results")
    log_dir = os.path.join(results_root, "worker_logs")

    # A wallet is a self-contained entity: it is not "the worker's" and is not
    # created on the fly. The worker opens a wallet by name and password (the same
    # results/keys.db). The process name below is only a label for logs and the panel.
    worker_name = args.name or identity.new_worker_name()
    conn = wallet_store.open_db(os.path.join(results_root, "keys.db"))
    try:
        wallet = wallet_store.open_wallet(
            conn, args.wallet or os.environ.get("WORKER_WALLET"),
            _worker_password(args.password))
    except wallet_store.WalletError as e:
        print(f"FAIL {e}")
        sys.exit(2)

    key = wallet.latest_key()
    pubkey_hash = key["address"]
    public_key = key["public_key"]

    # Transport encryption: the X25519 key is derived from the wallet seed.
    # The master key is remembered on first contact (results/worker_trust.json).
    global CLIENT
    try:
        from ..transport.client import SecureClient
        trust_path = os.path.join(results_root, "worker_trust.json")
        CLIENT = SecureClient(wallet.private_seed(key["address"]), trust_path)
    except Exception as e:  # noqa: BLE001
        print(f"WARN transport encryption unavailable ({e}); a master will answer 426 over the network")
        CLIENT = None

    # Registration is blocking (the worker does not start "into the void"), but
    # is not tied to the first address: a live master is searched in the whole list.
    # Other masters are met lazily - when looking for work or carrying a ready result.
    #
    reg, primary = register_with_retry(masters, worker_name, pubkey_hash,
                                       public_key, wallet=wallet,
                                       retry_delay=args.retry_delay)
    sessions: dict[str, dict] = {
        primary: {"worker_id": reg["worker_id"], "session": reg["session"]}}
    sessions_lock = threading.Lock()
    worker_id, _session = reg["worker_id"], reg["session"]

    logger = setup_logger(worker_id, log_dir)
    logger.info(f"Worker {worker_id} registered (name={worker_name}, "
                f"address={pubkey_hash[:16]}...). Logs: {log_dir}/{worker_id}.log")
    logger.info(f"Wallet '{wallet.name}': {len(wallet.keys())} address(es), "
                f"rewards go to {key['address'][:16]}...")
    if len(masters) > 1:
        logger.info(f"Masters in the list: {len(masters)} - taking work from any: "
                    + ", ".join(masters))

    # heartbeat - to every master with a session
    start_heartbeat(sessions, sessions_lock, logger)
    logger.info(f"Heartbeat every {HEARTBEAT_SEC} s to every master - it sees "
                f"a missing worker in minutes, not in task_timeout_sec")

    logger.info("Polling the task queue (any master from the list)...")
    last_peer_refresh = 0.0
    rr = 0

    try:
        while True:
            try:
                if time.time() - last_peer_refresh > PEER_REFRESH_SEC:
                    last_peer_refresh = time.time()
                    refresh_masters(masters, logger, _http())

                url, rec, task, statuses = _fetch_task(
                    masters, worker_name, pubkey_hash, public_key, wallet,
                    sessions, sessions_lock, logger, rr)
                if task is None:
                    rr = (rr + 1) % max(1, len(masters))
                    if any("empty" not in st for st in statuses):
                        logger.info("No work: " + "; ".join(statuses))
                    time.sleep(3)
                    continue
                if url in masters:
                    rr = masters.index(url)

                struct_id = task["struct_id"]
                n_atoms = int(task["n_atoms"])
                if not 1 <= n_atoms <= consensus.MAX_TASK_ATOMS:
                    logger.error(f"task {struct_id}: n_atoms {n_atoms} outside "
                                 f"1..{consensus.MAX_TASK_ATOMS} - skipping")
                    continue
                if not isinstance(task.get("geometry"), list) \
                        or len(task["geometry"]) != n_atoms:
                    logger.error(f"task {struct_id}: geometry does not "
                                 f"match n_atoms - skipping")
                    continue
                dim = int(task.get("dim", 3))
                # Physics from the task, execution local (see _local_cfg):
                # the master must not choose the binary and directories of the worker.
                cfg = _local_cfg(task["cfg"], project_root, results_root,
                                 verbose=args.verbose)
                os.makedirs(cfg["output_dir"], exist_ok=True)

                logger.info(f"Got task {struct_id} from {url}: element "
                            f"{cfg['element']} ({cfg['potential']}), n={n_atoms}, dim={dim}")

                success, data = run_task(task, cfg, logger, verbose=args.verbose)

                if success:
                    logger.info(f"Result {struct_id} ready: sending "
                                f"-RESTART.wfn and geometry to {url}")
                else:
                    logger.error(f"Task {struct_id} was not completed: "
                                 f"{data.get('message')}")

                send_data = {k: v for k, v in data.items() if k != "wfn_path"}
                if success:
                    sha = _upload_state(url, rec["session"], rec["worker_id"],
                                        struct_id, data.get("wfn_path"), logger)
                    if sha:
                        send_data["state_sha256"] = sha
                    else:
                        logger.warning("state was not uploaded - another master will "
                                       "accept the submission")

                accepted = False
                sub_data = {}
                try:
                    sub_resp = _http().post(url + "/submit-result", json={
                        "worker_id": rec["worker_id"],
                        "session": rec["session"],
                        "struct_id": struct_id,
                        "success": success,
                        "data": send_data,
                        # The worker is a client without a port: the network learns about live
                        # masters only through such submissions.
                        "masters": alive_masters(masters),
                    }, timeout=180)
                    sub_resp.raise_for_status()
                    sub_data = sub_resp.json() or {}
                    status = sub_data.get("status")
                except Exception as e:  # noqa: BLE001
                    status = f"{type(e).__name__}: {e}"
                    logger.warning(f"Master {url} did not accept the submission ({status})")
                else:
                    accepted = status == "accepted"
                    if accepted:
                        logger.info(f"Result {struct_id} accepted by master "
                                    f"{url} ({status}), block "
                                    f"{sub_data.get('block')}, height "
                                    f"{sub_data.get('height')}")
                        got = _check_reward_in_chain(
                            url, sub_data.get("height"), pubkey_hash, logger)
                        if got is not None and got <= 0:
                            logger.warning(
                                f"Master {url} accepted {struct_id}, but block "
                                f"{sub_data.get('height')} has no output to my "
                                f"address - the reward was not paid.")
                        elif (sub_data.get("reward_paid") is not True
                              and got is None):
                            logger.warning(
                                f"Master {url} accepted {struct_id}, but there is "
                                f"no payout confirmation "
                                f"(reward_paid={sub_data.get('reward_paid')}).")
                    else:
                        logger.warning(f"Master {url} did not accept ({status})"
                                       + (f": {sub_data.get('reason')}"
                                          if sub_data.get("reason") else ""))

                if accepted:
                    continue
                if not success:
                    logger.warning("The calculation failed - sending the result to nobody")
                    continue
                # There is work, but this master did not take it (busy, unreachable,
                # task withdrawn, block not assembled): carry it to another master from
                # the list. It will verify by (prev_id, nonce) and, if the head is the
                # same, put it into its own block.
                logger.info(f"Looking for another master for {struct_id} "
                            f"({len(masters)} in the list)")
                target, res = deliver_result(
                    masters, url, cfg["element"], worker_name,
                    pubkey_hash, struct_id, data, logger,
                    wallet=wallet, public_key=public_key, task=task,
                    state_path=data.get("wfn_path"))
                if target:
                    logger.info(f"Work {struct_id} accepted by master {target} "
                                f"({res.get('kept')})")
                else:
                    logger.error(f"Work {struct_id} was not accepted by any master "
                                 f"({len(masters)} in the list)")

            except requests.exceptions.HTTPError as http_err:
                logger.warning(f"HTTP error: {http_err}. "
                               f"Retry in {args.retry_delay} s")
                time.sleep(args.retry_delay)
            except requests.exceptions.RequestException as re_err:
                logger.warning(f"Network error: {re_err}. "
                               f"Retry in {args.retry_delay} s")
                time.sleep(args.retry_delay)
            except Exception as ex:  # noqa: BLE001
                logger.exception(f"Unexpected error in the worker loop: {ex}")
                time.sleep(3)

    except KeyboardInterrupt:
        logger.info("Worker stopped by the user.")


if __name__ == "__main__":
    main()
