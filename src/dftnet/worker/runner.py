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

from ..core import cli, identity
from ..core.paths import project_root
from ..protocol import consensus, crypto
from ..wallet import store as wallet_store
from . import client, cp2k_verify
from . import cp2k as cp2k_runner
from . import status as worker_status
from .client import (  # noqa: F401 - the entry point re-exports what tests use
    HEARTBEAT_SEC,
    RETRY_DELAY,
    _check_reward_in_chain,
    _fetch_task,
    _register_once,
    _upload_state,
    deliver_result,
    register_with_retry,
    start_heartbeat,
)

# _MASTER_STATE is the same dict object masters.py uses: tests clear it to
# reset liveness, and they reach it through this module (historical name).
from .masters import (  # noqa: F401
    _MASTER_STATE,
    PEER_REFRESH_SEC,
    _masters_list,
    alive_masters,
    default_priority,
    refresh_masters,
)

# Project root is found by a marker file (repo and sandbox layouts).
_HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = project_root(_HERE)


def worker_config_path(explicit: str | None = None) -> str | None:
    """Path of worker.json: --config, then <project>/src/, <project>/, here."""
    if explicit:
        return os.path.abspath(str(explicit))
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(PROJECT_ROOT, "src", WORKER_CONFIG_NAME),
                 os.path.join(PROJECT_ROOT, WORKER_CONFIG_NAME),
                 os.path.join(here, WORKER_CONFIG_NAME)):
        if os.path.isfile(path):
            return path
    return None


def load_worker_config(explicit: str | None = None) -> dict:
    """Worker-local settings from worker.json (never the master's config.json).

    The worker owns its CP2K binary, threads, SCF limit and timeout; the master
    owns the chain, the wallet and the node policy. A shared file let the two
    roles overwrite each other's settings, so they are separate files.

    Both a plain value and {"value": ..., "help": ...} are accepted, so the
    panel can keep help texts next to the values like it does in config.json.
    A missing file is not an error: the defaults below apply.
    """
    path = worker_config_path(explicit)
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as e:
        logging.getLogger("worker").warning(
            "%s is not readable (%s) - using defaults", path, e)
        return {}
    if not isinstance(raw, dict):
        logging.getLogger("worker").warning(
            "%s is not an object - using defaults", path)
        return {}
    return {k: (v.get("value") if isinstance(v, dict) and "value" in v else v)
            for k, v in raw.items()}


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
# Worker-local settings live in src/worker.json - a file of its own, not the
# master's config.json: the two roles are configured on their own machines and
# must not overwrite each other. Env still wins over the file.
WORKER_CONFIG_NAME = "worker.json"
# Defaults; the operator may raise them per worker (worker.json, env wins) for
# a slowly converging system (TODO §8).
LOCAL_CP2K_TIMEOUT = 86400
MAX_LOCAL_SCF = 10_000
# The master accepts a state only if the SCF from it converges in 3 steps. Do
# the same check here before uploading; on failure continue the SCF from this
# state with eps_scf/10 and max_scf*2 (one retry by default).
SCF_PRECHECK_RETRIES = 1
SCF_PRECHECK_FACTOR = 0.1
_SYMBOL_RE = re.compile(r"^[A-Z][a-z]?$")


def _local_cfg(task_cfg: dict, project_root: str, results_root: str,
               verbose: bool | None = None,
               worker_cfg: dict | None = None) -> dict:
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
    local = worker_cfg if worker_cfg is not None else load_worker_config()
    cp2k = local.get("cp2k") if isinstance(local.get("cp2k"), dict) else {}
    cfg["cp2k_cmd"] = os.environ.get("CP2K_CMD") or str(
        cp2k.get("command") or "cp2k")

    # Execution, not physics: mpi_ranks/omp_threads/print_level define how to
    # compute on THIS node. They are not part of consensus (protocol v8), so they
    # come from the worker's own worker.json even if the master sent a profile:
    # env beats the file.
    for key, env_name in (("mpi_ranks", "WORKER_MPI_RANKS"),
                          ("omp_threads", "WORKER_OMP_THREADS"),
                          ("print_level", "WORKER_PRINT_LEVEL"),
                          # stopping rules of a slow run (TODO §8)
                          ("cp2k_timeout_sec", "WORKER_CP2K_TIMEOUT"),
                          ("max_scf", "WORKER_MAX_SCF")):
        raw = os.environ.get(env_name)
        value = raw if raw not in (None, "") else cp2k.get(key)
        if value is None:
            continue
        try:
            if key == "print_level":
                cfg[key] = str(value)
            else:
                number = int(value)
                if key in ("cp2k_timeout_sec", "max_scf") and number <= 0:
                    raise ValueError(value)
                cfg[key] = number
        except (TypeError, ValueError):
            print(f"[Worker] ! worker.json -> cp2k.{key}={value!r} - skipping")
    # Limits of a slow run (TODO §8): a stopping rule, not physics. Env wins,
    # then worker.json -> cp2k, then the default; max_scf falls
    # back to the master's profile value carried by the task. The block keeps
    # the profile and the master re-runs the state with RESTART_VERIFY_SCF = 3,
    # so a bigger local limit changes neither the block nor the acceptance - it
    # only lets a slowly converging system finish.
    cfg.setdefault("cp2k_timeout_sec", LOCAL_CP2K_TIMEOUT)
    if int(cfg.get("max_scf") or 0) > MAX_LOCAL_SCF:
        cfg["max_scf"] = MAX_LOCAL_SCF
    cfg["output_dir"] = out_dir
    cfg["failed_ids_file"] = os.path.join(out_dir, f"{element}_failed_ids.txt")
    if verbose is not None:
        cfg["verbose_cp2k"] = bool(verbose)
    else:
        cfg.setdefault("verbose_cp2k", bool(local.get("verbose_cp2k", True)))
    return cfg


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()



def _worker_password() -> str | None:
    """Worker password: WORKER_PASSWORD (env) -> interactive prompt."""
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
        piece = cp2k_runner.isolated_atom_config(cfg, sym)
        piece["species"] = [sym]
        piece["isolated_atom_energy_file"] = os.path.join(
            cfg["output_dir"], f"{sym}_isolated_atom_energy.txt")
        value = cp2k_runner.calculate_isolated_atom_energy(piece)
        if value is None:
            return None, ("system", f"isolated atom {sym} did not converge")
        out[sym] = float(value)
        logger.info(f"Isolated atom {sym}: {out[sym]:.6f} eV")
    return out, None


TASK_HEAD_CHECK_SEC = 20   # how often a running task checks the master's head


def _watch_task_head(url: str, task: dict, cancel: threading.Event,
                     stop: threading.Event, logger) -> None:
    """Stop CP2K when the master's head moves past the task's prev_id.

    The heartbeat only proves the worker is alive; it does not notice that the
    block being computed can no longer extend the chain. A short poll of
    /chain/height is enough: if head_sha256 != task.prev_id, the result would be
    rejected as stale anyway, so kill the run and ask for a new task.
    """
    want = str(task.get("prev_id") or "")
    if not want:
        return
    while not stop.wait(TASK_HEAD_CHECK_SEC):
        try:
            r = client._http().get(url + "/chain/height", timeout=5)
            if r.status_code != 200:
                continue
            head = str((r.json() or {}).get("head_sha256") or "")
        except Exception:  # noqa: BLE001
            continue
        if head and head != want:
            logger.info(f"Task {task.get('struct_id')}: master head moved "
                        f"{want[:12]}... -> {head[:12]}... - cancelling CP2K")
            cancel.set()
            return


def run_task(task: dict, cfg: dict, logger, verbose: bool | None = None,
             cancel: threading.Event | None = None):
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

    def _run_once(restart_wfn: str | None = None):
        started = time.time()
        try:
            cancel_kw = {"cancel": cancel} if cancel is not None else {}
            out = cp2k_runner.run_dft_for_single_structure(
                coords=coords, n_atoms=n_atoms, dim=dim,
                struct_id=struct_id, cfg=cfg, save_wfn=True,
                force_recompute=restart_wfn is not None,
                restart_wfn=restart_wfn, **cancel_kw)
        except Exception as ex:  # noqa: BLE001
            logger.exception(f"Error while running {struct_id}")
            return None, time.time() - started, {
                "error": True, "reason_kind": "system",
                "message": f"{type(ex).__name__}: {ex}"}
        spent = time.time() - started
        if out.get("error"):
            kind = _failure_kind(out)
            logger.error(f"Run {struct_id} failed: rc={out.get('rc')}, "
                         f"reason {kind}")
            return None, spent, {
                "error": True, "reason_kind": kind, "rc": out.get("rc"),
                "timeout": bool(out.get("timeout")),
                "message": f"CP2K error (rc={out.get('rc')})"}
        if out.get("cancelled"):
            return out, spent, {
                "error": True, "cancelled": True, "reason_kind": "system",
                "message": "cancelled: the master head moved"}
        if not out.get("scf_converged", False):
            msg = (f"SCF did not converge ({out.get('scf_steps')} steps)"
                   if out.get("scf_steps") else "SCF did not converge")
            logger.warning(f"Run {struct_id}: {msg}")
            return out, spent, {
                "error": True, "reason_kind": "scf", "nonconverged": True,
                "scf_steps": out.get("scf_steps"), "message": msg}
        path = out.get("wfn_path")
        if not path or not os.path.exists(path):
            logger.error("CP2K did not create a state file (-RESTART.wfn)")
            return None, spent, {
                "error": True, "reason_kind": "system",
                "message": "CP2K did not create a state file (-RESTART.wfn)"}
        return out, spent, None

    base_eps = float(cfg.get("eps_scf") or 1e-6)
    base_max_scf = int(cfg.get("max_scf") or 200)
    res = None
    wfn_path = None
    elapsed = 0.0
    for attempt in range(SCF_PRECHECK_RETRIES + 1):
        res, spent, problem = _run_once(wfn_path if attempt else None)
        elapsed += spent
        if problem:
            # A run that used up max_scf may still be continued from its state:
            # more steps often finish the OT tail. Divergence/timeout are final.
            if (problem.get("nonconverged") and res is not None
                    and attempt < SCF_PRECHECK_RETRIES):
                candidate = res.get("wfn_path")
                if candidate and os.path.exists(candidate):
                    wfn_path = candidate
                    cfg["max_scf"] = base_max_scf * (2 ** (attempt + 1))
                    logger.warning(
                        f"Run {struct_id}: SCF did not converge in "
                        f"{res.get('scf_steps')} steps; continuing from the state "
                        f"with max_scf={cfg['max_scf']}")
                    continue
            return False, problem
        wfn_path = res["wfn_path"]
        try:
            check = cp2k_verify.verify_state_from_wfn(
                coords, wfn_path, dict(cfg, eps_scf=base_eps),
                project=f"precheck_{struct_id}",
                max_scf=cp2k_verify.RESTART_VERIFY_SCF, verbose=False)
        except Exception as ex:  # noqa: BLE001
            logger.exception(f"Local 3-step check failed to run for {struct_id}")
            return False, {"error": True, "reason_kind": "system",
                           "message": f"{type(ex).__name__}: {ex}"}
        if check.get("ok"):
            logger.info(f"Run {struct_id}: local 3-step check passed")
            break
        reason = str(check.get("reason") or "not stationary")
        if attempt >= SCF_PRECHECK_RETRIES:
            logger.error(f"Run {struct_id}: local 3-step check failed after "
                         f"{attempt + 1} run(s): {reason}")
            return False, {"error": True, "reason_kind": "scf",
                           "message": f"state is not stationary: {reason}"}
        cfg["eps_scf"] = base_eps * (SCF_PRECHECK_FACTOR ** (attempt + 1))
        cfg["max_scf"] = base_max_scf * (2 ** (attempt + 1))
        logger.warning(f"Run {struct_id}: local 3-step check failed ({reason}); "
                       f"continuing from the state with eps_scf="
                       f"{cfg['eps_scf']:.1e}, max_scf={cfg['max_scf']}")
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



def main():
    cli.refuse_password_flag("WORKER_PASSWORD")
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
    parser.add_argument("--config", type=str, default=None,
                        help="worker settings file (default: src/worker.json); "
                             "the master's config.json is never read")
    parser.add_argument("--wallet", type=str, default=None,
                        help="legacy: wallet name (otherwise WORKER_WALLET); the "
                             "worker proves it owns the payout address. Prefer "
                             "--reward-address")
    parser.add_argument("--reward-address", type=str, default=None,
                        help="payable dft1... address the block reward goes to "
                             "(otherwise WORKER_REWARD_ADDRESS); no wallet is used")
    parser.add_argument("--master", action="append", default=None,
                        help="master URL (several allowed); the first one is the main")
    parser.add_argument("--priority-master", type=str, default=None,
                        help="master asked for work FIRST (the panel's paperclip); "
                             "the others are asked only when it has no task. "
                             "Default: the master on 127.0.0.1, if there is one")
    parser.add_argument("--verbose", dest="verbose", action="store_true", default=None,
                        help="verbose CP2K log (by default - as sent by the master)")
    parser.add_argument("--no-verbose", dest="verbose", action="store_false",
                        help="do not print SCF steps")
    args = parser.parse_args()

    # Worker-local settings: its own file, never the master's config.json.
    worker_cfg = load_worker_config(args.config)
    cp2k_cfg = worker_cfg.get("cp2k") if isinstance(worker_cfg.get("cp2k"), dict) else {}
    if cp2k_cfg.get("data_dir"):
        os.environ.setdefault("CP2K_DATA_DIR", str(cp2k_cfg["data_dir"]))
    cp2k_cmd = os.environ.get("CP2K_CMD") or str(cp2k_cfg.get("command") or "cp2k")

    # CP2K build fingerprint: computing with a foreign build is pointless - the
    # master will drop the state anyway (different arithmetic/format) while the
    # hours are already spent. The worker only prepares the initial state: the
    # master runs the SCF from the submitted .wfn itself and takes E/forces ONLY
    # from its own run. So a foreign build at the worker is a warning, not a
    # refusal to start: otherwise a cluster worker would never join the network.
    build = cp2k_runner.cp2k_build({"cp2k_cmd": cp2k_cmd})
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
    given = getattr(args, "priority_master", None)
    note = ""
    if given is None:
        # Default: the master on THIS machine (the worker usually runs next to
        # one). An explicit --priority-master overrides; no local master means no
        # preference at all.
        priority = default_priority(masters)
        note = " (default, local)" if priority else ""
    else:
        priority = str(given).strip().rstrip("/") or None
    if priority:
        if priority not in masters:
            masters.insert(0, priority)
        print(f"Priority master{note}: {priority} - asked for work first; the "
              f"others only when it has none")

    # PROJECT_ROOT is computed above taking src/<role>/ into account: after moving
    # the worker into src/worker/ a local dirname(dirname(__file__)) pointed at
    # src, and the worker would look for the wallet in src/results (caught in review).
    project_root = PROJECT_ROOT
    # WORKER_RESULTS_DIR overrides worker.json for container runs: the panel and
    # run.sh pass one results root, and an absolute path is used as is.
    worker_results = (os.environ.get("WORKER_RESULTS_DIR")
                      or worker_cfg.get("results_dir") or "results")
    results_root = os.path.join(project_root, str(worker_results))
    # Logs are central (outside the chain results): logs/workers/<id>.log.
    log_dir = os.path.join(PROJECT_ROOT, "logs", "workers")

    worker_name = args.name or identity.new_worker_name()
    if args.name is None:
        print(f"worker name {worker_name} is random: pass --name to keep this "
              f"worker's identity across restarts")

    # Transport encryption: the node key is the worker's own (transport.identity),
    # not a wallet key. In the pool mode the same key signs the registration
    # nonce, so it is loaded before the payout decision.
    node_seed = None
    try:
        from ..transport import identity as node_identity
        from ..transport.client import SecureClient
        trust_path = os.path.join(results_root, "worker_trust.json")
        node_seed = node_identity.load_or_create(
            node_identity.path_for(results_root, "worker", worker_name))
        client.CLIENT = SecureClient(node_seed, trust_path)
    except Exception as e:  # noqa: BLE001
        print(f"WARN transport encryption unavailable ({e}); a master will answer 426 over the network")
        client.CLIENT = None

    # Payout: a reward ADDRESS by default (pool style), or the legacy wallet.
    reward = (args.reward_address or os.environ.get("WORKER_REWARD_ADDRESS")
              or "").strip()
    wallet_name = args.wallet or os.environ.get("WORKER_WALLET")
    wallet = None
    if reward:
        if not crypto.address_is_valid(reward):
            print(f"FAIL reward address {reward!r} is not a payable dft1... address")
            sys.exit(2)
        if node_seed is None:
            print("FAIL the node identity is unavailable - cannot sign the registration")
            sys.exit(2)
        from ..transport import secure as transport_secure
        ed_seed = transport_secure.node_ed_seed(node_seed)
        pubkey_hash = reward
        public_key = crypto.public_key_from_seed(ed_seed).hex()
        client.PAYOUT_SIGNER = lambda msg: crypto.sign(ed_seed, msg)
    elif wallet_name:
        conn = wallet_store.open_db(os.path.join(results_root, "keys.db"))
        try:
            wallet = wallet_store.open_wallet(conn, wallet_name, _worker_password())
        except wallet_store.WalletError as e:
            print(f"FAIL {e}")
            sys.exit(2)
        key = wallet.latest_key()
        pubkey_hash = key["address"]
        public_key = key["public_key"]
    else:
        print("FAIL a worker needs a reward address: --reward-address "
              "(or WORKER_REWARD_ADDRESS). The legacy --wallet still works.")
        sys.exit(2)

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
    # The panel shows which system this process computes NOW: a worker has no
    # port to ask, and the master that issued the task may be out of its reach.
    status = worker_status.WorkerStatus(project_root, worker_name)
    status.update(worker_id=worker_id)
    status.idle()
    if wallet is not None:
        logger.info(f"Wallet '{wallet.name}': {len(wallet.keys())} address(es), "
                    f"rewards go to {key['address'][:16]}...")
    else:
        logger.info(f"Reward address {pubkey_hash}; node key {public_key[:16]}... "
                    f"(no wallet involved)")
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
            # No task in hand between iterations; a long run_task stays inside
            # one iteration, so "working" is not cleared by this call.
            status.idle()
            try:
                if time.time() - last_peer_refresh > PEER_REFRESH_SEC:
                    last_peer_refresh = time.time()
                    refresh_masters(masters, logger, client._http())

                url, rec, task, statuses = _fetch_task(
                    masters, worker_name, pubkey_hash, public_key, wallet,
                    sessions, sessions_lock, logger, rr, priority=priority)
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
                                 verbose=args.verbose, worker_cfg=worker_cfg)
                os.makedirs(cfg["output_dir"], exist_ok=True)

                logger.info(f"Got task {struct_id} from {url}: element "
                            f"{cfg['element']} ({cfg['potential']}), n={n_atoms}, dim={dim}")
                status.working(element=cfg["element"],
                               potential=cfg.get("potential"),
                               n_atoms=n_atoms, dim=dim,
                               struct_id=str(struct_id), master=url,
                               started_at=time.time())

                cancel = threading.Event()
                stop = threading.Event()
                watcher = threading.Thread(
                    target=_watch_task_head,
                    args=(url, task, cancel, stop, logger),
                    daemon=True, name=f"head:{struct_id}")
                watcher.start()
                try:
                    success, data = run_task(task, cfg, logger,
                                             verbose=args.verbose,
                                             cancel=cancel)
                finally:
                    stop.set()

                if data.get("cancelled"):
                    success = False
                    logger.info(f"Task {struct_id} cancelled: the master moved "
                                f"to a new head; asking for new work")
                elif success:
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
                    sub_resp = client._http().post(url + "/submit-result", json={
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
                status_text = str(status or "")
                if status_text in client.FINAL_STATUSES:
                    logger.warning(
                        f"Master {url} rejected the result "
                        f"({sub_data.get('reason') or status_text}); the task is back "
                        f"in the queue - not retrying")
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
        status.clear()


if __name__ == "__main__":
    main()
