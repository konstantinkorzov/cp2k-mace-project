#!/usr/bin/env python3
"""
Offline tests of the zero-trust architecture (CP2K is NOT required).

Project modules are imported from `src/` directly; only stubs of heavy
dependencies (fastapi, uvicorn, pydantic, mace, ase, find_minimum, xyz_to_html)
are written into `_test_env/`. The S_master matrix is emulated by an analytic
synthetic function fake_overlap(), so the checks run without CP2K.

Run (from the project root):
    python3 test/test_zero_trust.py

What is checked:
  * parsing AO matrices from the CP2K log;
  * recovery of (lambda, C) from H and S (Lowdin);
  * master verification rules (what they catch and what they do not);
  * "deep" selective energy checking;
  * worker structure generation and payload assembly with matrices;
  * writing results only after successful verification;
  * building the task queue from config.json.
"""

import base64
import functools
import gzip
import hashlib
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import time
import types

import numpy as np

TEST_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(TEST_DIR)
SRC = os.path.join(PROJECT_ROOT, "src")
ENV = os.path.join(TEST_DIR, "_test_env")

sys.path.insert(0, TEST_DIR)
from _maturity import relax  # noqa: E402

RESULTS = []

# An identity for fixtures that never create a real block 1 (synthetic UTXO
# snapshots, shape checks). A real chain takes its id from its first block.
TEST_FORKID = "cd" * 32
# Wallet passwords: the policy (12+) applies when one is SET, and the
# tests create wallets through the same API the CLI uses.
WALLET_PW = "test-wallet-12"
WALLET_PW2 = "test-wallet-34"


def bech(seed: str) -> str:
    """A valid hybrid address from arbitrary bytes (no private key needed)."""
    from dftnet.protocol import pq
    raw = hashlib.sha256((seed * 32).encode("utf-8")).digest()
    pq_pub = pq.public_from_seed(pq.seed_from_ed25519(raw))
    return crypto.address_v2_from_keys(raw, pq_pub)


def v2_addr(seed: bytes) -> str:
    """Hybrid address of an Ed25519 seed (PQ seed is derived from it)."""
    from dftnet.protocol import pq
    pub = crypto.public_key_from_seed(seed)
    pq_pub = pq.public_from_seed(pq.seed_from_ed25519(seed))
    return crypto.address_v2_from_keys(pub, pq_pub)


def pq_entry(seed: bytes, tid_hex: str) -> dict:
    """The ML-DSA-65 witness entry for a transaction signed by `seed`."""
    from dftnet.protocol import pq
    pq_seed = pq.seed_from_ed25519(seed)
    return {"key": pq.public_from_seed(pq_seed).hex(),
            "signature": pq.sign(pq_seed, bytes.fromhex(tid_hex)).hex()}


def quota_ok(worker_id, kind="normal"):
    """The acceptance quota as tests see it: module rule, live master wiring.

    Same call the master makes (`quotas.Bound.ok`), but without reaching into
    the entry point for the rule itself.
    """
    return quotas.allow_for(quota, worker_id, kind,
                            registered_workers=master_state.registered_workers,
                            history=workers.app_history().has_history,
                            limits=limits.quota_limits())



def sq_limits(n_atoms=None):
    """Hourly byte windows for state uploads, floors from the live limits."""
    return state_quota.limits(n_atoms, limits.state_floors())


def sq_ok(worker_id, size, ip=None, dry_run=False, n_atoms=None):
    return state_quota.check(state_q, worker_id, size, ip=ip,
                             floors=limits.state_floors(), n_atoms=n_atoms,
                             dry_run=dry_run)


def sq_left(worker_id, ip=None, n_atoms=None):
    return state_quota.left(state_q, worker_id, ip=ip,
                            floors=limits.state_floors(), n_atoms=n_atoms)


def sq_refund(worker_id, size, ip=None):
    state_quota.refund(state_q, worker_id, size, ip=ip)



def expire_tasks(now=None):
    """Expire the leases the way the watchdog does (master.tasks.expire)."""
    return tasks.app_policy().expire(now, policy=main.EXPIRY)


def accept_peer(peer, seq, head, data):
    """A peer block through the module, wired the way the master wires it."""
    return peer_blocks.accept_peer_block(
        peer, seq, head, data,
        ctx=peer_blocks.PeerBlockContext(
            cfg=app_cfg, chain_lock=master_state.chain_lock, bad_peer=main._bad_peer,
            fetch_blob=functools.partial(blobs.fetch_blob, blobs.app_blobs(),
                                         cfg=app_cfg,
                                         max_bytes=64 * 1024 ** 2),
            peer_run=main._peer_wiring().peer_run,
            blobs=blobs.app_blobs(), verify_busy=verification.Busy,
            tol_prop=main.PEER_TOL_PROP,
            tol_force_ev_ang=main.PEER_TOL_FORCE_EV_ANG))


def reset_quota():
    """Clear the acceptance windows and the ready dedup (both live singletons)."""
    quota.reset()
    master_state.reset_ready()


def register_worker(name, pubkey_hash=None, public_key=None, **kw):
    """Register a worker through the module, wired like the master wires it."""
    return workers.register(
        workers.app_workers(master_state), name, pubkey_hash, public_key,
        ctx=workers.RegistrationContext(
            lock=main._STATE.task_queue_lock,
            max_workers=limits.max_registered_workers,
            max_per_address=limits.max_workers_per_address,
            session_max=main.WORKER_SESSION_MAX,
            forget_sec=main.WORKER_FORGET_SEC,
            requeue=tasks.app_policy().requeue_worker,
            drop=main._drop_worker_locked,
            reasons={"restarted": tr("worker restarted"),
                     "silent": tr("no connection"),
                     "keyless": tr("no key, master overloaded"),
                     "idle": tr("idle, master overloaded")}),
        **kw)


def incoming_trim(max_bytes, min_age=None):
    """Evict old uploads past the directory limit (master.states rule)."""
    return state_files.trim_incoming(
        app_cfg, max_bytes=int(max_bytes),
        min_age=main.INCOMING_MIN_AGE_SEC if min_age is None else min_age)


def incoming_sweep(max_age_sec=6 * 3600):
    """Remove abandoned uploads (master.states rule)."""
    return state_files.sweep_incoming(app_cfg, max_age_sec=max_age_sec)

def check(name, ok, extra=""):
    RESULTS.append((name, bool(ok), extra))
    print(f"[{'OK ' if ok else 'FAIL'}] {name} {extra}")


# ---------- isolated environment ----------
STUB_FILES = {
    "fastapi.py": '''
class HTTPException(Exception):
    def __init__(self, status_code=500, detail="", headers=None):
        self.status_code = status_code
        self.detail = detail
        self.headers = headers or {}
        super().__init__(detail)


class FastAPI:
    def __init__(self, *a, **k):
        pass

    def _deco(self, *a, **k):
        def wrap(f):
            return f
        return wrap

    get = _deco
    post = _deco
    delete = _deco
    middleware = _deco
''',
    "uvicorn.py": "def run(*a, **k):\n    pass\n",
    "pydantic.py": '''
class BaseModel:
    def __init__(self, **data):
        ann = {}
        for klass in reversed(type(self).__mro__):
            ann.update(getattr(klass, "__annotations__", {}) or {})
        for name in ann:
            setattr(self, name, data.get(name, None))
        for k, v in data.items():
            setattr(self, k, v)
''',
    "find_minimum.py": "def run_find_minimum(*a, **k):\n    return None\n",
    "xyz_to_html.py": "def structure_to_html(*a, **k):\n    return ''\n",
}


class _StateProxy:
    """Lazy access to the master state singleton (the same object main holds)."""

    def __getattr__(self, name):
        if name == "MEMPOOL":
            from dftnet.master.mempool import app_mempool
            return app_mempool().txs
        from dftnet.master.state import app_state
        return getattr(app_state(), name)

    def __setattr__(self, name, value):
        """A write must land on the live state, not on this proxy."""
        from dftnet.master.state import app_state
        setattr(app_state(), name, value)


master_state = _StateProxy()


def prepare_env():
    """Write stubs of the heavy dependencies; the project itself comes from src.

    No copies: `src` is on sys.path, so a test runs the very files the master
    runs (config.json, elements.json and src/locales are read from there). The
    sandbox keeps only the stubs that stand in for fastapi/CP2K/MACE, because
    the container has no reason to install them for an offline run.
    """
    if os.path.exists(ENV):
        shutil.rmtree(ENV)
    os.makedirs(ENV)

    # stubs of heavy dependencies (fastapi as a package: refusal handlers
    # import fastapi.responses.JSONResponse)
    for fname, content in STUB_FILES.items():
        if fname == "fastapi.py":
            continue
        with open(os.path.join(ENV, fname), "w", encoding="utf-8") as f:
            f.write(content)

    os.makedirs(os.path.join(ENV, "fastapi"), exist_ok=True)
    with open(os.path.join(ENV, "fastapi", "__init__.py"), "w", encoding="utf-8") as f:
        f.write(STUB_FILES["fastapi.py"] + """

class Request:
    def __init__(self, *a, **k):
        self.client = None
        self.url = type("_U", (), {"path": "/"})()
        self.headers = {}
        self.query_params = {}
""")
    with open(os.path.join(ENV, "fastapi", "responses.py"), "w", encoding="utf-8") as f:
        f.write("""class JSONResponse:
    def __init__(self, content=None, status_code=200, headers=None):
        self.content = content
        self.status_code = status_code
        self.headers = headers or {}


class FileResponse:
    def __init__(self, path=None, media_type=None, filename=None):
        self.path = path
        self.media_type = media_type
        self.filename = filename
""")

    os.makedirs(os.path.join(ENV, "mace"), exist_ok=True)
    with open(os.path.join(ENV, "mace", "__init__.py"), "w", encoding="utf-8") as f:
        f.write("from . import calculators\n")
    with open(os.path.join(ENV, "mace", "calculators.py"), "w", encoding="utf-8") as f:
        f.write("class MACECalculator:\n    def __init__(self, *a, **k):\n        pass\n")

    os.makedirs(os.path.join(ENV, "ase"), exist_ok=True)
    with open(os.path.join(ENV, "ase", "__init__.py"), "w", encoding="utf-8") as f:
        f.write("from . import io\n")
    with open(os.path.join(ENV, "ase", "io.py"), "w", encoding="utf-8") as f:
        f.write("def read(*a, **k):\n    return None\n\n\ndef write(*a, **k):\n    return None\n")


# ---------- synthetic overlap matrix ----------
B = 6   # "number of basis functions" per atom


def worker_tests():
    print("\n--- 12. Worker: structure generation + payload assembly ---")
    logger = logging.getLogger("test_worker")
    logger.addHandler(logging.NullHandler())

    from dftnet.worker import cp2k_verify as cp2k_verify_mod
    original_runner = cp2k_runner.run_dft_for_single_structure
    original_precheck = cp2k_verify_mod.verify_state_from_wfn

    def fake_runner(coords, n_atoms, dim, struct_id, cfg, force_recompute=False,
                    save_wfn=True, restart_wfn=None):
        res = {
            "energy_ev": -42.0, "energy_hartree": -1.5,
            "forces_ev_ang": [[0.0, 0.0, 0.0]] * n_atoms,
            "gap": 0.8, "mag": 0.0, "cached": False, "elapsed": 1.0, "hash": "abc",
            "scf_converged": True, "scf_steps": 7,
        }
        if save_wfn:
            wfn = os.path.join(cfg["output_dir"], "fake-RESTART.wfn")
            make_wfn(wfn, nspin=2, nao=50, n_occ=11)
            res["wfn_path"] = wfn
        return res

    cp2k_runner.run_dft_for_single_structure = fake_runner
    # The worker now repeats the master's 3-step check locally; the synthetic
    # wfn here is not a real CP2K state, so the check is stubbed.
    cp2k_verify_mod.verify_state_from_wfn = lambda *a, **k: {"ok": True}
    app_cfg["e_isolated_atom"] = -1000.0  # as if the master computed it
    try:
        cfg = taskqueue.task_cfg_payload(app_cfg)
        cfg["output_dir"] = tempfile.mkdtemp(prefix="worker_scratch_")
        task = {"struct_id": "n2_d3_0000", "n_atoms": 2, "dim": 3, "seed": 12345,
                "geometry": [[0.0, 0.0, 0.0], [0.0, 0.0, 2.7]],
                "species": ["Cu", "Cu"]}

        ok, data = worker.run_task(task, cfg, logger)
        check("task completed", ok, data.get("message", ""))
        check("payload contains geometry of the required size", ok and len(data["geometry"]) == 2)
        check("payload references the state file (path + sha256)",
              ok and bool(data.get("wfn_path")) and os.path.exists(data["wfn_path"])
              and len(data.get("wfn_sha256") or "") == 64
              and data.get("wfn_size", 0) > 1000,
              f"size={data.get('wfn_size')} sha={str(data.get('wfn_sha256'))[:12]}")
        check("no base64 in the payload (wfn is not carried through memory)",
              "wfn_b64" not in (data or {}))
        check("H/lam/C matrices are not sent", "H" not in data and "C" not in data)
        check("E_iso and E_binding/atom are computed",
              data.get("e_isolated_atom_ev") == -1000.0
              and abs((data.get("e_binding_per_atom") or 0) - (-1000.0 * 2 - (-42.0)) / 2) < 1e-9,
              f"iso={data.get('e_isolated_atom_ev')} bind={data.get('e_binding_per_atom')}")
        check("payload contains energies and calculation conditions",
              ok and data["energy_ev"] is not None
              and data["cell_size"] == cp2k_runner.resolve_cell_size(
                  np.asarray(data["geometry"]), cfg)
              and data["potential"] == cfg["potential"])

        g = np.asarray(data["geometry"])
        d = float(np.linalg.norm(g[0] - g[1]))
        check("interatomic distance >= min_dist",
              d >= structure_generator.min_dist(cfg) - 1e-9, f"d={d:.3f}")
        check("all atoms are inside the cell",
              float(np.abs(g - data["cell_size"] / 2.0).max()) <= data["cell_size"] / 2.0)

        with open(data["wfn_path"], "rb") as f:
            state_bytes = f.read()
        check("the state is read and parsed by the master",
              cp2k_runner.parse_wfn_header(
                  os.path.join(cfg["output_dir"], "fake-RESTART.wfn"))["ok"]
              and len(state_bytes) == data["wfn_size"])

        # --- a non-stationary state: continue with eps_scf/10, max_scf*2 ---
        calls = {"n": 0, "runs": []}

        def retry_runner(coords, n_atoms, dim, struct_id, cfg,
                         force_recompute=False, save_wfn=True, restart_wfn=None):
            calls["runs"].append((cfg.get("eps_scf"), cfg.get("max_scf"),
                                  bool(restart_wfn)))
            return fake_runner(coords, n_atoms, dim, struct_id, cfg,
                               force_recompute=force_recompute,
                               save_wfn=save_wfn, restart_wfn=restart_wfn)

        def fail_then_ok(*a, **k):
            calls["n"] += 1
            return {"ok": calls["n"] > 1, "reason": "last residual 2e-06"}

        cp2k_runner.run_dft_for_single_structure = retry_runner
        cp2k_verify_mod.verify_state_from_wfn = fail_then_ok
        ok5, data5 = worker.run_task(task, cfg, logger)
        check("a non-stationary state is continued with a tighter eps",
              ok5 and len(calls["runs"]) == 2
              and calls["runs"][1][0] < calls["runs"][0][0]
              and calls["runs"][1][1] > calls["runs"][0][1]
              and calls["runs"][1][2] is True,
              calls)
        cp2k_runner.run_dft_for_single_structure = fake_runner
        cp2k_verify_mod.verify_state_from_wfn = lambda *a, **k: {"ok": True}

        # --- non-converged calculation: the worker must take a new structure ---
        bad = dict(
            energy_ev=-42.0, energy_hartree=-1.5, forces_ev_ang=[[0.0, 0.0, 0.0]] * 2,
            gap=None, mag=None, cached=False, elapsed=1.0, hash="x",
            scf_converged=False, scf_steps=None, wfn_path=None,
        )
        cp2k_runner.run_dft_for_single_structure = lambda **kw: dict(bad)
        ok3, data3 = worker.run_task(task, cfg, logger)
        check("a non-converged calculation is not sent to the master",
              (not ok3) and "converge" in data3.get("message", "").lower(), data3.get("message", ""))

        # --- CP2K failure ---
        cp2k_runner.run_dft_for_single_structure = lambda **kw: {"error": True, "rc": 1, "elapsed": 0.1}
        ok4, data4 = worker.run_task(task, cfg, logger)
        check("a CP2K failure is reported to the master as a failure", (not ok4) and "message" in data4)
    finally:
        cp2k_runner.run_dft_for_single_structure = original_runner
        cp2k_verify_mod.verify_state_from_wfn = original_precheck
        app_cfg.pop("e_isolated_atom", None)
        shutil.rmtree(cfg["output_dir"], ignore_errors=True)


def queue_tests():
    print("\n--- 13. Task queue and config ---")
    cfg = app_cfg

    st1 = taskqueue.stage_for_height(0, cfg)
    check("stage 1: 2 atoms, 10 blocks",
          st1["n_atoms"] == 2 and st1["blocks"] == 10, str(st1))
    st2 = taskqueue.stage_for_height(10, cfg)
    check("height 10 -> 3 atoms (the dimer is no longer accepted)",
          st2["n_atoms"] == 3 and st2["stage"] == 2, str(st2))
    check("the size grows with height",
          taskqueue.stage_for_height(5000, cfg)["n_atoms"] > st2["n_atoms"])

    tasks = taskqueue.app_queue().tasks_for_stage(st1)
    ids = [t["struct_id"] for t in tasks]
    check("tasks per stage = blocks", len(tasks) == st1["blocks"], f"{len(tasks)}")
    check("ids are unique", len(ids) == len(set(ids)))
    check("dimensions alternate 2D/3D",
          sorted({t["dim"] for t in tasks}) == [2, 3],
          str([t["dim"] for t in tasks[:6]]))
    check("the master does not pass ready coords", all("coords" not in t for t in tasks))

    check("the schedule is constants, not config.json",
          "schedule" not in cfg and "max_atoms" in consensus.ATOM_SCHEDULE)
    check("charge/multiplicity are in the config",
          "charge" in cfg and "multiplicity" in cfg)
    check("config: pseudopotential and valence are defined",
          "GTH-PBE-q11" in str(cfg["potential"]) and cfg["n_valence"] == 11)
    check("config: registries are set",
          all(app_cfg.get(k) for k in ("verified_ids_file", "failed_ids_file")))
    payload_cfg = taskqueue.task_cfg_payload(app_cfg)
    check("the atom diameter is passed to the worker", "atom_diameter" in payload_cfg)
    check("the composition is passed to the worker", "composition" in payload_cfg)
    # v6: the network profile goes to the worker in full and exactly with our values -
    # it is not a "choice knob" but a requirement to compute with the same numbers.
    check("the network profile is passed to the worker (not a physics choice)",
          all(payload_cfg.get(k) == v
              for k, v in chain.consensus.CP2K_PROFILE.items())
          and not any(k in payload_cfg for k in (
              "verify_mode", "box_size_margin", "min_dist", "max_dist",
              "random_seed", "max_attempts_per_atom")),
          {k: payload_cfg.get(k) for k in ("cutoff", "eps_scf", "max_scf")})


# ---------- state file fixture (-RESTART.wfn) in the REAL format ----------
# The format was captured by test/probe_wfn.py on CP2K 2024.3:
#   [20B: 5x int32] [8B] [8B] [56B: 14x int32] [16B: 4x int32] [176B: nspin*n_occ x f8]
#   then nspin*n_occ blocks of 8*nao bytes (coefficient columns) and a 200-byte tail.
def make_wfn(path, nspin=2, nao=50, n_occ=11, nset=7):
    import struct

    def rec(data):
        return struct.pack("<i", len(data)) + data + struct.pack("<i", len(data))

    def f8(vals):
        return struct.pack(f"<{len(vals)}d", *vals)

    parts = [
        struct.pack("<5i", nspin, 2, nao, 1, nset),
        struct.pack("<2i", 1, 1),
        struct.pack("<2i", nset, nset),
        struct.pack("<14i", 1, 1, 3, 3, 5, 5, 7, 1, 1, 3, 3, 5, 5, 7),
        struct.pack("<4i", n_occ, n_occ, n_occ + 1, n_occ),
        f8([-0.5 - 0.01 * i for i in range(nspin * n_occ)]),
    ]
    for _spin in range(nspin):
        for _col in range(n_occ):
            parts.append(f8([0.1] * nao))
    parts.append(f8([0.0] * 25))

    blob = b"".join(rec(p) for p in parts)
    with open(path, "wb") as f:
        f.write(blob)
    return len(blob)


STATE_CONTROL = {"ok": True, "nao": 50, "n_occ": 11, "nspin": 2, "converged": True,
                 "energy_ev": -2614.38, "warnings": [], "grad": 1e-7}


def fake_verify_state(coords, wfn_path, cfg, project="master_state", max_scf=None,
                      timeout=None, verbose=False):
    """Stub of the master-side CP2K run: emulates log parsing."""
    head = cp2k_runner.parse_wfn_header(wfn_path)
    c = STATE_CONTROL
    res = {
        "ok": False, "reason": "", "submitted": head,
        "sysinfo": {"nao": c["nao"], "n_occ": c["n_occ"], "nmo": c["n_occ"] * 2,
                    "nelec": c["n_occ"] * 2, "nspin": c["nspin"]},
        "scf": {"converged": c["converged"], "steps": 1 if c["converged"] else None,
                "not_converged": not c["converged"]},
        "restart": {"mentioned": True, "warnings": list(c["warnings"]), "lines": ["read"]},
        "first_step": {"grad": c["grad"], "energy_hartree": None, "line": "1 OT DIIS ..."},
        "canonical": {"ok": True, "size": head["size"], "nao": c["nao"],
                      "columns": head["columns"], "nspin": c["nspin"]},
        "elapsed": 0.05, "log_path": "<stub>",
    }
    if c["warnings"]:
        res["reason"] = "CP2K warned about an incompatible restart: " + c["warnings"][0]
        return res
    if not c["converged"]:
        res["reason"] = f"the state does not converge within {max_scf} steps"
        return res
    res.update({"ok": True, "energy_ev": c["energy_ev"],
                "energy_hartree": c["energy_ev"] / 27.211386,
                "forces_ev_ang": [[0.01, -0.02, 0.03]] * len(coords),
                "gap": 0.8, "mag": 0.0})
    return res


def restart_tests():
    print("\n--- 15. -RESTART.wfn format and state acceptance ---")
    tmp = tempfile.mkdtemp(prefix="wfn_test_")
    # v17: the first block is the composite task - the payload carries the
    # per-element E_iso map and the master has its own reference.
    saved_iso_map = app_cfg.get("e_isolated_atom_by_element")
    app_cfg["e_isolated_atom_by_element"] = {"Cu": -1306.14}
    try:
        # 1) Cu2 fixture (nao=50, nspin=2, n_occ=11) - an exact copy of the real file structure
        p = os.path.join(tmp, "cu2-RESTART.wfn")
        size = make_wfn(p, nspin=2, nao=50, n_occ=11)
        check("the fixture reproduces the size of a real Cu2 wfn (9516 bytes)", size == 9516, f"{size} bytes")
        head = cp2k_runner.parse_wfn_header(p)
        check("header parse: ok/nao/nspin/columns",
              head["ok"] and head["nao"] == 50 and head["nspin"] == 2 and head["columns"] == 22,
              f"nao={head['nao']}, nspin={head['nspin']}, cols={head['columns']}")

        # 2) "another element" file: another nao
        p_other = os.path.join(tmp, "fe2-RESTART.wfn")
        make_wfn(p_other, nspin=2, nao=78, n_occ=16)
        head_other = cp2k_runner.parse_wfn_header(p_other)
        check("another element/basis is visible by nao", head_other["nao"] == 78)

        # 3) garbage instead of a file
        p_bad = os.path.join(tmp, "bad.wfn")
        with open(p_bad, "wb") as f:
            f.write(os.urandom(4096))
        check("a garbage file does not pass the syntax check", not cp2k_runner.parse_wfn_header(p_bad)["ok"])

        # 4) acceptance: an honest state
        original_verify = cp2k_runner.verify_state_from_wfn
        cp2k_runner.verify_state_from_wfn = fake_verify_state
        cfg = app_cfg
        verification.NAO_TOTAL.clear()
        task = {"struct_id": "n2_d3_0000", "task_index": 0, "n_atoms": 2, "dim": 3, "attempts": 0}
        A = [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0]]
        payload = {"geometry": A, "energy_ev": -2614.38,
                   "e_isolated_atom": {"Cu": -1306.14},
                   "wfn_b64": base64.b64encode(open(p, "rb").read()).decode("ascii")}
        v = verification.verify_state_payload(cfg, task, payload, ctx=VERIFY)
        check("an honest state is accepted", v["valid"], v.get("reason", ""))
        check("energy/forces from the master", v.get("energy_ev") == -2614.38 and v.get("forces_ev_ang"))
        check("the system nao is trained (50 for Cu2)", verification.NAO_TOTAL.get(("Cu", 2)) == 50,
              str(verification.NAO_TOTAL))

        # 5) "another element" state is caught before CP2K (by the trained nao)
        payload_other = {"geometry": A, "wfn_b64": base64.b64encode(open(p_other, "rb").read()).decode("ascii")}
        v2 = verification.verify_state_payload(cfg, task, payload_other, ctx=VERIFY)
        check("nao from another task is rejected", not v2["valid"], v2.get("reason", ""))

        # 6) a non-converged state
        STATE_CONTROL["converged"] = False
        v3 = verification.verify_state_payload(cfg, task, payload, ctx=VERIFY)
        check("a non-stationary state is rejected", not v3["valid"], v3.get("reason", ""))
        STATE_CONTROL["converged"] = True

        # 7) CP2K warned about an incompatible restart
        STATE_CONTROL["warnings"] = ["*** WARNING restart file not compatible ***"]
        v4 = verification.verify_state_payload(cfg, task, payload, ctx=VERIFY)
        check("an incompatible restart warning = refusal", not v4["valid"])
        STATE_CONTROL["warnings"] = []

        # 8) the file size limit - the budget depends on n (consensus.max_state_bytes)
        _budget = chain.consensus.max_state_bytes
        chain.consensus.max_state_bytes = lambda n: 10
        v5 = verification.verify_state_payload(cfg, task, payload, ctx=VERIFY)
        chain.consensus.max_state_bytes = _budget
        check("an oversized file is rejected", not v5["valid"], v5.get("reason", ""))

        print("\n--- 16. Keep-best by geometry (MACE set) ---")
        v = verification.verify_state_payload(cfg, task, payload, ctx=VERIFY)
        v["forces_ev_ang"] = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
        check("the first frame is accepted", frames.app_writer().write_verified(task, payload, v) == "accepted")
        frame_files = os.listdir(app_cfg["frames_dir"])
        check("exactly one frame is created", len([f for f in frame_files if f.endswith('.xyz')]) == 1, str(frame_files))

        worse = dict(v, energy_ev=v["energy_ev"] + 1.0)
        check("the worst energy of the same geometry does not overwrite the frame",
              frames.app_writer().write_verified(task, payload, worse) == "kept_old")
        better = dict(v, energy_ev=v["energy_ev"] - 1.0)
        check("the better energy replaces the frame",
              frames.app_writer().write_verified(task, payload, better) == "accepted")

        agg = os.path.join(app_cfg["output_dir"], app_cfg["output_all_xyz_name"])
        with open(agg, encoding="utf-8") as f:
            text = f.read()
        check("the aggregate XYZ contains exactly one frame with the best energy",
              text.count("\n") > 3 and text.count("Properties=species") == 1
              and f"energy={better['energy_ev']:.8f}" in text)

        print("\n--- 17. Master loop in restart mode ---")
        master_state.pending_tasks.clear(); master_state.active_tasks.clear()
        master_state.completed_tasks.clear(); master_state.failed_tasks.clear(); master_state.registered_workers.clear()
        reg = register_worker("test", None, None)
        wid, sess = reg["worker_id"], reg["session"]
        # In v4 the geometry check is enabled for blocks with a registered
        # template (checked by a separate test); here - the mechanism itself.
        t = {**task, "struct_id": "n2_d3_0007", "attempts": 0}
        master_state.pending_tasks.append(t)
        got = task_routes.get_task(wid, session=sess)
        check("the master does not pass a verification mode (it is always restart)",
              "verify_mode" not in got["task"]["cfg"])
        issued = got["task"]
        wrong = {"geometry": [[0.0, 0.0, 0.0], [3.4, 0.0, 0.0]],
                 "species": issued["species"],
                 "wfn_b64": base64.b64encode(open(p, "rb").read()).decode("ascii")}
        bad = submit_routes.submit_result(TaskResult(
            worker_id=wid, session=sess, struct_id=issued["struct_id"],
            success=True, data=wrong))
        check("substituted geometry is rejected before CP2K",
              bad.get("status") == "rejected"
              and bad.get("code") == reasons.GEOMETRY_MISMATCH, str(bad))

        # the task returned to the queue - issue it again (new nonce -> new geometry)
        got = task_routes.get_task(wid, session=sess)
        issued = got["task"]
        good = {"geometry": issued["geometry"],
                "species": issued["species"],
                "energy_ev": -2614.38,
                "e_isolated_atom": {"Cu": -1306.14},
                "wfn_b64": base64.b64encode(open(p, "rb").read()).decode("ascii")}
        resp = submit_routes.submit_result(TaskResult(worker_id=wid, session=sess,
                                                  struct_id=issued["struct_id"],
                                                  success=True, data=good))
        check("submit-result accepted the state", resp["status"] == "accepted", str(resp))

        unknown = submit_routes.submit_result(TaskResult(
            worker_id=wid, session=sess, struct_id="n2_d3_0008",
            success=True, data=good))
        check("a result for an unknown task is not accepted",
              unknown.get("status") == "not_found", str(unknown))

        # there are no templates any more, but the geometry is still compared with the issued one:
        # the master issued the coordinates itself, the worker must compute exactly them
        master_state.pending_tasks.clear(); master_state.active_tasks.clear()
        master_state.pending_tasks.append({**task, "struct_id": "n2_d3_0010", "attempts": 0})
        issued2 = task_routes.get_task(wid, session=sess)["task"]
        check("without a template the task still contains geometry",
              len(issued2.get("geometry") or []) == 2)
        free = {"geometry": [[0.0, 0.0, 0.0], [3.4, 0.0, 0.0]],
                "species": issued2["species"],
                "wfn_b64": base64.b64encode(open(p, "rb").read()).decode("ascii")}
        free_resp = submit_routes.submit_result(TaskResult(
            worker_id=wid, session=sess, struct_id=issued2["struct_id"],
            success=True, data=free))
        check("substituted geometry is rejected without any templates",
              free_resp.get("status") == "rejected", str(free_resp))

        shutil.rmtree(app_cfg["frames_dir"], ignore_errors=True)
        for f in (agg, app_cfg["verified_ids_file"], app_cfg["failed_ids_file"]):
            if os.path.exists(f):
                os.remove(f)
    finally:
        cp2k_runner.verify_state_from_wfn = original_verify
        if saved_iso_map is None:
            app_cfg.pop("e_isolated_atom_by_element", None)
        else:
            app_cfg["e_isolated_atom_by_element"] = saved_iso_map
        shutil.rmtree(tmp, ignore_errors=True)


FAKE_CP2K = r'''
import os, re, sys
mode = os.environ.get("FAKE_CP2K_MODE", "ok")
args = sys.argv[1:]
inp = args[args.index("-i") + 1] if "-i" in args else "in.inp"
project = "master_state"
natoms = 2
try:
    text = open(inp, encoding="utf-8").read()
    m = re.search(r"PROJECT\s+(\S+)", text)
    if m:
        project = m.group(1)
    natoms = len(re.findall(r"^\s+[A-Z][a-z]?\s+[-0-9.]+\s+[-0-9.]+\s+[-0-9.]+", text, re.M)) or 2
except Exception:
    pass
print(" CP2K| version 2024.3 (fake)")
print(" SCF PARAMETERS         Density guess:                                   RESTART")
print(" Extrapolation method: initial_guess")
if mode == "fallback":
    print(" *** WARNING in qs_initial_guess.F:306 :: User requested to restart the   ***")
    print(" *** wavefunction from the file named: submitted-RESTART.wfn. This file   ***")
    print(" *** does not exist. Please check the existence of the file or change     ***")
    print(" *** properly the value of the keyword WFN_RESTART_FILE_NAME. Calculation ***")
    print(" *** continues using ATOMIC GUESS.                                        ***")
if mode == "warning":
    print(" *** WARNING *** restart file is not compatible: different number of basis functions")
print(" Number of orbital functions: 50")
print(" Number of molecular orbitals: 50")
print(" Number of occupied orbitals: 11")
print(" Number of electrons: 22")
print(" Number of spin channels: 2")
print("  SCF WAVEFUNCTION OPTIMIZATION")
print("   Step     Update method      Time    Convergence         Total energy    Change")
print("   ----------------------------------------------------------------")
print("      1 OT DIIS     0.15E+00    0.5     0.44442328     -2609.4767334953 -2.61E+03")
print("      2 OT DIIS     0.15E+00    0.6     0.00000012     -2609.4767334953 -1.00E-09")
print("  *** SCF run NOT converged ***" if mode == "notconverged" else
      "  *** SCF run converged in     2 steps ***")
print(" ENERGY| Total FORCE_EVAL ( QS ) energy [a.u.]:   -96.0987654321")
print(" HOMO - LUMO gap [eV] :    1.234500")
with open(project + ".forces", "w", encoding="utf-8") as f:
    f.write(" ATOMIC FORCES in [a.u.]\n")
    for i in range(natoms):
        f.write(" %6d      1   Cu     0.001000      -0.002000       0.003000\n" % (i + 1))
    f.write(" SUM OF ATOMIC FORCES           0.000000       0.000000       0.000000\n")
'''


def master_state_tests():
    """Verification of the master itself through a "fake cp2k" - without real CP2K."""
    print("\n--- 18. Master: real acceptance run (fake cp2k) ---")
    tmp = tempfile.mkdtemp(prefix="fakecp2k_")
    try:
        fake = os.path.join(tmp, "fake_cp2k.py")
        with open(fake, "w", encoding="utf-8") as f:
            f.write(FAKE_CP2K)
        wfn = os.path.join(tmp, "submitted-RESTART.wfn")
        make_wfn(wfn, nspin=2, nao=50, n_occ=11)

        cfg = dict(app_cfg)
        cfg["cp2k_cmd"] = f"{sys.executable} {fake}"
        cfg["hartree_to_ev"] = 27.211386
        cfg["hartree_bohr_to_ev_ang"] = 51.422067
        cfg["require_restart_read_confirmation"] = True
        coords = [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0]]

        os.environ.pop("FAKE_CP2K_MODE", None)
        res = cp2k_runner.verify_state_from_wfn(coords, wfn, cfg, project="master_state")
        check("state acceptance: ok", res["ok"], res.get("reason", ""))
        check("energy parsed from the log",
              abs(res["energy_ev"] - (-96.0987654321 * 27.211386)) < 1e-6,
              f"E={res.get('energy_ev')}")
        check("forces parsed (2 atoms)", len(res.get("forces_ev_ang") or []) == 2)
        check("convergence: 2 steps", res["scf"]["converged"] and res["scf"]["steps"] == 2)
        check("restart reading confirmed by the log", res["restart"]["read_ok"])
        check("system info: nao/occupied/electrons",
              res["sysinfo"].get("nao") == 50 and res["sysinfo"].get("n_occ") == 11
              and res["sysinfo"].get("nelec") == 22)
        check("the first OT residual is parsed",
              res["first_step"].get("grad") is not None
              and abs(res["first_step"]["grad"] - 0.44442328) < 1e-9,
              str(res["first_step"]))
        check("the HOMO-LUMO gap is parsed", abs((res.get("gap") or 0) - 1.2345) < 1e-9)

        os.environ["FAKE_CP2K_MODE"] = "notconverged"
        res2 = cp2k_runner.verify_state_from_wfn(coords, wfn, cfg, project="master_state")
        check("a non-converged state is rejected",
              (not res2["ok"]) and "converge" in res2.get("reason", ""), res2.get("reason", ""))

        os.environ["FAKE_CP2K_MODE"] = "warning"
        res3 = cp2k_runner.verify_state_from_wfn(coords, wfn, cfg, project="master_state")
        check("an incompatible restart warning = refusal",
              (not res3["ok"]) and "restart" in res3.get("reason", "").lower(),
              res3.get("reason", ""))

        os.environ["FAKE_CP2K_MODE"] = "fallback"
        res4 = cp2k_runner.verify_state_from_wfn(coords, wfn, cfg, project="master_state")
        check("L-01: falling back to ATOMIC guess = refusal (even if the input was printed)",
              (not res4["ok"]) and "restart" in res4.get("reason", "").lower(),
              res4.get("reason", ""))
        os.environ.pop("FAKE_CP2K_MODE", None)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def identity_tests():
    print("\n--- 19. Worker identity ---")
    a = identity.make_identity("alpha")
    b = identity.make_identity("beta")
    check("private key is 256 bits", len(a["private_key"]) == 64, a["private_key"][:16] + "...")
    check("public key is 32 bytes", len(bytes.fromhex(a["public_key"])) == 32)
    check("pubkey_hash is an address with a checksum", crypto.address_is_valid(a["pubkey_hash"]),
          a["pubkey_hash"][:12] + "…")
    check("different names give different ids", a["pubkey_hash"] != b["pubkey_hash"])
    check("every run gives a new pair",
          identity.make_identity("alpha")["pubkey_hash"] != a["pubkey_hash"])


def block_dft(element_dir, n_atoms=2, dim=None, nonce=0, system="Cu",
              composition=None):
    """dft.json whose geometry follows from (prev_id, nonce) - rule v3.

    dim=None means the dimension by height (protocol v6), as the master builds it.
    """
    from dftnet.protocol import geometry as structure_generator

    comp = composition or {system: 1}
    seq = chain.next_seq(element_dir)
    prev = chain.previous_hash(element_dir, seq)
    if dim is None:
        dim = chain.consensus.dim_for_height(seq - 1)
    header = {"prev_id": prev, "nonce": nonce, "n_atoms": n_atoms, "dim": dim,
              "atom_diameter": 2.0, "system": system, "composition": comp}
    geom = chain.expected_geometry(header)
    species = structure_generator.assign_species(
        n_atoms, {"composition": comp},
        seed=chain.geometry_seed(prev, nonce))
    return {"energy_ev": -42.0,
            "forces_ev_ang": [[0.0, 0.0, 0.0]] * n_atoms,
            "geometry": np.asarray(geom).tolist(),
            "species": species}


def chain_tests():
    print("\n--- 20. Blockchain blocks, signatures and fees ---")
    import zipfile
    from datetime import datetime

    tmp = tempfile.mkdtemp(prefix="chain_test_")
    tmp2 = tempfile.mkdtemp(prefix="chain_nosig_")
    try:
        wfn = os.path.join(tmp, "state.wfn")
        make_wfn(wfn)
        sha1, rel1 = chain.store_blob(tmp, wfn)
        sha2, rel2 = chain.store_blob(tmp, wfn)
        check("a blob is deduplicated by sha256",
              sha1 == sha2 and rel1 == rel2 == f"blobs/{sha1}.wfn")
        # Two-node run: /chain/blob serves the blob AS STORED (gzip), so a peer
        # must hash the unpacked content - the raw bytes never match.
        gz = os.path.join(tmp, "gz.wfn")
        with gzip.open(gz, "wb") as f:
            f.write(b"state" * 1000)
        check("blob: a gzip blob hashes as the unpacked file",
              chain.state_digest(gz) == hashlib.sha256(b"state" * 1000).hexdigest())

        conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
        wallet = wallet_store.create_wallet(conn, "master", WALLET_PW)
        master = wallet.latest_key()["address"]
        worker = bech("b")
        cp2k = {"cp2k_version": "2024.3",
                "cp2k_build": cp2k_runner.CP2K_BUILD_CPU,
                "cp2k_params": dict(chain.consensus.CP2K_PROFILE)}

        p1 = chain.write_block(tmp, "Cu", 2, sha1, rel1,
                               [chain.make_coinbase(1, master)],
                               dft=block_dft(tmp), **cp2k)
        check("block name 000001_Cu_2.zip",
              os.path.basename(p1) == "000001_Cu_2.zip", os.path.basename(p1))

        with zipfile.ZipFile(p1) as z:
            names = set(z.namelist())
            h1 = json.loads(z.read("header.json"))
            tx1 = json.loads(z.read("tx-0000-coinbase.json"))

        expected = {"version", "seq", "system", "composition",
                    "charge", "multiplicity", "n_atoms", "dim", "chemistry",
                    "atom_diameter", "prev_id", "created_at", "state_sha256",
                    "state_path", "cp2k_version", "cp2k_build", "cp2k_params",
                    "tx_root", "utxo_root", "nonce", "dft_sha256",
                    "geom_version", "block_id"}
        check("the header has only the required fields", set(h1) == expected, sorted(h1))
        check("the CP2K build fingerprint is in the header",
              h1.get("cp2k_build") == cp2k_runner.CP2K_BUILD_CPU, h1.get("cp2k_build"))
        check("version = BLOCK_VERSION",
              h1["version"] == chain.consensus.BLOCK_VERSION)
        p_ver = chain.validate_header(
            dict(h1, version=chain.consensus.BLOCK_VERSION - 1))
        check("v17: the previous block version is rejected",
              reasons.has_code(p_ver, reasons.BLOCK_VERSION), p_ver[:2])
        check("created_at — ISO 8601 UTC",
              datetime.strptime(h1["created_at"], "%Y-%m-%dT%H:%M:%SZ") is not None)
        check("CP2K version and params in the block",
              h1["cp2k_version"] == "2024.3" and h1["cp2k_params"]["cutoff"] == 400)
        check("first block: prev = zeros", h1["prev_id"] == chain.ZERO_HASH)

        # --- the size schedule is checked by a peer too, not only by the master ---
        off = dict(h1, n_atoms=3)
        p_off = chain.validate_header(off)
        check("n_atoms not by the schedule is rejected",
              reasons.has_code(p_off, reasons.BLOCK_SCHEDULE), p_off[:2])

        ok_n = chain.validate_header(dict(h1, block_id=h1["block_id"]))
        check("our n_atoms matches the schedule",
              not reasons.has_code(ok_n, reasons.BLOCK_SCHEDULE), ok_n[:2])

        p_dim = chain.validate_header(dict(h1, dim=1))
        check("dim outside the schedule (1) is rejected",
              reasons.has_code(p_dim, reasons.BLOCK_DIM), p_dim[:2])

        # v6: the dimension is set by height (seq 2 -> 2D)
        p_h = chain.validate_header(dict(h1, seq=2, dim=3))
        check("dim not by height is rejected",
              reasons.has_code(p_h, reasons.BLOCK_DIM), p_h[:2])
        check("dim by height is accepted",
              not reasons.has_code(chain.validate_header(dict(h1, seq=2, dim=2)),
                                   reasons.BLOCK_DIM))

        # v6: the calculation profile is part of consensus
        check("network profile in the block",
              not chain.consensus.profile_mismatch(h1["cp2k_params"]))
        p_prof = chain.validate_header(
            dict(h1, cp2k_params=dict(h1["cp2k_params"], cutoff=200)))
        check("a foreign profile (cutoff=200) is rejected",
              reasons.has_code(p_prof, reasons.BLOCK_PROFILE), p_prof[:2])
        # v8: mpi_ranks is node execution, not checked by consensus
        check("v8: mpi_ranks is outside the consensus profile",
              "mpi_ranks" not in chain.consensus.PROFILE_KEYS)
        p_rank = chain.validate_header(
            dict(h1, cp2k_params=dict(h1["cp2k_params"], mpi_ranks=8)))
        check("v8: an extra profile key (mpi_ranks) is rejected",
              reasons.has_code(p_rank, reasons.BLOCK_PROFILE), p_rank[:2])
        s0 = taskqueue.stage_for_height(0, {"formula_size": 1})
        s10 = taskqueue.stage_for_height(10, {"formula_size": 1})
        check("schedule: height 10 -> n=3, height 0 -> n=2",
              s0["n_atoms"] == 2 and s10["n_atoms"] == 3)

        # --- molecule: system slug + composition in the header ---
        tmpm = tempfile.mkdtemp(prefix="chain_mol_")
        try:
            wfnm = os.path.join(tmpm, "state.wfn")
            make_wfn(wfnm)
            sham, relm = chain.store_blob(tmpm, wfnm)
            comp = {"Al": 2, "O": 3}
            dftm = block_dft(tmpm, n_atoms=5, system="al2o3", composition=comp)
            pm = chain.write_block(tmpm, "al2o3", 5, sham, relm,
                                   [chain.make_coinbase(1, master)], dft=dftm,
                                   composition=comp, **cp2k)
            check("molecule: block name with a slug",
                  os.path.basename(pm) == "000001_al2o3_5.zip", os.path.basename(pm))
            with zipfile.ZipFile(pm) as z:
                hm = json.loads(z.read("header.json"))
            check("molecule: composition in the header", hm["composition"] == comp)
            check("molecule: the chain is verified",
                  chain.verify_chain(tmpm, "al2o3")["ok"],
                  chain.verify_chain(tmpm, "al2o3")["problems"][:2])
            bad = chain.validate_header(dict(hm, system="Al2O3!"))
            check("molecule: a wrong slug is rejected",
                  reasons.has_code(bad, reasons.BLOCK_SYSTEM), bad[:2])

        finally:
            shutil.rmtree(tmpm, ignore_errors=True)
        check("wfn is not put into the block, only a reference",
              not any(n.endswith(".wfn") for n in names) and h1["state_path"] == rel1)
        check("coinbase - 50 000 000 coins",
              sum(o["value"] for o in tx1["outputs"]) == chain.COINBASE_VALUE)

        no_reward = chain.build_transfer(tmp, {master}, worker, master,
                                         chain.REWARD_VALUE, 1, height=1)
        check("one block cannot pay a reward (no confirmations)", no_reward is None)

        reward = chain.build_transfer(tmp, {master}, worker, master,
                                      chain.REWARD_VALUE, 1, height=2,
                                      fee=chain.DEFAULT_FEE)
        check("the transfer of 25 to the worker is assembled", reward is not None
              and any(worker in chain.output_owners(o)
                      and o["value"] == chain.REWARD_VALUE
                      for o in reward["outputs"]))

        utxo = chain.utxo_set(tmp)
        fee = chain.tx_fee(reward, utxo)
        check("fee = inputs - outputs", fee == chain.DEFAULT_FEE, fee)
        chain.sign_transaction(reward, wallet, utxo)
        check("inputs are signed with Ed25519",
              all(i.get("witness") and i["witness"][0].get("signature")
                  for i in reward["inputs"]))

        cb2 = chain.make_coinbase(2, master, chain.COINBASE_VALUE + fee)
        p2 = chain.write_block(tmp, "Cu", 2, sha1, rel1, [cb2, reward],
                               dft=block_dft(tmp), **cp2k)

        with zipfile.ZipFile(p2) as z:
            h2 = json.loads(z.read("header.json"))
            cb_tx = json.loads(z.read("tx-0000-coinbase.json"))
        check("second block: prev_id = block_id(first)",
              h2["prev_id"] == h1["block_id"])
        check("coinbase = 50 000 000 + fee",
              sum(o["value"] for o in cb_tx["outputs"]) == chain.COINBASE_VALUE + fee)

        v = chain.verify_chain(tmp, "Cu")
        check("the chain is intact", v["ok"], v["problems"])

        bal = chain.balances(tmp, None, 1)
        check("25 000 000 is available to the worker", bal[worker]["available"] == chain.REWARD_VALUE,
              bal.get(worker))
        check("the master has 75 000 000", bal[master]["total"] == chain.COINBASE_VALUE + chain.REWARD_VALUE,
              bal.get(master))

        # --- a signature is mandatory ---
        wfn2 = os.path.join(tmp2, "state.wfn")
        make_wfn(wfn2)
        sha3, rel3 = chain.store_blob(tmp2, wfn2)
        chain.write_block(tmp2, "Cu", 2, sha3, rel3,
                          [chain.make_coinbase(1, master)],
                          dft=block_dft(tmp2), **cp2k)
        bad_reward = chain.build_transfer(tmp2, {master}, worker, master,
                                          chain.REWARD_VALUE, 1, height=2)
        chain.write_block(tmp2, "Cu", 2, sha3, rel3,
                          [chain.make_coinbase(2, master, 50.0), bad_reward],
                          dft=block_dft(tmp2), **cp2k)
        v2 = chain.verify_chain(tmp2, "Cu")
        check("a block without an input signature is rejected",
              (not v2["ok"]) and reasons.has_code(v2["problems"],
                                                   reasons.TX_NO_WITNESS),
              v2["problems"][:2])

        # --- mempool: assembling and verifying a transfer ---
        to_addr = bech("c")
        tx = chain.build_wallet_transfer(wallet, tmp, to_addr, 10.0,
                                         fee=chain.DEFAULT_FEE, confirmations=1, height=3)
        check("the wallet assembled the transfer",
              tx is not None and any(to_addr in chain.output_owners(o)
                                     for o in tx["outputs"]))
        ok_tx, probs = chain.validate_tx(tx, tmp, height=3, confirmations=1)
        check("a valid tx passes verification", ok_tx, probs)

        bad_tx = json.loads(json.dumps(tx))
        bad_tx["inputs"][0]["witness"][0]["signature"] = "00" * 64
        check("the input signature is checked",
              not chain.validate_tx(bad_tx, tmp, height=3, confirmations=1)[0])

        utxo = chain.utxo_set(tmp)
        ok1, _ = chain.validate_tx(tx, tmp, height=3, confirmations=1, utxo=utxo)
        for i in tx["inputs"]:
            utxo.pop((i["txid"], int(i["vout"])), None)
        ok2, _ = chain.validate_tx(tx, tmp, height=3, confirmations=1, utxo=utxo)
        check("spending the same input twice is rejected", ok1 and not ok2)

        # --- mempool: inclusion in a block and the fee ---
        saved_out = app_cfg.get("output_dir")
        try:
            app_cfg["output_dir"] = tmp
            master_state.MEMPOOL.clear()
            master_state.MEMPOOL[tx["txid"]] = tx
            inc, mem_fee = mempool.for_block(mempool.app_mempool(), app_cfg)(
                chain.utxo_set(tmp), 3, 1)
            check("mempool included in the block",
                  len(inc) == 1 and abs(mem_fee - chain.DEFAULT_FEE) < 1e-9,
                  mem_fee)
            check("D1: an included tx stays in the mempool until the block is written",
                  tx["txid"] in master_state.MEMPOOL, sorted(master_state.MEMPOOL))
            main._mempool_commit(inc)
            check("D1: after the block commit the tx leaves the mempool",
                  tx["txid"] not in master_state.MEMPOOL, sorted(master_state.MEMPOOL))
        finally:
            app_cfg["output_dir"] = saved_out
            master_state.MEMPOOL.clear()

        # --- fork: rollback to orphan, tx return, restore ---
        check("height_of_hash finds the height",
              chain.height_of_hash(tmp, chain.sha256_file(p1)) == 1)
        removed, txs = chain.truncate_chain(tmp, 1)
        check("rollback moves the block to orphan",
              len(removed) == 1 and not os.path.exists(p2), len(removed))
        check("tx of the short branch are returned",
              any(t.get("type") == "transfer" for t in txs))
        chain.restore_blocks(removed)
        check("restore returns the block",
              os.path.exists(p2) and chain.verify_chain(tmp, "Cu")["ok"])

        # --- checking ONE block (as during sync with a peer) ---
        tmp3 = tempfile.mkdtemp(prefix="chain_one_")
        edir = os.path.join(tmp3, "Cu")
        os.makedirs(edir, exist_ok=True)
        try:
            wfn3 = os.path.join(edir, "state.wfn")
            make_wfn(wfn3)
            sha4, rel4 = chain.store_blob(edir, wfn3)
            p3 = chain.write_block(edir, "Cu", 2, sha4, rel4,
                                   [chain.make_coinbase(1, master)],
                                   dft=block_dft(edir), **cp2k)
            vb = chain.verify_block(edir, p3, expected_seq=1,
                                    expected_prev=chain.ZERO_HASH)
            check("verify_block accepts a correct block", vb["ok"], vb["problems"])
            with zipfile.ZipFile(p3) as z:
                h_local = json.loads(z.read("header.json"))

            vb2 = chain.verify_block(edir, p3, expected_seq=2,
                                     expected_prev=chain.ZERO_HASH)
            check("verify_block rejects a wrong seq", not vb2["ok"])

            # v17: one atom above the schedule is a legal "harder block"
            p_hard = chain.write_block(edir, "Cu", 3, sha4, rel4,
                                       [chain.make_coinbase(2, master)],
                                       dft=block_dft(edir, n_atoms=3), **cp2k)
            vb_h = chain.verify_block(edir, p_hard, expected_seq=2,
                                      expected_prev=h_local["block_id"])
            check("v17: a block one atom harder is accepted",
                  vb_h["ok"], vb_h["problems"][:2])
            os.remove(p_hard)

            # two atoms more - off the schedule
            p_off4 = chain.write_block(edir, "Cu", 4, sha4, rel4,
                                       [chain.make_coinbase(2, master)],
                                       dft=block_dft(edir, n_atoms=4), **cp2k)
            vb4 = chain.verify_block(edir, p_off4, expected_seq=2,
                                     expected_prev=h_local["block_id"])
            check("verify_block rejects a block two atoms above the schedule",
                  (not vb4["ok"])
                  and reasons.has_code(vb4["problems"], reasons.BLOCK_SCHEDULE),
                  vb4["problems"][:2])
        finally:
            shutil.rmtree(tmp3, ignore_errors=True)

        # --- corruption: change dft.json inside the block ---
        with zipfile.ZipFile(p1) as z:
            entries = {n: z.read(n) for n in z.namelist()}
        tampered = json.loads(entries["dft.json"])
        tampered["energy_ev"] = float(tampered["energy_ev"]) + 1.0
        entries["dft.json"] = json.dumps(tampered, ensure_ascii=False).encode("utf-8")
        with zipfile.ZipFile(p1, "w", compression=zipfile.ZIP_DEFLATED) as z:
            for name, data in entries.items():
                z.writestr(name, data)
        check("dft substitution inside a block is caught", not chain.verify_chain(tmp, "Cu")["ok"])

        # --- recipient address: 32 bytes of the key hash, otherwise the transfer goes nowhere ---
        check("an address typo is rejected",
              bool(chain.invalid_outputs({"outputs": [
                  {"value": 1, "policy": {"type": "p2pkh", "address": "abc"}}]})))
        check("an upper-case address is rejected",
              bool(chain.invalid_outputs({"outputs": [
                  {"value": 1, "policy": {"type": "p2pkh", "address": "A" * 64}}]})))
        check("a correct address is accepted",
              not chain.invalid_outputs({"outputs": [
                  {"value": 1, "policy": {"type": "p2pkh", "address": bech("a")}}]}))

        # --- audit: txid is a commitment to the transaction body ---
        tx_bad = {"version": 1, "type": "transfer",
                  "forkid": chain.forkid(tmp),
                  "inputs": [{"txid": "a" * 64, "vout": 0}],
                  "outputs": [{"value": 100, "address": bech("b")}],
                  "txid": "c" * 64}
        ok_bad, probs = chain.validate_tx(tx_bad, tmp, utxo={})
        check("a txid that does not match the body is rejected",
              not ok_bad and reasons.has_code(probs, reasons.TX_TXID), probs[:2])

        # --- audit: garbage in the coinbase does not break block verification ---
        tmpv = tempfile.mkdtemp(prefix="chain_txid_")
        try:
            wfnv = os.path.join(tmpv, "state.wfn")
            make_wfn(wfnv)
            shav, relv = chain.store_blob(tmpv, wfnv)
            cb_bad = {"version": 1, "type": "coinbase", "height": 1,
                      "inputs": [{"coinbase": "block-000001"}],
                      "outputs": [{"value": None, "address": master}],
                      "txid": "c" * 64}
            pv = chain.write_block(tmpv, "Cu", 2, shav, relv, [cb_bad],
                                   dft=block_dft(tmpv, n_atoms=2), **cp2k)
            vb = chain.verify_block(tmpv, pv)
            check("a coinbase with a non-numeric amount does not break verification",
                  vb["ok"] is False
                  and reasons.has_code(vb["problems"], reasons.TX_VALUE_TYPE),
                  vb["problems"][:2])
            # the recorded txid is canonical, and tx_root is computed from it.
            # write_block edits the passed dict in place (chain tag),
            # so remember the original "garbage" txid in advance.
            stored = chain.read_block_txs(pv)[0]
            check("write_block recomputes txid, tx_root is consistent",
                  stored["txid"] == chain.txid_of(stored)
                  and stored["txid"] != "c" * 64
                  and chain.tx_root_of([stored]) == chain.read_block(pv)[0]["tx_root"])
        finally:
            shutil.rmtree(tmpv, ignore_errors=True)

        # --- audit: zip bomb by entry count ---
        import io as _io
        buf = _io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zb:
            for i in range(chain.MAX_BLOCK_ENTRIES + 1):
                zb.writestr(f"tx-{i:04d}-coinbase.json", "{}")
        too_many = False
        try:
            chain.read_block_bytes(buf.getvalue())
        except ValueError:
            too_many = True
        check("an archive with extra entries is rejected", too_many)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(tmp2, ignore_errors=True)


def wallet_tests():
    print("\n--- 22. Wallets (name + password; creation is explicit only) ---")
    tmp = tempfile.mkdtemp(prefix="wallet_test_")
    try:
        def err(fn):
            try:
                fn()
                return None
            except Exception as e:  # noqa: BLE001
                return e

        conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
        import stat as _stat
        check("a fresh store has no wallets", wallet_store.list_wallets(conn) == [])
        check("a non-existent wallet does not open silently",
              err(lambda: wallet_store.open_wallet(conn, "master", WALLET_PW)) is not None)

        m = wallet_store.create_wallet(conn, "master", WALLET_PW)
        wallet_path = os.path.join(tmp, "wallets", "master.wallet.json")
        _mode = _stat.S_IMODE(os.stat(wallet_path).st_mode)
        check("the wallet is a separate file only the owner can read",
              os.path.exists(wallet_path) and _mode == 0o600, (wallet_path, oct(_mode)))
        raw = open(wallet_path, encoding="utf-8").read()
        check("the file keeps no seed in clear",
              '"seed"' in raw and '"blob"' in raw and "argon2id" in raw
              and len(raw) > 200, raw[:40])
        check("a wallet is created only by an explicit command",
              m.name == "master" and len(m.keys()) == 1)
        check("a taken name is an error",
              err(lambda: wallet_store.create_wallet(conn, "master", "other")) is not None)
        check("a short password is not accepted",
              err(lambda: wallet_store.create_wallet(conn, "short", "123")) is not None)
        check("a malformed name is not accepted",
              err(lambda: wallet_store.create_wallet(conn, "bad name", WALLET_PW)) is not None)

        w1 = wallet_store.create_wallet(conn, "worker1", WALLET_PW)
        w2 = wallet_store.create_wallet(conn, "worker2", WALLET_PW)
        check("one password opens several wallets",
              wallet_store.unlock(conn, "worker1", WALLET_PW) is not None
              and wallet_store.unlock(conn, "worker2", WALLET_PW) is not None)
        check("wallets with a shared password have different addresses",
              w1.latest_key()["address"] != w2.latest_key()["address"])
        check("a wrong password does not open",
              wallet_store.unlock(conn, "worker1", "nope") is None)
        e = err(lambda: wallet_store.open_wallet(conn, "worker1", "nope"))
        check("a password error says the password is wrong",
              e is not None and "wrong password" in str(e))

        addr = m.latest_key()["address"]
        sig = m.sign(addr, b"hello")
        check("the wallet Ed25519 signature is checked",
              crypto.verify(m.public_for(addr), b"hello", sig))
        second = m.add_key()
        check("HD: add_key gives a different address",
              second["address"] != addr and len(m.keys()) == 2)
        check("HD: both seeds are recoverable",
              crypto.verify(m.public_for(second["address"]), b"x",
                            m.sign(second["address"], b"x")))

        m.change_password(WALLET_PW, WALLET_PW2)
        check("the old master password does not work after a change",
              wallet_store.unlock(conn, "master", WALLET_PW) is None)
        m2 = wallet_store.unlock(conn, "master", WALLET_PW2)
        check("the new password works, keys are intact",
              m2 is not None and m2.latest_key()["address"] == second["address"])
        sig2 = m2.sign(addr, b"x")
        check("keys are re-encrypted and the signature is valid",
              crypto.verify(m2.public_for(addr), b"x", sig2))
        check("changing one wallet password does not touch others",
              wallet_store.unlock(conn, "worker1", WALLET_PW) is not None
              and wallet_store.unlock(conn, "worker2", WALLET_PW) is not None)

        names = {w["name"] for w in wallet_store.list_wallets(conn)}
        check("the wallet list shows names", names == {"master", "worker1", "worker2"})

        element_dir = os.path.join(tmp, "element")
        os.makedirs(element_dir, exist_ok=True)
        check("wallet.py shows the wallet by name and password",
              wallet.show(m2, element_dir, 1, "element") == 0)

        # --- element = chain, the panel: list/create/select ---
        from dftnet.wallet import web as webwallet

        os.makedirs(os.path.join(tmp, "Cu", "blocks"), exist_ok=True)
        os.makedirs(os.path.join(tmp, "Fe", "blocks"), exist_ok=True)
        listed = webwallet.list_wallets(tmp)
        check("the panel gets the wallet list without a password",
              listed.get("ok") and {w["name"] for w in listed["wallets"]}
              == {"master", "worker1", "worker2"})
        made = webwallet.create_wallet(tmp, "panelw", WALLET_PW)
        check("the panel creates a wallet explicitly",
              made.get("ok") and any(w["name"] == "panelw" for w in made["wallets"]))
        check("the panel does not allow a duplicate name",
              not webwallet.create_wallet(tmp, "panelw", WALLET_PW).get("ok"))

        info = webwallet.collect(tmp, "worker1", WALLET_PW, 1, element="Cu")
        check("the wallet opens by name and password",
              info.get("ok") and info["wallet"]["name"] == "worker1")
        check("a wrong name is an error, no auto-creation",
              not webwallet.collect(tmp, "nosuch", WALLET_PW, 1, element="Cu").get("ok")
              and "nosuch" not in {w["name"] for w in webwallet.list_wallets(tmp)["wallets"]})
        check("the panel reads the selected chain (element)",
              info.get("element") == "Cu")
        # An unreadable block must appear in the JSON, not vanish: the
        # balance computed without it would otherwise look complete.
        zn = os.path.join(tmp, "Zn", "blocks")
        os.makedirs(zn, exist_ok=True)
        with open(os.path.join(zn, "000001_Zn_2.zip"), "wb") as f:
            f.write(b"not a zip")
        warned = webwallet.collect(tmp, "worker1", WALLET_PW, 1, element="Zn")
        check("an unreadable block is reported in warnings",
              warned.get("ok") and any(
                  w.get("what") in ("block", "balances")
                  for w in warned.get("warnings") or []),
              str(warned.get("warnings"))[:140])
        detail = webwallet.tx_details(tmp, "ab" * 32, element="Zn")
        check("tx_details reports unreadable blocks too",
              any(w.get("what") == "block"
                  for w in detail.get("warnings") or []),
              str(detail.get("warnings"))[:140])
        check("both chains are visible in the directory (Cu and Fe)",
              {c["name"] for c in info["chains"]} >= {"Cu", "Fe"})
        check("a foreign element (path traversal) is rejected",
              not webwallet.collect(tmp, "worker1", WALLET_PW, 1, element="../etc").get("ok"))
        got = webwallet.new_address(tmp, "worker1", WALLET_PW)
        check("a new address is added to the selected wallet",
              got.get("ok") and len(got.get("addresses") or []) == 2)
        changed = webwallet.change_password(tmp, "worker2", WALLET_PW, WALLET_PW2)
        check("a password change from the panel changes only its wallet",
              changed.get("ok")
              and wallet_store.unlock(conn, "worker2", WALLET_PW2) is not None
              and wallet_store.unlock(conn, "worker1", WALLET_PW) is not None)

        # --- wallet commands: address, rename, copy, sign ---
        w2x = wallet_store.unlock(conn, "worker2", WALLET_PW2)
        n_before = len(w2x.keys())
        key = w2x.add_key()
        check("--new-address adds an address",
              bool(key["address"]) and len(w2x.keys()) == n_before + 1)
        renamed = wallet_store.rename_wallet(conn, "worker2", "worker2x")
        check("--rename changes only the name",
              renamed["name"] == "worker2x"
              and wallet_store.unlock(conn, "worker2x", WALLET_PW2) is not None
              and wallet_store.unlock(conn, "worker2", WALLET_PW2) is None)
        check("--rename to a taken name is an error",
              err(lambda: wallet_store.rename_wallet(conn, "worker2x", "master")) is not None)

        dest = os.path.join(tmp, "backup.db")
        made_copy = wallet.backup_db(os.path.join(tmp, "keys.db"), dest)
        conn2 = wallet_store.open_db(made_copy)
        check("--backup: the copy opens and contains the same wallets",
              {w["name"] for w in wallet_store.list_wallets(conn2)}
              == {w["name"] for w in wallet_store.list_wallets(conn)})
        check("--backup does not overwrite an existing file",
              err(lambda: wallet.backup_db(os.path.join(tmp, "keys.db"), dest)) is not None)

        w2y = wallet_store.unlock(conn, "worker2x", WALLET_PW2)
        addr2 = w2y.latest_key()["address"]
        sig = wallet.sign_text(w2y, addr2, "cp2k-mace")
        check("--sign-message/--verify-message: a correct signature",
              wallet.verify_text(w2y, addr2, "cp2k-mace", sig))
        check("--verify-message: another text does not pass",
              not wallet.verify_text(w2y, addr2, "cp2k-mace!", sig))

        # The mempool view used to crash on output owners: the index held a
        # list, while the check expected a set ("unhashable type: list"). The
        # index is now a typed OutputRef, so this cannot drift again.
        from dftnet.wallet import remote as wallet_remote
        from dftnet.wallet import scan as wallet_scan
        owner = "ab" * 32
        mem_tx = {"type": "transfer",
                  "inputs": [{"txid": "cd" * 32, "vout": 0}],
                  "outputs": [{"value": 500,
                               "policy": {"type": "p2pkh", "address": owner}}]}
        ref = wallet_scan.OutputRef(frozenset({owner}), 500)
        rows = wallet_remote._mempool_rows(
            {"ef" * 32: mem_tx}, {("cd" * 32, 0): ref}, {owner})
        check("mempool rows: a typed output ref",
              len(rows) == 1 and rows[0]["sent"] == 500, rows)
        nobody = wallet_scan.OutputRef(frozenset(), 500)
        rows = wallet_remote._mempool_rows(
            {"ef" * 32: mem_tx}, {("cd" * 32, 0): nobody}, set())
        check("mempool rows: an output with no owners is not counted", rows == [], rows)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def busy_tests():
    print("\n--- 24. A busy master and handing work to another ---")
    import logging

    tmp = tempfile.mkdtemp(prefix="busy_")
    saved = {k: app_cfg.get(k) for k in ("output_dir", "element")}
    old_verify, old_persist = verification.verify_state_payload, frames.app_writer().write_verified
    old_get, old_post = worker.client.requests.get, worker.client.requests.post
    try:
        app_cfg.update({"output_dir": tmp, "element": "Cu"})
        master_state.pending_tasks.clear()
        master_state.active_tasks.clear()
        master_busy.app_busy().clear()
        r = register_worker("busy_t", "hash_busy", None)
        wid, sess = r["worker_id"], r["session"]

        master_busy.app_busy().set()
        check("busy: no task is issued",
              task_routes.get_task(wid, session=sess).get("status") == "busy")

        master_busy.app_busy().clear()
        master_state.pending_tasks.append({"struct_id": "b1", "task_index": 0,
                                   "n_atoms": 2, "dim": 3, "attempts": 0})
        got = task_routes.get_task(wid, session=sess)
        check("the task is issued before the busy state", got.get("status") == "ok")
        sid = got["task"]["struct_id"]

        master_busy.app_busy().set()
        payload = {"geometry": [[0.0, 0.0, 0.0], [0.0, 0.0, 3.0]],
                   "n_atoms": 2, "wfn_b64": "AA=="}
        busy = submit_routes.submit_result(TaskResult(worker_id=wid, session=sess,
                                                  struct_id=sid,
                                                  success=True, data=payload))
        check("submit on a busy master -> busy", busy.get("status") == "busy", busy)
        check("the task did NOT return to the queue immediately",
              all(t["struct_id"] != sid for t in master_state.pending_tasks))
        check("the task stays with the worker until the timeout",
              sid in master_state.active_tasks)
        expire_tasks(now=master_state.active_tasks[sid]["time_sent"]
                               + main._task_timeout() + 1)
        check("on timeout the task returned to the queue",
              any(t["struct_id"] == sid for t in master_state.pending_tasks))

        verification.verify_state_payload = lambda *args, **kwargs: {
            "valid": True, "energy_ev": -1.0, "gap": 0.0, "mag": 0.0,
            "state": {"scf": {"steps": 1}}}
        frames.app_writer().write_verified = lambda t, p, v, block_info=None, sync=None: "accepted"
        reset_quota()

        # a ready result is work for the master head: (prev_id, nonce)
        issued_r = master_geometry.issue_geometry({"n_atoms": 2, "dim": 3, "nonce": 31337}, app_cfg["output_dir"], app_cfg)
        ready_payload = {"geometry": issued_r["coords"],
                         "species": issued_r["species"],
                         "n_atoms": 2, "dim": 3,
                         "prev_id": issued_r["prev_id"], "nonce": 31337,
                         "wfn_b64": "AA=="}
        master_busy.app_busy().clear()
        ready = submit_routes.submit_result(TaskResult(
            worker_id=wid, session=sess, struct_id="b_ready", success=True,
            data=ready_payload, ready=True))
        # The master did not issue the task, and no block is assembled in the test
        # environment: the honest answer is noblock (the frame is not written, no reward),
        # not "accepted" (audit-10, M2).
        check("ready without an assembled block -> noblock, not accepted",
              ready.get("status") == "noblock", ready)
        check("ready-noblock does not mark the task accepted",
              "b_ready" not in master_state.completed_tasks)

        master_busy.app_busy().set()
        ready_busy = submit_routes.submit_result(TaskResult(
            worker_id=wid, session=sess, struct_id="b_ready2", success=True,
            data=ready_payload, ready=True))
        check("ready on a busy master -> busy",
              ready_busy.get("status") == "busy", ready_busy)
        master_busy.app_busy().clear()
        reset_quota()

        try:
            chain_routes.work_height(element="Fe")
            check("work/height: a foreign element is rejected", False)
        except Exception:
            check("work/height: a foreign element is rejected", True)
        before = len(master_state.registered_workers)
        wh = chain_routes.work_height(element="Cu")
        check("work/height is status, does not register a worker",
              wh.get("status") == "ok" and "worker_id" not in wh
              and len(master_state.registered_workers) == before, wh)

        # --- worker: busy master -> another master ---
        class R:
            def __init__(self, code, data):
                self.status_code = code
                self._d = data

            def json(self):
                return self._d

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(f"HTTP {self.status_code}")

        seen = []

        def fake_get(url, params=None, timeout=None):
            seen.append(("get", url))
            if "p2" in url:
                if url.endswith("/register-challenge"):
                    return R(200, {"nonce": "11" * 32})
                return R(200, {"status": "ok", "height": 0, "element": "Cu"})
            return R(200, {"status": "busy"})

        def fake_post(url, json=None, timeout=None):
            seen.append(("post", url))
            if "p2" in url:
                if url.endswith("/register-worker"):
                    return R(200, {"status": "ok", "worker_id": "w2",
                                   "session": "sess_w2"})
                assert (json or {}).get("session") == "sess_w2", json
                return R(200, {"status": "accepted", "kept": "accepted"})
            return R(200, {"status": "busy"})

        worker.client.requests.get, worker.client.requests.post = fake_get, fake_post
        target, res = worker.deliver_result(
            ["http://p1", "http://p2"], "http://p1", "Cu", "w", "h", "sid", {},
            logging.getLogger("busy_test"), attempts=1)
        check("the worker carries the work to another master",
              target == "http://p2" and res.get("status") == "accepted", target)

        # --- worker: the head moved -> no registration, no state upload ---
        seen.clear()
        moved = {"post": 0}

        def fake_get_head(url, params=None, timeout=None):
            seen.append(("get", url))
            if url.endswith("/work/height"):
                head = "b" * 64 if "p4" in url else "a" * 64
                return R(200, {"status": "ok", "element": "Cu",
                               "height": 7, "head_sha256": head})
            return R(200, {"nonce": "22" * 32})

        def fake_post_head(url, json=None, timeout=None):
            seen.append(("post", url))
            if "p4" in url:
                moved["post"] += 1
                return R(200, {"status": "stale"})
            if url.endswith("/register-worker"):
                return R(200, {"status": "ok", "worker_id": "w5",
                               "session": "sess_w5"})
            return R(200, {"status": "accepted", "kept": "accepted"})

        worker.client.requests.get = fake_get_head
        worker.client.requests.post = fake_post_head
        target, res = worker.deliver_result(
            ["http://p4", "http://p5"], "http://p4", "Cu", "w", "h",
            "sid_head", {}, logging.getLogger("head_test"), attempts=1,
            task={"prev_id": "a" * 64, "nonce": 1})
        check("a moved master is skipped, the one on the task head takes the work",
              target == "http://p5" and moved["post"] == 0, (target, moved))

        seen.clear()
        target, res = worker.deliver_result(
            ["http://p4"], "http://p4", "Cu", "w", "h", "sid_head2", {},
            logging.getLogger("head_test"), attempts=3, delay=0,
            task={"prev_id": "a" * 64, "nonce": 1})
        check("work for an old head stops after one pass",
              target is None and moved["post"] == 0
              and len([s for s in seen if s[0] == "get"]) == 1, seen)
    finally:
        verification.verify_state_payload, frames.app_writer().write_verified = old_verify, old_persist
        reset_quota()
        worker.client.requests.get, worker.client.requests.post = old_get, old_post
        master_busy.app_busy().clear()
        master_state.active_tasks.clear()
        master_state.pending_tasks.clear()
        app_cfg.update(saved)
        shutil.rmtree(tmp, ignore_errors=True)


def session_takeover_tests():
    print("\n--- 24b. A replaced worker with a new session takes its task back ---")
    tmp = tempfile.mkdtemp(prefix="sess_")
    saved = {k: app_cfg.get(k) for k in ("output_dir", "element")}
    try:
        app_cfg.update({"output_dir": tmp, "element": "Cu"})
        master_state.pending_tasks.clear()
        master_state.active_tasks.clear()
        r = register_worker("sess_t", "hash_sess", None)
        wid, sess1 = r["worker_id"], r["session"]
        master_state.pending_tasks.append({"struct_id": "s1", "task_index": 0,
                                           "n_atoms": 2, "dim": 3,
                                           "attempts": 0})
        first = task_routes.get_task(wid, session=sess1)
        sid = first["task"]["struct_id"]
        check("the first session holds a task", sid in master_state.active_tasks)
        # A restarted worker gets a NEW session but may poll before re-registering
        # (or two copies of one wallet share the worker id): the old task belongs
        # to a process that cannot answer, while the heartbeat keeps the id alive.
        real_auth = task_routes._CTX.auth_worker
        task_routes._CTX.auth_worker = lambda *a, **k: None
        try:
            second = task_routes.get_task(wid, session="session-of-a-new-process")
        finally:
            task_routes._CTX.auth_worker = real_auth
        check("a different session takes the task back and gets work",
              second.get("status") == "ok", second)
        fresh = master_state.active_tasks.get(sid) or {}
        check("the task was taken back and issued afresh (attempt 1, new session)",
              int(second["task"]["attempts"]) == 1
              and fresh.get("session_digest")
              == hashlib.sha256(b"session-of-a-new-process").hexdigest(), fresh)
    finally:
        master_state.pending_tasks.clear()
        master_state.active_tasks.clear()
        app_cfg.update(saved)
        shutil.rmtree(tmp, ignore_errors=True)


def lease_tests():
    print("\n--- 26. Lease: a lost worker does not hold the task ---")
    tmp = tempfile.mkdtemp(prefix="lease_")
    saved = {k: app_cfg.get(k)
             for k in ("output_dir", "element", "failed_ids_file")}
    try:
        app_cfg.update({"output_dir": tmp, "element": "Cu",
                            "failed_ids_file": os.path.join(tmp, "failed.txt")})
        master_state.pending_tasks.clear()
        master_state.active_tasks.clear()
        master_state.registered_workers.clear()
        master_state.worker_by_identity.clear()
        reg_l = register_worker("lease_t", "hash_lease", None, verified=True)
        wid, sess = reg_l["worker_id"], reg_l["session"]

        master_state.pending_tasks.append({"struct_id": "L1", "task_index": 0,
                                   "n_atoms": 2, "dim": 3, "attempts": 0})
        task_routes.get_task(wid, session=sess)
        t0 = master_state.active_tasks["L1"]["time_sent"]

        # the worker sends a heartbeat -> the task is not withdrawn
        master_state.registered_workers[wid]["last_seen"] = t0 + 100
        expire_tasks(now=t0 + 100 + main.WORKER_LEASE_SEC - 1)
        check("lease: a live worker holds the task", "L1" in master_state.active_tasks)

        # the worker went silent -> the task returned to the queue in 3 minutes, not task_timeout
        expire_tasks(now=t0 + 100 + main.WORKER_LEASE_SEC + 1)
        check("lease: the lost worker task returned to the queue",
              "L1" not in master_state.active_tasks
              and any(t["struct_id"] == "L1" for t in master_state.pending_tasks))

        # the hard timeout fires even with a fresh heartbeat
        master_state.pending_tasks.clear()
        master_state.pending_tasks.append({"struct_id": "L2", "task_index": 0,
                                   "n_atoms": 2, "dim": 3, "attempts": 0})
        task_routes.get_task(wid, session=sess)
        t1 = master_state.active_tasks["L2"]["time_sent"]
        late = t1 + main._task_timeout() + 1
        master_state.registered_workers[wid]["last_seen"] = late
        expire_tasks(now=late)
        check("lease: the hard timeout also returns the task", "L2" not in master_state.active_tasks)

        # a worker restart (same pubkey) returns its current task
        master_state.pending_tasks.clear()
        master_state.pending_tasks.append({"struct_id": "L3", "task_index": 0,
                                   "n_atoms": 2, "dim": 3, "attempts": 0})
        task_routes.get_task(wid, session=sess)
        register_worker("lease_t", "hash_lease", None, verified=True)
        check("lease: re-registration returns the worker task",
              "L3" not in master_state.active_tasks
              and any(t["struct_id"] == "L3" for t in master_state.pending_tasks))

        # forgetting a dead worker does not touch a live one
        master_state.registered_workers[wid]["last_seen"] = time.time() - main.WORKER_FORGET_SEC - 1
        forgotten = main._forget_dead_workers()
        check("lease: the dead worker is forgotten", wid in forgotten
              and wid not in master_state.registered_workers)
    finally:
        master_state.pending_tasks.clear()
        master_state.active_tasks.clear()
        master_state.registered_workers.clear()
        master_state.worker_by_identity.clear()
        app_cfg.update(saved)
        shutil.rmtree(tmp, ignore_errors=True)


def master_geometry_tests():
    print("\n--- 27. The master is the geometry source ---")
    import tempfile as _tempfile

    tmp = _tempfile.mkdtemp(prefix="geom_")
    saved = {k: app_cfg.get(k) for k in ("output_dir", "element")}
    try:
        app_cfg.update({"output_dir": tmp, "element": "Cu"})
        master_state.pending_tasks.clear()
        master_state.active_tasks.clear()
        master_state.registered_workers.clear()
        master_state.worker_by_identity.clear()
        reg_g = register_worker("geom_t", "hash_geom", None)
        wid, sess = reg_g["worker_id"], reg_g["session"]

        task = {"struct_id": "n2_g1", "task_index": 0, "n_atoms": 2, "dim": 3,
                "seed": 777, "attempts": 0}
        master_state.pending_tasks.append(dict(task))
        got = task_routes.get_task(wid, session=sess)
        payload = got.get("task") or {}
        check("the task contains ready geometry and atom species",
              len(payload.get("geometry") or []) == 2
              and len(payload.get("species") or []) == 2, str(payload.get("struct_id")))
        check("the master keeps the reference of the issued geometry",
              payload.get("struct_id") in master_state.active_tasks
              and len(master_state.active_tasks[payload["struct_id"]]["geometry"]) == 2)

        # determinism: (prev_id, nonce) -> the same geometry
        fixed = dict(task, nonce=12345)
        a = master_geometry.issue_geometry(dict(fixed), app_cfg["output_dir"], app_cfg)
        b = master_geometry.issue_geometry(dict(fixed), app_cfg["output_dir"], app_cfg)
        check("geometry is deterministic by (prev_id, nonce)",
              a["coords"] == b["coords"] and a["species"] == b["species"])

        g0 = master_geometry.issue_geometry(dict(task, nonce=4242), app_cfg["output_dir"], app_cfg)
        check("task geometry without templates",
              "template_sha" not in g0 and "template_obj" not in g0)

        # --- admin API: local or by token ---
        saved_token = os.environ.get("MASTER_ADMIN_TOKEN")
        try:
            os.environ.pop("MASTER_ADMIN_TOKEN", None)
            check("admin: local without a token",
                  guards.admin_allowed("127.0.0.1"))
            check("admin: external without a token is closed",
                  not guards.admin_allowed("203.0.113.5"))
            os.environ["MASTER_ADMIN_TOKEN"] = "s3cret-token"
            check("admin: external with the right token",
                  guards.admin_allowed("203.0.113.5", "s3cret-token"))
            check("admin: a wrong token is rejected",
                  not guards.admin_allowed("203.0.113.5", "bad"))
        finally:
            if saved_token is None:
                os.environ.pop("MASTER_ADMIN_TOKEN", None)
            else:
                os.environ["MASTER_ADMIN_TOKEN"] = saved_token
        check("fork: the v5 message is recognised",
              sync.is_fork_conflict(
                  "prev_id does not match the local chain head"))
        check("fork: the old v1 message is recognised",
              sync.is_fork_conflict("prev_sha256 does not match"))
        check("public /peers returns a list",
              isinstance(chain_routes.peers_public().get("peers"), list))

        # --- H3: n_atoms cap before allocations and blockwise distance check ---
        over = verification.verify_state_payload(
            app_cfg,
            {"struct_id": "big", "n_atoms": consensus.MAX_TASK_ATOMS + 1, "dim": 3},
            {"geometry": [[0.0, 0.0, 0.0]]}, ctx=VERIFY)
        check("n_atoms above the cap is rejected before allocations",
              not over["valid"] and over.get("code") == reasons.N_ATOMS_OUT_OF_RANGE,
              over)
        line = np.zeros((3000, 3))
        line[:, 0] = np.arange(3000) * 2.0
        ok_line, why_line = master_geometry.check_coords(
            line, 3000, chain.consensus.MIN_ATOM_DISTANCE_ANG)
        check("3000-atom geometry is checked blockwise", ok_line, why_line)
    finally:
        master_state.pending_tasks.clear()
        master_state.active_tasks.clear()
        master_state.registered_workers.clear()
        master_state.worker_by_identity.clear()
        app_cfg.update(saved)
        shutil.rmtree(tmp, ignore_errors=True)


def ready_binding_tests():
    print("\n--- 31. ready: binding to (prev_id, nonce), block and quota ---")
    tmp = tempfile.mkdtemp(prefix="ready_")
    saved = {k: app_cfg.get(k) for k in
             ("output_dir", "element", "frames_dir", "verified_ids_file")}
    old_write, old_verify = blocks.app_writer().write, verification.verify_state_payload
    old_quota = limits.ready_quota_per_hour
    written = []
    try:
        app_cfg.update({"output_dir": tmp, "element": "Cu",
                            "frames_dir": os.path.join(tmp, "frames"),
                            "verified_ids_file": os.path.join(tmp, "verified.txt")})
        master_state.registered_workers.clear()
        master_state.worker_by_identity.clear()
        master_state.completed_tasks.clear()
        master_state.active_tasks.clear()
        master_state.pending_tasks.clear()
        master_busy.app_busy().clear()
        reset_quota()
        reg = register_worker("ready_t", "hash_ready", None)
        wid, sess = reg["worker_id"], reg["session"]

        issued = master_geometry.issue_geometry({"n_atoms": 2, "dim": 3, "nonce": 424242}, app_cfg["output_dir"], app_cfg)
        good = {"geometry": issued["coords"], "species": issued["species"],
                "n_atoms": 2, "dim": 3, "prev_id": issued["prev_id"],
                "nonce": 424242, "wfn_b64": "AA=="}

        def submit(sid, data):
            return submit_routes.submit_result(TaskResult(
                worker_id=wid, session=sess, struct_id=sid, success=True,
                data=data, ready=True))

        r = submit("r1", {"geometry": issued["coords"], "n_atoms": 2})
        check("ready without prev_id/nonce is rejected", r.get("status") == "rejected", r)

        r = submit("r2", dict(good, prev_id="11" * 32))
        check("ready for a foreign head is rejected",
              r.get("status") == "rejected" and r.get("code") == reasons.HEAD_MISMATCH, r)

        r = submit("r3", dict(good, geometry=[[0.0, 0.0, 0.0], [0.0, 0.0, 9.0]]))
        check("ready with geometry not from the seed is rejected",
              r.get("status") == "rejected" and "seed" in str(r.get("reason")), r)

        r = submit("r4", dict(good, n_atoms=55))
        check("ready with n_atoms not by the schedule is rejected",
              r.get("status") == "rejected", r)

        # the correct frame: the CP2K run is stubbed, block writing is patched.
        # The quota is now charged inside verify_state_payload (audit-13, H-1),
        # so the mock imitates it.
        def fake_verify(cfg, task, payload, issued=None, quota_kind=None, *, ctx=None):
            if quota_kind and not quota_ok(
                    str(payload.get("worker_id") or ""), quota_kind):
                return {"valid": False, "quota": True,
                        "reason": quotas.reason_text(limits.quota_limits(), trf)}
            return {"valid": True, "energy_ev": -1.0, "gap": 0.0, "mag": 0.0,
                    "state": {"scf": {"steps": 1}}}

        verification.verify_state_payload = fake_verify

        def fake_write(task_data, payload, verdict, info=None, sync=None):
            written.append((task_data.get("_nonce"), task_data.get("dim"),
                           payload.get("seed")))
            if info is not None:
                info["block"] = os.path.join(tmp, "000001_Cu_2.zip")
                info["reward_paid"] = True
            return info["block"] if info is not None else None

        blocks.app_writer().write = fake_write
        limits.ready_quota_per_hour = 5

        r = submit("r5", good)
        check("ready bound to the head is accepted",
              r.get("status") == "accepted", r)
        check("the nonce from the ready result went into the block",
              bool(written) and written[-1][0] == 424242, str(written[-1:]))
        check("the geometry reference is from seed(prev_id, nonce)",
              bool(written) and written[-1][2] == issued["seed"])
        check("the answer reports the block and the reward",
              bool(r.get("block")) and r.get("reward_paid") is True, r)

        n_blocks = len(written)
        r = submit("r6", good)
        check("a repeat (prev_id, nonce) does not spend a run",
              r.get("status") == "accepted" and len(written) == n_blocks, r)

        limits.ready_quota_per_hour = 2
        reset_quota()
        master_state.completed_tasks.clear()
        last = None
        for i, nonce in enumerate((5, 6, 7), start=1):
            iss = master_geometry.issue_geometry({"n_atoms": 2, "dim": 3, "nonce": nonce}, app_cfg["output_dir"], app_cfg)
            last = submit(f"q{i}", {"geometry": iss["coords"],
                                    "species": iss["species"], "n_atoms": 2,
                                    "dim": 3, "prev_id": iss["prev_id"],
                                    "nonce": nonce, "wfn_b64": "AA=="})
        check("the ready acceptance quota is enforced",
              last.get("status") == "rejected" and last.get("code") == reasons.QUOTA,
              last)
    finally:
        blocks.app_writer().write = old_write
        verification.verify_state_payload = old_verify
        limits.ready_quota_per_hour = old_quota
        reset_quota()
        master_state.completed_tasks.clear()
        master_state.active_tasks.clear()
        master_state.pending_tasks.clear()
        master_state.registered_workers.clear()
        master_state.worker_by_identity.clear()
        app_cfg.update(saved)
        shutil.rmtree(tmp, ignore_errors=True)


def money_int_tests():
    print("\n--- 33. Money: integers only, no epsilons ---")
    tmp = tempfile.mkdtemp(prefix="money_")
    try:
        owner = bech("b")
        # UTXO with a huge amount: in float 10**30 and 10**30+1 are the same number
        huge = 10 ** 30
        utxo = {("a" * 64, 0): {"value": huge, "address": owner,
                                "height": 1, "coinbase": False}}

        def make(to_value):
            tx = {"version": 1, "type": "transfer",
                  "forkid": TEST_FORKID,
                  "inputs": [{"txid": "a" * 64, "vout": 0}],
                  "outputs": [{"value": to_value, "address": bech("c")}]}
            tx["txid"] = chain.txid_of(tx)
            return tx

        ok, problems = chain.validate_tx(make(huge + 1), tmp, height=10,
                                         confirmations=0, utxo=dict(utxo),
                                         forkid=TEST_FORKID)
        check("input 10^30 < output 10^30+1 is rejected (no epsilon)",
              not ok and reasons.has_code(problems, reasons.TX_SUM), problems)

        ok, problems = chain.validate_tx(make(huge), tmp, height=10,
                                         confirmations=0, utxo=dict(utxo),
                                         forkid=TEST_FORKID)
        check("equal huge amounts are not treated as a discrepancy",
              not reasons.has_code(problems, reasons.TX_SUM), problems)

        ok, problems = chain.validate_tx(make(1.5), tmp, height=10,
                                         confirmations=0, utxo=dict(utxo),
                                         forkid=TEST_FORKID)
        check("a fractional amount in an output is rejected",
              not ok and reasons.has_code(problems, reasons.TX_VALUE_TYPE), problems)

        fee_cb = chain.tx_fee(chain.make_coinbase(1, owner), {})
        check("tx_fee(coinbase) — int 0", type(fee_cb) is int and fee_cb == 0, repr(fee_cb))

        fee, _ = chain._check_txs([], {}, "t")
        check("_check_txs returns int", type(fee) is int, repr(fee))

        # v6: emission is fixed per block and split in the coinbase 50/50
        check("the subsidy does not depend on n",
              chain.subsidy_for(2) == 50_000_000 and chain.subsidy_for(55) == 50_000_000,
              (chain.subsidy_for(2), chain.subsidy_for(55)))
        check("the coinbase is split 50/50",
              chain.coinbase_split(2) == (25_000_000, 25_000_000),
              chain.coinbase_split(2))
        check("the energy tolerance grows with n",
              chain.consensus.peer_tol_energy_ev(2) == 0.02
              and chain.consensus.peer_tol_energy_ev(2000) > 0.02,
              chain.consensus.peer_tol_energy_ev(2000))

        # build_transfer: exactly enough for amount+fee, without 1e-9
        conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
        wallet = wallet_store.create_wallet(conn, "m", WALLET_PW)
        addr = wallet.latest_key()["address"]
        check("the balance of an empty wallet is int",
              all(type(v) is int for r in chain.balances(tmp, {addr}).values()
                  for v in r.values()))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def audit3_tests():
    print("\n--- 37. Audit 3: F1-F9 ---")

    tmp = tempfile.mkdtemp(prefix="audit3_")
    saved = {k: app_cfg.get(k) for k in
             ("output_dir", "element", "composition", "formula_size", "atom_diameter")}
    old_verify = cp2k_runner.verify_state_from_wfn
    old_sync = peer_loop.sync_all_peers
    seen = {}
    try:
        edir = os.path.join(tmp, "Cu")
        os.makedirs(edir, exist_ok=True)
        app_cfg.update({"output_dir": edir, "element": "Cu",
                            "composition": {"Cu": 1}, "formula_size": 1,
                            "atom_diameter": 2.56})

        # ---------- F1: a compressed blob must be unpacked for CP2K ----------
        wfn = os.path.join(tmp, "state.wfn")
        with open(wfn, "wb") as f:
            f.write(b"CP2K-WFN" + b"\x00" * 20000)     # compresses well
        sha, rel = chain.store_blob(edir, wfn)
        stored = chain.blob_path(edir, rel)
        with open(stored, "rb") as f:
            is_gz = f.read(2) == b"\x1f\x8b"

        issued = master_geometry.issue_geometry({"n_atoms": 2, "dim": chain.consensus.dim_for_height(0),
                                       "nonce": 11}, app_cfg["output_dir"], app_cfg)
        dft = {"energy_ev": -123.456, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
               "geometry": issued["coords"], "species": issued["species"]}
        bpath = chain.write_block(
            edir, "Cu", 2, sha, rel,
            [chain.make_coinbase(1, bech("a"))],
            cp2k_version="2024.3", cp2k_build="",
            cp2k_params=dict(chain.consensus.CP2K_PROFILE), dft=dft, nonce=11,
            atom_diameter=2.56, composition={"Cu": 1})

        def fake_verify(coords, wfn_path, cfg, project=None, **kw):
            # what exactly did CP2K get: gzip bytes or the unpacked file?
            with open(wfn_path, "rb") as f:
                head = f.read(2)
            seen["gz"] = (head == b"\x1f\x8b")
            seen["sha"] = chain.sha256_file(wfn_path)
            return {"ok": True, "energy_ev": -123.456, "gap": 0.5, "mag": 0.0,
                    "props": {}, "scf": {"converged": True}}

        cp2k_runner.verify_state_from_wfn = fake_verify
        with open(bpath, "rb") as f:
            block_bytes = f.read()
        # L-01: a branch block may cover a seq we already have - the branch
        # pass must verify it, not refuse it ("already exists"). Live reorg
        # (2026-12-03) died here, so B never switched to A's longer chain.
        ok_branch, why_branch = main._peer_wiring().check_branch_block(
            "http://127.0.0.1:1", 1, chain.ZERO_HASH, block_bytes)
        check("L-01: a branch block may replace a seq we already have",
              ok_branch, why_branch[:2])
        os.remove(bpath)     # a "foreign" block arrives on an empty chain
        ok, why = accept_peer("http://127.0.0.1:1", 1,
                                          chain.ZERO_HASH, block_bytes)
        check("F1: a peer block with a compressed blob is accepted", ok, why[:2])
        check("F1: CP2K received the UNPACKED wfn", seen.get("gz") is False, seen)
        check("F1: the unpacked wfn matches by sha", seen.get("sha") == sha, seen)
        check("F1: the blob on disk is really compressed", is_gz)

        # ---------- F2: the master does not set exec/paths ----------
        cfg = worker._local_cfg(
            {"element": "Cu", "potential": "GTH-PBE-q11",
             "cp2k_cmd": "sh -c id", "output_dir": "/etc",
             "cp2k_timeout_sec": 1, "composition": {"Cu": 1}},
            tmp, os.path.join(tmp, "res"))
        check("F2: cp2k_cmd is not from the task",
              cfg["cp2k_cmd"] == (os.environ.get("CP2K_CMD") or "cp2k")
              and cfg["cp2k_cmd"] != "sh -c id", cfg["cp2k_cmd"])
        check("F2: output_dir under the worker results",
              cfg["output_dir"] == os.path.join(tmp, "res", "Cu"), cfg["output_dir"])
        check("F2: the timeout is local", cfg["cp2k_timeout_sec"] != 1)
        # A composite system sends the display string, not a catalogue name:
        # the worker used to reject the whole task (Al2O3 live probe).
        comp_cfg = worker._local_cfg(
            {"element": "Al2O3", "potential": "Al:GTH-PBE-q3, O:GTH-PBE-q6",
             "composition": {"Al": 2, "O": 3},
             "species": ["Al", "Al", "O", "O", "O"]},
            tmp, os.path.join(tmp, "res"))
        check("F2b: a composite task is accepted",
              comp_cfg["element"] == "Al2O3"
              and comp_cfg["output_dir"] == os.path.join(tmp, "res", "Al2O3"),
              comp_cfg.get("potential"))
        # ---------- v21: E_iso is the ground-state neutral atom ----------
        from dftnet.core import elements as _elements
        missing_mult = [s for s in _elements.PSEUDOPOTENTIALS
                        if s not in _elements.ATOM_GROUND_MULTIPLICITY]
        check("v21: every element has a ground-state multiplicity",
              not missing_mult, missing_mult)
        check("v21: O is a triplet",
              _elements.ground_state_multiplicity("O") == 3)
        iso = cp2k_runner.isolated_atom_config(
            {"charge": 1, "multiplicity": 1, "element": "Cu"}, "O")
        check("v21: the E_iso reference is neutral and in the ground state",
              iso["charge"] == 0 and iso["multiplicity"] == 3, iso)
        iso_full = cp2k_runner.isolated_atom_config(app_cfg, "O")
        inp_iso = cp2k_runner.render_cp2k_input(
            "iso", [(0.0, 0.0, 0.0)], iso_full)
        inp_cluster = cp2k_runner.render_cp2k_input(
            "cluster", [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0)], app_cfg)
        check("v21: the isolated atom stops at the 5e-4 gradient floor",
              "EPS_SCF 5.0E-04" in inp_iso)
        check("v21: a cluster run keeps EPS_SCF 1e-6",
              "EPS_SCF 1.0E-06" in inp_cluster)

        # Both call sites (master and worker) must take the rule from the
        # helper; the regression is on the cfg they hand to CP2K.
        seen_master, seen_worker = [], []
        old_calc = cp2k_runner.calculate_isolated_atom_energy
        try:
            cp2k_runner.calculate_isolated_atom_energy = (
                lambda piece: seen_master.append(dict(piece)) or -1.0)
            from dftnet.master import blocks as _blocks
            _blocks.isolated_atom_energy(
                {"composition": {"O": 1}, "formula_size": 1,
                 "isolated_atom_energy_files": {"O": os.path.join(tmp, "o.txt")},
                 "charge": 1, "multiplicity": 1})
            cp2k_runner.calculate_isolated_atom_energy = (
                lambda piece: seen_worker.append(dict(piece)) or -2.0)
            worker.compute_isolated_atoms(
                [{"element": "O", "potential": "GTH-PBE-q6"}],
                dict(app_cfg, output_dir=tmp), logging.getLogger("iso"))
        finally:
            cp2k_runner.calculate_isolated_atom_energy = old_calc
        check("v21: the master runs E_iso on the atomic reference",
              bool(seen_master) and seen_master[0]["charge"] == 0
              and seen_master[0]["multiplicity"] == 3, seen_master[:1])
        check("v21: the worker runs E_iso on the atomic reference",
              bool(seen_worker) and seen_worker[0]["charge"] == 0
              and seen_worker[0]["multiplicity"] == 3, seen_worker[:1])
        # ELPA crashes on some matrix sizes in both shipped builds; the
        # library is execution, so the run retries once with SCALAPACK.
        elpa_calls = []
        old_once = cp2k_run._run_cp2k_once

        def fake_once(inp, out, timeout, workdir, cfg, kill_info=None):
            elpa_calls.append(inp)
            with open(out, "w", encoding="utf-8") as f:
                f.write(" *** WARNING in fm/cp_fm_elpa.F:518 :: "
                        "Setting real_kernel for ELPA failed ***\n")
            return True, 1

        cp2k_run._run_cp2k_once = fake_once
        try:
            elpa_inp = os.path.join(tmp, "elpa.inp")
            with open(elpa_inp, "w", encoding="utf-8") as f:
                f.write("&GLOBAL\n  PROJECT e\n&END GLOBAL\n")
            cp2k_run.run_cp2k_with_live_log(
                elpa_inp, os.path.join(tmp, "elpa.out"), 5, tmp,
                {"verbose_cp2k": False})
        finally:
            cp2k_run._run_cp2k_once = old_once
        check("ELPA crash: one retry with SCALAPACK",
              len(elpa_calls) == 2 and elpa_calls[1].endswith(".alt"),
              elpa_calls)
        check("ELPA crash: the retry pins SCALAPACK",
              len(elpa_calls) == 2
              and "PREFERRED_DIAG_LIBRARY SCALAPACK"
              in open(elpa_calls[1], encoding="utf-8").read())
        os.environ["CP2K_DIAG_LIBRARY"] = "SCALAPACK"
        try:
            diag_txt = cp2k_runner.render_cp2k_input(
                "t", [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0)], app_cfg)
        finally:
            os.environ.pop("CP2K_DIAG_LIBRARY", None)
        check("the diagonalization library is an execution setting",
              "PREFERRED_DIAG_LIBRARY SCALAPACK" in diag_txt)
        for bad_cfg, name in (
            ({"element": "Cu", "potential": "GTH; &END"}, "potential injection"),
            ({"element": "../../etc", "potential": "GTH-PBE-q11"}, "system name with .."),
            ({"element": "Cu", "potential": "GTH-PBE-q11",
              "composition": {"Cu\n&END": 1}}, "composition injection"),
        ):
            try:
                worker._local_cfg(bad_cfg, tmp, os.path.join(tmp, "res"))
                check(f"F2: {name} rejected", False)
            except Exception:
                check(f"F2: {name} rejected", True)

        # ---------- F3: announce single-flight ----------
        peer_loop.sync_active.clear()
        peer_loop.reset_announce()
        calls = []

        def fake_sync():
            calls.append(time.time())
            time.sleep(0.2)

        peer_loop.sync_all_peers = fake_sync
        started = sum(1 for _ in range(50) if peer_loop.start_sync("test"))
        time.sleep(0.4)
        check("F3: 50 requests -> one sync thread", started == 1 and len(calls) <= 1,
              (started, len(calls)))

        # ---------- F4: quotas and incoming trimming ----------
        state_q.hits.clear()
        check("F4: the per-worker quota is enforced",
              sq_ok("w1", limits.state_quota_bytes_hour - 10)
              and not sq_ok("w1", 100))
        d = state_files.incoming_dir(app_cfg["output_dir"])
        for i in range(3):
            p = os.path.join(d, f"old{i}.wfn")
            with open(p, "wb") as f:
                f.write(b"x" * 1000)
            old = time.time() - main.INCOMING_MIN_AGE_SEC - 100 + i
            os.utime(p, (old, old))
        removed = incoming_trim(max_bytes=1500)
        check("F4: the directory is trimmed by size", removed >= 1 and
              sum(os.path.getsize(os.path.join(d, n)) for n in os.listdir(d)) <= 1500,
              removed)

        # ---------- F6: a CP2K warning about an incompatible restart ----------
        log = os.path.join(tmp, "cp2k.log")
        with open(log, "w", encoding="utf-8") as f:
            f.write(" READ RESTART : WARNING : DIFFERENT natom, returning 2 "
                    "density matrix elements\n")
        r = cp2k_runner.check_restart_reading(log)
        check("F6: 'READ RESTART : WARNING' is caught", bool(r["warnings"]), r)

        # ---------- F8: a broken block does not disappear silently ----------
        chain.BROKEN_BLOCKS.clear()
        bad = os.path.join(chain.blocks_dir(edir), "000009_Cu_2.zip")
        with open(bad, "wb") as f:
            f.write(b"not a zip")
        chain.utxo_set(edir)
        check("F8: a broken block is marked", bad in chain.BROKEN_BLOCKS, chain.BROKEN_BLOCKS)
        chain.BROKEN_BLOCKS.clear()
        os.remove(bad)

        # ---------- F9: a short password on change ----------
        conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
        w = wallet_store.create_wallet(conn, "pwtest", WALLET_PW)
        try:
            w.change_password(WALLET_PW, "x")
            check("F9: a password change shorter than the minimum is rejected", False)
        except wallet_store.WalletError:
            check("F9: a password change shorter than the minimum is rejected", True)

        # ---------- fee: any, not consensus ----------
        utxo = {("a" * 64, 0): {"value": 1000, "address": bech("b"),
                                "height": 1, "coinbase": False}}
        for fee, name in ((0, "zero"), (1, "minimal"), (999, "large")):
            tx = {"version": 1, "type": "transfer",
                  "inputs": [{"txid": "a" * 64, "vout": 0}],
                  "outputs": [{"value": 1000 - fee, "address": bech("c")}]}
            tx["txid"] = chain.txid_of(tx)
            ok, probs = chain.validate_tx(tx, edir, height=10, confirmations=0,
                                          utxo=dict(utxo))
            check(f"fee {fee} ({name}) is valid",
                  not any("integer" in p for p in probs), probs)
        check("fee is not in consensus: TX_FEE is absent from consensus",
              not hasattr(chain.consensus, "TX_FEE")
              and chain.DEFAULT_FEE == 100_000)
    finally:
        cp2k_runner.verify_state_from_wfn = old_verify
        peer_loop.sync_all_peers = old_sync
        peer_loop.sync_active.clear()
        chain.BROKEN_BLOCKS.clear()
        state_q.hits.clear()
        app_cfg.update(saved)
        shutil.rmtree(tmp, ignore_errors=True)


def wire_tests():
    print("\n--- 40. Binary canon (protocol v11) ---")
    import struct

    from dftnet.protocol import wire

    check("wire: null", wire.encode(None) == b"\x00")
    check("wire: bool", wire.encode(True) == b"\x02"
          and wire.encode(False) == b"\x01")
    check("wire: int zigzag", wire.encode(0) == b"\x03\x00"
          and wire.encode(-1) == b"\x03\x01"
          and wire.encode(1) == b"\x03\x02", wire.encode(1).hex())
    check("wire: float in nano-units",
          wire.encode(1.0) == b"\x04" + struct.pack("<q", 10 ** 9),
          wire.encode(1.0).hex())
    check("wire: -0.0 == 0.0", wire.encode(-0.0) == wire.encode(0.0))
    check("wire: 0.1 -> exactly 1e8 (Decimal, not double)",
          wire.encode(0.1) == b"\x04" + struct.pack("<q", 100_000_000),
          wire.encode(0.1).hex())
    check("wire: truncation, not rounding",
          wire.encode(2.5689) == b"\x04" + struct.pack("<q", 2_568_900_000))
    check("wire: key order does not matter",
          wire.encode({"b": 1, "a": 2}) == wire.encode({"a": 2, "b": 1}))
    check("wire: nested structures are deterministic",
          wire.encode({"x": [1, {"y": 2.5}]}) ==
          wire.encode({"x": [1, {"y": 2.5}]}))
    check("wire: a string is UTF-8 with a length",
          wire.encode("é") == b"\x05\x02\xc3\xa9", wire.encode("é").hex())
    check("wire: NaN/Inf have separate tags (the hash is defined)",
          wire.encode(float("nan")) == b"\x09"
          and wire.encode(float("inf")) == b"\x0a"
          and wire.encode(float("-inf")) == b"\x0b")
    try:
        wire.encode({1: 2})
        bad_key = False
    except wire.WireError:
        bad_key = True
    check("wire: a map key must be a string", bad_key)

    h1 = {"version": 11, "seq": 1, "x": [1.0, 2.5]}
    h2 = dict(reversed(list(h1.items())))
    check("block_id: key order does not matter",
          chain.block_id_of(h1) == chain.block_id_of(h2))
    tx1 = {"type": "transfer", "inputs": [{"txid": "ab" * 32, "vout": 0}],
           "outputs": [{"value": 5, "address": bech("cd")}]}
    tx2 = dict(reversed(list(tx1.items())))
    check("txid: key order does not matter",
          chain.txid_of(tx1) == chain.txid_of(tx2))
    check("dft_sha256: -0.0 and 0.0 are equal",
          chain.dft_sha256({"f": [[-0.0, 0.0]]})
          == chain.dft_sha256({"f": [[0.0, 0.0]]}))
    check("dft_sha256: 400 and 400.0 are different types",
          chain.dft_sha256({"x": 400}) != chain.dft_sha256({"x": 400.0}))


def audit11_tests():
    print("\n--- 41. Audit 11: block budget, body limits, quotas ---")
    tx = {"type": "transfer", "inputs": [], "outputs": [], "pad": "x"}
    check("F-01: an unknown tx field is rejected by shape",
          bool(chain.tx_shape_problems(tx))
          and submit.tx_shape_problem(tr=tr, trf=trf, tx=tx) is not None)
    check("F-02: the block budget leaves room for header/dft",
          mempool.BLOCK_BYTES_BUDGET + chain.MAX_DFT_BYTES + chain.MAX_HEADER_BYTES
          <= chain.MAX_BLOCK_UNPACKED,
          mempool.BLOCK_BYTES_BUDGET)
    check("F-03: the /tx/submit body is limited to 1 MB",
          guards.body_limit_bytes("/tx/submit") == guards.TX_SUBMIT_MAX_BYTES
          and guards.TX_SUBMIT_MAX_BYTES <= 1024 * 1024,
          guards.TX_SUBMIT_MAX_BYTES)

    state_q.hits.clear()
    state_q.ip_hits.clear()
    state_q.total.clear()
    w = "worker-quota"
    ok1 = sq_ok(w, 100, dry_run=True)
    ok2 = sq_ok(w, 100, dry_run=True)
    check("F-06: dry_run does not charge the quota", ok1 and ok2)
    ok3 = sq_ok(w, 100)
    ok4 = sq_ok(w, 100)
    check("F-06: a real check charges", ok3 and ok4,
          (ok3, ok4))

    master_state.MEMPOOL.clear()
    master_state.MEMPOOL["a" * 64] = {"type": "transfer", "inputs": [],
                              "outputs": [], "txid": "a" * 64}
    out = chain_routes.tx_mempool(None)
    check("F-07: /tx/mempool without full does not return bodies",
          "txs" not in out and out.get("count") == 1, out)
    master_state.MEMPOOL.clear()

    # F-01: the block is written with the same compact JSON that was verified
    import zipfile as _zip
    tmp = tempfile.mkdtemp(prefix="a11_")
    try:
        sha = "a" * 64
        hdr = {"prev_id": chain.ZERO_HASH, "nonce": 1, "n_atoms": 2,
               "dim": chain.consensus.dim_for_height(0), "atom_diameter": 2.56,
               "system": "Cu", "composition": {"Cu": 1}}
        geom = chain.expected_geometry(hdr).tolist()
        p = chain.write_block(tmp, "Cu", 2, sha, "blobs/" + sha + ".wfn",
                              [chain.make_coinbase(1, bech("c"))],
                              cp2k_version="x", cp2k_build="x",
                              cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                              dft={"energy_ev": -1.0, "geometry": geom,
                                   "forces_ev_ang": [[0.0] * 3] * 2,
                                   "species": ["Cu", "Cu"]},
                              nonce=1, atom_diameter=2.56,
                              composition={"Cu": 1})
        with _zip.ZipFile(p) as z:
            raw = z.read("header.json")
        compact = json.dumps(json.loads(raw), separators=(",", ":")).encode()
        check("F-01: header.json in the block is compact", raw == compact,
              len(raw))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def audit12_tests():
    print("\n--- 42. Audit 12: signatures, gossip, tickets ---")
    # H-02: early exit after 16 wrong signatures
    tmp = tempfile.mkdtemp(prefix="sig_")
    try:
        u = {}
        for i in range(32):
            u[(f"{i:064x}", 0)] = {"value": 1000, "address": bech("cd"),
                                   "height": 1, "coinbase": False}
        tx = {"type": "transfer", "forkid": TEST_FORKID,
              "inputs": [{"txid": f"{i:064x}", "vout": 0,
                          "public_key": "11" * 32, "signature": "22" * 64}
                         for i in range(32)],
              "outputs": [{"value": 1, "address": bech("cd")}]}
        tx["txid"] = chain.txid_of(tx)
        ok, pr = chain.validate_tx(tx, tmp, height=2, confirmations=0, utxo=u,
                                   forkid=TEST_FORKID)
        check("H-02: after 16 wrong signatures verification stops",
              (not ok) and reasons.has_code(pr, reasons.TX_SIGNATURE),
              pr[:2])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # M-03: gossip limits both accepted and candidate addresses
    class _R:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"peers": [f"http://10.9.0.{i}:8000" for i in range(1000)]}

    old_get, old_master = peer_http.get, peer_http.is_master
    old_p1, old_p2 = peer_loop.persist_peers, peer_loop.persist_candidates
    saved_peers = list(app_cfg.get("peers") or [])
    try:
        peer_http.get = lambda url, params=None, timeout=None, **k: _R()
        peer_http.is_master = lambda url, **k: True
        peer_loop.persist_peers = lambda *a, **k: None
        peer_loop.persist_candidates = lambda *a, **k: None
        app_cfg["peers"] = ["http://10.9.9.9:8000"]
        added = peer_loop.gossip_peers()
        check("M-03: at most MAX_GOSSIP_ADD are accepted per cycle",
              len(added) <= peerloop.MAX_GOSSIP_ADD, len(added))
        peer_http.is_master = lambda url, **k: False
        got = []
        peer_loop.persist_candidates = lambda c: got.extend(c)
        app_cfg["peers"] = ["http://10.9.9.9:8000"]
        peer_loop.gossip_peers()
        check("M-03: candidates per cycle are within the limit",
              len(got) <= peerloop.MAX_GOSSIP_CANDIDATES, len(got))
    finally:
        peer_http.get, peer_http.is_master = old_get, old_master
        peer_loop.persist_peers, peer_loop.persist_candidates = old_p1, old_p2
        app_cfg["peers"] = saved_peers

    # L-01: the ticket dictionary is bounded
    state_files.app_tickets().reset()
    for _ in range(10_100):
        state_files.app_tickets().issue("w")
    check("L-01: the ticket dictionary is bounded",
          len(state_files.app_tickets().tickets) <= 10_000, len(state_files.app_tickets().tickets))
    state_files.app_tickets().reset()


def audit14_tests():
    print("\n--- 43. Audit 14: observables, coinbase input, UTXO invariant ---")
    # H-03: energy in two units must agree
    bad = {"energy_hartree": -1.0, "energy_ev": -1.0}
    check("H-03: energy_hartree disagrees with energy_ev",
          any("energy_hartree" in p for p in chain.dft_number_problems(bad)),
          chain.dft_number_problems(bad))
    ok_dft = {"energy_hartree": -48.0, "energy_ev": -48.0 * 27.211386}
    check("H-03: consistent units pass",
          not any("energy_hartree" in p
                  for p in chain.dft_number_problems(ok_dft)))
    check("H-03: the props comparison catches substitution",
          not acceptance.compare_numbers(1.0, 1.5, 0.1)[0]
          and acceptance.compare_numbers([1, 2], [1, 2], 0.1)[0]
          and not acceptance.compare_numbers({"a": 1}, {"a": 2}, 0.1)[0])

    # L-02: a coinbase has exactly one stub input of the right height
    cb1 = chain.make_coinbase(1, bech("c"))
    two = dict(cb1, inputs=[{"coinbase": "block-000001"},
                            {"coinbase": "block-000001"}])
    _fee, probs = chain._check_txs([two], {}, "blk", height=1, n_atoms=2)
    check("L-02: two coinbase inputs are rejected",
          any("coinbase" in p for p in probs), probs[:2])
    wrong = dict(cb1, inputs=[{"coinbase": "block-000009"}])
    _fee, probs = chain._check_txs([wrong], {}, "blk", height=1, n_atoms=2)
    check("L-02: a coinbase input of the wrong height is rejected",
          any("block-000001" in p for p in probs), probs[:2])

    # M-02: logical corruption of the UTXO table is rebuilt by count/sum
    import sqlite3

    from dftnet.chain import index as chain_index
    tmp = tempfile.mkdtemp(prefix="utxo_inv_")
    try:
        sha = "a" * 64
        hdr = {"prev_id": chain.ZERO_HASH, "nonce": 1, "n_atoms": 2,
               "dim": chain.consensus.dim_for_height(0), "atom_diameter": 2.56,
               "system": "Cu", "composition": {"Cu": 1}}
        geom = chain.expected_geometry(hdr).tolist()
        chain.write_block(tmp, "Cu", 2, sha, "blobs/" + sha + ".wfn",
                          [chain.make_coinbase(1, bech("c"))],
                          cp2k_version="x", cp2k_build="x",
                          cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                          dft={"energy_ev": -1.0, "geometry": geom,
                               "forces_ev_ang": [[0.0] * 3] * 2,
                               "species": ["Cu", "Cu"]},
                          nonce=1, atom_diameter=2.56, composition={"Cu": 1})
        before = chain.utxo_set(tmp)
        con = sqlite3.connect(chain_index.db_path(tmp))
        con.execute("DELETE FROM utxo")
        con.execute("UPDATE meta SET value='0' WHERE key='utxo_checked_at'")
        con.commit()
        con.close()
        after = chain.utxo_set(tmp)
        check("M-02: the count/sum invariant rebuilds UTXO",
              len(before) == len(after) == 1, (len(before), len(after)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # M-01: an unreachable peer is not polled every cycle
    old_sync = sync.sync_from_peer
    saved_peers = list(app_cfg.get("peers") or [])
    try:
        called = []
        sync.sync_from_peer = lambda p, **kw: called.append(p) or {"ok": True,
                                                             "accepted": 0}
        bad_peers["http://dead-peer:8000"] = time.time() + 300
        app_cfg["peers"] = ["http://dead-peer:8000"]
        peer_loop.sync_all_peers()
        check("M-01: a quarantined peer is not polled", not called, called)
        # L-02: `errors` may be an empty list; indexing it used to raise
        # IndexError and kill the sync thread (live probe 2026-12-03).
        sync.sync_from_peer = lambda p, **kw: {"ok": False, "accepted": 0,
                                         "errors": []}
        app_cfg["peers"] = ["http://empty-errors:8000"]
        res_sync = peer_loop.sync_all_peers()
        check("L-02: an empty errors list does not raise",
              len(res_sync) == 1, res_sync)
        bad_peers.pop("http://empty-errors:8000", None)
    finally:
        sync.sync_from_peer = old_sync
        app_cfg["peers"] = saved_peers
        bad_peers.pop("http://dead-peer:8000", None)


def audit15_tests():
    print("\n--- 44. Audit 15: blobs GC, multiplicity, admin-SSRF ---")
    # H-01: the GC removes unreferenced blobs and does not touch used ones
    tmp = tempfile.mkdtemp(prefix="blob_gc_")
    saved_dir = app_cfg.get("output_dir")
    try:
        d = chain.blobs_dir(tmp)
        os.makedirs(d, exist_ok=True)
        used_sha, junk_sha = "a" * 64, "b" * 64
        used = os.path.join(d, used_sha + ".wfn")
        junk = os.path.join(d, junk_sha + ".wfn")
        for p in (used, junk):
            with open(p, "wb") as f:
                f.write(b"x" * 1024)
        old = time.time() - 7200
        os.utime(junk, (old, old))
        app_cfg["output_dir"] = tmp
        registry = blobs.app_blobs()
        registry.used.clear()
        registry.pending.clear()
        registry.mark_used(f"blobs/{used_sha}.wfn")
        registry.gc(chain.blobs_dir(tmp), main.BLOBS_MAX_BYTES,
                    main.BLOB_PENDING_SEC, main.BLOB_ORPHAN_SEC)
        check("H-01: the GC removed an unreferenced blob", not os.path.exists(junk))
        check("H-01: the GC did not touch a used blob", os.path.exists(used))
    finally:
        app_cfg["output_dir"] = saved_dir
        blobs.app_blobs().used.clear()
        blobs.app_blobs().pending.clear()
        shutil.rmtree(tmp, ignore_errors=True)

    # L-02: multiplicity is pinned in verify_chain
    tmp = tempfile.mkdtemp(prefix="mult_")
    try:
        sha = "a" * 64
        hdr = {"prev_id": chain.ZERO_HASH, "nonce": 1, "n_atoms": 2,
               "dim": chain.consensus.dim_for_height(0), "atom_diameter": 2.56,
               "system": "Cu", "composition": {"Cu": 1}}
        geom = chain.expected_geometry(hdr).tolist()
        chain.write_block(tmp, "Cu", 2, sha, "blobs/" + sha + ".wfn",
                          [chain.make_coinbase(1, bech("c"))],
                          cp2k_version="x", cp2k_build="x",
                          cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                          dft={"energy_ev": -1.0, "geometry": geom,
                               "forces_ev_ang": [[0.0] * 3] * 2,
                               "species": ["Cu", "Cu"]},
                          nonce=1, atom_diameter=2.56, composition={"Cu": 1},
                          multiplicity=3)
        vc_no = chain.verify_chain(tmp, "Cu")
        check("L-02: without the check there is no multiplicity problem",
              not reasons.has_code(vc_no["problems"], reasons.BLOCK_MULTIPLICITY),
              vc_no["problems"][:2])
        vc = chain.verify_chain(tmp, "Cu", multiplicity_check=lambda n: 1)
        check("L-02: multiplicity not by the node rule is caught",
              (not vc["ok"])
              and reasons.has_code(vc["problems"], reasons.BLOCK_MULTIPLICITY),
              vc["problems"][:2])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # L-06: a peer does not reach the admin API
    try:
        peer_http.get("http://127.0.0.1:8000/admin/peers", timeout=1)
        blocked = False
    except ValueError:
        blocked = True
    check("L-06: an admin path for a peer is forbidden", blocked)

    # L-03: completed_tasks does not grow without a bound
    master_state.completed_tasks.clear()
    for i in range(20_100):
        master_state.mark_completed(f"s{i}")
    check("L-03: completed_tasks is bounded", len(master_state.completed_tasks) <= 20_000,
          len(master_state.completed_tasks))
    master_state.completed_tasks.clear()

    # M-02: the state quota remainder is computed
    state_q.hits.clear()
    state_q.ip_hits.clear()
    state_q.total.clear()
    left = sq_left("w-left", "10.0.0.9")
    check("M-02: the state quota remainder > 0", left > 0, left)


def audit16_tests():
    print("\n--- 45. Audit 16: branch n_atoms, admin filter, quota reserve ---")
    # H-01: verify_block can compare n_atoms with the schedule
    tmp = tempfile.mkdtemp(prefix="n_atoms_")
    try:
        sha = "a" * 64
        hdr = {"prev_id": chain.ZERO_HASH, "nonce": 1, "n_atoms": 2,
               "dim": chain.consensus.dim_for_height(0), "atom_diameter": 2.56,
               "system": "Cu", "composition": {"Cu": 1}}
        geom = chain.expected_geometry(hdr).tolist()
        p = chain.write_block(tmp, "Cu", 2, sha, "blobs/" + sha + ".wfn",
                              [chain.make_coinbase(1, bech("c"))],
                              cp2k_version="x", cp2k_build="x",
                              cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                              dft={"energy_ev": -1.0, "geometry": geom,
                                   "forces_ev_ang": [[0.0] * 3] * 2,
                                   "species": ["Cu", "Cu"]},
                              nonce=1, atom_diameter=2.56, composition={"Cu": 1})
        v = chain.verify_block(tmp, p, expected_n_atoms=3)
        check("H-01: a foreign n_atoms is rejected before geometry",
              (not v["ok"]) and any("n_atoms" in p_ for p_ in v["problems"]),
              v["problems"][:2])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # L-01: admin-path filter over decoded segments
    for bad in ("http://127.0.0.1:8000/%61dmin/peers",
                "http://h//admin/peers",
                "http://h/./admin/peers"):
        check(f"L-01: {bad} is forbidden", not netpolicy.peer_url_ok(bad))
    check("L-01: a public path is allowed",
          netpolicy.peer_url_ok("http://h/chain/height"))

    # L-02: quota reserve and remainder return
    state_q.hits.clear()
    state_q.ip_hits.clear()
    state_q.total.clear()
    w, ip = "w-res", "10.9.9.9"
    left0 = sq_left(w, ip)
    check("L-02: the reserve is charged immediately",
          sq_ok(w, 1000, ip=ip)
          and sq_left(w, ip) == left0 - 1000,
          (left0, sq_left(w, ip)))
    sq_refund(w, 1000, ip)
    check("L-02: an unused reserve is returned",
          sq_left(w, ip) == left0,
          sq_left(w, ip))


def audit17_tests():
    print("\n--- 46. Audit 17: zip cap, body slots, tx dedup, proxy ---")
    # H-1: reading an entry with a cap (a large dft is not unpacked entirely)
    import io as _io
    import zipfile as _zip
    buf = _io.BytesIO()
    with _zip.ZipFile(buf, "w", _zip.ZIP_DEFLATED) as z:
        z.writestr("header.json", "{}")
        z.writestr("dft.json", "x" * (chain.MAX_DFT_BYTES + 1024))
    try:
        chain.read_block_bytes(buf.getvalue())
        heavy = True
    except ValueError:
        heavy = False
    check("H-1: an entry above the limit is not read", not heavy)

    # H-2: the body read timeout is declared
    check("H-2: the body read timeout is set", main.BODY_READ_TIMEOUT > 0)

    # M-2: behind a proxy loopback is not considered local
    class _Req:
        client = type("C", (), {"host": "127.0.0.1"})()
        headers = {"x-forwarded-for": "1.2.3.4"}

    class _ReqLocal:
        client = type("C", (), {"host": "127.0.0.1"})()
        headers = {}

    check("M-2: X-Forwarded-For removes loopback",
          not guards.is_loopback(_Req())
          and guards.is_loopback(_ReqLocal()))

    # M-1: a replay of a known tx does not go through verification again
    tx = {"version": chain.consensus.TX_VERSION, "type": "transfer",
          "forkid": TEST_FORKID,
          "inputs": [{"txid": "ab" * 32, "vout": 0,
                      "witness": [{"key": "11" * 32, "signature": "22" * 64}]}],
          "outputs": [{"value": 1,
                       "policy": {"type": "p2pkh", "address": bech("cd")}}]}
    tx["txid"] = chain.txid_of(tx)
    master_state.MEMPOOL.clear()
    master_state.MEMPOOL[tx["txid"]] = tx
    r = chain_routes.tx_submit(TxSubmit(tx=tx))
    check("M-1: a known tx is accepted without re-verification",
          r.get("status") == "accepted" and r.get("txid") == tx["txid"], r)
    master_state.MEMPOOL.clear()

    # L-2: an unknown type is rejected by shape
    check("L-2: a type outside transfer/coinbase is rejected",
          bool(chain.tx_shape_problems({"type": "foo", "inputs": [],
                                        "outputs": []})))

    # M-4: frames are exported from blocks idempotently
    tmp = tempfile.mkdtemp(prefix="frames_")
    saved = {k: app_cfg.get(k) for k in ("output_dir", "frames_dir")}
    try:
        sha = "a" * 64
        hdr = {"prev_id": chain.ZERO_HASH, "nonce": 1, "n_atoms": 2,
               "dim": chain.consensus.dim_for_height(0), "atom_diameter": 2.56,
               "system": "Cu", "composition": {"Cu": 1}}
        geom = chain.expected_geometry(hdr).tolist()
        chain.write_block(tmp, "Cu", 2, sha, "blobs/" + sha + ".wfn",
                          [chain.make_coinbase(1, bech("c"))],
                          cp2k_version="x", cp2k_build="x",
                          cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                          dft={"energy_ev": -1.0, "geometry": geom,
                               "forces_ev_ang": [[0.0] * 3] * 2,
                               "species": ["Cu", "Cu"]},
                          nonce=1, atom_diameter=2.56, composition={"Cu": 1})
        app_cfg["output_dir"] = tmp
        app_cfg["frames_dir"] = os.path.join(tmp, "frames")
        n1 = frames.export_from_chain(app_cfg, chain)
        n2 = frames.export_from_chain(app_cfg, chain)
        check("M-4: frame from the block created", n1 == 1 and n2 == 0, (n1, n2))
    finally:
        app_cfg.update(saved)
        shutil.rmtree(tmp, ignore_errors=True)


def frames_drop_orphan_tests():
    print("\n--- 43b. Frames: dropping the branch that was rolled back ---")
    tmp = tempfile.mkdtemp(prefix="drop_orphan_")
    saved = {k: app_cfg.get(k) for k in
             ("output_dir", "frames_dir", "element", "verified_ids_file",
              "output_all_xyz_name")}

    class _FakeChain:
        """Only read_block is used: the frame cleanup must not need a real zip."""

        def __init__(self, dft):
            self.dft = dft

        def read_block(self, _path):
            return {}, self.dft, [], []

    try:
        app_cfg.update({"output_dir": tmp, "element": "Cu",
                        "frames_dir": os.path.join(tmp, "frames"),
                        "verified_ids_file": os.path.join(tmp, "verified.txt"),
                        "output_all_xyz_name": "all.xyz"})
        os.makedirs(app_cfg["frames_dir"], exist_ok=True)
        coords = [[0.0, 0.0, 0.0], [0.0, 0.0, 2.5]]
        key = frames.geometry_key(np.asarray(coords, dtype=float), app_cfg)
        xyz = os.path.join(app_cfg["frames_dir"], f"{key}.xyz")
        meta = os.path.join(app_cfg["frames_dir"], f"{key}.json")
        with open(xyz, "w", encoding="utf-8") as f:
            f.write("2\nframe\nCu 0 0 0\nCu 0 0 2.5\n")
        with open(meta, "w", encoding="utf-8") as f:
            json.dump({"struct_id": "ghost"}, f)
        with open(app_cfg["verified_ids_file"], "w", encoding="utf-8") as f:
            f.write("ghost\nkept\n")

        dropped = frames.drop_orphan([{"orphan_path": "ignored.zip"}],
                                     app_cfg, _FakeChain({"geometry": coords}))
        check("frame of the rolled-back block is gone", not os.path.exists(xyz))
        check("its metadata is gone too", not os.path.exists(meta))
        check("the cleanup reports one dropped frame", dropped == 1, dropped)
        with open(app_cfg["verified_ids_file"], encoding="utf-8") as f:
            ids = f.read().split()
        check("the verified-ids record drops the removed struct_id",
              ids == ["kept"], ids)
        aggregate = os.path.join(app_cfg["output_dir"], "all.xyz")
        check("the aggregate is rebuilt without that frame",
              os.path.exists(aggregate)
              and os.path.getsize(aggregate) == 0, os.path.getsize(aggregate))
        # A block without geometry must not break the cleanup.
        check("a block without geometry is skipped",
              frames.drop_orphan([{"orphan_path": "x"}], app_cfg,
                                 _FakeChain({})) == 0)

        # The same cleanup through the reorg path: it used to name main's
        # globals (CONFIG, chain_mod) and would fail on the success branch.
        with open(xyz, "w", encoding="utf-8") as f:
            f.write("2\nframe\nCu 0 0 0\nCu 0 0 2.5\n")
        with open(meta, "w", encoding="utf-8") as f:
            json.dump({"struct_id": "ghost2"}, f)
        calls = {"requeue": 0}

        class _ReorgChain(_FakeChain):
            def truncate_chain(self, _element_dir, _ancestor):
                return ([{"orphan_path": "orphan.zip", "path": "block.zip"}], [])

            def list_blocks(self, _element_dir):
                return []

            def restore_blocks(self, _removed):
                pass

        res = sync.reorg_locked(
            "http://peer:1", 0, 1, tmp, [(1, b"data")],
            cfg=app_cfg, chain=_ReorgChain({"geometry": coords}),
            blobs=blobs.app_blobs(),
            store_block=lambda peer, seq, data: [],
            local_head=lambda: (0, chain.ZERO_HASH),
            requeue_orphan_txs=lambda txs: calls.__setitem__(
                "requeue", calls["requeue"] + 1),
            deadline_sec=5, trf=trf)
        check("the branch is applied", res == {"accepted": 1, "errors": []}, res)
        check("the rolled-back frame is gone after a successful reorg",
              not os.path.exists(xyz))
        check("nothing was requeued without transfers", calls["requeue"] == 0,
              calls)
    finally:
        app_cfg.update(saved)
        shutil.rmtree(tmp, ignore_errors=True)


def dft_units_tests():
    print("\n--- 38. Money: display in DFT (1 DFT = 10^6 base units) ---")
    check("1 DFT = 1 000 000 base units", money.BASE == 1_000_000)
    check("fmt: 25 coins", money.fmt(25_000_000) == "25", money.fmt(25_000_000))
    check("fmt: 0.1", money.fmt(100_000) == "0.1", money.fmt(100_000))
    check("fmt: one base unit", money.fmt(1) == "0.000001", money.fmt(1))
    check("fmt: trailing zeros removed", money.fmt(12_340_000) == "12.34",
          money.fmt(12_340_000))
    check("fmt: sign", money.fmt(-100_000, signed=True) == "-0.1",
          money.fmt(-100_000, signed=True))
    check("fmt: ticker", money.fmt(50_000_000, ticker=True) == "50 DFT")
    check("parse: 12.5", money.parse("12.5") == 12_500_000)
    check("parse: integer", money.parse("25") == 25_000_000)
    check("parse: 6 decimals", money.parse("0.000001") == 1)
    check("parse: comma", money.parse("12,5") == 12_500_000)
    check("round-trip", all(money.parse(money.fmt(v)) == v
                            for v in (0, 1, 999_999, 1_000_000, 12_345_678)))
    for bad in ("1.2345678", "abc", "", "1.2.3", "-1", "5 DFT"):
        try:
            money.parse(bad)
            ok = False
        except ValueError:
            ok = True
        check(f"parse rejects {bad!r}", ok)


def audit4_tests():
    print("\n--- 39. Audit 4: forces, backoff, UTXO, sqlite, diameter ---")
    tmp = tempfile.mkdtemp(prefix="audit4_")
    saved = {k: app_cfg.get(k) for k in
             ("output_dir", "element", "composition", "formula_size",
              "atom_diameter")}
    old_verify = cp2k_runner.verify_state_from_wfn
    try:
        edir = os.path.join(tmp, "Cu")
        os.makedirs(edir, exist_ok=True)
        app_cfg.update({"output_dir": edir, "element": "Cu",
                            "composition": {"Cu": 1}, "formula_size": 1,
                            "atom_diameter": 2.56})
        conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
        wallet = wallet_store.create_wallet(conn, "m", WALLET_PW)
        master = wallet.latest_key()["address"]

        wfn = os.path.join(tmp, "s.wfn")
        with open(wfn, "wb") as f:
            f.write(b"CP2K-WFN" + b"\x00" * 20000)
        sha, rel = chain.store_blob(edir, wfn)
        issued = master_geometry.issue_geometry({"n_atoms": 2, "nonce": 3,
                                       "dim": chain.consensus.dim_for_height(0)}, app_cfg["output_dir"], app_cfg)
        dft1 = {"energy_ev": -1.5,
                "forces_ev_ang": [[0.0, 0.0, 0.0], [0.0, 0.0, 0.5]],
                "geometry": issued["coords"], "species": issued["species"]}
        p1 = chain.write_block(edir, "Cu", 2, sha, rel,
                               [chain.make_coinbase(1, master)],
                               cp2k_version="x", cp2k_build="",
                               cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                               dft=dft1, nonce=3, atom_diameter=2.56,
                               composition={"Cu": 1})
        data1 = open(p1, "rb").read()
        os.remove(p1)

        # ---------- M1: tinted forces ----------
        def forces(shift):
            def fake(coords, wfn_path, cfg, project=None, **kw):
                return {"ok": True, "energy_ev": -1.5, "gap": None, "mag": None,
                        "props": {},
                        "forces_ev_ang": [[0.0, 0.0, 0.0], [0.0, 0.0, 0.5 + shift]]}
            return fake

        bad_peers.clear()
        cp2k_runner.verify_state_from_wfn = forces(0.10)
        ok, why = accept_peer("http://peer1:8000", 1,
                                          chain.ZERO_HASH, data1)
        check("M1: tinted forces rejected",
              not ok and any("forces" in w for w in why), why[:2])
        check("M3: a peer with forged forces is quarantined",
              "http://peer1:8000" in bad_peers, list(bad_peers))

        cp2k_runner.verify_state_from_wfn = forces(0.0)
        ok, why = accept_peer("http://peer2:8000", 1,
                                          chain.ZERO_HASH, data1)
        check("forces matching the recompute are accepted", ok, why[:2])
        for b in chain.list_blocks(edir):
            if b["seq"] == 1:
                os.remove(b["path"])

        # ---------- v9: the build is not a gate, the numbers are ----------
        # The same frame, but the block is assembled by "another build": accepted by numbers,
        # because verification recomputes from the .wfn, not by the CP2K version.
        p1b = chain.write_block(edir, "Cu", 2, sha, rel,
                                [chain.make_coinbase(1, master)],
                                cp2k_version="x",
                                cp2k_build="cluster@sha256:dead",
                                cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                                dft=dft1, nonce=3, atom_diameter=2.56,
                                composition={"Cu": 1})
        data1b = open(p1b, "rb").read()
        os.remove(p1b)
        cp2k_runner.verify_state_from_wfn = forces(0.0)
        ok, why = accept_peer("http://peer9:8000", 1,
                                          chain.ZERO_HASH, data1b)
        check("v9: a block of another build is accepted by numbers", ok, why[:2])
        for b in chain.list_blocks(edir):
            if b["seq"] == 1:
                os.remove(b["path"])

        # ---------- H2: block atom species reach the recomputation ----------
        seen_cfg = {}

        def capture(coords_, wfn_path, cfg_, project=None, **kw):
            seen_cfg.update(cfg_)
            return {"ok": True, "energy_ev": -1.5, "gap": None, "mag": None,
                    "props": {},
                    "forces_ev_ang": [[0.0, 0.0, 0.0], [0.0, 0.0, 0.5]]}

        cp2k_runner.verify_state_from_wfn = capture
        ok, why = accept_peer("http://peer7:8000", 1,
                                          chain.ZERO_HASH, data1)
        check("H2: block species passed to CP2K on acceptance",
              ok and seen_cfg.get("species") == ["Cu", "Cu"],
              (ok, seen_cfg.get("species"), why[:1]))
        for b in chain.list_blocks(edir):
            if b["seq"] == 1:
                os.remove(b["path"])

        # ---------- M1: verify_chain is not weaker than verify_block ----------
        bad_dft = {"energy_ev": -1.5, "geometry": dft1["geometry"],
                   "species": ["Ag", "Ag"]}
        p_bad = chain.write_block(edir, "Cu", 2, sha, rel,
                                  [chain.make_coinbase(1, master)],
                                  cp2k_version="x", cp2k_build="",
                                  cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                                  dft=bad_dft, nonce=3, atom_diameter=2.56,
                                  composition={"Cu": 1})
        vbad = chain.verify_chain(edir, "Cu")
        check("M1: verify_chain catches a block without forces",
              (not vbad["ok"])
              and reasons.has_code(vbad["problems"], reasons.DFT_NUMBER),
              vbad["problems"][:2])
        check("M1: verify_chain catches foreign atom species",
              reasons.has_code(vbad["problems"], reasons.DFT_SPECIES),
              vbad["problems"][:3])
        os.remove(p_bad)

        # ---------- L1: mempool and block count inputs the same way ----------
        cb_x = chain.make_coinbase(1, master, chain.COINBASE_VALUE)
        tx_str = {"type": "transfer",
                  "inputs": [{"txid": chain.txid_of(cb_x), "vout": "0"}],
                  "outputs": [{"value": 1_000, "address": master}]}
        tx_str["txid"] = chain.txid_of(tx_str)
        u_str = {(chain.txid_of(cb_x), 0): {"value": chain.COINBASE_VALUE,
                                            "address": master, "height": 1,
                                            "coinbase": True}}
        ok_tx, pr_tx = chain.validate_tx(tx_str, edir, height=2,
                                         confirmations=0, utxo=dict(u_str))
        check("L1: vout as a string is rejected by the mempool",
              (not ok_tx) and pr_tx, pr_tx[:2])

        # ---------- H1: a block JSON bomb ----------
        bomb_tx = {"type": "transfer", "inputs": [],
                   "outputs": [{} for _ in range(chain.MAX_OUTPUTS_PER_TX + 10)]}
        probs_b = chain.invalid_outputs(bomb_tx)
        check("H1: the output count is limited by one problem",
              len(probs_b) == 1 and ">" in probs_b[0], probs_b[:2])
        import io as _io
        import zipfile as _zip
        buf = _io.BytesIO()
        with _zip.ZipFile(buf, "w", _zip.ZIP_DEFLATED) as z:
            z.writestr("header.json", "{}")
            z.writestr("dft.json", "x" * (chain.MAX_DFT_BYTES + 1024))
        try:
            chain.read_block_bytes(buf.getvalue())
            heavy = True
        except ValueError:
            heavy = False
        check("H1: dft.json above the limit is rejected", not heavy)

        # ---------- H2: input limit before cryptography ----------
        many_in = {"type": "transfer", "forkid": TEST_FORKID,
                   "inputs": [{"txid": "ab" * 32, "vout": i}
                              for i in range(chain.MAX_INPUTS_PER_TX + 1)],
                   "outputs": [{"value": 1, "address": master}]}
        many_in["txid"] = chain.txid_of(many_in)
        ok_many, pr_many = chain.validate_tx(many_in, edir, height=2,
                                             confirmations=0, utxo={},
                                             forkid=TEST_FORKID)
        check("H2: too many inputs are rejected",
              (not ok_many) and reasons.has_code(pr_many,
                                                 reasons.TX_TOO_MANY_INPUTS), pr_many[:2])

        # ---------- M3: the tx body is limited ----------
        big_tx = {"type": "transfer",
                  "inputs": [{"txid": "ab" * 32, "vout": 0}],
                  "outputs": [{"value": 1, "address": master}],
                  "padding": "x" * (chain.MAX_TX_BYTES + 1024)}
        check("M3: a tx body above the limit is rejected",
              submit.tx_shape_problem(tr=tr, trf=trf, tx=big_tx) is not None)

        # ---------- M5: REG_NONCES respects the limit ----------
        workers.app_proof().reset()
        for _ in range(workers.app_proof().max_nonces + 500):
            workers.app_proof().issue()
        check("M5: REG_NONCES does not exceed the limit",
              len(workers.app_proof().nonces) <= workers.app_proof().max_nonces,
              len(workers.app_proof().nonces))

        # ---------- H3: the reorg branch length is bounded ----------
        # The bound is the rule for an ADULT chain. A chain shorter than the
        # window is a newborn node and takes the join path instead (roll back to
        # the common ancestor), covered by test_newborn_sync.py - disable it
        # here so this check stays about the bound itself.
        bad_peers.clear()
        saved_newborn = sync.NEWBORN_MAX_BLOCKS
        sync.NEWBORN_MAX_BLOCKS = 0
        try:
            res_reorg = main.reorg_from_peer("http://peer-h3:8000", 0,
                                             main.REORG_MAX_BLOCKS + 5)
        finally:
            sync.NEWBORN_MAX_BLOCKS = saved_newborn
        check("H3: an overlong reorg branch is rejected",
              res_reorg.get("accepted") == 0
              and res_reorg.get("reason_code") == reasons.BRANCH_TOO_LONG,
              res_reorg)
        bad_peers.clear()

        # ---------- M3: quarantine on a DFT refusal ----------
        bad_peers.clear()
        cp2k_runner.verify_state_from_wfn = lambda *a, **k: {"ok": False,
                                                             "reason": "SCF"}
        ok, why = accept_peer("http://peer3:8000", 1,
                                          chain.ZERO_HASH, data1)
        check("M3: a DFT refusal quarantines the peer",
              (not ok) and "http://peer3:8000" in bad_peers, why[:2])

        # ---------- L4: verify_block without utxo on a block with a transfer ----------
        cp2k_runner.verify_state_from_wfn = forces(0.0)
        p1 = chain.write_block(edir, "Cu", 2, sha, rel,
                               [chain.make_coinbase(1, master)],
                               cp2k_version="x", cp2k_build="",
                               cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                               dft=dft1, nonce=3, atom_diameter=2.56,
                               composition={"Cu": 1})
        reward = chain.build_wallet_transfer(wallet, edir, bech("c"), 1_000_000,
                                             fee=100_000, confirmations=1,
                                             height=2)
        cb2 = chain.make_coinbase(2, master, chain.COINBASE_VALUE + 100_000)
        issued2 = master_geometry.issue_geometry({"n_atoms": 2, "nonce": 4,
                                        "dim": chain.consensus.dim_for_height(1)}, app_cfg["output_dir"], app_cfg)
        dft2 = {"energy_ev": -2.0,
                "forces_ev_ang": [[0.0, 0.0, 0.0], [0.0, 0.0, 0.1]],
                "geometry": issued2["coords"], "species": issued2["species"]}
        p2 = chain.write_block(edir, "Cu", 2, sha, rel, [cb2, reward],
                               cp2k_version="x", cp2k_build="",
                               cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                               dft=dft2, nonce=4, atom_diameter=2.56,
                               composition={"Cu": 1})
        v = chain.verify_block(edir, p2)          # without utxo= - as in the API/CLI
        check("L4: verify_block without utxo does not reject its own transfer",
              v["ok"], v["problems"][:2])

        # ---------- L1: one diameter per chain ----------
        # geometry for ANOTHER diameter: otherwise write_block rightly complains
        hdr3 = {"prev_id": chain.previous_hash(edir, 3), "nonce": 5,
                "n_atoms": 2, "dim": chain.consensus.dim_for_height(2),
                "atom_diameter": 2.9, "system": "Cu",
                "composition": {"Cu": 1}}
        geom3 = chain.expected_geometry(hdr3).tolist()
        from dftnet.protocol import geometry as structure_generator
        spec3 = structure_generator.assign_species(
            2, {"composition": {"Cu": 1}},
            seed=chain.geometry_seed(hdr3["prev_id"], 5))
        p3 = chain.write_block(edir, "Cu", 2, sha, rel,
                               [chain.make_coinbase(3, master)],
                               cp2k_version="x", cp2k_build="",
                               cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                               dft={"energy_ev": -1.0,
                                    "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                                    "geometry": geom3,
                                    "species": [str(x) for x in spec3]},
                               nonce=5, atom_diameter=2.9,
                               composition={"Cu": 1})
        problems = chain.verify_chain(edir, "Cu")["problems"]
        check("L1: another atom_diameter in the chain is rejected",
              reasons.has_code(problems, reasons.BLOCK_DIAMETER), problems[:2])
        os.remove(p3)

        # ---------- v9: chemistry (basis/potential) is part of consensus ----------
        hdr0, _dd0, _tt0, _nn0 = chain.read_block(p1)
        check("v9: chemistry (basis/potential/valence) in the header",
              hdr0.get("chemistry") == {
                  "Cu": {"basis": "DZVP-MOLOPT-SR-GTH",
                         "potential": "GTH-PBE-q11", "valence": 11}},
              hdr0.get("chemistry"))
        no_chem = {k: v for k, v in hdr0.items() if k != "chemistry"}
        check("v9: a header without chemistry is invalid",
              any("chemistry" in x for x in chain.validate_header(no_chem)))
        other_chem = {"Cu": {"basis": "SZV-MOLOPT-SR-GTH",
                             "potential": "GTH-PBE-q11", "valence": 11}}
        check("v9: another basis means another block_id",
              chain.block_id_of(dict(hdr0, chemistry=other_chem))
              != chain.block_id_of(hdr0))
        check("v9: chemistry not for these elements is an error",
              reasons.has_code(chain.validate_header(
                  dict(hdr0, chemistry={"Fe": other_chem["Cu"]})),
                  reasons.BLOCK_CHEMISTRY))
        check("v9: valence disagrees with the potential q-number - error",
              reasons.has_code(chain.validate_header(
                  dict(hdr0, chemistry={"Cu": dict(other_chem["Cu"],
                                                   valence=9)})),
                  reasons.BLOCK_CHEMISTRY))
        # A base for "another basis" in the chain: same geometry, another chemistry.
        hdr4 = {"prev_id": chain.previous_hash(edir, 3), "nonce": 6,
                "n_atoms": 2, "dim": chain.consensus.dim_for_height(2),
                "atom_diameter": 2.56, "system": "Cu",
                "composition": {"Cu": 1}}
        geom4 = chain.expected_geometry(hdr4).tolist()
        spec4 = structure_generator.assign_species(
            2, {"composition": {"Cu": 1}},
            seed=chain.geometry_seed(hdr4["prev_id"], 6))
        p4b = chain.write_block(edir, "Cu", 2, sha, rel,
                                [chain.make_coinbase(3, master)],
                                cp2k_version="x", cp2k_build="",
                                cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                                dft={"energy_ev": -1.0,
                                     "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                                     "geometry": geom4,
                                     "species": [str(x) for x in spec4]},
                                nonce=6, atom_diameter=2.56,
                                composition={"Cu": 1},
                                chemistry=other_chem)
        problems = chain.verify_chain(edir, "Cu")["problems"]
        check("v9: another basis in the chain is rejected",
              reasons.has_code(problems, reasons.BLOCK_CHEMISTRY), problems[:2])
        os.remove(p4b)

        # ---------- L2: the wallet is a file, written atomically ----------
        conn2 = wallet_store.open_db(os.path.join(tmp, "w2.db"))
        made2 = wallet_store.create_wallet(conn2, "atomic", WALLET_PW)
        path2 = os.path.join(tmp, "wallets", "atomic.wallet.json")
        check("L2: the wallet file exists next to keys.db",
              os.path.exists(path2) and not os.path.exists(path2 + ".tmp"), path2)
        made2.add_key()                    # a change: .bak keeps the previous file
        check("L2: a change keeps the previous file as .bak",
              os.path.exists(path2 + ".bak"))
        check("L2: both files are readable only by the owner",
              all(stat.S_IMODE(os.stat(p).st_mode) == 0o600
                  for p in (path2, path2 + ".bak")))

        # ---------- canonicalisation: the same block gives one block_id ----------
        header1, _d1, _t1, _n1 = chain.read_block(p1)
        check("canonicalisation: the block diameter is a string with 3 decimals",
              header1.get("atom_diameter") == "2.560",
              repr(header1.get("atom_diameter")))
        probs = chain.validate_header(dict(header1, atom_diameter=2))
        check("canonicalisation: atom_diameter 2 (number) is rejected",
              reasons.has_code(probs, reasons.BLOCK_DIAMETER), probs[:2])
        probs = chain.validate_header(dict(header1, atom_diameter=2.56))
        check("canonicalisation: atom_diameter 2.56 (no third decimal) is rejected",
              reasons.has_code(probs, reasons.BLOCK_DIAMETER), probs[:2])
        probs = chain.validate_header(dict(header1, atom_diameter="2.56"))
        check("canonicalisation: the string \"2.56\" is rejected (no third decimal)",
              reasons.has_code(probs, reasons.BLOCK_DIAMETER), probs[:2])
        probs = chain.validate_header(dict(header1, atom_diameter="2.5600"))
        check("canonicalisation: the string \"2.5600\" is rejected (four decimals)",
              reasons.has_code(probs, reasons.BLOCK_DIAMETER), probs[:2])
        # Diameter minimum is consensus: 0.5 A (min_dist = diameter).
        probs = chain.validate_header(dict(header1, atom_diameter="0.400"))
        check("consensus: diameter 0.400 A is rejected (minimum 0.5 A)",
              reasons.has_code(probs, reasons.BLOCK_DIAMETER), probs[:2])
        try:
            chain.consensus.canonical_diameter_text(0.4)
            raised = False
        except ValueError:
            raised = True
        check("consensus: writing a block with diameter 0.4 A fails with an error", raised)
        check("consensus: the minimum diameter is 0.5 A",
              chain.consensus.MIN_DIAMETER_ANG == 0.5
              and chain.consensus.canonical_diameter_text(0.5) == "0.500",
              chain.consensus.MIN_DIAMETER_ANG)
        # Diameter precision is 3 decimals and by TRUNCATION: 2.5689 -> 2.568,
        # not 2.569. Rounding would silently shift the geometry distribution.
        check("canonicalisation: the diameter has exactly 3 decimals",
              chain.consensus.DIAMETER_DECIMALS == 3,
              chain.consensus.DIAMETER_DECIMALS)
        check("canonicalisation: extra digits are truncated, not rounded",
              chain.consensus.canonical_diameter(2.5689) == 2.568
              and chain.consensus.canonical_diameter(2.5699999) == 2.569,
              (chain.consensus.canonical_diameter(2.5689),
               chain.consensus.canonical_diameter(2.5699999)))
        check("canonicalisation: diameter 2.5689 (number) in the header is rejected",
              reasons.has_code(chain.validate_header(
                  dict(header1, atom_diameter=2.5689)), reasons.BLOCK_DIAMETER))
        check("canonicalisation: writing 2.5689 gives \"2.568\" (truncation)",
              chain.consensus.canonical_diameter_text(2.5689) == "2.568",
              chain.consensus.canonical_diameter_text(2.5689))
        # ---------- v10: charge/multiplicity, L4: geom_version ----------
        check("v10: charge and multiplicity in the header",
              type(header1.get("charge")) is int
              and type(header1.get("multiplicity")) is int,
              (header1.get("charge"), header1.get("multiplicity")))
        check("v10: charge is part of block_id",
              chain.block_id_of(dict(header1, charge=1)) != header1["block_id"])
        probs_c = chain.validate_header(dict(header1, charge=99))
        check("v10: charge out of range is rejected",
              any("charge" in x for x in probs_c), probs_c[:2])
        probs_g = chain.validate_header(dict(header1, geom_version=1))
        check("L4: geom_version not from the generator is rejected",
              any("geom_version" in x for x in probs_g), probs_g[:2])

        check("canonicalisation: writing 2.56 gives \"2.560\" (three decimals)",
              chain.consensus.canonical_diameter_text(2.56) == "2.560"
              and chain.consensus.canonical_diameter_text("2.56") == "2.560",
              chain.consensus.canonical_diameter_text(2.56))
        # Parsing by decimal representation: float arithmetic at the 2.9999 boundary
        # gives 2999 or 3000 depending on the binary representation.
        check("canonicalisation: thousandth boundaries do not depend on float noise",
              chain.consensus.canonical_diameter(2.9999) == 2.999
              and chain.consensus.canonical_diameter("2.9999") == 2.999,
              (chain.consensus.canonical_diameter(2.9999),
               chain.consensus.canonical_diameter("2.9999")))
        check("canonicalisation: 2 and 2.0 give different block_id (and the second is now invalid)",
              chain.block_id_of(dict(header1, atom_diameter=2))
              != chain.block_id_of(dict(header1, atom_diameter=2.0)))
        check("canonicalisation: a profile with cutoff=400.0 is rejected",
              bool(chain.consensus.profile_mismatch(
                  dict(header1["cp2k_params"], cutoff=400.0))))
        check("canonicalisation: the canonical profile is accepted",
              not chain.consensus.profile_mismatch(dict(header1["cp2k_params"])))

        # ---------- L3: body limits ----------
        check("L3: a normal JSON request is limited to 8 MB",
              guards.body_limit_bytes("/admin/config") == guards.JSON_BODY_MAX_BYTES)
        check("L3: /tx/submit is limited to 1 MB",
              guards.body_limit_bytes("/tx/submit") == guards.TX_SUBMIT_MAX_BYTES)
        check("L3: /submit-result is by the state budget",
              guards.body_limit_bytes("/submit-result") > guards.JSON_BODY_MAX_BYTES)
    finally:
        cp2k_runner.verify_state_from_wfn = old_verify
        bad_peers.clear()
        app_cfg.update(saved)
        shutil.rmtree(tmp, ignore_errors=True)


def audit5_tests():
    print("\n--- 40. Audit 5: NaN in a block, diameter on acceptance, coinbase.height ---")
    from dftnet.protocol import geometry as structure_generator

    tmp = tempfile.mkdtemp(prefix="audit5_")
    saved = {k: app_cfg.get(k) for k in
             ("output_dir", "element", "composition", "formula_size", "atom_diameter")}
    old_verify = cp2k_runner.verify_state_from_wfn
    try:
        edir = os.path.join(tmp, "Cu")
        os.makedirs(edir, exist_ok=True)
        app_cfg.update({"output_dir": edir, "element": "Cu",
                            "composition": {"Cu": 1}, "formula_size": 1,
                            "atom_diameter": 2.56})
        conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
        wallet = wallet_store.create_wallet(conn, "m", WALLET_PW)
        master = wallet.latest_key()["address"]

        wfn = os.path.join(tmp, "s.wfn")
        with open(wfn, "wb") as f:
            f.write(b"CP2K-WFN" + b"\x00" * 20000)
        sha, rel = chain.store_blob(edir, wfn)

        # ---------- H5: the number checks themselves ----------
        nan = float("nan")
        check("H5: NaN in energy is caught",
              chain.dft_number_problems({"energy_ev": nan}) ==
              ["dft.json: energy_ev is not a finite number"],
              chain.dft_number_problems({"energy_ev": nan}))
        check("H5: NaN in forces is caught",
              reasons.has_code(chain.dft_number_problems(
                  {"energy_ev": -1.0,
                   "forces_ev_ang": [[0.0, 0.0, 0.0], [nan, 0.0, 0.0]]}),
                  reasons.DFT_NUMBER))
        check("H5: NaN/Inf in gap and magnetic moment are caught",
              len(chain.dft_number_problems(
                  {"energy_ev": -1.0, "homo_lumo_gap_ev": nan,
                   "magnetic_moment": float("inf")})) == 2)
        check("H5: finite numbers pass",
              chain.dft_number_problems(
                  {"energy_ev": -1.5, "homo_lumo_gap_ev": 0.5,
                   "forces_ev_ang": [[0.0, 0.0, 0.5], [0.1, 0.0, 0.0]]}) == [])

        issued = master_geometry.issue_geometry({"n_atoms": 2, "nonce": 3,
                                       "dim": chain.consensus.dim_for_height(0)}, app_cfg["output_dir"], app_cfg)
        dft1 = {"energy_ev": -1.5,
                "forces_ev_ang": [[0.0, 0.0, 0.0], [0.0, 0.0, 0.5]],
                "geometry": issued["coords"], "species": issued["species"]}
        p1 = chain.write_block(edir, "Cu", 2, sha, rel,
                               [chain.make_coinbase(1, master)],
                               cp2k_version="x", cp2k_build="",
                               cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                               dft=dft1, nonce=3, atom_diameter=2.56,
                               composition={"Cu": 1})
        head1 = chain.read_block(p1)[0]["block_id"]
        check("H5: the chain diameter is visible to acceptance",
              chain.chain_diameter(edir) == "2.560", chain.chain_diameter(edir))

        def block2(diameter, override, nonce):
            """A height-2 block for the given diameter; returns its bytes."""
            hdr = {"prev_id": head1, "nonce": nonce, "n_atoms": 2,
                   "dim": chain.consensus.dim_for_height(1),
                   "atom_diameter": diameter, "system": "Cu",
                   "composition": {"Cu": 1}}
            body = {"energy_ev": -1.5,
                    "forces_ev_ang": [[0.0, 0.0, 0.0], [0.0, 0.0, 0.5]],
                    "geometry": chain.expected_geometry(hdr).tolist(),
                    "species": [str(s) for s in structure_generator.assign_species(
                        2, {"composition": {"Cu": 1}},
                        seed=chain.geometry_seed(hdr["prev_id"], nonce))]}
            body.update(override)
            path = chain.write_block(edir, "Cu", 2, sha, rel,
                                     [chain.make_coinbase(2, master)],
                                     cp2k_version="x", cp2k_build="",
                                     cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                                     dft=body, nonce=nonce,
                                     atom_diameter=diameter,
                                     composition={"Cu": 1})
            data = open(path, "rb").read()
            os.remove(path)
            return data

        def nan_energy(coords, wfn_path, cfg, project=None, **kw):
            return {"ok": True, "energy_ev": nan, "gap": None, "mag": None,
                    "props": {}, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2}

        def nan_forces(coords, wfn_path, cfg, project=None, **kw):
            return {"ok": True, "energy_ev": -1.5, "gap": None, "mag": None,
                    "props": {}, "forces_ev_ang": [[0.0, 0.0, 0.0], [nan, 0.0, 0.0]]}

        bad_peers.clear()
        cp2k_runner.verify_state_from_wfn = nan_energy
        ok, why = accept_peer("http://nan1:8000", 2, head1,
                                          block2(2.56, {"energy_ev": nan}, 11))
        check("H5: a peer block with NaN energy is not accepted",
              (not ok) and any("energy_ev" in w for w in why), why[:2])
        check("H5: a peer with NaN energy is quarantined",
              "http://nan1:8000" in bad_peers, list(bad_peers))

        bad_peers.clear()
        cp2k_runner.verify_state_from_wfn = nan_forces
        ok, why = accept_peer(
            "http://nan2:8000", 2, head1,
            block2(2.56, {"forces_ev_ang": [[0.0, 0.0, 0.0], [nan, 0.0, 0.0]]}, 12))
        check("H5: a peer block with NaN in forces is not accepted",
              (not ok) and reasons.has_code(why, reasons.DFT_NUMBER), why[:2])

        bad_peers.clear()
        ok, why = accept_peer(
            "http://nan3:8000", 2, head1,
            block2(2.56, {"homo_lumo_gap_ev": nan}, 13))
        check("H5: a peer block with NaN in gap is not accepted",
              (not ok) and any("homo_lumo_gap_ev" in w for w in why), why[:2])

        # ---------- M1: a foreign diameter is a refusal on acceptance, not in verify_chain ----------
        bad_peers.clear()
        cp2k_runner.verify_state_from_wfn = nan_energy   # must not reach here
        ok, why = accept_peer("http://diam:8000", 2, head1,
                                          block2(2.9, {}, 14))
        check("M1: a peer block with a foreign atom_diameter is not accepted",
              (not ok) and any("atom_diameter" in w for w in why), why[:2])
        check("M1: a foreign diameter is rejected BEFORE DFT (the peer is not quarantined)",
              "http://diam:8000" not in bad_peers, list(bad_peers))

        # ---------- L1: coinbase.height != seq ----------
        hdr15 = {"prev_id": head1, "nonce": 15, "n_atoms": 2,
                 "dim": chain.consensus.dim_for_height(1),
                 "atom_diameter": 2.56, "system": "Cu", "composition": {"Cu": 1}}
        dft15 = {"energy_ev": -1.5,
                 "forces_ev_ang": [[0.0, 0.0, 0.0], [0.0, 0.0, 0.5]],
                 "geometry": chain.expected_geometry(hdr15).tolist(),
                 "species": ["Cu", "Cu"]}
        p_cb = chain.write_block(edir, "Cu", 2, sha, rel,
                                 [chain.make_coinbase(99, master)],
                                 cp2k_version="x", cp2k_build="",
                                 cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                                 dft=dft15, nonce=15, atom_diameter=2.56,
                                 composition={"Cu": 1})
        v = chain.verify_block(edir, p_cb)
        check("L1: verify_block catches coinbase.height != seq",
              (not v["ok"]) and reasons.has_code(v["problems"], reasons.BLOCK_COINBASE),
              v["problems"][:2])
        os.remove(p_cb)

        dft16 = dict(dft15, geometry=chain.expected_geometry(
            dict(hdr15, nonce=16)).tolist())
        p_reuse = chain.write_block(edir, "Cu", 2, sha, rel,
                                    [chain.make_coinbase(1, master)],
                                    cp2k_version="x", cp2k_build="",
                                    cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                                    dft=dft16, nonce=16, atom_diameter=2.56,
                                    composition={"Cu": 1})
        probs = chain.verify_chain(edir, "Cu")["problems"]
        check("L1: verify_chain catches a reused coinbase (same txid)",
              reasons.has_code(probs, reasons.BLOCK_COINBASE), probs[:2])
        os.remove(p_reuse)

        # ---------- L3: worker_id from the request body ----------
        master_state.pending_tasks.clear()
        master_state.active_tasks.clear()
        master_state.completed_tasks.clear()
        master_state.failed_tasks.clear()
        master_state.registered_workers.clear()
        reg = register_worker("audit5", None, None)
        wid, sess = reg["worker_id"], reg["session"]
        master_state.pending_tasks.append({"struct_id": "n2_d3_9001", "n_atoms": 2,
                                   "attempts": 0})
        issued_t = task_routes.get_task(wid, session=sess)["task"]
        captured = {}
        real_vsp = verification.verify_state_payload

        def spy(cfg_, task_, payload_, issued_=None, quota_kind=None, **kw):
            captured.update(payload_)
            return {"valid": False, "reason": "test: stop here"}

        verification.verify_state_payload = spy
        try:
            submit_routes.submit_result(TaskResult(
                worker_id=wid, session=sess, struct_id=issued_t["struct_id"],
                success=True,
                data={"worker_id": "worker_999",
                      "geometry": issued_t["geometry"],
                      "species": issued_t["species"]}))
        finally:
            verification.verify_state_payload = real_vsp
        check("L3: worker_id from the body does not change the author of the work",
              captured.get("worker_id") == wid, captured.get("worker_id"))
    finally:
        cp2k_runner.verify_state_from_wfn = old_verify
        bad_peers.clear()
        master_state.registered_workers.clear()
        master_state.pending_tasks.clear()
        master_state.active_tasks.clear()
        app_cfg.update(saved)
        shutil.rmtree(tmp, ignore_errors=True)


def transport_ticket_tests():
    print("\n--- 41. Transport: ticket for /submit-state, fail-closed ---")
    import asyncio

    from dftnet.transport import http as secure_http

    check("B: /submit-state does not need an envelope (a stream cannot be fully encrypted)",
          "/submit-state" not in secure_http.SECURE_REQUIRED_PREFIXES)
    check("B: /submit-state is recognised as a ticket path",
          "/submit-state" in secure_http.TICKET_AUTHORIZED_PATHS)
    check("B: /state-ticket needs an envelope (a ticket is issued only over encryption)",
          "/state-ticket" in secure_http.SECURE_REQUIRED_PREFIXES)
    check("B: the docker gateway is not considered loopback",
          not guards.is_loopback(
              types.SimpleNamespace(client=types.SimpleNamespace(host="172.17.0.1"))))

    # ---------- fail-closed ----------
    def dies(secure_flag: bool, bind: str) -> bool:
        ctx = startup.StartupContext(
            cfg=app_cfg, secure=secure_flag, bind=bind,
            loopback_hosts=guards.LOOPBACK_HOSTS, blobs=blobs.app_blobs(),
            state=master_state, password=lambda: None,
            quarantine_sweep=lambda: 0, load_id_set=lambda path: set(),
            queue_lock=main._STATE.task_queue_lock, sync_stage=lambda why: None)
        try:
            startup.check_secure_transport(ctx)
            return False
        except SystemExit:
            return True

    check("B: without encryption the master on 0.0.0.0 does not start",
          dies(False, "0.0.0.0"))
    check("B: without encryption it starts on loopback (local mode)",
          not dies(False, "127.0.0.1"))
    check("B: with encryption we listen on the network",
          not dies(True, "0.0.0.0"))

    # ---------- route /submit-state ----------
    master_state.registered_workers.clear()
    reg = register_worker("b", None, None)
    wid, sess = reg["worker_id"], reg["session"]

    def fake_request(host):
        return types.SimpleNamespace(
            client=types.SimpleNamespace(host=host), headers={})

    def call(request, **kw):
        try:
            asyncio.run(submit_routes.submit_state(request, **kw))
            return 200
        except main.HTTPException as e:
            return e.status_code

    check("B: state without a ticket from a foreign IP is 403 even with a valid session",
          call(fake_request("10.1.2.3"), worker_id=wid, session=sess,
               struct_id="n2_d3_0001") == 403)
    check("B: from loopback with a session the route reaches struct_id (400)",
          call(fake_request("127.0.0.1"), worker_id=wid, session=sess,
               struct_id="bad id") == 400)

    ticket = state_files.app_tickets().issue(wid)
    check("B: a ticket replaces the session from a foreign IP (reaches struct_id)",
          call(fake_request("10.1.2.3"), worker_id="worker_999",
               struct_id="bad id", ticket=ticket) == 400)
    check("B: the ticket is one-time (a repeat is 403)",
          call(fake_request("10.1.2.3"), worker_id=wid,
               struct_id="bad id", ticket=ticket) == 403)
    check("B: an unknown ticket is 403",
          call(fake_request("10.1.2.3"), worker_id=wid,
               struct_id="n2_d3_0001", ticket="deadbeef") == 403)

    master_state.registered_workers.clear()


def worker_profile_tests():
    print("\n--- 42. Worker: profile numbers, print_level local, species ---")
    base = dict(cp2k_runner.CP2K_PARAMS, element="Cu",
                potential=cp2k_runner.get_potential("Cu"),
                charge=0, multiplicity=1, species=["Cu", "Cu"],
                verbose_cp2k=False)
    coords = [[0.0, 0.0, 0.0], [0.0, 0.0, 2.56]]

    def render(**over):
        return cp2k_runner.render_cp2k_input("p", coords, dict(base, **over))

    def raises(**over):
        try:
            render(**over)
            return False
        except ValueError:
            return True

    text = render()
    check("C: a normal profile is rendered",
          "CUTOFF 400" in text and "MINIMIZER DIIS" in text)

    check("C: a cutoff with a newline does not reach the .inp",
          raises(cutoff="400\n&END MGRID\n &MGRID\n  CUTOFF 50"))
    check("C: a numeric-string cutoff is accepted",
          "CUTOFF 400" in render(cutoff="400"))
    check("C: eps_scf=bool is rejected", raises(eps_scf=True))
    check("C: ot_minimizer with a section is rejected",
          raises(ot_minimizer="DIIS\n&END SCF"))
    check("C: print_level with a section is rejected",
          raises(print_level="LOW\n&END SCF"))
    check("C: an unknown atom species is rejected", raises(species=["Cu", "Au2"]))
    check("C: known species pass",
          cp2k_runner._species_list(2, {"species": ["Cu", "Al"], "element": "Cu"})
          == ["Cu", "Al"])

    # print_level/omp_threads are local: the task does not override them
    task_cfg = dict(base, print_level="DEBUG", omp_threads=8)
    cfg = worker._local_cfg(task_cfg, "/workspace", "/tmp/res_c")
    local = worker.load_worker_config().get("cp2k") or {}
    check("C: print_level from worker.json, not from the task",
          cfg.get("print_level") == local.get("print_level", "LOW")
          and cfg.get("print_level") != "DEBUG", cfg.get("print_level"))
    check("C: omp_threads is local too",
          cfg.get("omp_threads") == local.get("omp_threads", 0),
          cfg.get("omp_threads"))
    check("C: the profile physics still comes from the task",
          cfg.get("cutoff") == cp2k_runner.CP2K_PARAMS["cutoff"]
          and cfg.get("eps_scf") == cp2k_runner.CP2K_PARAMS["eps_scf"],
          (cfg.get("cutoff"), cfg.get("eps_scf")))

    # TODO §8: a slow system gets more time and SCF steps, per worker
    real_defaults = worker.load_worker_config
    saved_env = {k: os.environ.get(k)
                 for k in ("WORKER_MAX_SCF", "WORKER_CP2K_TIMEOUT")}

    def local_with(execution):
        worker.load_worker_config = lambda *a, **k: {"cp2k": execution}
        try:
            return worker._local_cfg(dict(base), "/workspace", "/tmp/res_lim")
        finally:
            worker.load_worker_config = real_defaults

    try:
        for key in saved_env:
            os.environ.pop(key, None)
        cfg_lim = local_with({"max_scf": 450, "cp2k_timeout_sec": 7200})
        check("§8: max_scf comes from worker.json",
              cfg_lim.get("max_scf") == 450, cfg_lim.get("max_scf"))
        check("§8: cp2k_timeout_sec comes from worker.json",
              cfg_lim.get("cp2k_timeout_sec") == 7200,
              cfg_lim.get("cp2k_timeout_sec"))
        os.environ["WORKER_MAX_SCF"] = "600"
        os.environ["WORKER_CP2K_TIMEOUT"] = "9000"
        cfg_env = local_with({"max_scf": 450, "cp2k_timeout_sec": 7200})
        check("§8: env beats worker.json",
              cfg_env.get("max_scf") == 600
              and cfg_env.get("cp2k_timeout_sec") == 9000,
              (cfg_env.get("max_scf"), cfg_env.get("cp2k_timeout_sec")))
        os.environ["WORKER_MAX_SCF"] = "not-a-number"
        cfg_bad = local_with({})
        check("§8: an invalid env value is skipped (the task profile stays)",
              cfg_bad.get("max_scf") == cp2k_runner.CP2K_PARAMS["max_scf"],
              cfg_bad.get("max_scf"))
        os.environ["WORKER_MAX_SCF"] = "999999"
        cfg_cap = local_with({})
        check("§8: a typo guard caps max_scf",
              cfg_cap.get("max_scf") == worker.MAX_LOCAL_SCF,
              cfg_cap.get("max_scf"))
    finally:
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        worker._config_defaults = real_defaults

    # species: a length mismatch is an explicit error before CP2K
    ok, data = worker.run_task(
        {"struct_id": "n2_d3_0000", "n_atoms": 2, "dim": 3,
         "geometry": coords, "species": ["Cu"]}, cfg,
        logging.getLogger("worker_profile_test"))
    check("C: a species count mismatch fails the task with a reason",
          (not ok) and "species" in str(data.get("message")),
          str(data.get("message"))[:90])


def audit5_d_tests():
    print("\n--- 43. D1/D3/D5: in-block outputs, fork depth, limits ---")
    tmp = tempfile.mkdtemp(prefix="audit5d_")
    saved_dir = app_cfg.get("output_dir")
    try:
        app_cfg["output_dir"] = tmp

        # ---------- D1: a transaction spends an output of the previous one in the same block ----------
        seed = os.urandom(32)
        pub = crypto.public_key_from_seed(seed)
        addr = v2_addr(seed)
        state = os.path.join(tmp, "state.wfn")
        with open(state, "wb") as f:
            f.write(b"d1-test" * 100)
        sha, rel = chain.store_blob(tmp, state)
        cb1 = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
        hdr1 = {"prev_id": chain.ZERO_HASH, "nonce": 7, "n_atoms": 2,
                "dim": chain.consensus.dim_for_height(0),
                "atom_diameter": 2.56, "system": "Cu",
                "composition": {"Cu": 1}}
        chain.write_block(tmp, "Cu", 2, sha, rel, [cb1],
                          dft={"energy_ev": -1.0,
                               "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                               "geometry": chain.expected_geometry(hdr1).tolist(),
                               "species": ["Cu", "Cu"]},
                          nonce=7, atom_diameter=2.56,
                          composition={"Cu": 1},
                          cp2k_version="x", cp2k_build="",
                          cp2k_params=dict(chain.consensus.CP2K_PROFILE))

        def signed(inputs, outputs):
            tx = chain.make_transfer(inputs, outputs,
                                     forkid=chain.forkid(tmp))
            tid = chain.txid_of(tx)
            for i in tx["inputs"]:
                i["public_key"] = pub.hex()
                i["signature"] = crypto.sign(seed, bytes.fromhex(tid)).hex()
                tx["pq"] = [pq_entry(seed, tid)]
            tx["txid"] = chain.txid_of(tx)
            return tx

        parent = signed([{"txid": chain.txid_of(cb1), "vout": 0}],
                        [{"value": 1_000, "address": addr}])
        child = signed([{"txid": parent["txid"], "vout": 0}],
                       [{"value": 900, "address": addr}])
        cb2 = chain.make_coinbase(2, addr, chain.COINBASE_VALUE + 100,
                                  forkid=chain.forkid(tmp))
        utxo_before = chain.utxo_set(tmp)
        fee, problems = chain._check_txs([cb2, parent, child], utxo_before,
                                         "t", height=2, n_atoms=2,
                                         forkid=chain.forkid(tmp))
        check("D1: a parent -> child block passes verification",
              not problems, problems[:2])
        check("D1: fees of both transfers are counted",
              fee == (chain.COINBASE_VALUE - 1_000) + (1_000 - 900), fee)
        check("D1: the foreign UTXO snapshot is not corrupted",
              utxo_before == chain.utxo_set(tmp))
        _, bad = chain._check_txs([parent, child], utxo_before, "t",
                                  height=2, n_atoms=2,
                                  forkid=chain.forkid(tmp))
        check("D1: without a coinbase the block is still invalid",
              any("coinbase" in p for p in bad), bad[:2])

        # ---------- D3: ancestor search depth ----------
        calls = {"n": 0}
        real_fetch = peer_http.fetch_block
        peer_http.fetch_block = lambda peer, seq, limit_bytes=None: (calls.__setitem__("n", calls["n"] + 1)
                                                or b"garbage")
        old_depth = main.FORK_SEARCH_MAX_DEPTH
        try:
            main.FORK_SEARCH_MAX_DEPTH = 3
            anc = reorg.find_fork_ancestor(
                app_cfg, chain, "http://fake:8000", 100,
                fetch_block=lambda p, s: peer_http.fetch_block(
                    p, s, limit_bytes=main._block_max_bytes()),
                depth=main.FORK_SEARCH_MAX_DEPTH,
                max_bytes=main.FORK_SEARCH_MAX_BYTES,
                max_sec=main.FORK_SEARCH_MAX_SEC)
            check("D3: the ancestor search is bounded by depth", anc is None and calls["n"] <= 3,
                  f"anc={anc}, calls {calls['n']}")
        finally:
            peer_http.fetch_block = real_fetch
            main.FORK_SEARCH_MAX_DEPTH = old_depth

        # ---------- D5: limits ----------
        check("D5: /submit-state is not buffered", not guards.needs_body_guard("/submit-state"))
        check("D5: /tx/submit is buffered with a limit", guards.needs_body_guard("/tx/submit"))
        check("D5: an unknown path is not buffered", not guards.needs_body_guard("/nope"))

        rate.reset()
        check("D5: the first request from an IP passes",
              rate.ip_ok("t", "10.0.0.1", 1))
        check("D5: the second immediately is a refusal",
              not rate.ip_ok("t", "10.0.0.1", 1))
        check("D5: another IP is not affected", rate.ip_ok("t", "10.0.0.2", 1))
        check("D5: a limit of 0 disables the check",
              rate.ip_ok("t", "10.0.0.1", 0) and rate.ip_ok("t", "10.0.0.1", 0))
        rate.reset()

        check("D5: a garbage tx is rejected by shape, not by the chain",
              submit.tx_shape_problem(tr=tr, trf=trf, tx={"type": "transfer", "inputs": [
                  {"txid": "zz", "vout": 0}], "outputs": []}) is not None)
        check("D5: a well-formed tx passes",
              submit.tx_shape_problem(tr=tr, trf=trf, tx={"version": chain.consensus.TX_VERSION,
                                      "type": "transfer",
                                      "forkid": TEST_FORKID,
                                      "inputs": [{"txid": "0" * 64, "vout": 0}],
                                      "outputs": [{"value": 1, "policy": {
                                          "type": "p2pkh", "address": bech("1")}}]})
              is None)
        check("D5: a fractional amount is rejected by shape",
              submit.tx_shape_problem(tr=tr, trf=trf, tx={"type": "transfer",
                                      "inputs": [{"txid": "0" * 64, "vout": 0}],
                                      "outputs": [{"value": 1.5,
                                                   "address": bech("1")}]}) is not None)
    finally:
        app_cfg["output_dir"] = saved_dir
        rate.reset()
        shutil.rmtree(tmp, ignore_errors=True)


def ready_quota_v2_tests():
    print("\n--- 44. D2: acceptance quota - worker / IP / node ---")
    saved = (limits.ready_quota_per_hour, limits.ready_quota_total_per_hour,
             limits.ready_quota_per_ip_per_hour)
    saved_workers = dict(master_state.registered_workers)
    try:
        def reg(name, ip):
            return register_worker(name, None, None, ip=ip)["worker_id"]

        # --- node budget ---
        limits.ready_quota_per_hour = 100
        limits.ready_quota_per_ip_per_hour = 100
        limits.ready_quota_total_per_hour = 2
        reset_quota()
        w1 = reg("q1", "10.0.0.1")
        w2 = reg("q2", "10.0.0.2")
        w3 = reg("q3", "10.0.0.3")
        check("D2: the worker IP is remembered at registration",
              master_state.registered_workers[w1]["ip"] == "10.0.0.1")
        check("D2: the first acceptances are within the node budget",
              quota_ok(w1, "ready") and quota_ok(w2, "ready"))
        check("D2: the node budget is exhausted - a third worker from another IP is refused",
              not quota_ok(w3, "ready"))
        check("D2: a refusal does not spend the budget (a repeat is refused too)",
              not quota_ok(w3, "ready"))

        # --- per-IP quota ---
        limits.ready_quota_total_per_hour = 100
        limits.ready_quota_per_ip_per_hour = 2
        reset_quota()
        a = reg("q4", "10.1.0.1")
        b = reg("q5", "10.1.0.1")          # another key, the same IP
        c = reg("q6", "10.1.0.2")
        check("D2: two workers from one IP are within the IP quota",
              quota_ok(a, "ready") and quota_ok(b, "ready"))
        check("D2: a third from the same IP is refused (recreating the key does not help)",
              not quota_ok(a, "ready"))
        check("D2: another IP is not affected", quota_ok(c, "ready"))

        # --- the per-worker quota remains ---
        limits.ready_quota_total_per_hour = 100
        limits.ready_quota_per_ip_per_hour = 100
        limits.ready_quota_per_hour = 1
        reset_quota()
        master_state.MEMPOOL.clear() if hasattr(main, "MEMPOOL") else None
        check("D2: the per-worker quota works",
              quota_ok(a, "ready") and not quota_ok(a, "ready"))
        check("D2: the reason text names all three limits",
              "per node" in quotas.reason_text(limits.quota_limits(), trf, "en")
              and "per IP" in quotas.reason_text(limits.quota_limits(), trf, "en"))
    finally:
        limits.ready_quota_per_hour, limits.ready_quota_total_per_hour, \
            limits.ready_quota_per_ip_per_hour = saved
        master_state.registered_workers.clear()
        master_state.registered_workers.update(saved_workers)
        reset_quota()


def chain_index_tests():
    print("\n--- 45. D4a: block index (SQLite) ---")
    from dftnet.chain import index as chain_index

    tmp = tempfile.mkdtemp(prefix="index_")
    old_dir = app_cfg.get("output_dir")
    app_cfg["output_dir"] = tmp
    try:
        def add_block(seq, nonce, n_atoms=2, nxt=None):
            hdr = {"prev_id": nxt or chain.ZERO_HASH, "nonce": nonce,
                   "n_atoms": n_atoms,
                   "dim": chain.consensus.dim_for_height(seq - 1),
                   "atom_diameter": 2.56, "system": "Cu",
                   "composition": {"Cu": 1}}
            sha = chain.store_blob(tmp, _write_tmp_wfn(tmp, seq))[0]
            return chain.write_block(
                tmp, "Cu", n_atoms, sha, "blobs/" + sha + ".wfn",
                [chain.make_coinbase(seq, bech("a"))],
                cp2k_version="x", cp2k_build="",
                cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                dft={"energy_ev": -1.0,
                     "forces_ev_ang": [[0.0, 0.0, 0.0]] * n_atoms,
                     "geometry": chain.expected_geometry(hdr).tolist(),
                     "species": ["Cu"] * n_atoms},
                nonce=nonce, atom_diameter=2.56, composition={"Cu": 1})

        def _write_tmp_wfn(d, seq):
            path = os.path.join(d, f"state_{seq}.wfn")
            with open(path, "wb") as f:
                f.write(b"IDX" + bytes([seq]) * 2000)
            return path

        check("D4a: an empty chain gives an empty list",
              chain.list_blocks(tmp) == [])

        p1 = add_block(1, 11)
        b1 = chain.read_block(p1)[0]
        p2 = add_block(2, 12, nxt=b1["block_id"])

        idx = chain.list_blocks(tmp)
        files = chain_index._from_files(tmp)
        check("D4a: the index sees the blocks", [b["seq"] for b in idx] == [1, 2],
              [b["seq"] for b in idx])
        check("D4a: the index matches reading the files",
              [(b["seq"], b["block_id"], b["sha256"], b["n_atoms"]) for b in idx]
              == [(b["seq"], b["block_id"], b["sha256"], b["n_atoms"]) for b in files])
        check("D4a: index.db is created in the system directory",
              os.path.exists(chain_index.db_path(tmp)))

        # the block was deleted - the index saw it
        os.remove(p2)
        check("D4a: a removed block leaves the index",
              [b["seq"] for b in chain.list_blocks(tmp)] == [1])

        # a block with the same name but different content - reindexing
        p2b = add_block(2, 13, nxt=b1["block_id"])
        b2b = chain.read_block(p2b)[0]
        check("D4a: a rewritten block is reindexed",
              chain.list_blocks(tmp)[-1]["block_id"] == b2b["block_id"], b2b["block_id"])

        # a broken index - fallback path and recovery
        with open(chain_index.db_path(tmp), "wb") as f:
            f.write(b"garbage" * 100)
        got = chain.list_blocks(tmp)
        check("D4a: a broken index does not break reading (fallback path)",
              [b["seq"] for b in got] == [1, 2], [b["seq"] for b in got])
        check("D4a: rebuild builds the index again",
              chain_index.rebuild(tmp) == {"blocks": 2}
              and [b["seq"] for b in chain.list_blocks(tmp)] == [1, 2])

        # next_seq/previous_hash work through the index
        check("D4a: next_seq through the index", chain.next_seq(tmp) == 3)
        check("D4a: previous_hash through the index",
              chain.previous_hash(tmp, 3) == b2b["block_id"])
    finally:
        app_cfg["output_dir"] = old_dir
        shutil.rmtree(tmp, ignore_errors=True)


def chain_utxo_index_tests():
    print("\n--- 46. D4b: UTXO from the index vs files (parity) ---")
    from dftnet.chain import index as chain_index

    tmp = tempfile.mkdtemp(prefix="utxo_idx_")
    old_dir = app_cfg.get("output_dir")
    app_cfg["output_dir"] = tmp
    try:
        seed = os.urandom(32)
        pub = crypto.public_key_from_seed(seed)
        addr = v2_addr(seed)

        def wfn(seq):
            p = os.path.join(tmp, f"s{seq}.wfn")
            with open(p, "wb") as f:
                f.write(b"U" + bytes([seq]) * 1500)
            return chain.store_blob(tmp, p)[0]

        def block(seq, nonce, prev, txs, n_atoms=2):
            hdr = {"prev_id": prev, "nonce": nonce, "n_atoms": n_atoms,
                   "dim": chain.consensus.dim_for_height(seq - 1),
                   "atom_diameter": 2.56, "system": "Cu",
                   "composition": {"Cu": 1}}
            sha = wfn(seq)
            return chain.write_block(
                tmp, "Cu", n_atoms, sha, "blobs/" + sha + ".wfn", txs,
                cp2k_version="x", cp2k_build="",
                cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                dft={"energy_ev": -1.0,
                     "forces_ev_ang": [[0.0, 0.0, 0.0]] * n_atoms,
                     "geometry": chain.expected_geometry(hdr).tolist(),
                     "species": ["Cu"] * n_atoms},
                nonce=nonce, atom_diameter=2.56, composition={"Cu": 1})

        cb1 = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
        p1 = block(1, 21, chain.ZERO_HASH, [cb1])
        h1 = chain.read_block(p1)[0]["block_id"]
        tx = chain.make_transfer([{"txid": chain.txid_of(cb1), "vout": 0}],
                                 [{"value": 1_000, "address": addr}],
                                 forkid=chain.forkid(tmp))
        tid = chain.txid_of(tx)
        for i in tx["inputs"]:
            i["public_key"] = pub.hex()
            i["signature"] = crypto.sign(seed, bytes.fromhex(tid)).hex()
            tx["pq"] = [pq_entry(seed, tid)]
        tx["txid"] = chain.txid_of(tx)
        cb2 = chain.make_coinbase(2, addr, chain.COINBASE_VALUE + 100)
        p2 = block(2, 22, h1, [cb2, tx])

        idx = chain.utxo_set(tmp)
        files = chain.utxo_set_files(tmp)
        check("D4b: the UTXO index matches the recomputation from files", idx == files,
              (len(idx), len(files)))
        check("D4b: the spent input is gone, new outputs exist",
              (chain.txid_of(cb1), 0) not in idx
              and (chain.txid_of(cb2), 0) in idx)

        before = chain.utxo_set(tmp, before_seq=2)
        before_files = chain.utxo_set_files(tmp, before_seq=2)
        check("D4b: before_seq gives the state before the block",
              before == before_files and (chain.txid_of(cb1), 0) in before)

        # rollback (reorg): block 2 removed - the index must rebuild
        os.remove(p2)
        idx2 = chain.utxo_set(tmp)
        check("D4b: after a rollback the index matches the files",
              idx2 == chain.utxo_set_files(tmp) and (chain.txid_of(cb1), 0) in idx2)

        # view: lazy reading, pop does not touch the index, the child is isolated
        with chain.utxo_view(tmp) as view:
            key = (chain.txid_of(cb1), 0)
            check("D4b: the view returns an output by key", key in view and view[key]["value"]
                  == chain.COINBASE_VALUE)
            child = view.child()
            child.pop(key)
            check("D4b: changes in the child are not visible to the parent", key in view)
            view.pop(key)
            check("D4b: pop in the view itself hides the output", key not in view)
        check("D4b: the index was not affected by pop in views",
              (chain.txid_of(cb1), 0) in chain.utxo_set(tmp))

        # balances through the SQL aggregate
        agg = chain_index.balances_by_address(tmp)
        manual: dict[str, int] = {}
        for info in chain.utxo_set_files(tmp).values():
            for owner in (info.get("addresses") or [info.get("address")]):
                manual[owner] = manual.get(owner, 0) + int(info["value"])
        check("D4b: the SQL balance aggregate matches the manual one", agg == manual, agg)

        # after a "restart" (fresh index.db) the result is the same
        chain_index.rebuild(tmp)
        check("D4b: after rebuilding the index UTXO is the same",
              chain.utxo_set(tmp) == chain.utxo_set_files(tmp))

        # ---------- L2: block substitution in the middle of the chain ----------
        import sqlite3
        d2 = tempfile.mkdtemp(prefix="idx_forge_")
        try:
            dummy_sha = "f" * 64
            rel2 = "blobs/" + dummy_sha + ".wfn"

            def mk2(seq, nonce, addr_, prev):
                h = {"prev_id": prev, "nonce": nonce, "n_atoms": 2,
                     "dim": chain.consensus.dim_for_height(seq - 1),
                     "atom_diameter": 2.56, "system": "Cu",
                     "composition": {"Cu": 1}}
                return chain.write_block(
                    d2, "Cu", 2, dummy_sha, rel2,
                    [chain.make_coinbase(seq, addr_, chain.COINBASE_VALUE)],
                    cp2k_version="x", cp2k_build="",
                    cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                    dft={"energy_ev": -1.0,
                         "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                         "geometry": chain.expected_geometry(h).tolist(),
                         "species": ["Cu", "Cu"]},
                    nonce=nonce, atom_diameter=2.56, composition={"Cu": 1})

            q1 = mk2(1, 31, "d" * 64, chain.ZERO_HASH)
            q1id = chain.read_block(q1)[0]["block_id"]
            q2 = mk2(2, 32, "d" * 64, q1id)
            chain.utxo_set(d2)              # warm-up: UTXO applied up to seq 2
            shutil.copyfile(q2, q1)         # substitute block 1 (the tip is the same)
            check("L2: a block substitution in the middle is caught by the index",
                  chain.utxo_set(d2) == chain.utxo_set_files(d2))
            # ---------- L3: the block list comes from files, not the index ----------
            con = sqlite3.connect(chain_index.db_path(d2))
            con.execute("DELETE FROM blocks")
            con.commit()
            con.close()
            check("L3: utxo_set_files does not depend on the blocks table",
                  len(chain.utxo_set_files(d2)) == 1,
                  len(chain.utxo_set_files(d2)))
        finally:
            shutil.rmtree(d2, ignore_errors=True)
    finally:
        app_cfg["output_dir"] = old_dir
        shutil.rmtree(tmp, ignore_errors=True)


def audit6_tests():
    print("\n--- 47. Audit 6: blob bomb, verification slots, limits, noblock ---")

    tmp = tempfile.mkdtemp(prefix="audit6_")
    old_dir = app_cfg.get("output_dir")
    saved_q = (limits.ready_quota_per_hour, limits.ready_quota_total_per_hour,
               limits.ready_quota_per_ip_per_hour, limits.verify_quota_per_hour)
    app_cfg["output_dir"] = tmp
    try:
        edir = os.path.join(tmp, "Cu")
        os.makedirs(chain.blobs_dir(edir), exist_ok=True)

        # ---------- F1: a gzip bomb is not unpacked ----------
        bomb = os.path.join(chain.blobs_dir(edir), "bomb.wfn")
        with gzip.open(bomb, "wb", compresslevel=9) as f:
            chunk = b"\x00" * (1 << 20)
            for _ in range(200):           # 200 MiB of zeros -> ~200 KB on disk
                f.write(chunk)
        compressed = os.path.getsize(bomb)
        hint = chain.gzip_isize(bomb)
        check("F1: ISIZE from the trailer is visible",
              hint is not None and hint >= 200 * 1024 * 1024, hint)
        check("F1: the bomb is compressed heavily", compressed < 5 * 1024 * 1024, compressed)
        try:
            chain.blob_sha256(edir, "blobs/bomb.wfn", max_bytes=1024 * 1024)
            ok = False
        except chain.BlobTooBig:
            ok = True
        check("F1: blob_sha256 rejects the bomb before unpacking", ok)

        dst = os.path.join(tmp, "out.wfn")
        try:
            chain.materialize_blob(edir, "blobs/bomb.wfn", dst, max_bytes=1024 * 1024)
            ok = False
        except chain.BlobTooBig:
            ok = True
        check("F1: materialize_blob rejects the bomb and leaves no file",
              ok and not os.path.exists(dst))

        # ---------- F2: verification slot ----------
        check("F2: verification slots do not exceed the setting",
              main.VERIFY_MAX_CONCURRENT >= 1)
        got_busy = False
        with verification.app_slots().take():
            try:
                with verification.app_slots().take():
                    pass
            except verification.Busy:
                got_busy = True
        check("F2: the second slot is busy - _VerifyBusy", got_busy)
        with verification.app_slots().take():
            pass
        check("F2: the slot is released", True)

        # ---------- F2: normal-path quota ----------
        reset_quota()
        limits.verify_quota_per_hour = 2
        limits.ready_quota_total_per_hour = 100
        limits.ready_quota_per_ip_per_hour = 100
        w = register_worker("quota6", None, None)["worker_id"]
        check("F2: a normal acceptance counts in the quota",
              quota_ok(w, "normal")
              and quota_ok(w, "normal")
              and not quota_ok(w, "normal"))
        check("F2: the ready path has its own (stricter) quota",
              quota_ok(w, "ready"))
        limits.ready_quota_total_per_hour = 1
        reset_quota()
        w2 = register_worker("quota6b", None, None)["worker_id"]
        check("F2: the node-wide budget is shared between paths",
              quota_ok(w, "normal")
              and not quota_ok(w2, "ready"))

        # ---------- F3: body limits ----------
        check("F3: /submit-result is limited to 12 MiB",
              guards.body_limit_bytes("/submit-result") == guards.SUBMIT_RESULT_MAX_BYTES
              and guards.SUBMIT_RESULT_MAX_BYTES <= 12 * 1024 * 1024)
        check("F3: a normal JSON is still 8 MiB",
              guards.body_limit_bytes("/admin/config") == guards.JSON_BODY_MAX_BYTES)
        big = base64.b64encode(b"x" * (9 * 1024 * 1024)).decode("ascii")
        check("F3: a large base64 state is not decoded",
              verification.decode_inline({"wfn_b64": big}, main.INLINE_STATE_MAX_BYTES) is None)
        small = base64.b64encode(b"wfn" * 10).decode("ascii")
        check("F3: a small base64 state passes",
              verification.decode_inline({"wfn_b64": small}, main.INLINE_STATE_MAX_BYTES) == b"wfn" * 10)

        # ---------- F4: an output without an address ----------
        os.makedirs(edir, exist_ok=True)
        st = os.path.join(tmp, "s.wfn")
        with open(st, "wb") as f:
            f.write(b"F4" + b"\x00" * 1000)
        sha, rel = chain.store_blob(edir, st)
        hdr = {"prev_id": chain.ZERO_HASH, "nonce": 31, "n_atoms": 2,
               "dim": chain.consensus.dim_for_height(0),
               "atom_diameter": 2.56, "system": "Cu",
               "composition": {"Cu": 1}}
        cb = chain.make_coinbase(1, bech("a"))
        cb["outputs"].append({"value": 5})          # an output without an address
        cb["txid"] = chain.txid_of(cb)
        p = chain.write_block(edir, "Cu", 2, sha, rel, [cb],
                              cp2k_version="x", cp2k_build="",
                              cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                              dft={"energy_ev": -1.0,
                                   "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                                   "geometry": chain.expected_geometry(hdr).tolist(),
                                   "species": ["Cu", "Cu"]},
                              nonce=31, atom_diameter=2.56,
                              composition={"Cu": 1})
        try:
            probs = chain.verify_chain(edir, "Cu")["problems"]
            raised = False
        except Exception as e:  # noqa: BLE001
            probs, raised = [str(e)], True
        check("F4: verify_chain does not crash on an output without an address",
              not raised, probs[:2])
        check("F4: the problem is in the list",
              any("policy" in p for p in probs), probs[:3])
        try:
            chain.utxo_set_files(edir)
            ok = True
        except Exception:  # noqa: BLE001
            ok = False
        check("F4: utxo_set_files does not crash on an output without an address", ok)
        os.remove(p)

        # ---------- F6: the limits dictionary does not grow ----------
        rate.reset()
        for i in range(rate.IP_RATE_MAX_KEYS + 300):
            rate.ip_ok("t", f"10.{(i // 65536) % 256}.{(i // 256) % 256}.{i % 256}", 60)
        check("F6: the limits dictionary stays within the cap",
              rate.size() <= rate.IP_RATE_MAX_KEYS,
              rate.size())
        rate.reset()

        # ---------- F7: "accepted" but no block ----------
        master_state.pending_tasks.clear()
        master_state.active_tasks.clear()
        master_state.completed_tasks.clear()
        master_state.registered_workers.clear()
        reset_quota()
        limits.verify_quota_per_hour = saved_q[3]
        reg = register_worker("f7", None, None)
        wid, sess = reg["worker_id"], reg["session"]
        master_state.pending_tasks.append({"struct_id": "n2_d3_9101", "n_atoms": 2,
                                   "attempts": 0})
        issued = task_routes.get_task(wid, session=sess)["task"]
        old_verify, old_write = verification.verify_state_payload, blocks.app_writer().write
        verification.verify_state_payload = lambda *a, **k: {
            "valid": True, "reason": "", "energy_ev": -1.0, "gap": None,
            "mag": None, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2, "props": {},
            "state": {}, "geometry_verified": True, "geometry_policy": "seed"}
        blocks.app_writer().write = lambda *a, **k: None      # block NOT assembled
        try:
            r = submit_routes.submit_result(TaskResult(
                worker_id=wid, session=sess, struct_id=issued["struct_id"],
                success=True, data={"geometry": issued["geometry"],
                                    "species": issued["species"]}))
        finally:
            verification.verify_state_payload, blocks.app_writer().write = old_verify, old_write
        check("F7: without a block the status is noblock, not accepted",
              r.get("status") == "noblock", r)

        # ---------- F8: diameter on an empty chain ----------
        edir2 = os.path.join(tmp, "Ag")
        os.makedirs(edir2, exist_ok=True)
        st2 = os.path.join(tmp, "s2.wfn")
        with open(st2, "wb") as f:
            f.write(b"F8" + b"\x00" * 1000)
        sha2, rel2 = chain.store_blob(edir2, st2)
        hdr29 = {"prev_id": chain.ZERO_HASH, "nonce": 41, "n_atoms": 2,
                 "dim": chain.consensus.dim_for_height(0),
                 "atom_diameter": 2.9, "system": "Ag",
                 "composition": {"Ag": 1}}
        p29 = chain.write_block(edir2, "Ag", 2, sha2, rel2,
                                [chain.make_coinbase(1, bech("b"))],
                                cp2k_version="x", cp2k_build="",
                                cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                                dft={"energy_ev": -1.0,
                                     "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                                     "geometry": chain.expected_geometry(hdr29).tolist(),
                                     "species": ["Ag", "Ag"]},
                                nonce=41, atom_diameter=2.9,
                                composition={"Ag": 1})
        data29 = open(p29, "rb").read()
        os.remove(p29)
        saved_cfg = {k: app_cfg.get(k) for k in
                     ("output_dir", "element", "composition", "formula_size",
                      "atom_diameter")}
        app_cfg.update({"output_dir": edir2, "element": "Ag",
                            "composition": {"Ag": 1}, "formula_size": 1,
                            "atom_diameter": 2.56})
        bad_peers.clear()
        try:
            ok, why = accept_peer("http://diam6:8000", 1,
                                              chain.ZERO_HASH, data29)
        finally:
            app_cfg.update(saved_cfg)
            bad_peers.clear()
        check("F8: on an empty chain the diameter is compared with the config",
              (not ok) and any("atom_diameter" in w for w in why), why[:2])
    finally:
        app_cfg["output_dir"] = old_dir
        (limits.ready_quota_per_hour, limits.ready_quota_total_per_hour,
         limits.ready_quota_per_ip_per_hour, limits.verify_quota_per_hour) = saved_q
        reset_quota()
        rate.reset()
        master_state.registered_workers.clear()
        master_state.pending_tasks.clear()
        master_state.active_tasks.clear()
        shutil.rmtree(tmp, ignore_errors=True)


def audit6_batch3_tests():
    print("\n--- 48. Audit 6 (3/4): view snapshot, token, coinbase cap ---")
    tmp = tempfile.mkdtemp(prefix="audit6b_")
    old_dir = app_cfg.get("output_dir")
    app_cfg["output_dir"] = tmp
    saved_token = os.environ.get("MASTER_ADMIN_TOKEN")
    try:
        seed = os.urandom(32)
        pub = crypto.public_key_from_seed(seed)
        addr = v2_addr(seed)

        def wfn(seq):
            p = os.path.join(tmp, f"b{seq}.wfn")
            with open(p, "wb") as f:
                f.write(b"B" + bytes([seq]) * 1200)
            return chain.store_blob(tmp, p)[0]

        def block(seq, nonce, prev, txs):
            hdr = {"prev_id": prev, "nonce": nonce, "n_atoms": 2,
                   "dim": chain.consensus.dim_for_height(seq - 1),
                   "atom_diameter": 2.56, "system": "Cu",
                   "composition": {"Cu": 1}}
            sha = wfn(seq)
            return chain.write_block(
                tmp, "Cu", 2, sha, "blobs/" + sha + ".wfn", txs,
                cp2k_version="x", cp2k_build="",
                cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                dft={"energy_ev": -1.0,
                     "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                     "geometry": chain.expected_geometry(hdr).tolist(),
                     "species": ["Cu", "Cu"]},
                nonce=nonce, atom_diameter=2.56, composition={"Cu": 1})

        cb1 = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
        p1 = block(1, 51, chain.ZERO_HASH, [cb1])
        h1 = chain.read_block(p1)[0]["block_id"]
        tx = chain.make_transfer([{"txid": chain.txid_of(cb1), "vout": 0}],
                                 [{"value": 1_000, "address": addr}],
                                 forkid=chain.forkid(tmp))
        tid = chain.txid_of(tx)
        for i in tx["inputs"]:
            i["public_key"] = pub.hex()
            i["signature"] = crypto.sign(seed, bytes.fromhex(tid)).hex()
            tx["pq"] = [pq_entry(seed, tid)]
        tx["txid"] = chain.txid_of(tx)
        cb2 = chain.make_coinbase(2, addr, chain.COINBASE_VALUE + 100)
        block(2, 52, h1, [cb2, tx])

        key2 = (chain.txid_of(cb2), 0)
        with chain.utxo_view(tmp) as full:
            check("F5: the view sees the output of block 2", key2 in full)
            with chain.utxo_view(tmp, before_seq=2) as past:
                check("F5: a snapshot at an earlier height has no block 2 output",
                      key2 not in past)
            check("F5: an open view did not lose an output after the snapshot",
                  key2 in full)
        check("F5: after the snapshot the index is intact",
              key2 in chain.utxo_set(tmp))

        # ---------- F9: ?token= is no longer accepted ----------
        os.environ["MASTER_ADMIN_TOKEN"] = "s3cret-token"
        import asyncio

        class _Req:
            def __init__(self, headers, params, host="203.0.113.5"):
                self.url = types.SimpleNamespace(path="/admin/status")
                self.client = types.SimpleNamespace(host=host)
                self.headers = headers
                self.query_params = params

        async def _next(_req):
            return {"ok": True}

        deny = asyncio.run(guards._admin_guard(
            _Req({}, {"token": "s3cret-token"}), _next))
        allow = asyncio.run(guards._admin_guard(
            _Req({"x-admin-token": "s3cret-token"}, {}), _next))
        check("F9: a token in the query no longer grants access",
              getattr(deny, "status_code", 200) == 401)
        check("F9: the token in the header works", allow == {"ok": True})

        # ---------- F10: one coinbase cap ----------
        check("F10: coinbase_cap = subsidy + fees",
              chain.coinbase_cap(2, 500) == chain.COINBASE_VALUE + 500)
        check("F10: without n it is the same subsidy",
              chain.coinbase_cap(None, 0) == chain.COINBASE_VALUE)
    finally:
        if saved_token is None:
            os.environ.pop("MASTER_ADMIN_TOKEN", None)
        else:
            os.environ["MASTER_ADMIN_TOKEN"] = saved_token
        app_cfg["output_dir"] = old_dir
        shutil.rmtree(tmp, ignore_errors=True)


def cluster_settings_tests():
    print("\n--- 49. R2/R3: cluster settings and auto concurrency ---")
    import json as _json

    with open(os.path.join(PROJECT_ROOT, "src", "config.json"),
              encoding="utf-8") as f:
        raw = _json.load(f)
    block = raw.get("cluster") or {}
    value = block.get("value") if isinstance(block, dict) else None
    check("R2: config.json has a cluster block",
          isinstance(value, dict) and "limits" in value and "execution" in value,
          list(value or {}))
    check("R2: the block has all limits",
          set(policy.CLUSTER_LIMIT_DEFAULTS) <= set((value or {}).get("limits") or {}),
          sorted((value or {}).get("limits") or {}))
    check("R2: the block has execution (mpi_ranks/omp/print)",
          {"mpi_ranks", "omp_threads", "print_level"}
          <= set((value or {}).get("execution") or {}))

    saved = limits.as_dict()
    saved_slots = main.VERIFY_MAX_CONCURRENT
    saved_cluster = app_cfg.get("cluster")
    saved_mpi = app_cfg.get("mpi_ranks")
    try:
        app_cfg["cluster"] = {
            "limits": {"max_registered_workers": 1000,
                       "reg_limit_per_ip": 600,
                       "verify_max_concurrent": 4,
                       "verify_quota_per_hour": 400,
                       "ready_quota_per_hour": 120,
                       "ready_quota_total_per_hour": 600,
                       "ready_quota_per_ip_per_hour": 0,
                       "tx_submit_per_min": 600,
                       "chain_read_per_min": 1200,
                       "peers_per_min": 300},
            "execution": {"mpi_ranks": 16, "omp_threads": 4,
                          "print_level": "DEBUG"},
        }
        info = main._apply_cluster_settings()
        check("R2: the limits were applied from config.json",
              limits.max_registered_workers == 1000
              and limits.verify_quota_per_hour == 400
              and limits.ready_quota_total_per_hour == 600
              and limits.ready_quota_per_ip_per_hour == 0
              and info["verify_max_concurrent"] == 4, info)
        check("R2: the semaphore was recreated for the new number",
              verification.app_slots().limit == 4)
        # Regression: the guards and the chain routes used to receive the limits
        # as values at import, so an admin change only took effect after a
        # restart (found while moving the limits into NodeLimits).
        check("R2: guards see the new per-minute limits",
              guards._CTX.tx_per_min() == 600 and guards._CTX.reg_limit() == 600,
              (guards._CTX.tx_per_min(), guards._CTX.reg_limit()))
        check("R2: chain routes see the new read budget",
              chain_routes._CTX.read_per_min() == 1200,
              chain_routes._CTX.read_per_min())
        check("R2: master execution from cluster.execution",
              app_cfg.get("mpi_ranks") == 16
              and app_cfg.get("omp_threads") == 4
              and app_cfg.get("print_level") == "DEBUG",
              {k: app_cfg.get(k) for k in ("mpi_ranks", "omp_threads")})

        os.environ["MASTER_MAX_WORKERS"] = "11"
        try:
            main._apply_cluster_settings()
        finally:
            os.environ.pop("MASTER_MAX_WORKERS", None)
        check("R2: env wins over config.json", limits.max_registered_workers == 11,
              limits.max_registered_workers)

        auto = policy.auto_concurrency()
        check("R3: auto concurrency >= 1", auto >= 1, auto)
        check("R3: auto concurrency is at most cores/8",
              auto <= max(1, (os.cpu_count() or 1) // 8), auto)
        check("R3: verify_max_concurrent=0 means auto",
              policy.CLUSTER_LIMIT_DEFAULTS["verify_max_concurrent"] == 0)
    finally:
        if saved_cluster is None:
            app_cfg.pop("cluster", None)
        else:
            app_cfg["cluster"] = saved_cluster
        if saved_mpi is not None:
            app_cfg["mpi_ranks"] = saved_mpi
        limits.update(saved)
        main.VERIFY_MAX_CONCURRENT = saved_slots
        verification.app_slots().resize(saved_slots)


def config_help_tests():
    print("\n--- 50. config.json: a comment for every parameter ---")
    import json as _json

    with open(os.path.join(PROJECT_ROOT, "src", "config.json"),
              encoding="utf-8") as f:
        raw = _json.load(f)

    bad = [k for k, v in raw.items()
           if not (isinstance(v, dict) and "value" in v
                   and str(v.get("help") or "").strip())]
    check("every top-level parameter has help", not bad, bad)

    cluster = raw.get("cluster") or {}
    value = cluster.get("value") or {}
    helps = value.get("help") or {}
    for section in ("limits", "execution"):
        keys = set(value.get(section) or {})
        marked = set(helps.get(section) or {})
        missing = sorted(keys - marked)
        empty = sorted(k for k in marked
                       if not str((helps.get(section) or {}).get(k) or "").strip())
        check(f"cluster.{section}: help for all keys", not missing, missing)
        check(f"cluster.{section}: help is not empty", not empty, empty)

    check("no duplicate print_level/omp_threads at the top level",
          "print_level" not in raw and "omp_threads" not in raw,
          [k for k in ("print_level", "omp_threads") if k in raw])

    cfg = main.Config.load(os.path.join(PROJECT_ROOT, "src", "config.json"))
    check("Config.load returns cluster as a dict",
          isinstance(cfg.get("cluster"), dict)
          and set((cfg.get("cluster") or {}).get("limits") or {}),
          type(cfg.get("cluster")).__name__)
    check("help(cluster) is not empty", bool(cfg.help("cluster").strip()))
    check("nested help does not prevent reading execution",
          (cfg.get("cluster") or {}).get("execution", {}).get("mpi_ranks") is not None)


def audit7_tests():
    print("\n--- 51. Audit 7: unified tx rules, canonicalisation, index ---")
    import sqlite3

    from dftnet.chain import index as chain_index

    tmp = tempfile.mkdtemp(prefix="audit7_")
    edir = os.path.join(tmp, "Cu")
    os.makedirs(edir, exist_ok=True)
    saved_dir = app_cfg.get("output_dir")
    app_cfg["output_dir"] = edir
    try:
        seed = os.urandom(32)
        pub = crypto.public_key_from_seed(seed)
        addr = v2_addr(seed)

        def wfn(seq):
            p = os.path.join(edir, f"w{seq}.wfn")
            with open(p, "wb") as f:
                f.write(b"R" + bytes([seq]) * 1500)
            return chain.store_blob(edir, p)[0]

        def block(seq, nonce, prev, txs, build=""):
            hdr = {"prev_id": prev, "nonce": nonce, "n_atoms": 2,
                   "dim": chain.consensus.dim_for_height(seq - 1),
                   "atom_diameter": 2.56, "system": "Cu",
                   "composition": {"Cu": 1}}
            sha = wfn(seq)
            return chain.write_block(
                edir, "Cu", 2, sha, "blobs/" + sha + ".wfn", txs,
                cp2k_version="2024.3", cp2k_build=build,
                cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                dft={"energy_ev": -1.0,
                     "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                     "geometry": chain.expected_geometry(hdr).tolist(),
                     "species": ["Cu", "Cu"]},
                nonce=nonce, atom_diameter=2.56, composition={"Cu": 1})

        def signed(inputs, outputs):
            tx = chain.make_transfer(inputs, outputs,
                                     forkid=chain.forkid(edir))
            tid = chain.txid_of(tx)
            for i in tx["inputs"]:
                i["public_key"] = pub.hex()
                i["signature"] = crypto.sign(seed, bytes.fromhex(tid)).hex()
                tx["pq"] = [pq_entry(seed, tid)]
            tx["txid"] = chain.txid_of(tx)
            return tx

        # ---------- H1: acceptance and history count the same ----------
        cb1 = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
        p1 = block(1, 71, chain.ZERO_HASH, [cb1])
        h1 = chain.read_block(p1)[0]["block_id"]
        parent = signed([{"txid": chain.txid_of(cb1), "vout": 0}],
                        [{"value": 1_000, "address": addr}])
        child = signed([{"txid": parent["txid"], "vout": 0}],
                       [{"value": 900, "address": addr}])

        # mempool on UTXO BEFORE block 2 is written: the child must not enter the same block
        master_state.MEMPOOL.clear()
        master_state.MEMPOOL[parent["txid"]] = dict(parent)
        master_state.MEMPOOL[child["txid"]] = dict(child)
        included, _fee = mempool.for_block(mempool.app_mempool(), app_cfg)(
            chain.utxo_view(edir), 2, 0)
        check("H1: the mempool does not include the child in the same block",
              len(included) == 1 and included[0]["txid"] == parent["txid"],
              [t["txid"][:8] for t in included])
        check("H1: the child stayed in the mempool",
              child["txid"] in master_state.MEMPOOL, sorted(master_state.MEMPOOL))
        master_state.MEMPOOL.clear()

        cb2 = chain.make_coinbase(2, addr, chain.COINBASE_VALUE + 100)
        p2 = block(2, 72, h1, [cb2, parent, child])
        vb = chain.verify_block(edir, p2)
        vc = chain.verify_chain(edir, "Cu")
        check("H1: a parent -> child block passes verify_block", vb["ok"],
              vb["problems"][:2])
        check("H1: and verify_chain agrees with it", vc["ok"], vc["problems"][:2])

        # ---------- L1: empty transfer and duplicate txids ----------
        empty = {"type": "transfer", "forkid": chain.forkid(edir),
                 "inputs": [], "outputs": []}
        empty["txid"] = chain.txid_of(empty)
        p3 = block(3, 73, chain.read_block(p2)[0]["block_id"],
                   [chain.make_coinbase(3, addr, chain.COINBASE_VALUE), empty])
        v3 = chain.verify_block(edir, p3)
        check("L1: an empty transfer is rejected",
              (not v3["ok"]) and reasons.has_code(v3["problems"], reasons.TX_SHAPE),
              v3["problems"][:2])
        os.remove(p3)

        dupe = dict(empty, type="transfer")
        p4 = block(3, 74, chain.read_block(p2)[0]["block_id"],
                   [chain.make_coinbase(3, addr, chain.COINBASE_VALUE),
                    dict(dupe), dict(dupe)])
        v4 = chain.verify_block(edir, p4)
        check("L1: a duplicate txid in a block is rejected",
              reasons.has_code(v4["problems"], reasons.BLOCK_DUP_TX), v4["problems"][:2])
        os.remove(p4)

        # ---------- L2: extra profile keys ----------
        check("L2: an extra key in the profile is a mismatch",
              bool(chain.consensus.profile_mismatch(
                  dict(chain.consensus.CP2K_PROFILE, mpi_ranks=8))))
        check("L2: exactly the profile matches",
              not chain.consensus.profile_mismatch(
                  dict(chain.consensus.CP2K_PROFILE)))

        # ---------- L3: CP2K build ----------
        # The build is a reproducibility label, not a gate: a block with another
        # build is written, read and does not break the chain. Numbers are verified
        # by recomputation on peer acceptance (see audit4_tests).
        p5 = block(3, 75, chain.read_block(p2)[0]["block_id"],
                   [chain.make_coinbase(3, addr, chain.COINBASE_VALUE)],
                   build="gcc -O0")
        check("L3: reading a block does not depend on the build",
              chain.verify_block(edir, p5)["ok"],
              chain.verify_block(edir, p5)["problems"][:2])
        h5, _d5, _t5, _n5 = chain.read_block(p5)
        check("L3: the build is part of block_id (byte reproducibility)",
              chain.block_id_of(dict(h5, cp2k_build="other")) != h5["block_id"])
        vc5 = chain.verify_chain(edir, "Cu")
        check("L3: the build is not pinned to the chain",
              vc5["ok"], vc5["problems"][:2])
        os.remove(p5)
        p6 = block(3, 76, chain.read_block(p2)[0]["block_id"],
                   [chain.make_coinbase(3, addr, chain.COINBASE_VALUE)],
                   build="")
        check("L3: an empty build (\"build not specified\") is allowed",
              chain.verify_block(edir, p6)["ok"])
        os.remove(p6)

        # ---------- M1: vout=null ----------
        bad_tx = {"type": "transfer",
                  "inputs": [{"txid": "ab" * 32, "vout": None}],
                  "outputs": [{"value": 1, "address": addr}]}
        bad_tx["txid"] = chain.txid_of(bad_tx)
        p7 = block(3, 77, chain.read_block(p2)[0]["block_id"],
                   [chain.make_coinbase(3, addr, chain.COINBASE_VALUE), bad_tx])
        try:
            vc1 = chain.verify_chain(edir, "Cu")
            raised = False
        except Exception as e:  # noqa: BLE001
            vc1, raised = {"problems": [str(e)]}, True
        check("M1: verify_chain does not crash on vout=null",
              not raised, vc1["problems"][:2])
        check("M1: the problem is in the list",
              any("malformed" in p or "unknown" in p
                  for p in vc1["problems"]), vc1["problems"][:3])
        os.remove(p7)

        # ---------- I2: a giant amount ----------
        huge = chain.make_coinbase(3, addr, 10 ** 30)
        p8 = block(3, 78, chain.read_block(p2)[0]["block_id"], [huge])
        try:
            v8 = chain.verify_block(edir, p8)
            raised = False
        except Exception as e:  # noqa: BLE001
            v8, raised = {"problems": [str(e)]}, True
        check("I2: the amount 10^30 is rejected without an exception",
              (not raised) and (not v8["ok"])
              and reasons.has_code(v8["problems"], reasons.BLOCK_COINBASE), v8["problems"][:2])
        os.remove(p8)

        # ---------- L5: admin on a non-empty chain ----------
        try:
            r = admin_routes.admin_chain(False)
            keys = set((r.get("blocks") or [{}])[0])
            ok = "system" in keys
        except Exception as e:  # noqa: BLE001
            ok, keys = False, [f"{type(e).__name__}: {e}"]
        check("L5: /admin/chain works on a non-empty chain", ok, keys)

        # ---------- L4: quota dictionaries do not grow ----------
        reset_quota()
        now = time.time()
        with master_state.ready_lock:
            quota.hits["normal:old"] = [now - 7200]
            quota.ip_hits["10.9.9.9"] = [now - 7200]
        quota_ok("fresh", "normal")
        with master_state.ready_lock:
            stale_worker = "normal:old" in quota.hits
            stale_ip = "10.9.9.9" in quota.ip_hits
        check("L4: expired quota windows are removed",
              not stale_worker and not stale_ip, (stale_worker, stale_ip))
        reset_quota()

        # ---------- I1: index parity ----------
        chain_index.rebuild_utxo(edir)
        conn = sqlite3.connect(chain_index.db_path(edir))
        with conn:
            conn.execute("UPDATE utxo SET value=999999999")
        conn.close()
        par = chain_index.assert_parity(edir)
        check("I1: an index.db edit is noticed", not par["ok"], par)
        check("I1: the index is rebuilt from files", par.get("rebuilt") is True)
        check("I1: after the rebuild balances match the files",
              chain.utxo_set(edir) == chain.utxo_set_files(edir))
    finally:
        app_cfg["output_dir"] = saved_dir
        master_state.MEMPOOL.clear()
        reset_quota()
        shutil.rmtree(tmp, ignore_errors=True)


def audit8_tests():
    print("\n--- 52. Audit 8: block limits, verify_chain, parity, quotas ---")
    import hashlib
    import sqlite3

    from dftnet.chain import index as chain_index
    from dftnet.core import netpolicy

    tmp = tempfile.mkdtemp(prefix="audit8_")
    saved_dir = app_cfg.get("output_dir")
    saved_results = app_cfg["results_root"]
    app_cfg["output_dir"] = tmp
    try:
        seed = os.urandom(32)
        pub = crypto.public_key_from_seed(seed)
        addr = v2_addr(seed)

        def edir_of(name):
            d = os.path.join(tmp, name)
            os.makedirs(d, exist_ok=True)
            return d

        def wfn(d, seq):
            p = os.path.join(d, f"w{seq}.wfn")
            with open(p, "wb") as f:
                f.write(b"A8" + bytes([seq]) * 1200)
            return chain.store_blob(d, p)[0]

        def block(d, seq, nonce, prev, txs):
            hdr = {"prev_id": prev, "nonce": nonce, "n_atoms": 2,
                   "dim": chain.consensus.dim_for_height(seq - 1),
                   "atom_diameter": 2.56, "system": "Cu",
                   "composition": {"Cu": 1}}
            sha = wfn(d, seq)
            return chain.write_block(
                d, "Cu", 2, sha, "blobs/" + sha + ".wfn", txs,
                cp2k_version="2024.3", cp2k_build="",
                cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                dft={"energy_ev": -1.0,
                     "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                     "geometry": chain.expected_geometry(hdr).tolist(),
                     "species": ["Cu", "Cu"]},
                nonce=nonce, atom_diameter=2.56, composition={"Cu": 1})

        def signed(inputs, outputs, path):
            tx = chain.make_transfer(inputs, outputs,
                                     forkid=chain.forkid(path))
            tid = chain.txid_of(tx)
            for i in tx["inputs"]:
                i["public_key"] = pub.hex()
                i["signature"] = crypto.sign(seed, bytes.fromhex(tid)).hex()
                tx["pq"] = [pq_entry(seed, tid)]
            tx["txid"] = chain.txid_of(tx)
            return tx

        # ---------- H1: block limits are consistent ----------
        check("H1: MAX_BLOCK_ENTRIES is derived from MAX_TXS_PER_BLOCK",
              chain.MAX_BLOCK_ENTRIES == chain.MAX_TXS_PER_BLOCK + 3,
              (chain.MAX_BLOCK_ENTRIES, chain.MAX_TXS_PER_BLOCK))

        d1 = edir_of("Cu")
        cb1 = chain.make_coinbase_outputs(
            1, [{"value": chain.COINBASE_VALUE // 100, "address": addr}
                for _ in range(64)])
        p1 = block(d1, 1, 101, chain.ZERO_HASH, [cb1])
        h1 = chain.read_block(p1)[0]["block_id"]
        txs = []
        for vout in range(64):
            txs.append(signed([{"txid": chain.txid_of(cb1), "vout": vout}],
                              [{"value": 1_000, "address": addr}], d1))
        cb2 = chain.make_coinbase(2, addr, chain.COINBASE_VALUE + 64 * 1000)
        p2 = block(d1, 2, 102, h1, [cb2] + txs)
        v2 = chain.verify_block(d1, p2)
        check("H1: a block with 64 transfers is readable and valid", v2["ok"],
              v2["problems"][:2])
        check("H1: and verify_chain agrees",
              chain.verify_chain(d1, "Cu")["ok"])

        # ---------- L1: the fee of a dirty tx does not inflate the coinbase ----------
        d2 = edir_of("Ag")
        cb = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
        pb = block(d2, 1, 111, chain.ZERO_HASH, [cb])
        hb = chain.read_block(pb)[0]["block_id"]
        dirty = signed([{"txid": chain.txid_of(cb), "vout": 0}],
                       [{"value": 1_000, "address": addr}], d2)
        dirty["inputs"][0]["signature"] = "00" * 64      # broken signature
        dirty["txid"] = chain.txid_of(dirty)             # txid without signatures
        cb_big = chain.make_coinbase(2, addr, chain.COINBASE_VALUE + 1_001)
        p_big = block(d2, 2, 112, hb, [cb_big, dirty])
        v_big = chain.verify_block(d2, p_big)
        check("L1: the fee of a tx with a broken signature does not enter the coinbase cap",
              any("coinbase" in p for p in v_big["problems"]),
              v_big["problems"][:3])
        os.remove(p_big)

        # ---------- L2: quarantine is cleaned ----------
        q = os.path.join(tmp, "quarantine", "20200101")
        os.makedirs(q, exist_ok=True)
        old = time.time() - (main.QUARANTINE_TTL_DAYS + 1) * 86400
        os.utime(q, (old, old))
        check("L2: old quarantine is deleted",
              blocks.quarantine_sweep(app_cfg, main.QUARANTINE_TTL_DAYS) >= 1 and not os.path.exists(q))

        # ---------- M1: a non-hex txid does not crash verify_chain ----------
        d3 = edir_of("Fe")
        cb3 = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
        block(d3, 1, 121, chain.ZERO_HASH, [cb3])
        bad = {"type": "transfer", "inputs": [],
               "outputs": [{"value": 1, "address": addr}], "txid": "zz"}
        p_bad = block(
            d3, 2, 122,
            chain.read_block(chain.list_blocks(d3)[0]["path"])[0]["block_id"],
            [chain.make_coinbase(2, addr, chain.COINBASE_VALUE), bad])
        # write_block recomputes txid, so the "corruption" goes into the zip itself
        import json as _json
        import zipfile
        with zipfile.ZipFile(p_bad) as z:
            items = {n: z.read(n) for n in z.namelist()}
        for name in items:
            if name.startswith("tx-") and b"coinbase" not in items[name]:
                items[name] = _json.dumps({"type": "transfer", "txid": "zz",
                                           "inputs": [],
                                           "outputs": [{"value": 1,
                                                        "address": addr}]}
                                          ).encode("utf-8")
        with zipfile.ZipFile(p_bad, "w") as z:
            for name, data in items.items():
                z.writestr(name, data)
        try:
            vc = chain.verify_chain(d3, "Fe")
            raised = False
        except Exception as e:  # noqa: BLE001
            vc, raised = {"problems": [str(e)]}, True
        check("M1: verify_chain does not crash on a non-hex txid", not raised,
              vc["problems"][:2])
        check("M1: the problem is in the list",
              any("tx_root" in p or "txid" in p for p in vc["problems"]),
              vc["problems"][:3])

        # ---------- M2: parity by set ----------
        chain_index.rebuild_utxo(d1)
        conn = sqlite3.connect(chain_index.db_path(d1))
        with conn:
            conn.execute("UPDATE utxo SET address=?", ("0" * 64,))
        conn.close()
        par = chain_index.assert_parity(d1)
        check("M2: an address substitution is noticed", not par["ok"], par)
        check("M2: the index is rebuilt", par.get("rebuilt") is True)
        check("M2: after the rebuild the sets match",
              chain.utxo_set(d1) == chain.utxo_set_files(d1))

        # ---------- M3: /submit-state budgets ----------
        saved_q = (limits.state_quota_bytes_hour, limits.state_quota_per_ip_hour,
                   limits.state_quota_total_hour)
        try:
            state_q.hits.clear()
            state_q.ip_hits.clear()
            state_q.total.clear()
            limits.state_quota_bytes_hour = 10 ** 9
            limits.state_quota_per_ip_hour = 100
            limits.state_quota_total_hour = 10 ** 9
            check("M3: the per-IP quota works",
                  sq_ok("w1", 60, ip="10.0.0.1")
                  and not sq_ok("w2", 60, ip="10.0.0.1"))
            check("M3: another IP is not affected",
                  sq_ok("w3", 60, ip="10.0.0.2"))
            state_q.hits.clear()
            state_q.ip_hits.clear()
            state_q.total.clear()
            limits.state_quota_per_ip_hour = 10 ** 9
            limits.state_quota_total_hour = 100
            check("M3: the node budget works",
                  sq_ok("w4", 60)
                  and not sq_ok("w5", 60))
        finally:
            (limits.state_quota_bytes_hour, limits.state_quota_per_ip_hour,
             limits.state_quota_total_hour) = saved_q
            state_q.hits.clear()
            state_q.ip_hits.clear()
            state_q.total.clear()

        d = state_files.incoming_dir(app_cfg["output_dir"])
        fresh = os.path.join(d, "fresh.wfn")
        with open(fresh, "wb") as f:
            f.write(b"x" * 1000)
        incoming_trim(max_bytes=1)
        check("M3: a fresh upload is not evicted", os.path.exists(fresh))
        os.remove(fresh)

        # ---------- M4: address policy ----------
        check("M4: http with a port is allowed", netpolicy.url_allowed("http://10.0.0.5:8000"))
        check("M4: LAN is allowed", netpolicy.url_allowed("http://192.168.1.10:8443"))
        check("M4: cloud metadata is forbidden",
              not netpolicy.url_allowed("http://169.254.169.254/latest"))
        check("M4: file:// is forbidden", not netpolicy.url_allowed("file:///etc/passwd"))
        check("M4: ftp:// is forbidden", not netpolicy.url_allowed("ftp://host/x"))
        check("M4: userinfo is forbidden", not netpolicy.url_allowed("http://u:p@host:80"))

        app_cfg["results_root"] = tmp
        app_cfg["peers"] = ["http://127.0.0.1:8000"]
        old_get, old_master = peer_http.get, peer_http.is_master

        class _R:
            status_code = 200

            @staticmethod
            def json():
                return {"peers": ["http://10.1.2.3:8000",
                                  "http://169.254.169.254:80"]}

        peer_http.get = lambda *a, **k: _R()
        peer_http.is_master = lambda u, **k: False
        try:
            added = peer_loop.gossip_peers()
        finally:
            peer_http.get, peer_http.is_master = old_get, old_master
        with open(gossip.candidates_file(app_cfg["results_root"]), encoding="utf-8") as f:
            file_cands = json.load(f)
        check("M4: an unconfirmed address does not become an active peer",
              app_cfg["peers"] == ["http://127.0.0.1:8000"] and added == [],
              (app_cfg["peers"], added))
        check("M4: it remains a candidate",
              "http://10.1.2.3:8000" in file_cands, file_cands)
        check("M4: link-local/metadata are rejected by netpolicy",
              "http://169.254.169.254:80" not in file_cands, file_cands)

        # a confirmed master (valid /secure/hello) is added by itself
        peer_http.get = lambda *a, **k: _R()
        peer_http.is_master = lambda u, **k: True
        app_cfg["peers_file"] = os.path.join(tmp, "peers.json")
        try:
            added2 = peer_loop.gossip_peers()
        finally:
            peer_http.get, peer_http.is_master = old_get, old_master
        check("M4: a confirmed master is added to active peers",
              added2 == ["http://10.1.2.3:8000"]
              and set(app_cfg["peers"]) == {"http://127.0.0.1:8000",
                                                "http://10.1.2.3:8000"},
              (added2, app_cfg["peers"]))

        # ---------- L3: diameter "0.000" is not replaced ----------
        try:
            chain.expected_geometry({"prev_id": chain.ZERO_HASH, "nonce": 1,
                                     "n_atoms": 2, "dim": 3,
                                     "atom_diameter": "0.000",
                                     "composition": {"Cu": 1}})
            raised = False
        except ValueError:
            raised = True
        check("L3: diameter \"0.000\" is not replaced by 2.0", raised)

        # ---------- I1: geometry golden vector ----------
        # GEOM_VERSION 5: grown clusters with jittered bond lengths, so the
        # vectors differ from both the scattered v3 and the symmetric v4.
        golden = {
            42: "b8ce81edd66284643e447af0fc69e947bac903c1b8d702909f2df9386179e061",
            123456789: "12c98173d574c2f9a18f971079fe5478dcdcecec42c2b6eba7947b99b948a771",
        }
        for seed_val, expect in golden.items():
            coords = structure_generator.generate_for_seed(
                seed_val, 2, 3, {"atom_diameter": 2.56,
                                 "composition": {"Cu": 1}})
            got = hashlib.sha256(
                np.asarray(coords, dtype=np.float64).tobytes()).hexdigest()
            check(f"I1: golden geometry seed={seed_val} unchanged",
                  got == expect, got)

        # ---------- I4: a homonuclear trimer is scalene (GEOM_VERSION 5) ----------
        # Exact covalent lengths made every Cu3 a perfect equilateral triangle:
        # maximum symmetry, a degenerate open-shell level, a -0.034 eV alpha gap
        # and 100-200 OT steps. The generator splits the two bonds to the third
        # atom by >= 3 %, so the degeneracy is lifted and the SCF converges.
        cu_cfg = {"atom_diameter": 2.56, "composition": {"Cu": 1}}
        ratios, bonds = [], []
        for s in range(1, 11):
            pts = structure_generator.generate_for_seed(s, 3, 3, cu_cfg)
            ds = sorted(float(np.linalg.norm(pts[i] - pts[j]))
                        for i in range(3) for j in range(i + 1, 3))
            ratios.append(ds[2] / ds[0])
            bonds.extend(ds)
        check("I4: every Cu3 triangle is scalene (symmetry broken)",
              min(ratios) >= 1.02, [round(r, 3) for r in ratios])
        check("I4: the split stays inside a physical Cu-Cu bond range",
              2.3 < min(bonds) and max(bonds) < 3.0,
              (round(min(bonds), 3), round(max(bonds), 3)))

        # ---------- I2: coordinates are canonicalised to 1e-3 (truncation) ----------
        c5 = structure_generator.generate_for_seed(
            42, 5, 3, {"atom_diameter": 2.56, "composition": {"Cu": 1}})
        scaled = np.asarray(c5) * 1000.0
        check("I2: all coordinates are multiples of 0.001",
              bool(np.all(np.abs(scaled - np.round(scaled)) < 1e-9)),
              scaled[:3])
        c5b = structure_generator.generate_for_seed(
            42, 5, 3, {"atom_diameter": 2.56, "composition": {"Cu": 1}})
        check("I2: repeated generation is bit-for-bit",
              np.asarray(c5).tobytes() == np.asarray(c5b).tobytes())
        check("I2: truncation, not rounding",
              structure_generator.canonical_coordinate(2.5689) == 2.568
              and structure_generator.canonical_coordinate(-2.5689) == -2.568
              and structure_generator.canonical_coordinate(2.5) == 2.5,
              (structure_generator.canonical_coordinate(2.5689),
               structure_generator.canonical_coordinate(-2.5689)))
        # ---------- I3: growth is the protocol rule (GEOM_VERSION 5) ----------
        from dftnet.protocol.geometry import expected_geometry
        al_cfg = {"atom_diameter": 1.8, "composition": {"Al": 2, "O": 3}}
        for n_at in (5, 10):
            pts = structure_generator.generate_for_seed(20261203, n_at, 3, al_cfg)
            spec = structure_generator.assign_species(n_at, al_cfg, seed=20261203)
            mult = n_at // 5
            counts = {s: spec.count(s) for s in set(spec)}
            check(f"I3: n={n_at} keeps the formula",
                  counts == {"Al": 2 * mult, "O": 3 * mult}, counts)
            dists = [float(np.linalg.norm(pts[i] - pts[j]))
                     for i in range(n_at) for j in range(i + 1, n_at)]
            check(f"I3: n={n_at} has no contact below the physical minimum",
                  min(dists) >= 1.0, min(dists))
            alo = [float(np.linalg.norm(pts[i] - pts[j]))
                   for i in range(n_at) for j in range(i + 1, n_at)
                   if {spec[i], spec[j]} == {"Al", "O"}]
            check(f"I3: n={n_at} has Al-O bonds at the covalent distance",
                  min(alo) < 2.0, min(alo))
        for dim in (3, 2):
            gpts = structure_generator.generate_for_seed(20261203, 5, dim, al_cfg)
            gspec = structure_generator.assign_species(5, al_cfg, seed=20261203)
            bonds = [sum(1 for j in range(5)
                         if i != j and {gspec[i], gspec[j]} == {"Al", "O"}
                         and float(np.linalg.norm(gpts[i] - gpts[j])) < 2.2)
                     for i in range(5)]
            check(f"I3: dim={dim} gives Al at least two O neighbours",
                  all(bonds[i] >= 2 for i in range(5) if gspec[i] == "Al"),
                  (gspec, bonds))
            check(f"I3: dim={dim} gives every O an Al neighbour",
                  all(bonds[i] >= 1 for i in range(5) if gspec[i] == "O"),
                  (gspec, bonds))
            if dim == 2:
                check("I3: a 2D cluster is flat",
                      len(set(np.round(gpts[:, 2], 6))) == 1)
        header = {"prev_id": "ab" * 32, "nonce": 7, "n_atoms": 5, "dim": 3,
                  "atom_diameter": "1.800", "composition": {"Al": 2, "O": 3}}
        check("I3: expected_geometry is the same growth",
              np.array_equal(
                  expected_geometry(header),
                  structure_generator.generate_for_seed(
                      chain.geometry_seed("ab" * 32, 7), 5, 3, al_cfg)))
    finally:
        app_cfg["output_dir"] = saved_dir
        app_cfg["results_root"] = saved_results
        app_cfg["peers"] = []
        shutil.rmtree(tmp, ignore_errors=True)


def worker_multi_master_tests():
    print("\n--- 53. Worker: any master, basis from the catalogue ---")
    import threading

    # ---------- basis by element ----------
    check("basis: every catalogue element has a basis",
          all(d.get("basis") for d in cp2k_runner.ELEMENT_DEFAULTS.values()),
          [(s, d.get("basis")) for s, d in cp2k_runner.ELEMENT_DEFAULTS.items()])
    saved = dict(cp2k_runner.BASIS_BY_ELEMENT)
    try:
        cp2k_runner.BASIS_BY_ELEMENT["Cu"] = "SZV-MOLOPT-SR-GTH"
        block = cp2k_runner.build_kinds_block(["Cu", "O"])
        check("basis: &KIND takes the element basis", "SZV-MOLOPT-SR-GTH" in block)
        check("basis: an element outside the catalogue uses DEFAULT_BASIS",
              "DZVP-MOLOPT-SR-GTH" in block and block.count("BASIS_SET") == 2,
              block[:120].replace("\n", " "))
    finally:
        cp2k_runner.BASIS_BY_ELEMENT.clear()
        cp2k_runner.BASIS_BY_ELEMENT.update(saved)

    # ---------- master rotation at task issuance ----------
    class _Resp:
        def __init__(self, status, payload=None):
            self.status_code = status
            self._p = payload or {}

        def json(self):
            return self._p

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    task = {"struct_id": "n2_d3_0001", "n_atoms": 2, "dim": 3, "cfg": {}}

    def fake_get(url, params=None, timeout=None):
        if url.startswith("http://m2"):
            return _Resp(200, {"status": "ok", "task": task})
        return _Resp(200, {"status": "empty"})

    old_http, old_reg = worker.client._http, worker.client._register_once
    worker.client._http = lambda: types.SimpleNamespace(get=fake_get, post=lambda *a, **k: None)
    worker.client._register_once = lambda url, n, p, pub, w: {
        "worker_id": "w" + url.rsplit("//", 1)[-1][:2], "session": "s"}
    try:
        sessions, lock = {}, threading.Lock()
        url, rec, got, statuses = worker._fetch_task(
            ["http://m1:8000", "http://m2:8000"], "name", "a" * 64, "b" * 64,
            None, sessions, lock, logging.getLogger("mm"))
    finally:
        worker.client._http, worker.client._register_once = old_http, old_reg
    check("worker: takes a task from the second master if the first is empty",
          url == "http://m2:8000" and got is task, (url, statuses))
    check("worker: sessions are opened with both masters",
          set(sessions) == {"http://m1:8000", "http://m2:8000"}, sessions)
    check("worker: the empty first master is recorded in statuses",
          any("http://m1:8000" in s for s in statuses), statuses)

    # all empty -> no task, but the masters were polled
    worker.client._http = lambda: types.SimpleNamespace(
        get=lambda url, params=None, timeout=None: _Resp(200, {"status": "empty"}),
        post=lambda *a, **k: None)
    worker.client._register_once = lambda url, n, p, pub, w: {
        "worker_id": "w", "session": "s"}
    try:
        sessions = {}
        url2, rec2, task2, statuses2 = worker._fetch_task(
            ["http://m1:8000", "http://m2:8000"], "name", "a" * 64, "b" * 64,
            None, sessions, threading.Lock(), logging.getLogger("mm"))
    finally:
        worker.client._http, worker.client._register_once = old_http, old_reg
    check("worker: if no master has tasks, returns None and statuses",
          url2 is None and task2 is None and len(statuses2) == 2, statuses2)


def elements_catalog_tests():
    print("\n--- 36. Element catalogue (src/elements.json) ---")
    el = cp2k_runner.ELEMENTS.get("elements") or {}
    check("the catalogue has Au, Ag, Cu, Fe, Al",
          set(el) >= {"Au", "Ag", "Cu", "Fe", "Al"}, sorted(el))
    for sym, d in el.items():
        check(f"{sym}: catalogue potential = CP2K potential",
              cp2k_runner.PSEUDOPOTENTIALS.get(sym) == d.get("pseudopotential"),
              (cp2k_runner.PSEUDOPOTENTIALS.get(sym), d.get("pseudopotential")))
        check(f"{sym}: valence from the potential name",
              cp2k_runner.valence_electrons(d.get("pseudopotential", ""))
              == d.get("valence"),
              (cp2k_runner.valence_electrons(d.get("pseudopotential", "")),
               d.get("valence")))
        dt = float(d.get("atom_diameter") or 0)
        # Metals use the metallic bond length (2.4-4.6 A for K), non-metals
        # twice the covalent radius (H2: 0.62 A): from below the consensus physical
        # minimum holds, from above a reasonable cluster bound.
        check(f"{sym}: diameter not below the physical minimum",
              dt >= chain.consensus.MIN_DIAMETER_ANG, dt)
        check(f"{sym}: diameter not above 5 A", dt <= 5.0, dt)
    check("the catalogue basis goes into CP2K",
          cp2k_runner.DEFAULT_BASIS == (cp2k_runner.ELEMENTS.get("basis") or ""),
          cp2k_runner.DEFAULT_BASIS)
    check("composite elements are not lost (O for Al2O3)",
          "O" in cp2k_runner.PSEUDOPOTENTIALS)
    check("the catalogue has all elements of the potential table",
          set(el) == set(cp2k_runner.PSEUDOPOTENTIALS),
          sorted(set(cp2k_runner.PSEUDOPOTENTIALS) - set(el)))
    check("every element has its own basis",
          all((d.get("basis") or "") for d in el.values()),
          [s for s, d in el.items() if not d.get("basis")])

    # Dry generation of the .inp for a composite system: both elements get a KIND,
    # a catalogue miss is visible at startup, not an hour into CP2K.
    dtmp = tempfile.mkdtemp(prefix="dryinp_")
    try:
        inp = cp2k_runner.dry_run_input(
            {"element": "al2o3", "atom_diameter": 2.86},
            {"Al": 2, "O": 3}, os.path.join(dtmp, "al2o3.inp"))
        with open(inp, encoding="utf-8") as f:
            text = f.read()
        check("dry .inp: a KIND for every system element",
              "&KIND Al" in text and "&KIND O" in text, text[:80])
        check("dry .inp: basis and potential from the catalogue",
              "BASIS_SET DZVP-MOLOPT-SR-GTH" in text
              and "POTENTIAL GTH-PBE-q6" in text)
        check("dry .inp: coordinates of the formula unit",
              text.count("\n      Al  ") + text.count("\n      O  ") == 5)
    finally:
        shutil.rmtree(dtmp, ignore_errors=True)


def state_storage_tests():
    print("\n--- 35. State: budget by n, blob compression, incoming ---")
    tmp = tempfile.mkdtemp(prefix="state_")
    saved = {k: app_cfg.get(k) for k in ("output_dir",)}
    try:
        b2 = chain.consensus.max_state_bytes(2)
        b500 = chain.consensus.max_state_bytes(500)
        check("the state budget grows with n",
              b2 == 64 * 1024 * 1024 and b500 > b2, (b2, b500))

        wfn = os.path.join(tmp, "s.wfn")
        with open(wfn, "wb") as f:
            f.write(b"CP2K-WFN" + b"\x00" * 200000)
        sha, rel = chain.store_blob(tmp, wfn)
        stored = chain.blob_path(tmp, rel)
        check("the blob is compressed on disk",
              os.path.getsize(stored) < os.path.getsize(wfn) * 0.5,
              (os.path.getsize(stored), os.path.getsize(wfn)))
        check("the blob sha is computed from uncompressed bytes",
              chain.blob_sha256(tmp, rel) == sha)
        out = os.path.join(tmp, "out.wfn")
        chain.materialize_blob(tmp, rel, out)
        with open(out, "rb") as a, open(wfn, "rb") as b:
            check("materialize returns the original bytes", a.read() == b.read())

        app_cfg.update({"output_dir": tmp})
        incoming = state_files.incoming_dir(app_cfg["output_dir"])
        dst = os.path.join(incoming, f"{sha}.wfn")
        with open(dst, "wb") as f:
            f.write(b"x")
        found = state_files.incoming_path(app_cfg["output_dir"], sha)
        passed = state_files.incoming_path(app_cfg["output_dir"],
                                           "../../etc/passwd")
        check("incoming finds the state by sha", found == dst)
        check("incoming does not accept a non-sha name", passed is None)
        old = time.time() - 7 * 3600
        os.utime(dst, (old, old))
        incoming_sweep()
        check("incoming cleans abandoned uploads", not os.path.exists(dst))
    finally:
        app_cfg.update(saved)
        shutil.rmtree(tmp, ignore_errors=True)


def reward_format_tests():
    print("\n--- 32. Block: emission split in the coinbase (master + worker) ---")
    root = tempfile.mkdtemp(prefix="ready_wb_")
    tmp = os.path.join(root, "Cu")      # the system = the chain directory name
    os.makedirs(tmp, exist_ok=True)
    saved = {k: app_cfg.get(k) for k in ("output_dir", "element", "wallet")}
    try:
        app_cfg.update({"output_dir": tmp, "element": "Cu"})
        wfn = os.path.join(root, "state.wfn")
        make_wfn(wfn)

        issued = master_geometry.issue_geometry({"n_atoms": 2, "dim": 3, "nonce": 7}, app_cfg["output_dir"], app_cfg)
        addr = bech("c")
        master_state.registered_workers["worker_x"] = {"pubkey_hash": addr, "name": "x",
                                               "sessions": []}

        class W:
            def latest_key(self):
                return {"address": addr}

            def addresses(self):
                return [addr]

        app_cfg["wallet"] = W()
        # as after POST /submit-state: the file is in incoming, the payload has the sha
        with open(wfn, "rb") as f:
            state_sha = hashlib.sha256(f.read()).hexdigest()
        incoming = state_files.incoming_dir(app_cfg["output_dir"])
        with open(os.path.join(incoming, f"{state_sha}.wfn"), "wb") as f:
            with open(wfn, "rb") as src_f:
                f.write(src_f.read())
        payload = {"state_sha256": state_sha, "geometry": issued["coords"],
                   "species": issued["species"], "worker_id": "worker_x",
                   "seed": issued["seed"]}
        verdict = {"energy_ev": -1.0,
                   "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                   "gap": 0.1, "mag": 0.0}
        task_data = {"struct_id": "wb1", "n_atoms": 2, "dim": 3,
                     "_nonce": 7, "attempts": 0}
        info = {}
        path = main._REAL_BLOCK_WRITE(task_data, payload, verdict, info=info)
        # v6: the reward no longer depends on whether the master has coins -
        # it is part of this block's emission (second coinbase output).
        check("block emission is split in the coinbase (master + worker)",
              bool(path) and info.get("emission") == chain.subsidy_for(2)
              and info.get("worker_share") == chain.coinbase_split(2)[1]
              and info.get("reward_paid") is True, info)
    finally:
        master_state.registered_workers.pop("worker_x", None)
        app_cfg.update(saved)
        shutil.rmtree(root, ignore_errors=True)


def build_tests():
    print("\n--- 28. CP2K build pins (Dockerfile/Makefile vs constants) ---")
    with open(os.path.join(PROJECT_ROOT, "Dockerfile"), encoding="utf-8") as f:
        dockerfile = f.read()
    with open(os.path.join(PROJECT_ROOT, "Makefile"), encoding="utf-8") as f:
        makefile = f.read()
    check("the CPU build is pinned in the Dockerfile",
          cp2k_runner.CP2K_BUILD_CPU in dockerfile)
    check("the GPU build is pinned in the Makefile",
          cp2k_runner.CP2K_BUILD_GPU in makefile)
    check("both builds contain a digest",
          all("@sha256:" in b for b in cp2k_runner.CP2K_BUILD_EXPECTED))
    check("an unknown build fingerprint is not skipped",
          not cp2k_runner.cp2k_build_allowed("cp2k/cp2k:2024.3_other@sha256:deadbeef"))


def rfc8032_tests():
    print("\n--- 29. Ed25519: RFC 8032 vectors and small orders ---")
    vectors = [
        ("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
         "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
         "",
         "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
         "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
        ("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
         "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
         "72",
         "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
         "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"),
        ("c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
         "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
         "af82",
         "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
         "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"),
    ]
    for i, (sk_hex, pk_hex, msg_hex, sig_hex) in enumerate(vectors, 1):
        seed = bytes.fromhex(sk_hex)
        msg = bytes.fromhex(msg_hex)
        pub = crypto.public_key_from_seed(seed)
        sig = crypto.sign(seed, msg)
        check(f"RFC 8032 vector {i}: public key", pub.hex() == pk_hex, pub.hex()[:16])
        check(f"RFC 8032 vector {i}: signature", sig.hex() == sig_hex, sig.hex()[:16])
        check(f"RFC 8032 vector {i}: verification", crypto.verify(pub, msg, sig))
        check(f"RFC 8032 vector {i}: another message is rejected",
              not crypto.verify(pub, msg + b"x", sig))

    # identity as a public key: with A=identity the equation S*B = R + h*A
    # reduces to S*B = R, so the signature passes the arithmetic - it must be
    # rejected by the small-order filter (it did not fire before).
    small = bytes([1]) + b"\x00" * 31
    S = 1
    R = crypto._encode_point(crypto._scalarmult(crypto._B, S))
    forged = R + S.to_bytes(32, "little")
    check("identity is recognised as a small-order point",
          crypto._is_small_order(small))
    check("identity as a public key: the signature does not pass",
          not crypto.verify(small, b"msg", forged))
    check("identity with any S does not pass",
          all(not crypto.verify(
                  small, b"msg",
                  crypto._encode_point(crypto._scalarmult(crypto._B, s))
                  + s.to_bytes(32, "little"))
              for s in (2, 5, 12345)))

    # non-canonical S: S + q with the same R must not pass
    seed = bytes.fromhex(vectors[0][0])
    msg = b""
    sig = crypto.sign(seed, msg)
    pub = crypto.public_key_from_seed(seed)
    S = int.from_bytes(sig[32:], "little")
    q = 2 ** 252 + 27742317777372353535851937790883648493
    if S + q < 2 ** 256:
        malleated = sig[:32] + (S + q).to_bytes(32, "little")
        check("a non-canonical S (S+q) is rejected", not crypto.verify(pub, msg, malleated))


def mempool_policy_tests():
    print("\n--- 30. Mempool: fee eviction and block selection ---")
    tmp = tempfile.mkdtemp(prefix="mempool_")
    old_dir = app_cfg.get("output_dir")
    old_max = main.MEMPOOL_MAX_TX
    old_block = chain.MAX_TXS_PER_BLOCK
    try:
        app_cfg["output_dir"] = tmp
        master_state.MEMPOOL.clear()
        main.MEMPOOL_MAX_TX = 3

        seed = os.urandom(32)
        pub = crypto.public_key_from_seed(seed)
        addr = v2_addr(seed)

        state = os.path.join(tmp, "state.wfn")
        with open(state, "wb") as f:
            f.write(b"mempool-test" * 50)
        sha, rel = chain.store_blob(tmp, state)
        coinbases = []
        for seq in range(1, 7):
            cb = chain.make_coinbase(seq, addr, chain.COINBASE_VALUE)
            chain.write_block(tmp, "Cu", 2, sha, rel, [cb],
                              dft=block_dft(tmp),
                              cp2k_version="2024.3",
                              cp2k_build=cp2k_runner.CP2K_BUILD_CPU,
                              cp2k_params=dict(chain.consensus.CP2K_PROFILE))
            coinbases.append(cb)

        def make_tx(cb, fee):
            tx = chain.make_transfer(
                [{"txid": chain.txid_of(cb), "vout": 0}],
                [{"value": chain.COINBASE_VALUE - fee, "address": addr}],
                forkid=chain.forkid(tmp))
            tid = chain.txid_of(tx)
            for i in tx["inputs"]:
                i["public_key"] = pub.hex()
                i["signature"] = crypto.sign(seed, bytes.fromhex(tid)).hex()
                tx["pq"] = [pq_entry(seed, tid)]
            tx["txid"] = chain.txid_of(tx)
            return tx

        def submit(tx):
            return chain_routes.tx_submit(TxSubmit(tx=tx))

        t100 = make_tx(coinbases[0], 100_000)
        t200 = make_tx(coinbases[1], 200_000)
        t300 = make_tx(coinbases[2], 300_000)
        # Gossip: a NEW tx is announced to the peers exactly once; a resubmitted
        # known tx returns early and must not be re-announced (no loop).
        from dftnet.master import tx_gossip
        gossiped = []
        real_publish = tx_gossip.publish
        tx_gossip.publish = lambda cfg, tx: gossiped.append(tx.get("txid")) or True
        try:
            check("a cheap tx is accepted", submit(t100).get("status") == "accepted")
            check("an accepted tx is announced to the peers",
                  t100["txid"] in gossiped, gossiped)
            announced = len(gossiped)
            check("resubmitting a known tx is accepted",
                  submit(t100).get("status") == "accepted")
            check("a known tx is not re-announced",
                  len(gossiped) == announced, gossiped)
            check("a medium tx is accepted", submit(t200).get("status") == "accepted")
            check("an expensive tx is accepted", submit(t300).get("status") == "accepted")
        finally:
            tx_gossip.publish = real_publish

        too_cheap = submit(make_tx(coinbases[3], 50_000))
        check("a full mempool does not take a tx below the minimum fee",
              too_cheap.get("status") == "rejected"
              and too_cheap.get("code") == reasons.MEMPOOL_FULL, str(too_cheap))

        t400 = make_tx(coinbases[3], 400_000)
        check("an expensive tx evicts a cheap one", submit(t400).get("status") == "accepted")
        check("the cheap (100k) tx is evicted",
              t100["txid"] not in master_state.MEMPOOL and len(master_state.MEMPOOL) == 3,
              f"in the mempool {len(master_state.MEMPOOL)}")

        low_replace = make_tx(coinbases[2], 250_000)
        r = submit(low_replace)
        check("a conflict cheaper than the existing one is rejected",
              r.get("status") == "rejected"
              and r.get("code") == reasons.REPLACE_TOO_CHEAP, str(r))
        high_replace = make_tx(coinbases[2], 350_000)
        check("a conflict more expensive than the existing one replaces it",
              submit(high_replace).get("status") == "accepted"
              and t300["txid"] not in master_state.MEMPOOL)

        # selection into a block: expensive first, transfer limit per block
        chain.MAX_TXS_PER_BLOCK = 1
        utxo = chain.utxo_set(tmp)
        included, fee = mempool.for_block(mempool.app_mempool(), app_cfg)(utxo, 7, 1)
        check("the most expensive tx entered the block", len(included) == 1
              and included[0]["txid"] == t400["txid"],
              f"included {len(included)}")
        check("D1: block selection does not remove tx from the mempool",
              len(master_state.MEMPOOL) == 3, f"remaining {len(master_state.MEMPOOL)}")
        main._mempool_commit(included)
        check("the rest stayed in the mempool for the next block",
              len(master_state.MEMPOOL) == 2, f"remaining {len(master_state.MEMPOOL)}")
        check("the block fee is computed", fee == 400_000, fee)

        # The master validates by consensus, not by the wallet's confirmations
        # policy: a valid tx must not be refused because a wallet would wait
        # longer before spending it.
        seen = {}
        real_validate = chain_routes._CTX.chain.validate_tx

        def spy(tx, chain_dir, height=None, confirmations=5, utxo=None):
            seen["confirmations"] = confirmations
            return False, ["stop after the call"]

        chain_routes._CTX.chain.validate_tx = spy
        try:
            submit(make_tx(coinbases[0], 10_000))
        finally:
            chain_routes._CTX.chain.validate_tx = real_validate
        check("the master validates with consensus confirmations (0)",
              seen.get("confirmations") == 0, seen)
    finally:
        chain.MAX_TXS_PER_BLOCK = old_block
        main.MEMPOOL_MAX_TX = old_max
        master_state.MEMPOOL.clear()
        if old_dir is not None:
            app_cfg["output_dir"] = old_dir
        shutil.rmtree(tmp, ignore_errors=True)


def peer_tests():
    print("\n--- 23. The longest chain (catch-up before mining) ---")
    import types

    tmp = tempfile.mkdtemp(prefix="catchup_")
    saved = {k: app_cfg.get(k) for k in ("output_dir", "peers", "element")}
    old_sync, old_get = sync.sync_from_peer, blobs.requests.get
    old_bad = dict(bad_peers)
    old_client = peer_loop.client
    peer_loop.client = lambda: None      # plain HTTP: the peers here are fakes
    bad_peers.clear()
    try:
        app_cfg.update({"output_dir": tmp, "peers": ["http://127.0.0.1:8000"], "element": "Cu"})
        state = {"h": 0}
        def fake_head():
            """The chain head the catch-up loop must see in this test."""
            return state["h"], "0" * 64
        blobs.requests.get = lambda *a, **k: types.SimpleNamespace(
            status_code=200, raise_for_status=lambda: None,
            json=lambda: {"element": "Cu", "height": 2})

        def good_sync(peer):
            state["h"] = 2
            return {"ok": True, "accepted": 2, "errors": []}

        sync.sync_from_peer = good_sync
        res = sync.catch_up_chain(
                busy=master_busy.app_busy(), local_head=fake_head,
                peer_heights=peer_loop.peer_heights,
                sync_from_peer=sync.sync_from_peer,
                bad_cooldown=main.BAD_PEER_COOLDOWN,
                max_rounds=main.MAX_CATCHUP_ROUNDS)
        check("catches up to the peer height",
              res["ok"] and res["height"] == 2 and res["accepted"] == 2, res)

        state["h"] = 0
        bad_peers.clear()
        sync.sync_from_peer = lambda peer, **kw: {"ok": False, "accepted": 0, "errors": ["boom"]}
        res2 = sync.catch_up_chain(
                busy=master_busy.app_busy(), local_head=fake_head,
                peer_heights=peer_loop.peer_heights,
                sync_from_peer=sync.sync_from_peer,
                bad_cooldown=main.BAD_PEER_COOLDOWN,
                max_rounds=main.MAX_CATCHUP_ROUNDS)
        check("a bad peer is excluded, work continues",
              res2["ok"] and "http://127.0.0.1:8000" in bad_peers, res2)

        check("without rounds catch-up is not successful",
              sync.catch_up_chain(
                  busy=master_busy.app_busy(), local_head=fake_head,
                  peer_heights=peer_loop.peer_heights,
                  sync_from_peer=sync.sync_from_peer,
                  bad_cooldown=main.BAD_PEER_COOLDOWN,
                  max_rounds=0)["ok"] is False)
    finally:
        sync.sync_from_peer, blobs.requests.get = old_sync, old_get
        peer_loop.client = old_client
        bad_peers.clear()
        bad_peers.update(old_bad)
        app_cfg.update(saved)
        shutil.rmtree(tmp, ignore_errors=True)


def worker_registry_tests():
    print("\n--- 21. Key registration and one task per worker ---")
    master_state.registered_workers.clear()
    master_state.worker_by_identity.clear()
    master_state.active_tasks.clear()
    master_state.pending_tasks.clear()
    master_state.paused = False

    r1 = register_worker("alpha", "hash_a", "pub_a", verified=True)
    r2 = register_worker("beta", "hash_b", "pub_b", verified=True)
    check("different keys give different workers", r1["worker_id"] != r2["worker_id"])
    r1b = register_worker("alpha", "hash_a", "pub_a", verified=True)
    check("the same key gives the same worker_id",
          r1b["worker_id"] == r1["worker_id"] and r1b["known"])
    check("registration issues a session",
          bool(r1.get("session")) and bool(r1b.get("session"))
          and r1["session"] != r1b["session"], "the old session stays alive")

    master_state.pending_tasks.append({"struct_id": "reg_0001", "task_index": 0,
                               "n_atoms": 2, "dim": 3, "attempts": 0})
    master_state.pending_tasks.append({"struct_id": "reg_0002", "task_index": 1,
                               "n_atoms": 2, "dim": 3, "attempts": 0})

    got1 = task_routes.get_task(r1["worker_id"], session=r1["session"])
    check("the first task is issued", got1.get("status") == "ok")
    busy = task_routes.get_task(r1["worker_id"], session=r1["session"])
    check("the worker does not get a second task", busy.get("status") == "busy",
          busy.get("struct_id"))
    got2 = task_routes.get_task(r2["worker_id"], session=r2["session"])
    check("another unique worker gets a task", got2.get("status") == "ok")

    # H2: worker_id is public (/queue-status), so a session is the only pass
    try:
        task_routes.get_task(r2["worker_id"], session=r1["session"])
        check("a foreign session is rejected", False)
    except Exception as e:
        check("a foreign session is rejected", getattr(e, "status_code", None) == 403, str(e))
    try:
        task_routes.get_task(r2["worker_id"])
        check("a task is not issued without a session", False)
    except Exception as e:
        check("a task is not issued without a session",
              getattr(e, "status_code", None) == 403, str(e))
    try:
        submit_routes.submit_result(TaskResult(worker_id=r2["worker_id"],
                                           struct_id="reg_0002",
                                           success=False, data={}))
        check("a result is not accepted without a session", False)
    except Exception as e:
        # a repeated attempt without a session may hit throttling (429) -
        # that is a refusal too, so 403 and 429 are accepted
        check("a result is not accepted without a session",
              getattr(e, "status_code", None) in (403, 429), str(e))

    hb = session_routes.heartbeat(r2["worker_id"], session="forged")
    check("a foreign heartbeat does not extend the lease", hb.get("status") == "unauthorized", hb)

    master_state.paused = True
    check("pause blocks issuance",
          task_routes.get_task(r1["worker_id"], session=r1["session"]).get("status") == "paused")
    master_state.paused = False

    master_state.pending_tasks.clear()
    master_state.active_tasks.clear()
    master_state.registered_workers.clear()
    master_state.worker_by_identity.clear()

    # --- registration in the HTTP layer requires a key signature ---
    try:
        worker_routes.register_worker(WorkerRegistration(name="anon"))
        check("registration without a signature is rejected", False)
    except Exception as e:
        check("registration without a signature is rejected",
              getattr(e, "status_code", None) == 403, str(e))

    try:
        worker_routes.register_worker_get()
        check("GET /register-worker is closed (410)", False)
    except Exception as e:
        check("GET /register-worker is closed (410)",
              getattr(e, "status_code", None) == 410, str(e))

    seed = b"\x11" * 32
    pub = crypto.public_key_from_seed(seed)
    addr = v2_addr(seed)
    from dftnet.protocol import pq as pq_sig
    pq_pub = pq_sig.public_from_seed(pq_sig.seed_from_ed25519(seed))
    nonce = workers.app_proof().issue()
    sig = crypto.sign(seed, b"cp2k-mace-register:" + bytes.fromhex(nonce))
    signed = worker_routes.register_worker(WorkerRegistration(
        name="signed", pubkey_hash=addr, public_key=pub.hex(),
        pq_public_key=pq_pub.hex(), nonce=nonce, signature=sig.hex()))
    check("registration with a signature is accepted",
          signed.get("status") == "ok" and bool(signed.get("session")), str(signed))
    try:
        worker_routes.register_worker(WorkerRegistration(
            name="signed", pubkey_hash=addr, public_key=pub.hex(),
            pq_public_key=pq_pub.hex(), nonce=nonce, signature=sig.hex()))
        check("a nonce replay is rejected", False)
    except Exception as e:
        check("a nonce replay is rejected",
              getattr(e, "status_code", None) == 403, str(e))

    # --- a payable address is proven with BOTH keys (hybrid registration) ---
    addr2 = crypto.address_v2_from_keys(pub, pq_pub)
    nonce = workers.app_proof().issue()
    sig = crypto.sign(seed, b"cp2k-mace-register:" + bytes.fromhex(nonce))
    try:
        worker_routes.register_worker(WorkerRegistration(
            name="hybrid", pubkey_hash=addr2, public_key=pub.hex(),
            nonce=nonce, signature=sig.hex()))
        check("a hybrid address without its PQ key is rejected", False)
    except Exception as e:
        check("a hybrid address without its PQ key is rejected",
              getattr(e, "status_code", None) == 403, str(e))
    nonce = workers.app_proof().issue()
    sig = crypto.sign(seed, b"cp2k-mace-register:" + bytes.fromhex(nonce))
    hybrid = worker_routes.register_worker(WorkerRegistration(
        name="hybrid", pubkey_hash=addr2, public_key=pub.hex(),
        pq_public_key=pq_pub.hex(), nonce=nonce, signature=sig.hex()))
    check("a hybrid address with both keys registers",
          hybrid.get("status") == "ok" and bool(hybrid.get("session")), str(hybrid))

    # --- one wallet, several workers: the node key tells them apart ---
    saved_per_addr = limits.max_workers_per_address
    master_state.registered_workers.clear()
    master_state.worker_by_identity.clear()
    master_state.active_tasks.clear()
    try:
        a = register_worker("same-1", "hash_same", "pub_same", verified=True,
                            node_id="a" * 64)
        b = register_worker("same-2", "hash_same", "pub_same", verified=True,
                            node_id="b" * 64)
        check("one wallet runs two workers when the node keys differ",
              a["worker_id"] != b["worker_id"] and not b["known"], (a, b))
        again = register_worker("same-1", "hash_same", "pub_same", verified=True,
                                node_id="a" * 64)
        check("a restart of one of them reconnects to its own record",
              again["worker_id"] == a["worker_id"] and again["known"], again)
        check("without a node key the old rule holds (one worker per wallet)",
              register_worker("plain-1", "hash_plain", "pub_plain",
                              verified=True)["worker_id"]
              == register_worker("plain-2", "hash_plain", "pub_plain",
                                 verified=True)["worker_id"])
        limits.max_workers_per_address = 2
        try:
            register_worker("same-3", "hash_same", "pub_same", verified=True,
                            node_id="c" * 64)
            check("the per-wallet worker cap is enforced", False)
        except workers.AddressLimit:
            check("the per-wallet worker cap is enforced", True)
        try:
            main._register_worker("same-3", "hash_same", "pub_same", verified=True,
                                  node_id="c" * 64)
            check("the entry point maps the cap to 429", False)
        except Exception as e:  # noqa: BLE001
            check("the entry point maps the cap to 429",
                  getattr(e, "status_code", None) == 429, str(e))
        limits.max_workers_per_address = 0
        c = register_worker("same-3", "hash_same", "pub_same", verified=True,
                            node_id="c" * 64)
        check("0 disables the per-wallet cap", c["status"] == "ok", c)
        master_state.pending_tasks.append({"struct_id": "same_1", "task_index": 0,
                                          "n_atoms": 2, "dim": 3, "attempts": 0})
        master_state.pending_tasks.append({"struct_id": "same_2", "task_index": 1,
                                          "n_atoms": 2, "dim": 3, "attempts": 0})
        g1 = task_routes.get_task(a["worker_id"], session=a["session"])
        g2 = task_routes.get_task(b["worker_id"], session=b["session"])
        s1 = (g1.get("task") or {}).get("struct_id")
        s2 = (g2.get("task") or {}).get("struct_id")
        check("both workers of one wallet get their own task",
              g1.get("status") == "ok" and g2.get("status") == "ok"
              and s1 and s2 and s1 != s2, (s1, s2))
    finally:
        limits.max_workers_per_address = saved_per_addr
        master_state.registered_workers.clear()
        master_state.worker_by_identity.clear()
        master_state.active_tasks.clear()
        master_state.pending_tasks.clear()

    # --- the worker count cap ---
    saved_cap = limits.max_registered_workers
    master_state.registered_workers.clear()
    master_state.worker_by_identity.clear()
    try:
        limits.max_registered_workers = 2
        r1 = register_worker("c1", "cap_a", "p1", verified=True)
        r2 = register_worker("c2", "cap_b", "p2", verified=True)
        # Both are busy with tasks - nobody to evict: the third gets 503.
        master_state.active_tasks.clear()
        master_state.active_tasks["s1"] = {"worker_id": r1["worker_id"], "task": {},
                                   "time_sent": 0}
        master_state.active_tasks["s2"] = {"worker_id": r2["worker_id"], "task": {},
                                   "time_sent": 0}
        try:
            register_worker("c3", "cap_c", "p3", verified=True)
            check("the worker cap is enforced", False)
        except workers.Overloaded:
            check("the worker cap is enforced", True)
        # The HTTP layer maps the refusal to 503; that mapping lives in the
        # entry point, so it is checked through it.
        try:
            main._register_worker("c4", "cap_d", "p4", verified=True)
            check("the entry point maps overflow to 503", False)
        except Exception as e:  # noqa: BLE001
            check("the entry point maps overflow to 503",
                  getattr(e, "status_code", None) == 503, str(e))
        check("on refusal the old workers are intact", len(master_state.registered_workers) == 2)
        # Audit-12, M-01: idle keyed workers are evicted, 503 is not forever.
        master_state.active_tasks.clear()
        r3 = register_worker("c3", "cap_c", "p3", verified=True)
        check("keyed-idle workers are evicted on overflow",
              r3.get("status") == "ok" and len(master_state.registered_workers) == 2,
              (r3.get("status"), len(master_state.registered_workers)))
    finally:
        limits.max_registered_workers = saved_cap
        master_state.registered_workers.clear()
        master_state.worker_by_identity.clear()

    # --- the per-IP registration limit ---
    workers.app_workers(master_state).reset_reg_rate()
    taken = sum(1 for _ in range(limits.reg_limit_per_ip) if workers.app_workers(master_state).reg_rate_ok("10.0.0.1"))
    check("the per-IP registration limit",
          taken == limits.reg_limit_per_ip
          and not workers.app_workers(master_state).reg_rate_ok("10.0.0.1")
          and workers.app_workers(master_state).reg_rate_ok("10.0.0.2"),
          f"taken {taken} of {limits.reg_limit_per_ip}")
    workers.app_workers(master_state).reset_reg_rate()


def audit18_tests():
    print("\n--- 47. Audit 18: a worker refusal - whose fault ---")
    tmp = tempfile.mkdtemp(prefix="audit18_")
    saved = {k: app_cfg.get(k)
             for k in ("output_dir", "element", "failed_ids_file")}
    try:
        app_cfg.update({"output_dir": tmp, "element": "Cu",
                            "failed_ids_file": os.path.join(tmp, "failed.txt")})
        master_state.pending_tasks.clear()
        master_state.active_tasks.clear()
        master_state.failed_tasks.clear()
        master_state.registered_workers.clear()
        master_state.worker_by_identity.clear()

        # 1) A soft refusal (OOM/SIGKILL) does not burn the task attempt budget
        t = {"struct_id": "S1", "task_index": 0, "n_atoms": 2, "dim": 3,
             "attempts": 0}
        tasks.app_policy().requeue_or_fail(t, "worker failure (system): rc=-9",
                              count_attempt=False)
        check("audit18: a soft refusal does not increase attempts", t["attempts"] == 0)
        check("audit18: a soft refusal goes to its own counter",
              t.get("soft_failures") == 1)
        check("audit18: a soft refusal returns the task to the queue",
              any(x is t for x in master_state.pending_tasks))
        check("audit18: a repeat immediately gets a new nonce",
              isinstance(t.get("nonce"), int))

        # 2) Soft refusal cap: beyond it this is a normal attempt
        for _ in range(main.MAX_SOFT_ATTEMPTS + 2):
            if t["attempts"]:
                break
            tasks.app_policy().requeue_or_fail(t, "system", count_attempt=False)
        check("audit18: after the cap a soft refusal is penalised",
              t["attempts"] == 1 and t["soft_failures"] == main.MAX_SOFT_ATTEMPTS)

        # 3) A task repeat gives another geometry (not the same calculation)
        t2 = {"struct_id": "G1", "task_index": 0, "n_atoms": 2, "dim": 3,
              "attempts": 0}
        g1 = master_geometry.issue_geometry(
            t2, app_cfg["output_dir"], app_cfg)
        tasks.app_policy().requeue_or_fail(t2, "repeat test", count_attempt=True)
        g2 = master_geometry.issue_geometry(
            t2, app_cfg["output_dir"], app_cfg)
        check("audit18: a repeat issues another geometry",
              g2["nonce"] == t2["nonce"] and g2["nonce"] != g1["nonce"]
              and g1["seed"] != g2["seed"])

        # 4) /submit-result: reason_kind decides whether to penalise the task
        reg = register_worker("a18", "hash_a18", None, verified=True)
        wid, sess = reg["worker_id"], reg["session"]

        counter = [0]

        def _submit(kind):
            counter[0] += 1
            master_state.pending_tasks.clear()
            task = {"struct_id": "F%d" % counter[0], "task_index": 0,
                    "n_atoms": 2, "dim": 3, "attempts": 0}
            master_state.pending_tasks.append(task)
            task_routes.get_task(wid, session=sess)
            data = {"error": True, "message": "boom"}
            if kind is not None:
                data["reason_kind"] = kind
            submit_routes.submit_result(TaskResult(
                worker_id=wid, session=sess, struct_id=task["struct_id"],
                success=False, data=data))
            return task

        sys_task = _submit("system")
        check("audit18: system through /submit-result is not penalised",
              sys_task["attempts"] == 0 and sys_task.get("soft_failures") == 1
              and any(x is sys_task for x in master_state.pending_tasks))
        cp2k_task = _submit("cp2k")
        check("audit18: cp2k through /submit-result is penalised",
              cp2k_task["attempts"] == 1)
        old_task = _submit(None)
        check("audit18: an old worker without reason_kind is penalised",
              old_task["attempts"] == 1)
        fake_task = _submit("make me whitelisted")
        check("audit18: an unknown reason_kind does not exempt from an attempt",
              fake_task["attempts"] == 1)

        # 5) Classification on the worker side
        check("audit18: OOM (rc<0, not CP2K) is a machine failure",
              worker._failure_kind({"rc": -9, "is_cp2k_error": False}) == "system")
        check("audit18: an internal CP2K error is the calculation fault",
              worker._failure_kind({"rc": 3, "is_cp2k_error": True}) == "cp2k")
        check("audit18: an SCF divergence is the calculation fault",
              worker._failure_kind({"rc": -1, "is_cp2k_error": True}) == "cp2k")
        check("audit18: a timeout is a machine failure",
              worker._failure_kind({"rc": -1, "is_cp2k_error": True,
                                    "timeout": True}) == "system")
        check("audit18: a non-numeric rc does not exempt from an attempt",
              worker._failure_kind({"rc": None}) == "cp2k")

        # 6) Deterministic failure cache: fresh / expired / removed
        fpath = os.path.join(tmp, "g.failed.json")
        cp2k_runner._write_fail_cache(fpath, -1)
        rec = cp2k_runner._fail_cache_read(fpath)
        check("audit18: a fresh failure cache is read",
              bool(rec) and rec.get("rc") == -1)
        with open(fpath, "w", encoding="utf-8") as f:
            json.dump({"rc": 5,
                       "at": time.time() - cp2k_runner.FAIL_CACHE_TTL - 10}, f)
        check("audit18: an expired failure cache is ignored",
              cp2k_runner._fail_cache_read(fpath) is None)
        cp2k_runner._drop_fail_cache(fpath)
        check("audit18: the failure cache is removed", not os.path.exists(fpath))
    finally:
        master_state.pending_tasks.clear()
        master_state.active_tasks.clear()
        master_state.failed_tasks.clear()
        master_state.registered_workers.clear()
        master_state.worker_by_identity.clear()
        app_cfg.update(saved)


def wfn_limits_tests():
    print("\n--- 48. wfn above 64 MiB: parsing is not clipped ---")
    import struct

    tmp = tempfile.mkdtemp(prefix="wfn_big_")
    try:
        nao, nspin, n_occ = 5000, 2, 1100        # Cu model at n=200
        col_len = 8 * nao
        path = os.path.join(tmp, "big-RESTART.wfn")

        def rec(f, length, body=b""):
            f.write(struct.pack("<i", length))
            if body:
                f.write(body)
            else:
                f.seek(length, 1)                # a hole in the file: sparse
            f.write(struct.pack("<i", length))

        with open(path, "wb") as f:
            rec(f, 20, struct.pack("<5i", nspin, 2, nao, 1, 7))
            rec(f, 8, b"\0" * 8)
            rec(f, 16, b"\0" * 16)
            for _ in range(nspin):
                rec(f, 8 * 22, b"\0" * (8 * 22))  # eigenvalues
                for _ in range(n_occ):
                    rec(f, col_len)

        size = os.path.getsize(path)
        check("wfn: the test file is larger than 64 MiB", size > 64 * 1024 * 1024,
              f"size {size}")
        fit = (64 * 1024 * 1024 - 4096) // (col_len + 8)
        check("wfn: fewer columns fit into 64 MiB", fit < nspin * n_occ,
              f"fits {fit}")

        head = cp2k_runner.parse_wfn_header(path)
        check("wfn: the large file is parsed completely", head.get("ok") is True,
              head.get("reason", ""))
        check("wfn: nao from the header", head.get("nao") == nao)
        check("wfn: exactly nspin*n_occ columns",
              head.get("columns") == nspin * n_occ, str(head.get("columns")))

        small = cp2k_runner.read_fortran_records(path, max_records=5)
        check("wfn: the record cap rejects garbage", small == [])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def format_vector_tests():
    print("\n--- 49. doc/{en,ru}/FORMAT.md: reference vectors vs wire.encode ---")
    import re as _re

    from dftnet.protocol import wire

    sources = [
        (os.path.join(PROJECT_ROOT, "doc", "ru", "FORMAT.md"),
         "## Примеры (эталонные векторы)"),
        (os.path.join(PROJECT_ROOT, "doc", "en", "FORMAT.md"),
         "## Examples (reference vectors)"),
    ]
    total, bad, docs = 0, [], 0
    for path, heading in sources:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        block = text.split(heading, 1)[1].split("```", 2)[1]
        docs += 1
        for line in block.splitlines():
            line = line.strip()
            if not line:
                continue
            m = _re.match(
                r"^(?P<val>.+?)\s{2,}(?P<hex>[0-9a-f]{2,})(?:\s*#.*)?$", line)
            if not m:
                continue
            try:
                value = json.loads(m.group("val"))
            except Exception:
                continue
            total += 1
            got = wire.encode(value).hex()
            if got != m.group("hex"):
                bad.append(f"{os.path.basename(path)}: {m.group('val')}: "
                           f"code {got}, doc {m.group('hex')}")
    check("format: vectors in both docs match wire.encode",
          docs == 2 and total >= 26 and not bad,
          f"vectors {total}" + (f"; {bad}" if bad else ""))


def peer_budget_tests():
    print("\n--- 50. Peer block recompute budget (audit 19) ---")
    peer_budget.app_budget().reset()
    allowed = sum(1 for _ in range(main.PEER_VERIFY_PER_HOUR)
                  if peer_budget.app_budget().allow_block())
    check("peer: the budget allows exactly N checks",
          allowed == main.PEER_VERIFY_PER_HOUR,
          f"{allowed}/{main.PEER_VERIFY_PER_HOUR}")
    check("peer: the N+1-th check is rejected",
          peer_budget.app_budget().allow_block() is False)
    peer_budget.app_budget().reset()
    check("peer: reset returns the budget", peer_budget.app_budget().allow_block() is True)
    check("peer: the recompute timeout is limited to 600 s",
          main.PEER_VERIFY_TIMEOUT == 600
          and main.PEER_VERIFY_TIMEOUT < 86400)
    peer_budget.app_budget().reset()


def audit19_tests():
    print("\n--- 51. Audit 19: cross-chain replay, blob, 2D, dedup ---")
    tmp = tempfile.mkdtemp(prefix="audit19_")
    saved_dir = app_cfg.get("output_dir")
    try:
        seed = os.urandom(32)
        pub = crypto.public_key_from_seed(seed)
        addr = v2_addr(seed)

        def make_chain(name):
            d = os.path.join(tmp, name)
            os.makedirs(d, exist_ok=True)
            wfn = os.path.join(d, "state.wfn")
            with open(wfn, "wb") as f:
                f.write(b"C01" * 500)
            sha, rel = chain.store_blob(d, wfn)
            cb = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
            chain.write_block(d, name, 2, sha, rel, [cb],
                              dft=block_dft(d, system=name),
                              cp2k_version="x", cp2k_build="",
                              cp2k_params=dict(chain.consensus.CP2K_PROFILE))
            return d, cb

        cu, cb_cu = make_chain("Cu")
        fe, cb_fe = make_chain("Fe")
        # v24: the identity is the block_id of block 1, so the coinbase txid is
        # no longer the tag (the genesis coinbase carries none); the chains are
        # told apart by their identity.
        check("C-01: different chains have different identities",
              chain.forkid(cu) != chain.forkid(fe),
              (chain.forkid(cu) or "")[:16])

        tx = chain.make_transfer([{"txid": chain.txid_of(cb_cu), "vout": 0}],
                                 [{"value": 1_000, "address": addr}],
                                 forkid=chain.forkid(cu))
        tid = chain.txid_of(tx)
        for i in tx["inputs"]:
            i["public_key"] = pub.hex()
            i["signature"] = crypto.sign(seed, bytes.fromhex(tid)).hex()
        tx["pq"] = [pq_entry(seed, tid)]
        tx["txid"] = chain.txid_of(tx)

        ok_cu, pr_cu = chain.validate_tx(tx, cu, height=2, confirmations=0)
        ok_fe, pr_fe = chain.validate_tx(tx, fe, height=2, confirmations=0)
        check("C-01: a Cu transfer passes on Cu", ok_cu, pr_cu[:2])
        check("C-01: the same signed transfer is rejected on Fe",
              not ok_fe and reasons.has_code(pr_fe, reasons.TX_FORKID), pr_fe[:2])

        no_tag = {k: v for k, v in tx.items() if k != "forkid"}
        no_tag["txid"] = chain.txid_of(no_tag)
        ok_none, pr_none = chain.validate_tx(no_tag, cu, height=2, confirmations=0)
        check("C-01: a transfer without a chain tag is rejected", not ok_none, pr_none[:2])

        app_cfg["output_dir"] = os.path.join(tmp, "Cu")

        # H-01: /chain/blob does not serve a blob no block references
        served = True
        try:
            chain_routes.chain_blob("ab" * 32)
        except Exception as e:  # noqa: BLE001
            served = getattr(e, "status_code", 500) != 404
        check("H-01: an unreferenced blob is not served", not served)

        # H-01: download without redirects and with a sha check before publishing
        class _FakeResp:
            def __init__(self, body):
                self.status_code = 200
                self.headers = {}
                self._body = body

            def iter_content(self, size):
                yield self._body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        saved_get = blobs.requests.get
        seen = {}

        def fake_get(url, **kw):
            seen.update(kw)
            return _FakeResp(b"not-the-sha")

        blobs.requests.get = fake_get
        try:
            got = blobs.fetch_blob(blobs.app_blobs(), "http://127.0.0.1:8000", "ab" * 32, 2,
                            cfg=app_cfg, max_bytes=64 * 1024 ** 2)
        finally:
            blobs.requests.get = saved_get
        leaked = os.path.join(chain.blobs_dir(app_cfg["output_dir"]),
                              "ab" * 32 + ".wfn")
        check("H-01: a blob is downloaded without redirects",
              seen.get("allow_redirects") is False)
        check("H-01: a blob with a wrong sha is not published",
              got is None and not os.path.exists(leaked))

        # H-04: 2D generation does not fail at the old threshold
        for n in (280, 300):
            try:
                pts = structure_generator.generate_random_cluster(
                    n, 2, {"atom_diameter": 2.56}, seed=5, max_attempts=1)
                ok = len(pts) == n
            except Exception:  # noqa: BLE001
                ok = False
            check(f"H-04: a 2D cluster n={n} is generated", ok)
        check("H-04: the dim rule accounts for the cell",
              chain.consensus.dim_for_height(1, 2.56, 1) == 2
              and chain.consensus.dim_for_height(1, 30.0, 1) == 3
              and not chain.consensus.dim2_fits_cell(300, 2.56)
              and chain.consensus.dim2_fits_cell(200, 2.56))

        # H-04b: the cell grows with the cluster, no static 100 A ceiling
        prof = dict(chain.consensus.CP2K_PROFILE)
        cell_far = cp2k_runner.resolve_cell_size(
            [[0.0, 0.0, 0.0], [0.0, 0.0, 200.0]], prof)
        cell_near = cp2k_runner.resolve_cell_size(
            [[0.0, 0.0, 0.0], [0.0, 0.0, 2.7]], prof)
        check("cell: a large geometry is not clipped to 100 A",
              cell_far == 280.0, cell_far)
        check("cell: a small geometry gets the 12 A floor",
              cell_near == 12.0, cell_near)
        check("cell: the cell grows with the cluster",
              cp2k_runner.resolve_cell_size([[0.0, 0.0, 0.0], [7.0, 0.0, 0.0]],
                                            prof) == 15.0)
        check("cell: there is no static max_cell_size in the profile",
              "max_cell_size" not in prof
              and "cell_padding_frac" in prof and "cell_max_factor" in prof)

        # H-05: a repeated ready frame does not generate geometry again
        empty = os.path.join(tmp, "Empty")
        os.makedirs(empty, exist_ok=True)
        app_cfg["output_dir"] = empty
        calls = {"n": 0}
        saved_issue = master_geometry.issue_geometry
        saved_vsp = verification.verify_state_payload

        def fake_issue(task, chain_dir=None, cfg=None, retries=None):
            calls["n"] += 1
            n = int(task["n_atoms"])
            coords = [[0.0, 0.0, float(i)] for i in range(n)]
            return {"coords": coords, "species": ["Cu"] * n, "seed": 1,
                    "nonce": int(task.get("nonce") or 7),
                    "prev_id": chain.ZERO_HASH}

        master_geometry.issue_geometry = fake_issue
        verification.verify_state_payload = lambda *a, **k: {"valid": False,
                                                     "reason": "stub"}
        reset_quota()
        try:
            reg = register_worker("a19", "hash_a19", None, verified=True)
            payload = {"prev_id": chain.ZERO_HASH, "nonce": 7, "n_atoms": 2,
                       "geometry": [[0.0, 0.0, 0.0], [0.0, 0.0, 1.0]],
                       "species": ["Cu", "Cu"]}

            def submit():
                return submit_routes.submit_result(TaskResult(
                    worker_id=reg["worker_id"], session=reg["session"],
                    struct_id="T19", success=True,
                    data=dict(payload), ready=True))

            r1 = submit()
            r2 = submit()
            check("H-05: the first ready request generates geometry once",
                  calls["n"] == 1, calls)
            check("H-05: a repeat returns the stored refusal reason",
                  r2.get("status") == "rejected" and calls["n"] == 1, (r1, r2))
        finally:
            master_geometry.issue_geometry = saved_issue
            verification.verify_state_payload = saved_vsp
            reset_quota()
    finally:
        app_cfg["output_dir"] = saved_dir
        shutil.rmtree(tmp, ignore_errors=True)


def wave_a_tests():
    print("\n--- 52. Wave A: wire int64, block names, dft comparison, peers, mempool ---")
    from dftnet.protocol import wire

    ok_wire = True
    try:
        wire.encode(1e10)
        ok_wire = False
    except ValueError:
        pass
    except Exception:  # noqa: BLE001
        ok_wire = False
    check("L-01: a float outside int64 gives WireError, not struct.error", ok_wire)
    check("L-01: 1e9 is still encoded",
          len(wire.encode(1e9)) == 9)

    name = chain.block_name(1_000_000, "Cu", 2)
    m = chain.BLOCK_NAME_RE.match(name)
    check("M-02: the block name at 1 000 000 is found",
          bool(m) and m.group(1) == "1000000", name)

    hdr = {"charge": 0, "multiplicity": 1, "atom_diameter": "2.560",
           "n_atoms": 2, "prev_id": chain.ZERO_HASH, "nonce": 0,
           "composition": {"Cu": 1}, "system": "Cu", "seq": 1,
           "block_id": chain.ZERO_HASH, "dft_sha256": "0" * 64}
    dft_bad = {"energy_ev": -1.0, "geometry": [[0.0, 0.0, 0.0]] * 2,
               "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
               "charge": 1, "multiplicity": 1, "atom_diameter": 2.560}
    probs = chain._dft_problems(hdr, dft_bad)
    check("L-09: dft.charge disagreeing with the header is a problem",
          any("charge" in x for x in probs), probs[:3])

    saved_peers = list(app_cfg.get("peers") or [])
    saved_env = os.environ.pop("MASTER_PEERS", None)
    try:
        app_cfg["peers"] = []
        args = type("A", (), {"peer": ["http://169.254.169.254/",
                                       "http://10.0.0.5:8000"], "port": 8000})()
        got = peerloop.collect_peers(app_cfg, args, os.environ)
        check("L-05: a link-local peer is dropped by netpolicy",
              not any("169.254" in p for p in got), got)
        check("L-05: a normal LAN peer remains",
              any("10.0.0.5" in p for p in got), got)
    finally:
        app_cfg["peers"] = saved_peers
        if saved_env is not None:
            os.environ["MASTER_PEERS"] = saved_env

    master_state.MEMPOOL.clear()
    master_state.MEMPOOL["ab" * 32] = {"txid": "ab" * 32, "type": "transfer"}
    full_local = chain_routes.tx_mempool(request=None, full=1)
    check("L-03: a local request gets tx bodies",
          "txs" in full_local and full_local["count"] == 1)

    class _ExtReq:
        client = type("C", (), {"host": "8.8.8.8"})()
        headers = {}

    ext = chain_routes.tx_mempool(request=_ExtReq(), full=1)
    check("L-03: an external request gets no bodies", "txs" not in ext, ext)
    master_state.MEMPOOL.clear()


def wave_b_tests():
    print("\n--- 53. Wave B: body, peer budget, reorg mempool, deadline ---")
    import asyncio

    from dftnet.transport import http as secure_http

    async def _slow_receive():
        await asyncio.sleep(0.5)
        return {"type": "http.request", "body": b"", "more_body": False}

    try:
        asyncio.run(secure_http._read_body(_slow_receive, 1024, timeout=0.01))
        slow_ok = False
    except ValueError:
        slow_ok = True
    check("H-03: a slow body is cut off by timeout", slow_ok)

    peer_budget.app_budget().reset()
    a_ok = sum(1 for _ in range(main.PEER_VERIFY_PER_PEER)
               if peer_budget.app_budget().allow_block("http://a:1"))
    check("H-06: a peer gets exactly its limit", a_ok == main.PEER_VERIFY_PER_PEER,
          a_ok)
    check("H-06: above the limit a peer is rejected",
          peer_budget.app_budget().allow_block("http://a:1") is False)
    check("H-06: another peer is not affected",
          peer_budget.app_budget().allow_block("http://b:1") is True)
    check("H-06: the budget is configurable (env/constants)",
          main.PEER_VERIFY_PER_HOUR >= 1 and main.PEER_VERIFY_PER_PEER >= 1)
    peer_budget.app_budget().reset()

    # M-01: invalid tx do not enter the mempool
    master_state.MEMPOOL.clear()
    bad_tx = {"version": 1, "type": "transfer", "forkid": TEST_FORKID,
              "inputs": [{"txid": "ab" * 32, "vout": 0,
                          "public_key": "11" * 32, "signature": "22" * 64}],
              "outputs": [{"value": 1, "address": bech("cd")}]}
    bad_tx["txid"] = chain.txid_of(bad_tx)
    tmp = tempfile.mkdtemp(prefix="waveb_")
    saved_dir = app_cfg.get("output_dir")
    try:
        app_cfg["output_dir"] = tmp
        added = mempool.app_mempool().requeue_orphan(
            [bad_tx], app_cfg, max_tx=main.MEMPOOL_MAX_TX,
            max_bytes=main.MEMPOOL_MAX_BYTES)
        check("M-01: an invalid tx from a reorg does not enter the mempool",
              added == 0 and not master_state.MEMPOOL, (added, list(master_state.MEMPOOL)))
        check("M-07: the reorg deadline is set and finite",
              0 < main.REORG_DEADLINE_SEC <= 3600, main.REORG_DEADLINE_SEC)
    finally:
        app_cfg["output_dir"] = saved_dir
        master_state.MEMPOOL.clear()
        shutil.rmtree(tmp, ignore_errors=True)


def wave_c_tests():
    print("\n--- 54. Wave C: block cache, wallet, verification marker ---")
    tmp = tempfile.mkdtemp(prefix="wavec_")
    saved_dir = app_cfg.get("output_dir")
    try:
        seed = os.urandom(32)
        addr = v2_addr(seed)

        def block(seq, nonce, prev):
            hdr = {"prev_id": prev, "nonce": nonce, "n_atoms": 2,
                   "dim": chain.consensus.dim_for_height(seq - 1),
                   "atom_diameter": 2.56, "system": "Cu",
                   "composition": {"Cu": 1}}
            p = os.path.join(tmp, f"s{seq}.wfn")
            with open(p, "wb") as f:
                f.write(b"C" + bytes([seq]) * 1200)
            sha, rel = chain.store_blob(tmp, p)
            return chain.write_block(
                tmp, "Cu", 2, sha, rel,
                [chain.make_coinbase(seq, addr, chain.COINBASE_VALUE)],
                cp2k_version="x", cp2k_build="",
                cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                dft={"energy_ev": -1.0,
                     "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                     "geometry": chain.expected_geometry(hdr).tolist(),
                     "species": ["Cu", "Cu"]},
                nonce=nonce, atom_diameter=2.56, composition={"Cu": 1})

        p1 = block(1, 31, chain.ZERO_HASH)
        b1 = chain.read_block(p1)[0]
        block(2, 32, b1["block_id"])

        # H-02: previous_hash in O(1) via the index cache
        check("H-02: previous_hash returns block_id of block 1",
              chain.previous_hash(tmp, 2) == b1["block_id"])

        # M-06: the wallet scan is cached by head
        from dftnet.wallet import core as wallet
        tip1, head1, amap1, vals1, entries1, _w1 = wallet._scan(tmp)
        tip2, head2, amap2, _v2, entries2, _w2 = wallet._scan(tmp)
        check("M-06: a repeated wallet scan comes from the cache",
              tip1 == tip2 == 2 and head1 == head2
              and amap2 is amap1 and entries2 is entries1)
        check("M-06: the scan knows block outputs",
              len(amap1) >= 2 and len(vals1) >= 2, (len(amap1), len(vals1)))

        # M-08: the verified-chain marker
        chk = chain.verify_chain(tmp, "Cu")
        check("M-08: the chain is verified and the marker is written",
              chk["ok"] and chain.marker_matches(tmp, "Cu"), chk["problems"][:2])
        fast = chain.verify_chain(tmp, "Cu", deep=False)
        check("M-08: the fast marker check passes", fast["ok"],
              fast["problems"][:2])
        with open(p1, "r+b") as f:   # file corruption: the marker must not match
            f.seek(40)
            f.write(b"XX")
        check("M-08: a changed block resets the marker",
              not chain.marker_matches(tmp, "Cu"))
    finally:
        app_cfg["output_dir"] = saved_dir
        shutil.rmtree(tmp, ignore_errors=True)


def address_tests():
    print("\n--- 56. Address with a checksum (bech32) and key migration ---")
    good = v2_addr(bytes.fromhex("11" * 32))
    bad = good[:-1] + ("q" if good[-1] != "q" else "p")
    check("address: dft1... format, 63 characters",
          good.startswith("dft1") and len(good) == 63, good)
    check("address: a one-character typo is rejected",
          not crypto.address_is_valid(bad))
    check("address: upper case is rejected",
          not crypto.address_is_valid(good.upper()))
    check("address: the old 64-hex form is rejected",
          not crypto.address_is_valid("a" * 64))
    check("address: payload is 33 bytes (Ed25519 + PQ)",
          len(crypto.address_payload(good) or b"") == 33)
    check("address: a policy with a broken checksum is rejected",
          bool(chain.policy_problems({"type": "p2pkh", "address": bad})))
    plain = crypto.key_id_from_public(bytes.fromhex("11" * 32))
    check("address: a plain key id is not a payable address",
          not chain.is_address(plain)
          and bool(chain.policy_problems(
              {"type": "p2pkh", "address": plain})))

    tmp = tempfile.mkdtemp(prefix="addr_")
    try:
        conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
        wallet = wallet_store.create_wallet(conn, "old", WALLET_PW)
        key = wallet.keys()[0]
        check("the wallet address commits to both keys (v2)",
              chain.is_address(key["address"])
              and crypto.address_pq_commitment(key["address"]) is not None
              and crypto.address_v2_from_keys(
                  bytes.fromhex(key["public_key"]),
                  bytes.fromhex(key["pq_public_key"])) == key["address"],
              key["address"][:12] + "…")
        # A seed is sealed with its address in the AAD: a blob moved to another
        # key must not decrypt (otherwise a wrong seed would sign for it).
        imported = wallet.add_imported_key(os.urandom(32))
        path = os.path.join(tmp, "wallets", "old.wallet.json")
        doc = json.load(open(path, encoding="utf-8"))
        for entry in doc["keys"]:
            if entry["address"] == imported["address"]:
                entry["seed"] = {"nonce": "00" * 12, "blob": "00" * 32}
        wallet_file.save(path, doc)
        tampered = wallet_store.open_wallet(conn, "old", WALLET_PW)
        moved = False
        try:
            tampered.private_seed(imported["address"])
        except wallet_store.WalletError:
            moved = True
        check("a seed blob moved to another address is refused", moved)
        # The untouched wallet still signs.
        seed2 = wallet.private_seed(key["address"])
        sig2 = crypto.sign(seed2, b"aad-test")
        check("the private key decrypts and signs",
              crypto.verify(crypto.public_key_from_seed(seed2), b"aad-test",
                            sig2))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def policy_tests():
    print("\n--- 55. Transactions v2: policy, multisig, timelock ---")
    tmp = tempfile.mkdtemp(prefix="policy_")
    saved_dir = app_cfg.get("output_dir")
    try:
        # three keys in one wallet - for 2-of-3
        conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
        wallet = wallet_store.create_wallet(conn, "p3", WALLET_PW)
        wallet.add_key()
        wallet.add_key()
        keys = wallet.keys()
        pubs = [k["public_key"] for k in keys]
        owners = [k["address"] for k in keys]

        # policy schema
        check("policy: p2pkh is valid",
              not chain.policy_problems({"type": "p2pkh", "address": bech("a")}))
        check("policy: 2-of-3 is valid",
              not chain.policy_problems({"type": "m_of_n", "m": 2, "keys": pubs}))
        check("policy: m > n is rejected",
              bool(chain.policy_problems({"type": "m_of_n", "m": 4, "keys": pubs})))
        check("policy: an unknown type is rejected",
              bool(chain.policy_problems({"type": "script", "code": "x"})))
        check("policy: an extra field is rejected",
              bool(chain.policy_problems({"type": "p2pkh", "address": bech("a"),
                                          "memo": "x"})))
        check("policy: a timelock with a wrong height is rejected",
              bool(chain.policy_problems({"type": "timelock", "not_before": -1,
                                          "inner": {"type": "p2pkh",
                                                    "address": bech("a")}})))

        def make_chain(name, policy):
            d = os.path.join(tmp, name)
            os.makedirs(d, exist_ok=True)
            wfn = os.path.join(d, "s.wfn")
            with open(wfn, "wb") as f:
                f.write(b"P" * 1200)
            sha, rel = chain.store_blob(d, wfn)
            hdr = {"prev_id": chain.ZERO_HASH, "nonce": 5, "n_atoms": 2,
                   "dim": chain.consensus.dim_for_height(0),
                   "atom_diameter": 2.56, "system": name,
                   "composition": {"Cu": 1}}
            chain.write_block(
                d, name, 2, sha, rel,
                [chain.make_coinbase_outputs(
                    1, [{"value": chain.COINBASE_VALUE, "policy": policy}])],
                cp2k_params=dict(chain.consensus.CP2K_PROFILE),
                dft={"energy_ev": -1.0,
                     "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                     "geometry": chain.expected_geometry(hdr).tolist(),
                     "species": ["Cu", "Cu"]},
                nonce=5, atom_diameter=2.56, composition={"Cu": 1})
            return d

        # ---- 2-of-3 ----
        ms = {"type": "m_of_n", "m": 2, "keys": pubs}
        d = make_chain("Ms", ms)
        utxo = chain.utxo_set(d)
        key = (chain.txid_of(chain.read_block_txs(chain.list_blocks(d)[0]["path"])[0]), 0)
        info = utxo[key]
        owners_v1 = [crypto.key_id_from_public(bytes.fromhex(p)) for p in pubs]
        check("UTXO: multisig owners are all three addresses",
              set(info.get("addresses") or []) == set(owners_v1),
              info.get("addresses"))
        check("balances: multisig is visible by each address",
              all(chain.balances(d).get(a, {}).get("total") == chain.COINBASE_VALUE
                  for a in owners_v1))

        tx = chain.make_transfer([{"txid": key[0], "vout": 0}],
                                 [{"value": 1000, "address": owners[0]}],
                                 forkid=chain.forkid(d))
        chain.sign_transaction(tx, wallet, utxo)
        tx["txid"] = chain.txid_of(tx)
        check("2-of-3: the wallet assembled 2 signatures",
              len(tx["inputs"][0].get("witness") or []) == 2,
              len(tx["inputs"][0].get("witness") or []))
        ok, probs = chain.validate_tx(tx, d, height=2, confirmations=0)
        check("2-of-3: 2 signatures pass", ok, probs[:2])

        one = json.loads(json.dumps(tx))
        one["inputs"][0]["witness"] = one["inputs"][0]["witness"][:1]
        one["txid"] = chain.txid_of(one)
        ok1, probs1 = chain.validate_tx(one, d, height=2, confirmations=0)
        check("2-of-3: one signature is not enough",
              not ok1 and reasons.has_code(probs1, reasons.TX_SIGNATURE_COUNT), probs1[:2])

        dup = json.loads(json.dumps(tx))
        w = dup["inputs"][0]["witness"]
        w[1] = dict(w[0])
        dup["txid"] = chain.txid_of(dup)
        okd, probsd = chain.validate_tx(dup, d, height=2, confirmations=0)
        check("2-of-3: a repeated key does not count as a second signature",
              not okd, probsd[:2])

        # ---- spending a multisig output by the wallet (creating a new payment) ----
        tx_new = chain.build_wallet_transfer(
            wallet, d, "", 1000, confirmations=0,
            to_policy={"type": "p2pkh", "address": owners[1]})
        check("the wallet spends the 2-of-3 output and creates a payment",
              tx_new is not None)
        if tx_new is not None:
            ok_new, pr_new = chain.validate_tx(tx_new, d, height=2,
                                               confirmations=0)
            check("a payment from multisig passes verification", ok_new, pr_new[:2])

        # ---- timelock ----
        tl = {"type": "timelock", "not_before": 5,
              "inner": {"type": "p2pkh", "address": owners[0]}}
        d2 = make_chain("Tl", tl)
        u2 = chain.utxo_set(d2)
        k2 = (chain.txid_of(chain.read_block_txs(chain.list_blocks(d2)[0]["path"])[0]), 0)
        check("timelock: the output is not available before the height",
              not chain.available_utxos(d2, {owners[0]}, confirmations=0, height=3))

        tx2 = chain.make_transfer([{"txid": k2[0], "vout": 0}],
                                  [{"value": 1000, "address": owners[0]}],
                                  forkid=chain.forkid(d2))
        chain.sign_transaction(tx2, wallet, u2)
        tx2["txid"] = chain.txid_of(tx2)
        early, why = chain.validate_tx(tx2, d2, height=3, confirmations=0)
        check("timelock: spending before the height is rejected",
              not early and any("timelock" in p for p in why), why[:2])
        late, why2 = chain.validate_tx(tx2, d2, height=5, confirmations=0)
        check("timelock: spending at the height is allowed", late, why2[:2])

        # transaction version
        old = json.loads(json.dumps(tx))
        old["version"] = 1
        old["txid"] = chain.txid_of(old)
        check("tx: version 1 is rejected",
              bool(chain.tx_shape_problems(old)),
              chain.tx_shape_problems(old)[:2])
    finally:
        app_cfg["output_dir"] = saved_dir
        shutil.rmtree(tmp, ignore_errors=True)


def htlc_tests():
    print("\n--- 57. HTLC: hashlock + or (atomic swap) ---")
    tmp = tempfile.mkdtemp(prefix="htlc_")
    saved_dir = app_cfg.get("output_dir")
    try:
        conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
        seller = wallet_store.create_wallet(conn, "seller", WALLET_PW)
        buyer = wallet_store.create_wallet(conn, "buyer", WALLET_PW)
        s_addr = seller.latest_key()["address"]
        b_addr = buyer.latest_key()["address"]

        secret = os.urandom(32).hex()
        digest = chain.htlc_hash(bytes.fromhex(secret))
        refund_height = 10
        htlc = {"type": "or", "branches": [
            {"type": "hashlock", "hash": digest,
             "inner": {"type": "p2pkh", "address": b_addr}},
            {"type": "timelock", "not_before": refund_height,
             "inner": {"type": "p2pkh", "address": s_addr}},
        ]}
        check("HTLC: the or/hashlock/timelock policy is valid",
              not chain.policy_problems(htlc), chain.policy_problems(htlc))
        check("HTLC: or without branches is rejected",
              bool(chain.policy_problems({"type": "or", "branches": []})))
        check("HTLC: a hashlock with a broken hash is rejected",
              bool(chain.policy_problems(
                  {"type": "hashlock", "hash": "zz",
                   "inner": {"type": "p2pkh", "address": b_addr}})))
        check("HTLC: too many branches are rejected",
              bool(chain.policy_problems(
                  {"type": "or", "branches": [htlc["branches"][0]] * 5})))

        d = os.path.join(tmp, "Cu")
        os.makedirs(d, exist_ok=True)
        wfn = os.path.join(d, "s.wfn")
        with open(wfn, "wb") as f:
            f.write(b"H" * 1500)
        sha, rel = chain.store_blob(d, wfn)
        hdr = {"prev_id": chain.ZERO_HASH, "nonce": 9, "n_atoms": 2,
               "dim": chain.consensus.dim_for_height(0),
               "atom_diameter": 2.56, "system": "Cu",
               "composition": {"Cu": 1}}
        chain.write_block(
            d, "Cu", 2, sha, rel,
            [chain.make_coinbase_outputs(
                1, [{"value": chain.COINBASE_VALUE, "policy": htlc}])],
            cp2k_version="x", cp2k_build="",
            cp2k_params=dict(chain.consensus.CP2K_PROFILE),
            dft={"energy_ev": -1.0,
                 "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                 "geometry": chain.expected_geometry(hdr).tolist(),
                 "species": ["Cu", "Cu"]},
            nonce=9, atom_diameter=2.56, composition={"Cu": 1})

        u = chain.utxo_set(d)
        key = (chain.txid_of(chain.read_block_txs(chain.list_blocks(d)[0]["path"])[0]), 0)
        check("HTLC: the utxo belongs to both addresses",
              set(u[key]["addresses"]) == {s_addr, b_addr}, u[key]["addresses"])

        secrets = {digest: secret}
        claim = chain.build_wallet_transfer(
            buyer, d, "", 1000, height=5, confirmations=0,
            to_policy={"type": "p2pkh", "address": b_addr}, secrets=secrets)
        check("HTLC: the buyer assembles a claim by secret", claim is not None)
        if claim is not None:
            inp = claim["inputs"][0]
            check("HTLC: the claim chose branch 0 and attached the preimage",
                  inp.get("branch") == 0 and inp.get("preimage") == secret,
                  (inp.get("branch"), bool(inp.get("preimage"))))
            ok_c, pr_c = chain.validate_tx(claim, d, height=5, confirmations=0)
            check("HTLC: the claim is valid", ok_c, pr_c[:2])

            wrong = json.loads(json.dumps(claim))
            wrong["inputs"][0]["preimage"] = os.urandom(32).hex()
            ok_w, pr_w = chain.validate_tx(wrong, d, height=5, confirmations=0)
            check("HTLC: a foreign preimage is rejected",
                  not ok_w and any("hash" in p for p in pr_w), pr_w[:2])

            no_pre = json.loads(json.dumps(claim))
            no_pre["inputs"][0].pop("preimage")
            ok_n, pr_n = chain.validate_tx(no_pre, d, height=5, confirmations=0)
            check("HTLC: a claim without a preimage is rejected", not ok_n, pr_n[:2])

            forced = chain.build_wallet_transfer(
                buyer, d, "", 1000, height=5, confirmations=0,
                secrets=secrets, include=[key])
            check("HTLC: --spend spends exactly the HTLC output",
                  forced is not None
                  and [(i["txid"], int(i["vout"])) for i in forced["inputs"]]
                  == [key], forced and [(i["txid"], i["vout"])
                                       for i in forced["inputs"]])
            check("HTLC: --spend on an unknown UTXO is not assembled",
                  chain.build_wallet_transfer(
                      buyer, d, "", 1000, height=5, confirmations=0,
                      secrets=secrets, include=[("ab" * 32, 0)]) is None)

        check("HTLC: before the timelock the refund is unavailable",
              not chain.available_utxos(d, {s_addr}, confirmations=0, height=5))
        refund = chain.build_wallet_transfer(
            seller, d, "", 1000, height=refund_height, confirmations=0,
            to_policy={"type": "p2pkh", "address": s_addr})
        check("HTLC: the refund after the timelock is assembled", refund is not None)
        if refund is not None:
            check("HTLC: the refund goes through branch 1 without a preimage",
                  refund["inputs"][0].get("branch") == 1
                  and "preimage" not in refund["inputs"][0],
                  refund["inputs"][0].get("branch"))
            ok_r, pr_r = chain.validate_tx(refund, d, height=refund_height,
                                           confirmations=0)
            check("HTLC: the refund is valid", ok_r, pr_r[:2])

        # without the secret and before the timelock the buyer cannot take the hashlock branch
        check("HTLC: without the secret the hashlock branch cannot be spent",
              not chain.build_wallet_transfer(
                  buyer, d, "", 1000, height=5, confirmations=0))

        # or: a branch out of range
        bad_tx = chain.make_transfer([{"txid": key[0], "vout": 0}],
                                     [{"value": 1000, "address": b_addr}],
                                     forkid=chain.forkid(d))
        chain.sign_transaction(bad_tx, buyer,
                               chain.utxo_set(d), height=5, secrets=secrets)
        bad_tx["txid"] = chain.txid_of(bad_tx)
        bad_tx["inputs"][0]["branch"] = 7
        ok_b, pr_b = chain.validate_tx(bad_tx, d, height=5, confirmations=0)
        check("HTLC: a branch out of range is rejected",
              not ok_b and any("branch" in p for p in pr_b), pr_b[:2])
    finally:
        app_cfg["output_dir"] = saved_dir
        shutil.rmtree(tmp, ignore_errors=True)


def gossip_tests():
    print("\n--- 58. Gossip: liveness pings, get_masters, masters from workers ---")
    tmp = tempfile.mkdtemp(prefix="gossip_")
    saved_peers = list(app_cfg.get("peers") or [])
    saved_results = app_cfg["results_root"]
    saved_peers_file = app_cfg.get("peers_file")
    saved_promote = peer_http.is_master
    saved_ask = peer_loop.ask_get_masters
    try:
        app_cfg["results_root"] = tmp
        app_cfg["peers_file"] = os.path.join(tmp, "peers.json")
        app_cfg["peers"] = ["http://p1:8000", "http://p2:8000"]
        peers.app_peers().clear()
        peers.app_peers().mark_ok("http://p1:8000")
        for _ in range(peerloop.PEER_DEAD_AFTER):
            peers.app_peers().mark_fail("http://p2:8000")

        masters = chain_routes.get_masters(request=None, limit=8)
        check("gossip: get_masters returns only live peers",
              masters.get("masters") == ["http://p1:8000"], masters)
        check("gossip: a dead peer goes down the list",
              app_cfg["peers"][0] == "http://p1:8000",
              app_cfg["peers"])

        peers.app_peers().clear()
        peers.app_peers().mark_ok("http://p2:8000")
        check("gossip: a fresh peer moves up",
              peer_loop.alive_peers() == ["http://p2:8000"], peer_loop.alive_peers())

        # masters from a worker -> candidates (the SSRF probe is deferred to gossip)
        app_cfg["peers"] = []
        peer_loop.reset_worker_gossip()
        peer_loop.absorb_worker_masters(
            ["http://169.254.169.254/", "http://good:8000"], "w1")
        with open(gossip.candidates_file(app_cfg["results_root"]), encoding="utf-8") as f:
            cand = json.load(f)
        check("gossip: link-local from a worker submission is dropped",
              not any("169.254" in u for u in cand), cand)
        check("gossip: a normal master from a worker submission is a candidate",
              "http://good:8000" in cand, cand)

        # a candidate is confirmed and becomes a peer
        peer_http.is_master = lambda url, **k: True
        peers.app_peers().mark_ok("http://good:8000")
        added = peer_loop.promote_candidates()
        check("gossip: the candidate is confirmed and added",
              added == ["http://good:8000"], added)
        app_cfg["peers"].extend(added)
        check("gossip: the peer list was extended",
              "http://good:8000" in app_cfg["peers"], app_cfg["peers"])

        # without confirmation the candidate is forgotten
        peer_http.is_master = lambda url, **k: False
        with open(gossip.candidates_file(app_cfg["results_root"]), "w", encoding="utf-8") as f:
            json.dump(["http://bad:8000"], f)
        peer_loop.promote_candidates()
        with open(gossip.candidates_file(app_cfg["results_root"]), encoding="utf-8") as f:
            check("gossip: an unconfirmed candidate is forgotten",
                  not json.load(f))

        # too few alive -> ask get_masters
        app_cfg["peers"] = ["http://p1:8000"]
        peers.app_peers().clear()
        peers.app_peers().mark_ok("http://p1:8000")
        peer_http.is_master = lambda url, **k: True
        peer_loop.ask_get_masters = lambda sources: ["http://new:8000"]
        added = peer_loop.gossip_peers()
        check("gossip: with too few alive, adds from get_masters",
              added == ["http://new:8000"], added)
        check("gossip: a new master is in the list",
              "http://new:8000" in app_cfg["peers"], app_cfg["peers"])

        # master: liveness ping
        class _PingResp:
            status_code = 200

            @staticmethod
            def json():
                return {"element": "Cu", "height": 1}

        old_get = peer_http.get
        old_bad = dict(bad_peers)
        peer_http.get = lambda *a, **k: _PingResp()
        app_cfg["peers"] = ["http://a:8000", "http://b:8000"]
        peers.app_peers().clear()
        bad_peers.clear()
        old_local = peer_loop.local_height
        old_wake = peer_loop.wake_push
        woken = []
        peer_loop.local_height = lambda: 5
        peer_loop.wake_push = lambda: woken.append(True)
        try:
            res = peer_loop.ping_peers()
        finally:
            peer_http.get = old_get
            bad_peers.update(old_bad)
            peer_loop.local_height = old_local
            peer_loop.wake_push = old_wake
        check("gossip: the ping marks live peers",
              res["alive"] == 2
              and set(peer_loop.alive_peers()) == {"http://a:8000",
                                               "http://b:8000"},
              (res, peer_loop.alive_peers()))
        check("gossip: a behind peer wakes push",
              res.get("behind") == 2 and bool(woken), res)

        # worker: ping + get_masters
        class _Resp:
            def __init__(self, code, body):
                self.status_code = code
                self._body = body

            def json(self):
                return self._body

        class _Http:
            def get(self, url, timeout=None, params=None):
                if url.endswith("/chain/height"):
                    if "dead" in url:
                        return _Resp(500, {})
                    return _Resp(200, {"element": "Cu"})
                if url.endswith("/get_masters"):
                    return _Resp(200, {"masters": ["http://fresh:8000"]})
                return _Resp(404, {})

        worker._MASTER_STATE.clear()
        try:
            ms = ["http://m1:8000", "http://dead:8000"]
            # The client is injected: discovery lives in worker/masters.py
            # and no longer reaches for the process-wide runner._http.
            worker.refresh_masters(ms, logging.getLogger("g"), _Http())
            check("gossip: the worker moved a live master up",
                  ms[0] == "http://m1:8000", ms)
            check("gossip: the worker added a master via get_masters",
                  "http://fresh:8000" in ms, ms)
            alive = worker.alive_masters(ms)
            check("gossip: the worker returns only live masters",
                  "http://m1:8000" in alive and "http://dead:8000" not in alive,
                  alive)
        finally:
            worker._MASTER_STATE.clear()
    finally:
        peer_http.is_master = saved_promote
        peer_loop.ask_get_masters = saved_ask
        app_cfg["results_root"] = saved_results
        app_cfg["peers"] = saved_peers
        if saved_peers_file is not None:
            app_cfg["peers_file"] = saved_peers_file
        peers.app_peers().clear()
        peer_loop.reset_worker_gossip()
        shutil.rmtree(tmp, ignore_errors=True)


def audit20_tests():
    print("\n--- 59. Audit 20: policy in the UTXO snapshot, quotas from state size ---")
    tmp = tempfile.mkdtemp(prefix="audit20_")
    try:
        # ---------- H-01: reorg verifies the branch against a utxo_set snapshot ----------
        # _precheck_branch takes chain.utxo_set() - a dict. If verify_block
        # rebuilds records from four fields, policy is lost, and any
        # branch spending m_of_n/hashlock is rejected as "key does not match
        # the address" - the node stays on the short branch forever (audit-20, H-01).
        d = os.path.join(tmp, "Cu")
        os.makedirs(d, exist_ok=True)
        wfn = os.path.join(tmp, "state.wfn")
        with open(wfn, "wb") as f:
            f.write(b"S" * 1200)
        sha, rel = chain.store_blob(d, wfn)

        seeds = [os.urandom(32) for _ in range(3)]
        pubs = [crypto.public_key_from_seed(s) for s in seeds]
        ms = {"type": "m_of_n", "m": 2, "keys": [p.hex() for p in pubs]}
        addr_c = v2_addr(seeds[2])

        def make_dft(prev_id, nonce, seq):
            hdr = {"prev_id": prev_id, "nonce": nonce, "n_atoms": 2,
                   "dim": chain.consensus.dim_for_height(seq - 1, 2.56, 2),
                   "atom_diameter": 2.56, "composition": {"Cu": 2},
                   "system": "Cu"}
            return {"energy_ev": -1.0,
                    "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                    "geometry": chain.expected_geometry(hdr).tolist(),
                    "species": ["Cu", "Cu"]}

        p1 = chain.write_block(
            d, "Cu", 2, sha, rel,
            [chain.make_coinbase_outputs(
                1, [{"value": chain.COINBASE_VALUE, "policy": ms}])],
            cp2k_version="x", cp2k_build="",
            cp2k_params=dict(chain.consensus.CP2K_PROFILE),
            dft=make_dft(chain.ZERO_HASH, 5, 1), nonce=5,
            atom_diameter=2.56, composition={"Cu": 2})
        hdr1, _dft1, txs1, _n1 = chain.read_block(p1)
        cb_txid = txs1[0]["txid"]

        tx2 = chain.make_transfer(
            [{"txid": cb_txid, "vout": 0}],
            [{"value": chain.COINBASE_VALUE - 1000, "address": addr_c}],
            forkid=chain.forkid(d))
        msg = bytes.fromhex(chain.txid_of(tx2))
        tx2["inputs"][0]["witness"] = [
            {"key": pubs[0].hex(),
             "signature": crypto.sign(seeds[0], msg).hex()},
            {"key": pubs[1].hex(),
             "signature": crypto.sign(seeds[1], msg).hex()},
        ]
        tx2["txid"] = chain.txid_of(tx2)

        p2 = chain.write_block(
            d, "Cu", 2, sha, rel,
            [chain.make_coinbase_outputs(
                2, [{"value": chain.COINBASE_VALUE, "address": addr_c}]),
             tx2],
            cp2k_version="x", cp2k_build="",
            cp2k_params=dict(chain.consensus.CP2K_PROFILE),
            dft=make_dft(str(hdr1.get("block_id")), 6, 2), nonce=6,
            atom_diameter=2.56, composition={"Cu": 2})

        snap = chain.utxo_set(d, before_seq=2)
        key = (cb_txid, 0)
        entry = snap.get(key) or {}
        check("H-01: the UTXO snapshot carries the output policy",
              isinstance(entry.get("policy"), dict) and entry["policy"], entry)
        v = chain.verify_block(d, p2, expected_seq=2,
                               expected_prev=str(hdr1.get("block_id")),
                               utxo=snap, expected_n_atoms=2)
        check("H-01: a branch spending m_of_n from the snapshot passes", v["ok"],
              v["problems"][:2])
        check("H-01: verification did not corrupt the foreign snapshot",
              isinstance((snap.get(key) or {}).get("policy"), dict)
              and snap.get(key) == entry, snap.get(key))
        v_idx = chain.verify_block(d, p2, expected_seq=2,
                                   expected_prev=str(hdr1.get("block_id")),
                                   expected_n_atoms=2)
        check("H-01: snapshot and index parity",
              v_idx["ok"] and v_idx["ok"] == v["ok"],
              (v["ok"], v_idx["problems"][:2]))

        # ---------- H-02: /submit-state quotas from the state size ----------
        one1000 = chain.consensus.max_state_bytes(1000)
        lim = sq_limits(1000)
        check("H-02: state n=1000 is larger than the old 2 GiB quota",
              one1000 > 2 * 1024 ** 3, one1000)
        check("H-02: the worker quota holds state n=1000",
              lim[0] >= one1000, lim[0])
        check("H-02: incoming holds state n=1000",
              lim[3] >= one1000, lim[3])
        check("H-02: the node holds several states n=1000",
              lim[2] >= 2 * one1000, lim[2])
        check("H-02: without a size the old floors apply",
              sq_limits()[0] == limits.state_quota_bytes_hour
              and sq_limits()[3] == limits.incoming_max_bytes)

        state_q.hits.clear()
        state_q.ip_hits.clear()
        state_q.total.clear()
        try:
            ok1 = sq_ok("w-h02", one1000, ip="10.7.7.7",
                                       n_atoms=1000)
            ok2 = sq_ok("w-h02", one1000, ip="10.7.7.7",
                                       n_atoms=1000)
            ok3 = sq_ok("w-h02", 1, ip="10.7.7.7",
                                       n_atoms=1000)
            check("H-02: state n=1000 passes the budget", ok1)
            check("H-02: a repeat in the same hour passes too", ok2)
            check("H-02: a third state does not", not ok3, (ok1, ok2, ok3))
        finally:
            state_q.hits.clear()
            state_q.ip_hits.clear()
            state_q.total.clear()

        # ---------- M-01: Sybil budget and a reserve for keys with history ----------
        saved_caps = (limits.new_key_ready_per_hour, limits.new_key_verify_per_hour,
                      limits.new_key_total_per_hour, limits.new_key_ip_per_hour,
                      limits.ready_quota_per_hour, limits.ready_quota_total_per_hour,
                      limits.ready_quota_per_ip_per_hour)
        saved_root = app_cfg["results_root"]
        saved_workers = dict(master_state.registered_workers)
        try:
            app_cfg["results_root"] = os.path.join(tmp, "hist_root")
            os.makedirs(app_cfg["results_root"], exist_ok=True)
            limits.new_key_ready_per_hour = 2
            limits.new_key_verify_per_hour = 2
            limits.new_key_total_per_hour = 3
            limits.new_key_ip_per_hour = 2
            limits.ready_quota_per_hour = 12
            limits.ready_quota_total_per_hour = 60
            limits.ready_quota_per_ip_per_hour = 24
            reset_quota()

            def reg(name, ip):
                return register_worker(name, None, None, ip=ip)["worker_id"]

            w1 = reg("sybil1", "10.5.0.1")
            w2 = reg("sybil2", "10.5.0.2")
            w3 = reg("sybil3", "10.5.0.3")
            check("M-01: a new key has no history",
                  not workers.app_history().has_history(w1))
            check("M-01: a new key gets only 2 acceptances",
                  quota_ok(w1, "ready") and quota_ok(w1, "ready")
                  and not quota_ok(w1, "ready"))
            check("M-01: the shared new-key pool lets the second key through",
                  quota_ok(w2, "ready"))
            check("M-01: a third new key hits the pool, not the node",
                  not quota_ok(w3, "ready")
                  and len(quota.total) < limits.ready_quota_total_per_hour,
                  len(quota.total))

            workers.app_history().note_accepted(w1)
            check("M-01: accepted work gives history",
                  workers.app_history().has_history(w1))
            check("M-01: a key with history spends the budget beyond the new pool",
                  quota_ok(w1, "ready"))
            hp = workers.history_path(app_cfg)
            try:
                with open(hp, encoding="utf-8") as f:
                    hist = json.load(f)
            except Exception:  # noqa: BLE001
                hist = {}
            check("M-01: the history is in the node file",
                  int((hist.get(w1) or {}).get("accepted") or 0) >= 1, hist)
        finally:
            (limits.new_key_ready_per_hour, limits.new_key_verify_per_hour,
             limits.new_key_total_per_hour, limits.new_key_ip_per_hour,
             limits.ready_quota_per_hour, limits.ready_quota_total_per_hour,
             limits.ready_quota_per_ip_per_hour) = saved_caps
            app_cfg["results_root"] = saved_root
            master_state.registered_workers.clear()
            master_state.registered_workers.update(saved_workers)
            reset_quota()

        # ---------- L-01: "printed the input" != "read the restart" ----------
        def _log(text):
            p = os.path.join(tmp, f"cp2k_{os.urandom(4).hex()}.log")
            with open(p, "w", encoding="utf-8") as f:
                f.write(text)
            return p

        r1 = cp2k_runner.check_restart_reading(_log(
            " WFN_RESTART_FILE_NAME submitted-RESTART.wfn\n"
            " Reading wavefunction from file submitted-RESTART.wfn\n"))
        check("L-01: the input echo is not counted as reading",
              not r1["mentioned"] and not r1["read_ok"], r1)
        r2 = cp2k_runner.check_restart_reading(_log(
            " SCF PARAMETERS         Density guess:                                   RESTART\n"
            " Extrapolation method: initial_guess\n"))
        check("L-01: starting from a file without a warning - reading confirmed",
              r2["configured"] and not r2["fallback"] and r2["read_ok"], r2)
        r3 = cp2k_runner.check_restart_reading(_log(
            " SCF PARAMETERS         Density guess:                                   RESTART\n"
            " *** does not exist. ... keyword WFN_RESTART_FILE_NAME ...\n"
            " *** continues using ATOMIC GUESS.\n"))
        check("L-01: the fallback to ATOMIC guess is caught",
              r3["configured"] and r3["fallback"] and not r3["read_ok"], r3)
        r4 = cp2k_runner.check_restart_reading(_log(
            " *** RESTART has been read successfully ***\n"))
        check("L-01: a positive build line is accepted too",
              r4["mentioned"] and r4["read_ok"], r4)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run(argv: list[str] | None = None) -> int:
    """All groups by default; --list / --only to narrow."""
    parsed = _parse_args(list(argv or []))
    if parsed is None:
        return 2
    listing, only = parsed
    if listing:
        print("\n".join(group_names()))
        return 0
    prepare_env()
    # Stubs first on the path, then the real sources: one module per name, no
    # copies that can drift from src. src/master is on the path because the entry
    # points are imported by their bare names (import main, import runtime).
    sys.path.insert(0, ENV)
    sys.path.insert(0, SRC)
    sys.path.insert(0, os.path.join(SRC, "master"))

    global main, cp2k_runner, cp2k_run, worker, structure_generator, identity, chain
    global app_cfg, bad_peers, state_q, quota, quotas, limits, VERIFY, peer_http, netpolicy, reorg, sync, mempool, peers, policy, admin_routes, chain_routes, worker_routes, guards, session_routes, task_routes, submit_routes
    global crypto, consensus, wallet_store, wallet_file, wallet, money, reasons, master_geometry
    global gossip, peerloop, peer_loop, blocks, submit, taskqueue, tasks, state_files, state_quota, blobs, acceptance, frames, verification, peer_blocks, peer_budget, rate, workers, master_busy
    global startup
    global tr, trf
    global TaskResult, TxSubmit, WorkerRegistration
    import main
    import startup

    from dftnet import chain
    from dftnet.core import identity, money, netpolicy, reasons
    from dftnet.master import (
        acceptance,
        blobs,
        blocks,
        config_load,
        frames,
        gossip,
        mempool,
        peer_blocks,
        peer_budget,
        peer_http,
        peerloop,
        peers,
        policy,
        quotas,
        rate,
        reorg,
        state_quota,
        submit,
        sync,
        taskqueue,
        tasks,
        verification,
        workers,
    )
    from dftnet.master import (
        busy as master_busy,
    )
    from dftnet.master import geometry as master_geometry
    from dftnet.master import states as state_files
    from dftnet.master.http import (
        admin_routes,
        chain_routes,
        guards,
        session_routes,
        submit_routes,
        task_routes,
        worker_routes,
    )
    # src/config.json may carry the live v30.1 switch (enable_templates);
    # the checks below are the v30 task path, so pin it off for this run.
    task_routes._CTX.cfg["enable_templates"] = False
    from dftnet.master.http.app import TaskResult, TxSubmit, WorkerRegistration
    from dftnet.protocol import consensus, crypto
    from dftnet.protocol import geometry as structure_generator
    from dftnet.wallet import core as wallet
    from dftnet.wallet import file as wallet_file
    from dftnet.wallet import store as wallet_store
    from dftnet.worker import cp2k as cp2k_runner
    from dftnet.worker import cp2k_run
    from dftnet.worker import runner as worker
    from i18n import tr, trf
    app_cfg = config_load.app_config()
    # This is the production config object; its dft_status belongs to the live
    # results/ chain, not to the temporary fixtures below. The fast-sync gate is
    # tested separately.
    app_cfg["dft_status"] = None
    app_cfg["peers"] = []
    # The live loop object of the entry point: same config dict, same liveness
    # and bad-peer books; the tests patch its callbacks, not `main`.
    peer_loop = peerloop.app_loop()
    bad_peers = peer_budget.app_bad_peers()
    state_q = state_quota.app_state_quota()
    quota = quotas.app_quota()
    # The live node limits: one object (policy.NodeLimits), not a dozen module
    # globals of the entry point. Tests change a field and restore it.
    limits = policy.app_limits()
    # State verification lives in dftnet/master/verification.py; the master's
    # callbacks (quota, translations) are wired here the same way main does it.
    VERIFY = verification.VerificationContext(
        tr=tr, trf=trf, inline_max_bytes=main.INLINE_STATE_MAX_BYTES,
        tol_energy_ev=main.TOL_ENERGY_EV, quota_ok=quota_ok,
        quota_reason=lambda lang=None: quotas.reason_text(
            limits.quota_limits(), trf, lang))

    # The block chain is checked separately (chain_tests); in acceptance tests
    # we do not write blocks, so as not to touch the production results/. The real
    # implementation is kept: it is checked by the reward format test.
    main._REAL_BLOCK_WRITE = blocks.app_writer().write

    def _stub_write_chain_block(task_data, payload, verdict, info=None,
                           sync=None):  # noqa: F811 - mirrors main
        """Block write stub: assume the block is assembled.

        Otherwise acceptance honestly returns noblock (audit-6, F7), while the
        acceptance tests need the successful path.
        """
        if info is not None:
            info["block"] = os.path.join("results", "stub", "000001_Cu_2.zip")
            info["reward_paid"] = True
        return info["block"] if info is not None else None

    blocks.app_writer().write = _stub_write_chain_block
    # Rate limit (5 s per issue/submit) is HTTP-layer policy; in unit tests
    # it gets in the way, so we disable it and check it separately.
    main.RATE_LIMIT_SEC = 0
    # Acceptance quotas are checked separately (section 44); in other tests
    # they must not hit the node cap.
    limits.ready_quota_total_per_hour = 10 ** 6
    limits.ready_quota_per_ip_per_hour = 10 ** 6
    # The Sybil pool of new keys (M-01) is checked separately: other tests
    # register fresh keys in dozens and must not hit its cap.
    limits.new_key_ready_per_hour = 10 ** 6
    limits.new_key_verify_per_hour = 10 ** 6
    limits.new_key_total_per_hour = 10 ** 6
    limits.new_key_ip_per_hour = 10 ** 6

    # All file artefacts of the tests are in a temp directory, the production results/ is untouched
    scratch = tempfile.mkdtemp(prefix="test_results_")
    saved = {k: app_cfg.get(k) for k in (
        "output_dir", "frames_dir", "verified_ids_file",
        "failed_ids_file", "output_all_xyz_name")}
    saved_root = app_cfg["results_root"]
    app_cfg["results_root"] = scratch
    app_cfg.update({
        "output_dir": scratch,
        "frames_dir": os.path.join(scratch, "frames"),
        "verified_ids_file": os.path.join(scratch, "verified_ids.txt"),
        "failed_ids_file": os.path.join(scratch, "failed_ids.txt"),
        "output_all_xyz_name": "all.xyz",
    })
    try:
        check("consensus: coinbase maturity is 30 blocks",
              chain.COINBASE_MATURITY == 30)
        # Legacy fixtures below use 2-3 block chains; the 30-block rule itself
        # is covered by attack_suite. Shorten only the imported copies here.
        relax()
        status = _run_tests(only)
    finally:
        app_cfg.update(saved)
        app_cfg["results_root"] = saved_root
        shutil.rmtree(scratch, ignore_errors=True)
    return status


def sync_smoke_tests():
    print("\n--- 59. Cross-peer sync: the module path works end to end ---")
    from dftnet.master import sync as sync_mod

    class _Resp:
        status_code = 200

        def __init__(self, body):
            self._body = body

        def raise_for_status(self):
            return None

        def json(self):
            return self._body

    saved_get, saved_fetch = peer_http.get, peer_http.fetch_block
    blocks = {1: b"blk-1", 2: b"blk-2"}
    accepted = []
    head = {"seq": 0}
    try:
        peer_http.get = lambda url, **kw: _Resp(
            {"element": app_cfg["element"], "height": 2})
        peer_http.fetch_block = lambda peer, seq, limit_bytes=None: blocks.get(seq)

        def fake_accept(peer, seq, head_id, data):
            accepted.append(seq)
            head["seq"] = seq
            return True, []

        res = sync_mod.sync_from_peer(
            "http://peer:8000", cfg=app_cfg, client=lambda: None,
            fetch_block=lambda p, s: peer_http.fetch_block(p, s),
            accept_block=fake_accept, verify_budget_error=RuntimeError,
            local_head=lambda: (head["seq"], chain.ZERO_HASH),
            bad_peer=lambda p, why: None,
            prune_mempool=lambda reason: None,
            sync_stage=lambda reason: None,
            reorg_from_peer=lambda *a, **k: {"accepted": 0, "errors": []},
            fork_limits=(3, 1024, 1.0), tr=tr, bad_cooldown=300)
        check("sync_from_peer accepts the blocks the peer offers",
              res["ok"] and res["accepted"] == 2 and accepted == [1, 2], res)
        check("sync_from_peer reports no errors", res["errors"] == [], res)

        head["seq"] = 0
        def blob_accept(peer, seq, head_id, data):
            return False, [f"peer did not give blob {seq:012d}..."]
        res = sync_mod.sync_from_peer(
            "http://peer:8000", cfg=app_cfg, client=lambda: None,
            fetch_block=lambda p, s: peer_http.fetch_block(p, s),
            accept_block=blob_accept, verify_budget_error=RuntimeError,
            local_head=lambda: (head["seq"], chain.ZERO_HASH),
            bad_peer=lambda p, why: None,
            prune_mempool=lambda reason: None,
            sync_stage=lambda reason: None,
            reorg_from_peer=lambda *a, **k: {"accepted": 0, "errors": []},
            fork_limits=(3, 1024, 1.0), tr=tr, bad_cooldown=300)
        check("a missing blob is a soft error",
              res.get("blob_missing") is True and not res["ok"], res)
    finally:
        peer_http.get, peer_http.fetch_block = saved_get, saved_fetch


def registration_guard_tests():
    print("\n--- 60. Registration guard: the per-IP limit is applied ---")
    import asyncio

    from dftnet.master.http import guards as guards_mod

    class _Client:
        host = "10.1.1.1"

    class _Url:
        path = "/register-worker"

    class _Req:
        url = _Url()
        client = _Client()
        headers = {}

    async def _next(_req):
        return {"ok": True}

    saved = guards_mod._CTX.reg_rate_ok
    try:
        guards_mod._CTX.reg_rate_ok = lambda ip: False
        denied = asyncio.run(guards_mod._reg_guard(_Req(), _next))
        check("a refused registration gets 429",
              getattr(denied, "status_code", 200) == 429, denied)
        guards_mod._CTX.reg_rate_ok = lambda ip: True
        allowed = asyncio.run(guards_mod._reg_guard(_Req(), _next))
        check("an allowed registration passes through", allowed == {"ok": True},
              allowed)
    finally:
        guards_mod._CTX.reg_rate_ok = saved


def schedule_v17_tests():
    print("\n--- 62. v17 schedule: staircase, 10-block epochs, nearest step ---")
    import zipfile

    from dftnet.master import blocks as block_assembly

    C = chain.consensus

    check("v17: the bootstrap ends at height 170",
          C.bootstrap_height(1) == 170 and C.bootstrap_height(5) == 170,
          (C.bootstrap_height(1), C.bootstrap_height(5)))

    sched = C.Schedule(1)
    check("v17: the staircase is still the v16 one",
          [sched.n_at(h) for h in (0, 9, 10, 89, 90, 169)] == [2, 2, 3, 4, 5, 5],
          [sched.n_at(h) for h in (0, 9, 10, 89, 90, 169)])

    check("v17: MTP is the median of the window",
          C.median_time([5, 1, 3]) == 3 and C.median_time([]) is None)

    # The decision itself: nearest step, 15 % in log terms, floor, two slow epochs.
    check("v17: fast epoch raises n by one", C.decide_atoms(5, 60, 60) == 6)
    check("v17: slow epoch lowers n by one (previous slow too)",
          C.decide_atoms(5, 1200, 1200) == 4)
    check("v17: a single slow epoch does not lower n",
          C.decide_atoms(5, 1200, 60) == 5, C.decide_atoms(5, 1200, 60))
    check("v17: the floor is 2 atoms", C.decide_atoms(2, 1200, 1200) == 2)
    check("v17: at the target the value is held", C.decide_atoms(5, 600, 600) == 5)
    check("v17: no measurement - the value is held",
          C.decide_atoms(5, None, None) == 5)

    # Time bounds.
    prev = 1_700_000_000
    check("v17: a block a day and a second later is refused",
          C.block_time_problem(prev + C.V17_DAY_SEC + 1, prev_sec=prev,
                               window=[], now_sec=None) is not None)
    check("v17: a block a day earlier is refused",
          C.block_time_problem(prev - C.V17_DAY_SEC - 1, prev_sec=prev,
                               window=[], now_sec=None) is not None)
    check("v17: a normal block passes",
          C.block_time_problem(prev + 600, prev_sec=prev,
                               window=[prev - 600, prev], now_sec=prev + 700) is None)
    check("v17: not later than the median-time-past is refused",
          C.block_time_problem(prev - 1, prev_sec=prev,
                               window=[prev - 1200, prev], now_sec=None) is not None)
    check("v17: more than two hours in the future is refused",
          C.block_time_problem(prev + 600, prev_sec=prev, window=[prev],
                               now_sec=prev + 600 - C.V17_FUTURE_SKEW_SEC - 60) is not None)

    # End to end on a synthetic chain: 170 bootstrap blocks 60 s apart -> raise.
    def synthetic(spacings):
        s = C.Schedule(1)
        t = 1_700_000_000
        for h in range(C.bootstrap_height(1)):
            s.record(t, s.n_at(h))
            t += spacings(h)
        return s, t

    fast, _ = synthetic(lambda h: 60)
    check("v17: a fast chain raises the size at 170", fast.n_at(170) == 6, fast.n_at(170))
    slow, _ = synthetic(lambda h: 1200)
    check("v17: a slow chain lowers the size at 170", slow.n_at(170) == 4, slow.n_at(170))
    mixed, _ = synthetic(lambda h: 1200 if h >= 150 else 60)
    check("v17: one slow window after a fast one holds",
          mixed.n_at(170) == 5, mixed.n_at(170))

    # --- stage 2 wiring: the chain on disk supplies times and size ---
    tmp = tempfile.mkdtemp(prefix="v17_wire_")
    try:
        addr = bech("ab")
        wfn = os.path.join(tmp, "state.wfn")
        make_wfn(wfn)
        sha, rel = chain.store_blob(tmp, wfn)
        cp2k = {"cp2k_version": "2024.3",
                "cp2k_build": cp2k_runner.CP2K_BUILD_CPU,
                "cp2k_params": dict(C.CP2K_PROFILE)}
        chain.write_block(tmp, "Cu", 2, sha, rel,
                          [chain.make_coinbase(1, addr)],
                          dft=block_dft(tmp), **cp2k)
        p2 = chain.write_block(tmp, "Cu", 2, sha, rel,
                               [chain.make_coinbase(2, addr)],
                               dft=block_dft(tmp), **cp2k)
        times = [t for t, _n in chain.block_times(tmp)]
        check("v17: block_times reads the chain", len(times) == 2, times)
        check("v17: two blocks in one second are separated",
              times[1] > times[0], times)
        check("v17: the expected size comes from the chain",
              chain.expected_n_at(tmp, 2, 1) == 2, chain.expected_n_at(tmp, 2, 1))
        with zipfile.ZipFile(p2) as z:
            h2 = json.loads(z.read("header.json"))
        def stamp(sec):
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(sec))
        win = [times[0]]
        good = chain.validate_header(dict(h2, created_at=stamp(times[0] + 60)),
                                     expected_n_atoms=2, prev_time=times[0],
                                     time_window=win, now_sec=times[0] + 600)
        check("v17: a normal block time passes",
              not any("created_at" in p for p in good), good[:2])
        early = chain.validate_header(dict(h2, created_at=stamp(times[0])),
                                      expected_n_atoms=2, prev_time=times[0],
                                      time_window=win, now_sec=times[0] + 600)
        check("v17: a time not later than the MTP is refused",
              reasons.has_code(early, reasons.BLOCK_TIME), early[:2])
        future = chain.validate_header(dict(h2, created_at=stamp(times[0] + 10_000)),
                                       expected_n_atoms=2, prev_time=times[0],
                                       time_window=win, now_sec=times[0] + 600)
        check("v17: a block more than two hours ahead is refused",
              any("future" in p for p in future), future[:2])
        harder = chain.validate_header(dict(h2, n_atoms=3),
                                       expected_n_atoms=2, prev_time=times[0],
                                       time_window=win, now_sec=times[0] + 600)
        check("v17: the header check takes expected + 1",
              not any("n_atoms" in p for p in harder), harder[:2])
        harder2 = chain.validate_header(dict(h2, n_atoms=4),
                                        expected_n_atoms=2, prev_time=times[0],
                                        time_window=win, now_sec=times[0] + 600)
        check("v17: expected + 2 is refused by the header check",
              any("schedule" in p for p in harder2), harder2[:2])
        vc = chain.verify_chain(tmp, "Cu")
        check("v17: a chain built now passes verification", vc["ok"],
              vc["problems"][:2])
        pcfg = dict(app_cfg)
        pcfg.update({"output_dir": tmp, "element": "Cu",
                     "composition": {"Cu": 1}, "formula_size": 1,
                     "atom_diameter": 2.0, "charge": 0, "multiplicity": 1})
        pb = block_assembly.peer_header_problems(tmp, pcfg, h2, 2, 2)
        check("v17: a peer header accepts expected + 1", not pb, pb[:2])
        pb2 = block_assembly.peer_header_problems(
            tmp, pcfg, dict(h2, n_atoms=4), 2, 2)
        check("v17: a peer header rejects expected + 2",
              any("schedule" in p for p in pb2), pb2[:2])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # A chain past the bootstrap: times decide the size, not the height.
    big = tempfile.mkdtemp(prefix="v17_big_")
    try:
        addr = bech("cd")
        sha = "a" * 64
        for h in range(C.bootstrap_height(1)):
            chain.write_block(big, "Cu", C.stage_for_height(h)["n_atoms"],
                              sha, "blobs/" + sha + ".wfn",
                              [chain.make_coinbase(h + 1, addr)])
        # The decision (60 s -> 6, 1200 s -> 4) is the synthetic test above; here
        # the point is that the on-disk chain reaches it at all. One-second
        # blocks are far from the 600 s target, so one step per epoch cannot be
        # 15 % closer and the size is held - the schedule value, not the height.
        s = C.Schedule(1)
        for created, n_atoms in chain.block_times(big):
            s.record(created, n_atoms)
        check("v17: expected_n_at follows the chain's own records",
              chain.expected_n_at(big, 170, 1) == s.n_at(170) == 5,
              (chain.expected_n_at(big, 170, 1), s.n_at(170)))
        cfg = dict(app_cfg)
        cfg.update({"output_dir": big, "formula_size": 1})
        st = taskqueue.stage_at_height(170, cfg)
        check("v17: the master issues the chain's size after the bootstrap",
              st["n_atoms"] == s.n_at(170) and st["stage"] == "e0",
              (st["n_atoms"], st["stage"]))
    finally:
        shutil.rmtree(big, ignore_errors=True)


def e_iso_block1_tests():
    print("\n--- 63. v17 block 1: per-element E_iso in the block ---")
    cfg = {"composition": {"Al": 2, "O": 3},
           "e_isolated_atom_by_element": {"Al": -1.0, "O": -2.0},
           "e_isolated_atom": -1.6, "formula_size": 5}
    got, why = acceptance.check_isolated_atoms(
        cfg, {"Al": -1.0005, "O": -2.0005}, tol=0.01)
    check("E_iso: a map within tolerance is accepted",
          got is not None and why is None, why)
    check("E_iso: the mean is composition-weighted",
          abs(acceptance.mean_iso({"Al": -1.0, "O": -2.0}, {"Al": 2, "O": 3})
              + 1.6) < 1e-9)
    _, why = acceptance.check_isolated_atoms(cfg, {"Al": -1.0}, tol=0.01)
    check("E_iso: a map without an element is refused", why is not None, why)
    _, why = acceptance.check_isolated_atoms(cfg, {"Al": -1.0, "O": -2.5}, tol=0.01)
    check("E_iso: a value outside tolerance is refused", why is not None, why)
    _, why = acceptance.check_isolated_atoms(
        {"composition": {"Al": 2}, "e_isolated_atom_by_element": {}},
        {"Al": -1.0}, tol=0.01)
    check("E_iso: without a master reference the map is refused",
          why is not None, why)

    n = 5
    seed = chain.geometry_seed(chain.ZERO_HASH, 0)
    species = structure_generator.assign_species(
        n, {"composition": {"Al": 2, "O": 3}}, seed=seed)
    dft = {"geometry": [[0.0, 0.0, 0.0]] * n,
           "forces_ev_ang": [[0.0, 0.0, 0.0]] * n,
           "species": [str(s) for s in species],
           "energy_ev": -10.0,
           "e_isolated_atom": {"Al": -1.0, "O": -2.0},
           "e_isolated_atom_ev": -1.6,
           "e_binding_per_atom_ev": (-1.6 * n + 10.0) / n}
    header = {"seq": 1, "n_atoms": n, "composition": {"Al": 2, "O": 3},
              "prev_id": chain.ZERO_HASH, "nonce": 0,
              "dft_sha256": chain.dft_sha256(dft)}
    probs = chain._dft_problems(header, dft, deep=False)
    check("E_iso: a consistent block-1 dft passes", not probs, probs[:2])
    probs = chain._dft_problems(dict(header, seq=2), dft, deep=False)
    check("E_iso: the map in the first computed block (seq 2) passes",
          not probs, probs[:2])
    probs = chain._dft_problems(dict(header, seq=3), dft, deep=False)
    check("E_iso: the map outside the first computed block is refused",
          any("first computed block" in p for p in probs), probs[:2])
    wrong = dict(dft, e_isolated_atom={"Al": -1.0})
    probs = chain._dft_problems(
        dict(header, dft_sha256=chain.dft_sha256(wrong)), wrong, deep=False)
    check("E_iso: a map that misses an element is refused",
          any("composition" in p for p in probs), probs[:2])
    bad = dict(dft, e_binding_per_atom_ev=0.0)
    probs = chain._dft_problems(
        dict(header, dft_sha256=chain.dft_sha256(bad)), bad, deep=False)
    check("E_iso: E_binding must follow from the map and E",
          any("e_binding" in p for p in probs), probs[:2])

    # block 1 of a real chain: the chain, not the local cache, is the source
    tmp = tempfile.mkdtemp(prefix="e_iso_chain_")
    try:
        addr = bech("ef")
        wfn = os.path.join(tmp, "state.wfn")
        make_wfn(wfn)
        sha, rel = chain.store_blob(tmp, wfn)
        dft1 = block_dft(tmp)
        dft1["e_isolated_atom"] = {"Cu": -1306.140389}
        dft1["e_isolated_atom_ev"] = -1306.140389
        dft1["e_binding_per_atom_ev"] = (-1306.140389 * 2 + 42.0) / 2
        cp2k = {"cp2k_version": "2024.3",
                "cp2k_build": cp2k_runner.CP2K_BUILD_CPU,
                "cp2k_params": dict(chain.consensus.CP2K_PROFILE)}
        chain.write_block(tmp, "Cu", 2, sha, rel,
                          [chain.make_coinbase(1, addr)], dft=dft1, **cp2k)
        c = dict(app_cfg)
        c.update({"output_dir": tmp, "composition": {"Cu": 1},
                  "e_isolated_atom": -999.0})
        check("E_iso: later blocks take the value from block 1",
              abs(acceptance.e_iso_from_chain(chain, c) + 1306.140389) < 1e-6,
              acceptance.e_iso_from_chain(chain, c))
        vc = chain.verify_chain(tmp, "Cu")
        check("E_iso: a chain with the map verifies", vc["ok"], vc["problems"][:2])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # worker side: the composite task runs one isolated atom per element
    calls = []
    old_iso = cp2k_runner.calculate_isolated_atom_energy
    cp2k_runner.calculate_isolated_atom_energy = (
        lambda piece: calls.append(piece["element"]) or -1.5)
    wdir = tempfile.mkdtemp(prefix="iso_w_")
    try:
        m, prob = worker.compute_isolated_atoms(
            [{"element": "Al", "potential": "x"},
             {"element": "O", "potential": "y"}],
            {"output_dir": wdir}, logging.getLogger("e_iso_test"))
    finally:
        cp2k_runner.calculate_isolated_atom_energy = old_iso
        shutil.rmtree(wdir, ignore_errors=True)
    check("E_iso: the composite task runs every element",
          prob is None and m == {"Al": -1.5, "O": -1.5}
          and calls == ["Al", "O"], (m, prob, calls))


def reorg_v17_tests():
    print("\n--- 64. v17 branches: the size follows the branch's times ---")
    C = chain.consensus

    class _Prefix:
        def __init__(self, spacing, count):
            self.spacing = spacing
            self.count = count

        def block_times(self, _dir):
            t = 1_700_000_000
            out = []
            for h in range(self.count):
                out.append((t, C.stage_for_height(h)["n_atoms"]))
                t += self.spacing
            return out

    pcfg = {"formula_size": 1, "output_dir": "/nonexistent/prefix"}
    sched, window, prev = reorg.branch_schedule(
        pcfg, _Prefix(1200, 170), 170)
    check("v17 branch: a slow prefix lowers the size",
          sched.n_at(170) == 4, sched.n_at(170))
    check("v17 branch: the window is the last 11 prefix times",
          len(window) == 11 and prev == 1_700_000_000 + 169 * 1200,
          (len(window), prev))

    fast, _, _ = reorg.branch_schedule(
        pcfg, _Prefix(1, 170), 170)
    check("v17 branch: a fast prefix holds the size",
          fast.n_at(170) == 5, fast.n_at(170))


def paths_tests():
    print("\n--- 65. project root: repo vs sandbox ---")
    from dftnet.core.paths import project_root

    repo = tempfile.mkdtemp(prefix="repo_")
    try:
        os.makedirs(os.path.join(repo, "src", "dftnet", "worker"))
        with open(os.path.join(repo, "src", "config.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        with open(os.path.join(repo, "src", "dftnet", "__init__.py"), "w",
                  encoding="utf-8") as f:
            f.write("")
        inner = os.path.join(repo, "src", "dftnet", "worker")
        # <repo>/src also looks like a sandbox (config.json + dftnet/) - the
        # worker used to keep its wallet and logs in src/results because of it.
        check("paths: a nested repo dir resolves to the repo root",
              project_root(inner) == repo, project_root(inner))
    finally:
        shutil.rmtree(repo, ignore_errors=True)

    box = tempfile.mkdtemp(prefix="box_")
    try:
        os.makedirs(os.path.join(box, "dftnet"))
        with open(os.path.join(box, "config.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        check("paths: a sandbox layout resolves to the sandbox root",
              project_root(os.path.join(box, "dftnet")) == box,
              project_root(os.path.join(box, "dftnet")))
    finally:
        shutil.rmtree(box, ignore_errors=True)


def cp2k_parsers_tests():
    print("\n--- 66. CP2K log formats: 2024.3 and 2026.2 ---")
    tmp = tempfile.mkdtemp(prefix="cp2k_log_")
    try:
        cases = [
            (" ENERGY| Total FORCE_EVAL ( QS ) energy [a.u.]:              -96.0199804142\n",
             -96.0199804142),
            (" ENERGY| Total FORCE_EVAL ( QS ) energy [hartree]            -47.999774413242449\n",
             -47.999774413242449),
        ]
        for i, (line, want) in enumerate(cases):
            p = os.path.join(tmp, f"energy{i}.out")
            with open(p, "w", encoding="utf-8") as f:
                f.write(line)
            got = cp2k_runner.parse_energy(p)
            check(f"energy line {i + 1} is parsed", abs(got - want) < 1e-12, got)

        p = os.path.join(tmp, "forces2026.out")
        with open(p, "w", encoding="utf-8") as f:
            f.write(
                " FORCES| Atomic forces [hartree/bohr]\n"
                " FORCES|   Atom     x               y               z               |f|\n"
                " FORCES|      1  1.12222125E-12  1.12246480E-12  1.12540421E-12   1.94572413E-12\n"
                " FORCES|      2 -1.00000000E-02  2.00000000E-02 -3.00000000E-02   3.74165739E-02\n"
                " FORCES| Sum     1.12222125E-12  1.12246480E-12  1.12540421E-12\n")
        got = cp2k_runner.parse_forces(p)
        check("2026.2 forces block is parsed",
              len(got) == 2 and abs(got[1][0] + 0.01) < 1e-12, got)

        p = os.path.join(tmp, "forces2024.out")
        with open(p, "w", encoding="utf-8") as f:
            f.write(
                " ATOMIC FORCES in [a.u.]\n"
                " # Atom   Kind   Element       X           Y           Z          |F|\n"
                "      1      1      Cu       0.001000   -0.002000    0.003000     0.003742\n"
                " SUM OF ATOMIC FORCES           0.001000   -0.002000    0.003000\n")
        got = cp2k_runner.parse_forces(p)
        check("2024.3 forces block is parsed",
              len(got) == 1 and abs(got[0][2] - 0.003) < 1e-12, got)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def startup_smoke_tests():
    print("\n--- 61. Startup gates moved to src/master/startup.py ---")
    tmp = tempfile.mkdtemp(prefix="startup_")
    cfg = dict(app_cfg)
    cfg["output_dir"] = tmp
    ctx = startup.StartupContext(
        cfg=cfg, secure=False, bind="127.0.0.1",
        loopback_hosts=guards.LOOPBACK_HOSTS, blobs=blobs.app_blobs(),
        state=master_state, password=lambda: None,
        quarantine_sweep=lambda: 0, load_id_set=lambda path: set(),
        queue_lock=main._STATE.task_queue_lock, sync_stage=lambda why: None)
    try:
        startup.check_chain_charge(ctx)
        startup.check_chain_chemistry(ctx)
        startup.check_chain_at_startup(ctx)
        check("startup: the gates pass on an empty chain", True)
    except SystemExit as e:
        check("startup: the gates pass on an empty chain", False, f"exit {e.code}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def forks_tests():
    print("\n--- 60. Fork candidates: work = n^3 (difficulty), first-seen, limits ---")
    from dftnet.master import forks
    from dftnet.protocol.block import format_block_time

    t = 1_700_000_000
    h2 = {"n_atoms": 2, "created_at": format_block_time(t)}
    check("forks: work is the difficulty n^3", forks.block_work(h2) == 8,
          forks.block_work(h2))
    check("forks: how long a block took buys no work (v24)",
          forks.block_work(h2, t - 10 ** 6) == 8
          and forks.block_work(h2, t - 10) == 8)
    check("forks: a missing time does not change the work",
          forks.block_work({**h2, "created_at": None}) == 8)
    check("forks: an invalid n has no work",
          forks.block_work({"n_atoms": 0, "created_at": format_block_time(t)}) == 0)
    check("forks: n=3 is 27, whatever the time",
          forks.block_work({"n_atoms": 3, "created_at": format_block_time(t)}) == 27)

    later = {**h2, "created_at": format_block_time(t + 5)}
    check("forks: cumulative work is the sum of difficulties",
          forks.headers_work([h2, later], t) == 16,
          forks.headers_work([h2, later], t))

    tmp = tempfile.mkdtemp(prefix="forks_")
    try:
        store = forks.ForkStore()

        def cand(tip, work, seq, headers=None, local=1):
            return {"peer": "http://p", "ancestor": 0, "tip_seq": seq,
                    "tip_block_id": tip, "work": work, "local_work": local,
                    "headers": headers or [h2], "status": "seen"}

        first = store.record(tmp, "c" * 64, cand("a" * 64, 100, 2), now=1000)
        again = store.record(tmp, "c" * 64, cand("a" * 64, 120, 2), now=2000)
        check("forks: first-seen survives a repeated sighting",
              first["first_seen"] == 1000 and again["first_seen"] == 1000,
              (first["first_seen"], again["first_seen"]))
        check("forks: a repeated sighting keeps the better work",
              again["work"] == 120, again["work"])

        store.record(tmp, "c" * 64, cand("b" * 64, 200, 3), now=1500)
        listed = store.list(tmp)
        check("forks: candidates are sorted by work",
              [b["tip_block_id"] for b in listed] == ["b" * 64, "a" * 64],
              [b["work"] for b in listed])

        store.record(tmp, "c" * 64, cand("e" * 64, 120, 4), now=1200)
        equal = [b["tip_block_id"] for b in store.list(tmp)
                 if b["work"] == 120]
        check("forks: equal work keeps first-seen order",
              equal == ["a" * 64, "e" * 64], equal)

        # TTL: the oldest sighting is dropped by the next record call.
        store.record(tmp, "c" * 64, cand("f" * 64, 1, 5), now=2000 + forks.FORK_TTL_SEC + 1)
        tips = {b["tip_block_id"] for b in store.list(tmp)}
        check("forks: expired candidates are dropped",
              "a" * 64 not in tips and "f" * 64 in tips, len(tips))

        for n in range(20):
            store.record(tmp, "c" * 64,
                         cand(f"{n:064x}", 1000 + n, 10 + n),
                         now=3000)
        check("forks: the branch count is bounded",
              len(store.list(tmp)) <= forks.FORK_MAX_BRANCHES,
              len(store.list(tmp)))

        summary = store.summary(tmp, 5, "h" * 64)
        check("forks: the summary marks a heavier branch",
              summary["ok"] and any(b["heavier"] for b in summary["branches"]),
              summary["branches"][:1])
        check("forks: the summary ships a header count, not the headers",
              all(isinstance(b.get("headers"), int)
                  for b in summary["branches"]))

        canonical = {int(b["tip_seq"]): b["tip_block_id"]
                     for b in store.list(tmp)}
        store.drop_canonical(tmp, canonical)
        check("forks: a candidate that became canonical is forgotten",
              not store.list(tmp), len(store.list(tmp)))
        store.reset()

        # 9.1: only work that passed CP2K here can defend a chain or justify a
        # switch; a structural fast-sync tail is provisional (a claim).
        from dftnet.master.dft_status import DftStatus

        class _LocalChain:
            def __init__(self, headers):
                self.headers = headers

            def list_blocks(self, _d):
                return [{"seq": s, "path": f"b{s}",
                         "block_id": h["block_id"]}
                        for s, h in sorted(self.headers.items())]

            def read_header(self, path):
                return self.headers[int(str(path)[1:])]

        heads = {1: {"block_id": "1" * 64, "n_atoms": 2},
                 2: {"block_id": "2" * 64, "n_atoms": 3},
                 3: {"block_id": "3" * 64, "n_atoms": 4}}
        chain9 = _LocalChain(heads)
        status9 = DftStatus(tmp)
        status9.mark(1, "1" * 64, True)
        status9.mark(2, "f" * 64, True)   # SOME block verified at this height
        status9.mark(3, "3" * 64, True)
        split = forks.segment_work(chain9, tmp, 0, status9)
        check("9.1: verified work counts only the exact block_id (8 + 64)",
              split == (72, 27), split)
        check("9.1: without a status map all local work counts as verified",
              forks.segment_work(chain9, tmp, 0) == (99, 0),
              forks.segment_work(chain9, tmp, 0))
        check("9.1: the ancestor itself is outside the segment",
              forks.segment_work(chain9, tmp, 1, status9) == (64, 27),
              forks.segment_work(chain9, tmp, 1, status9))
        check("9.1: a verified branch must beat verified work, ties keep ours",
              forks.branch_is_better(73, 72)
              and not forks.branch_is_better(72, 72)
              and not forks.branch_is_better(71, 72))

        store2 = forks.ForkStore()
        store2.record(tmp, "c" * 64,
                      {"tip_block_id": "t" * 64, "tip_seq": 3, "work": 80,
                       "local_work": 99, "local_verified": 72,
                       "provisional_work": 27, "headers": [h2]}, now=10)
        store2.record(tmp, "c" * 64,
                      {"tip_block_id": "u" * 64, "tip_seq": 3, "work": 72,
                       "local_work": 99, "local_verified": 72,
                       "headers": [h2]}, now=11)
        view2 = {b["tip_block_id"]: b
                 for b in store2.summary(tmp, 3, "h" * 64)["branches"]}
        check("9.1: the panel ranks a branch against verified work only",
              view2["t" * 64]["heavier"] is True
              and view2["u" * 64]["heavier"] is False,
              view2)
        check("9.1: the panel reports the provisional part separately",
              view2["t" * 64]["local_verified"] == 72
              and view2["t" * 64]["provisional_work"] == 27,
              view2["t" * 64])
        store2.reset()

        # The final gate under the lock: a branch that does not beat our
        # VERIFIED work is stale, and the chain is never touched.
        from dftnet.master import sync as sync9

        touched = []

        class _LockChain(_LocalChain):
            def truncate_chain(self, *_a):
                touched.append("truncate")
                return [], []

        res9 = sync9.reorg_locked(
            "http://p", 0, 3, tmp, [],
            cfg={"output_dir": tmp, "dft_status": status9},
            chain=_LockChain(heads), blobs=None,
            store_block=lambda *a: [], local_head=lambda: (3, "3" * 64),
            requeue_orphan_txs=lambda *a: None, deadline_sec=5, trf=str,
            branch_work=72)
        check("9.1: equal verified work does not even roll the chain back",
              res9.get("stale") is True and not touched, (res9, touched))

        # The attack: a fake branch claims far more n^3 than our verified work.
        # It passes the cheap rank by claim, but the deep pass refuses it, so the
        # verified chain is never replaced by unverified blocks.
        import threading as _th

        from dftnet.master import peer_http as peer_http9

        applied = []

        class _BranchChain(_LocalChain):
            def previous_hash(self, _d, _s):
                return "a" * 64

            def read_block_bytes(self, data):
                return ({"block_id": "id" + data.decode(), "n_atoms": 10},
                        {}, [], [])

            def truncate_chain(self, *_a):
                applied.append("truncate")
                return [], []

            def restore_blocks(self, _removed):
                pass

        branch9 = [(2, b"fake2"), (3, b"fake3")]
        saved_pre = sync9.reorg.precheck_branch
        saved_fetch = peer_http9.fetch_block
        saved_chain = sync9.chain_handle
        sync9.reorg.precheck_branch = lambda *a, **k: None
        peer_http9.fetch_block = lambda p, s, limit_bytes=None: dict(branch9)[s]
        sync9.chain_handle = _BranchChain(heads)
        try:
            res10 = sync9.reorg_from_peer(
                "http://p", 1, 3,
                cfg={"output_dir": tmp, "element": "Cu",
                     "dft_status": status9},
                busy=_th.Event(), chain_lock=_th.RLock(),
                bad_peer=lambda *a: None, local_head=lambda: (3, "3" * 64),
                requeue_orphan_txs=lambda *a: None,
                prune_mempool=lambda *a: None, sync_stage=lambda *a: None,
                block_max_bytes=1 << 20, max_blocks=64, max_bytes=1 << 24,
                deadline_sec=5, tr=str, trf=lambda s, **k: s,
                fetch_blob=lambda *a, **k: None,
                branch_check=lambda *a, **k: (False, ["E differs"]),
                store_block=lambda *a: applied.append("store") or [],
                charge_branch=lambda *a, **k: True, deep_deadline_sec=60)
        finally:
            sync9.reorg.precheck_branch = saved_pre
            peer_http9.fetch_block = saved_fetch
            sync9.chain_handle = saved_chain
        check("9.1: a fake heavier branch is stopped by the deep check",
              res10.get("accepted") == 0 and not applied, (res10, applied))

        # Lazy verification re-checks a block that is ALREADY on disk: it must
        # use write=False, otherwise accept_peer_block refuses it with "a block
        # with seq N already exists" and nothing is ever verified.
        from dftnet.master.lazy_verify import LazyVerifier

        seen_kw = {}

        class _Wiring:
            def accept(self, peer, seq, head, data, **kw):
                seen_kw.update(kw)
                return False, ["stub"]

        existing = os.path.join(tmp, "existing.zip")
        with open(existing, "wb") as f:
            f.write(b"x")
        status10 = DftStatus(tmp)
        verifier = LazyVerifier(
            {"output_dir": tmp, "dft_status": status10},
            None, wiring=lambda: _Wiring(), peers=lambda: ["http://p"])
        verifier._verify(2, [
            {"seq": 1, "block_id": "1" * 64, "path": existing},
            {"seq": 2, "block_id": "2" * 64, "path": existing}])
        check("9.1: lazy verification of an existing block is not the write path",
              seen_kw.get("write") is False
              and seen_kw.get("charge") is False, seen_kw)

        # Equal height is a fork too: a lighter branch must not trigger a reorg.
        from dftnet.master import sync as sync_mod

        class _Resp:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return {"element": "Cu", "height": 5,
                        "head_sha256": "z" * 64,
                        # same network: it is a fork, not a foreign genesis
                        "forkid": "c" * 64}

        old_get = sync_mod.peer_http.get
        sync_mod.peer_http.get = lambda *a, **k: _Resp()
        try:
            seen = []

            def observe_light(peer, remote, head):
                return {"ok": True, "better": False, "work": 10,
                        "local_work": 20, "ancestor": 2}

            res = sync_mod.sync_from_peer(
                "http://p", cfg={"element": "Cu", "output_dir": tmp,
                                 "genesis_id": "c" * 64},
                client=lambda: None, fetch_block=lambda *a, **k: None,
                accept_block=lambda *a, **k: (False, ["unused"]),
                verify_budget_error=RuntimeError,
                local_head=lambda: (5, "y" * 64),
                bad_peer=lambda *a: None, prune_mempool=lambda *a: None,
                sync_stage=lambda *a: None,
                reorg_from_peer=lambda *a: seen.append(a) or {},
                fork_limits=(8, 1024, 1.0), tr=str, bad_cooldown=1,
                observe_fork=observe_light)
            check("forks: a lighter equal-height branch is ignored",
                  res.get("ok") and res.get("not_heavier") and not seen, res)

            def observe_heavy(peer, remote, head):
                return {"ok": True, "better": True, "work": 30,
                        "local_work": 20, "ancestor": 2}

            res = sync_mod.sync_from_peer(
                "http://p", cfg={"element": "Cu", "output_dir": tmp,
                                 "genesis_id": "c" * 64},
                client=lambda: None, fetch_block=lambda *a, **k: None,
                accept_block=lambda *a, **k: (False, ["unused"]),
                verify_budget_error=RuntimeError,
                local_head=lambda: (5, "y" * 64),
                bad_peer=lambda *a: None, prune_mempool=lambda *a: None,
                sync_stage=lambda *a: None,
                reorg_from_peer=lambda *a: seen.append(a) or {"accepted": 2},
                fork_limits=(8, 1024, 1.0), tr=str, bad_cooldown=1,
                observe_fork=observe_heavy)
            check("forks: a heavier equal-height branch is applied",
                  res.get("accepted") == 2 and len(seen) == 1, res)
        finally:
            sync_mod.peer_http.get = old_get
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def utxo_commit_tests():
    print("\n--- 62. UTXO commitment: trie root, snapshots, proofs (v30) ---")
    import copy
    import hashlib
    import zipfile

    from dftnet.core import reasons as rc9

    # The commitment is a Patricia trie: an update copies one path and must
    # give the same root as a fresh rebuild; a proof rebuilds the root too.
    def _entry(i, value):
        return {"value": value, "address": "d" * 10,
                "addresses": ["d" * 10],
                "policy": {"type": "p2pkh", "address": "d" * 10},
                "height": i, "coinbase": True}

    def _ref(items):
        out = {}
        for text, entry in items.items():
            tid, vout = text.rsplit(":", 1)
            out[(tid, int(vout))] = entry
        return out

    trie = chain.utxo_trie.Trie.from_items({})
    current = {}
    for i in range(24):
        key = f"{i:064x}:0"
        current[key] = _entry(i, 10 + i)
        trie = trie.set_entry(key, current[key])
    check("utxo: an incremental root equals a fresh rebuild",
          trie.root_hash() == chain.utxo_trie.Trie.from_items(
              _ref(current)).root_hash())
    for i in range(0, 24, 3):
        trie = trie.remove_key(f"{i:064x}:0")
        current.pop(f"{i:064x}:0")
    check("utxo: a deletion keeps the incremental root canonical",
          trie.root_hash() == chain.utxo_trie.Trie.from_items(
              _ref(current)).root_hash())
    ok_paths = True
    for key, entry in current.items():
        prf = trie.proof(key)
        if not prf or not chain.utxo_trie.verify_path(
                key, entry, prf["path"], trie.root_hash()):
            ok_paths = False
            break
    check("utxo: every trie proof rebuilds the root", ok_paths)

    tmp = tempfile.mkdtemp(prefix="utxo_commit_")
    try:
        from dftnet.protocol import crypto
        from dftnet.protocol import pq as pq_sig

        seed = bytes(range(32))
        pub = crypto.public_key_from_seed(seed)
        pq_pub = pq_sig.public_from_seed(pq_sig.seed_from_ed25519(seed))
        addr = crypto.address_v2_from_keys(pub, pq_pub)

        def add_block(seq: int, value: int = 100) -> str:
            sha = hashlib.sha256(f"state-{seq}".encode()).hexdigest()
            cb = chain.make_coinbase(seq, addr, value)
            return chain.write_block(tmp, "Cu", 2, sha, f"blobs/{sha}.wfn",
                                     [cb])

        p1 = add_block(1)
        add_block(2)
        # The header commits to the set AFTER the block, and the same set built
        # independently from the files gives the same root.
        h2 = chain.read_header(chain.list_blocks(tmp)[-1]["path"])
        after = chain.utxo_set(tmp, before_seq=3)
        check("utxo: the header carries a 64-hex root",
              isinstance(h2.get("utxo_root"), str)
              and len(h2["utxo_root"]) == 64, h2.get("utxo_root"))
        check("utxo: the root is the set after the block",
              chain.root_of(after) == h2["utxo_root"],
              (chain.root_of(after), h2["utxo_root"]))
        check("utxo: the root is computed in the canonical (txid, vout) order",
              chain.root_of(dict(reversed(list(after.items()))))
              == h2["utxo_root"])
        check("utxo: block 1 has no unspent outputs of its predecessor",
              chain.read_header(p1).get("utxo_root") is not None)

        # A snapshot is provable against the header root; a changed leaf, a
        # changed claimed root and a foreign expected root are all refused.
        snap = chain.snapshot(tmp, 2)
        check("utxo: a snapshot of a height is served",
              snap.get("ok") and snap.get("count") == len(after), snap)
        verdict = chain.verify_snapshot(snap, expect_root=h2["utxo_root"])
        check("utxo: a snapshot verifies against the header root",
              verdict.get("ok"), verdict)
        forged = copy.deepcopy(snap)
        forged["entries"][0]["value"] += 1
        check("utxo: a changed leaf breaks the snapshot",
              not chain.verify_snapshot(forged,
                                        expect_root=h2["utxo_root"])["ok"])
        check("utxo: a foreign expected root is refused",
              not chain.verify_snapshot(snap, expect_root="0" * 64)["ok"])

        key = snap["entries"][0]["key"]
        prf = chain.proof(tmp, 2, key)
        check("utxo: an inclusion proof is served",
              prf.get("ok") and prf.get("key") == key, prf.get("reason"))
        check("utxo: the proof verifies against the root",
              chain.verify_proof(prf["key"], prf["entry"],
                                 prf["path"], prf["utxo_root"]))
        check("utxo: the proof does not verify for another leaf",
              not chain.verify_proof(prf["key"],
                                     dict(prf["entry"], value=1),
                                     prf["path"],
                                     prf["utxo_root"]))

        # The shape of the field is part of the schema, and the block gate
        # rejects a header whose root is not the set it carries.
        probs = chain.validate_header({"version": chain.BLOCK_VERSION,
                                       "seq": 1, "utxo_root": "zz"})
        check("utxo: a non-hex root is a schema problem",
              rc9.has_code(probs, rc9.BLOCK_UTXO_ROOT), probs[:2])

        src = chain.list_blocks(tmp)[-1]["path"]
        bad = os.path.join(tmp, "tampered.zip")
        with zipfile.ZipFile(src) as zin, \
                zipfile.ZipFile(bad, "w", zipfile.ZIP_DEFLATED) as zout:
            for name in zin.namelist():
                data = zin.read(name)
                if name == "header.json":
                    header = json.loads(data)
                    header["utxo_root"] = "0" * 64
                    # Recompute block_id, so the ONLY reason to refuse is the
                    # commitment itself, not "block_id does not match".
                    header["block_id"] = chain.block_id_of(header)
                    data = json.dumps(header).encode("utf-8")
                zout.writestr(name, data)
        v = chain.verify_block(tmp, bad, expected_seq=2, require_state=False)
        check("utxo: a block whose root is not its set is rejected",
              not v["ok"] and rc9.has_code(v["problems"],
                                           rc9.BLOCK_UTXO_ROOT),
              v["problems"][:2])

        # A verified snapshot can be installed into the index (an explicit
        # operator action); a forged one is refused before anything is written.
        fresh = chain.snapshot(tmp, 2)
        installed = chain.apply_snapshot(tmp, fresh, allow_unverified=True)
        check("utxo: a verified snapshot is installed",
              installed.get("ok")
              and installed.get("installed") == len(after), installed)
        check("utxo: the installed set is the chain's own set",
              chain.utxo_set(tmp, before_seq=3) == after)
        forged_doc = copy.deepcopy(fresh)
        forged_doc["entries"][0]["value"] += 1
        check("utxo: a forged snapshot is not installed",
              not chain.apply_snapshot(tmp, forged_doc,
                                       allow_unverified=True)["ok"])

        class _Unverified:
            def is_verified(self, seq, block_id):
                return False

        check("utxo: an unverified head needs the trust flag",
              not chain.apply_snapshot(tmp, fresh, status=_Unverified())["ok"])
        check("utxo: the trust flag overrides the gate",
              chain.apply_snapshot(tmp, fresh, status=_Unverified(),
                                   allow_unverified=True)["ok"])

        # Spending removes the leaf; the branch applies to a copy, never to the
        # caller's set.
        source = {("a" * 64, 0): {
            "value": 10, "address": addr, "addresses": [addr],
            "policy": {"type": "p2pkh", "address": addr},
            "height": 1, "coinbase": True}}
        spent = {("a" * 64, 0): dict(source[("a" * 64, 0)])}
        chain.apply_txs(spent, [{
            "type": "transfer", "txid": "b" * 64,
            "inputs": [{"txid": "a" * 64, "vout": 0}],
            "outputs": [{"value": 4,
                         "policy": {"type": "p2pkh", "address": addr}}]}], 2)
        check("utxo: a spent output leaves the set, the change stays",
              ("a" * 64, 0) not in spent and len(spent) == 1, spent)
        check("utxo: root_after does not touch the caller's set",
              len(source) == 1
              and chain.root_after(source, [], 9) == chain.root_of(source))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def pq_tests():
    print("\n--- 60. Hybrid signatures: Ed25519 + ML-DSA-65 ---")
    from dftnet.protocol import pq as pq_sig

    seed = os.urandom(32)
    ed_pub = crypto.public_key_from_seed(seed)
    pq_seed = pq_sig.seed_from_ed25519(seed)
    pq_pub = pq_sig.public_from_seed(pq_seed)
    addr = crypto.address_v2_from_keys(ed_pub, pq_pub)
    policy = {"type": "p2pkh", "address": addr}

    check("pq: ML-DSA-65 sizes are FIPS 204",
          len(pq_pub) == 1952 and len(pq_sig.sign(pq_seed, b"x")) == 3309)
    check("pq: a v2 address is valid and commits to both keys",
          crypto.address_is_valid(addr)
          and len(crypto.address_payload(addr)) == 33
          and crypto.address_pq_commitment(addr) is not None)
    check("pq: the policy with a v2 address is valid",
          not chain.policy_problems(policy))

    spent_txid = "ab" * 32
    base = chain.make_transfer([{"txid": spent_txid, "vout": 0}],
                               [{"value": 900, "address": addr}],
                               forkid=TEST_FORKID)
    tid = chain.txid_of(base)
    msg = bytes.fromhex(tid)
    entry = {"key": pq_pub.hex(), "signature": pq_sig.sign(pq_seed, msg).hex()}
    base["inputs"][0]["witness"] = [{"key": ed_pub.hex(),
                                     "signature": crypto.sign(seed, msg).hex()}]
    base["pq"] = [dict(entry)]
    base["txid"] = tid
    check("pq: the pq part is not part of the txid",
          chain.txid_of(base) == chain.txid_of(dict(base, pq=[])))

    tmp = tempfile.mkdtemp(prefix="pq_")
    try:
        utxo = {(spent_txid, 0): {"value": 1000, "policy": policy,
                                  "height": 1}}
        ok, problems = chain.validate_tx(base, tmp, height=2, confirmations=0,
                                         utxo=utxo, forkid=TEST_FORKID)
        check("pq: both signatures of a hybrid spend pass", ok, problems[:2])

        no_pq = json.loads(json.dumps(base))
        del no_pq["pq"]
        ok2, p2 = chain.validate_tx(no_pq, tmp, height=2, confirmations=0,
                                    utxo=utxo, forkid=TEST_FORKID)
        check("pq: a hybrid address without ML-DSA is rejected",
              not ok2 and reasons.has_code(p2, reasons.TX_PQ_MISSING), p2[:2])

        # a foreign PQ key cannot answer the address (it commits to both keys)
        other_seed = os.urandom(32)
        foreign = {"key": pq_sig.public_from_seed(other_seed).hex(),
                   "signature": pq_sig.sign(other_seed, msg).hex()}
        wrong_key = json.loads(json.dumps(base))
        wrong_key["pq"] = [foreign]
        ok3, p3 = chain.validate_tx(wrong_key, tmp, height=2, confirmations=0,
                                    utxo=utxo, forkid=TEST_FORKID)
        check("pq: a foreign PQ key does not stand for the address",
              not ok3 and (reasons.has_code(p3, reasons.TX_PQ_MISSING)
                           or reasons.has_code(p3, reasons.TX_PQ_KEY)), p3[:2])

        bad_sig = json.loads(json.dumps(base))
        bad_sig["pq"] = [{"key": pq_pub.hex(), "signature": "00" * 3309}]
        ok4, p4 = chain.validate_tx(bad_sig, tmp, height=2, confirmations=0,
                                    utxo=utxo, forkid=TEST_FORKID)
        check("pq: a broken ML-DSA signature is rejected",
              not ok4 and reasons.has_code(p4, reasons.TX_PQ_SIGNATURE), p4[:2])

        extra = json.loads(json.dumps(base))
        extra["pq"] = [dict(entry), dict(foreign)]
        ok5, p5 = chain.validate_tx(extra, tmp, height=2, confirmations=0,
                                    utxo=utxo, forkid=TEST_FORKID)
        check("pq: an entry that answers no output is rejected",
              not ok5 and reasons.has_code(p5, reasons.TX_PQ_KEY), p5[:2])

        shaped = json.loads(json.dumps(base))
        shaped["pq"] = [{"key": "01", "signature": "02"}]
        check("pq: the list shape is checked before any crypto",
              bool(chain.tx_shape_problems(shaped)))

        # ---- an m-of-n policy with its own PQ key (option "a") ----
        conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
        ms_wallet = wallet_store.create_wallet(conn, "ms", WALLET_PW)
        ms_wallet.add_key()
        pubs2 = [k["public_key"] for k in ms_wallet.keys()[:2]]
        ms_policy = ms_wallet.attach_policy_pq(
            {"type": "m_of_n", "m": 2, "keys": pubs2})
        check("pq: an m-of-n policy takes the policy PQ commitment",
              len(str(ms_policy.get("pq_sha256"))) == 64
              and not chain.policy_problems(ms_policy))
        check("pq: a broken policy commitment is refused",
              bool(chain.policy_problems(
                  dict(ms_policy, pq_sha256="00" * 31))))
        check("pq: the PQ key is the policy's own, not a participant's",
              ms_wallet.policy_pq_sign(ms_policy, b"x")["key"]
              not in [k["pq_public_key"] for k in ms_wallet.keys()])

        # build and sign a spend of that multisig output by the same wallet
        ms_utxo = {(spent_txid, 0): {"value": 1000, "policy": ms_policy,
                                     "height": 1}}
        ms_tx = chain.make_transfer([{"txid": spent_txid, "vout": 0}],
                                    [{"value": 900, "address": addr}],
                                    forkid=TEST_FORKID)
        chain.sign_transaction(ms_tx, ms_wallet, ms_utxo)
        ms_tx["txid"] = chain.txid_of(ms_tx)
        check("pq: the multisig spend carries the policy PQ signature",
              len(ms_tx.get("pq") or []) == 1)
        ok7, p7 = chain.validate_tx(ms_tx, tmp, height=2, confirmations=0,
                                    utxo=dict(ms_utxo), forkid=TEST_FORKID)
        check("pq: a multisig spend with both signatures passes", ok7, p7[:2])

        no_ms_pq = json.loads(json.dumps(ms_tx))
        del no_ms_pq["pq"]
        ok8, p8 = chain.validate_tx(no_ms_pq, tmp, height=2, confirmations=0,
                                    utxo=dict(ms_utxo), forkid=TEST_FORKID)
        check("pq: the multisig spend without the policy PQ part is refused",
              not ok8 and reasons.has_code(p8, reasons.TX_PQ_MISSING), p8[:2])

        other_ms = wallet_store.create_wallet(conn, "ms2", WALLET_PW)
        foreign_ms = json.loads(json.dumps(ms_tx))
        foreign_ms["pq"] = [other_ms.policy_pq_sign(
            dict(ms_policy, pq_sha256=other_ms.policy_pq_commitment(
                {"type": "m_of_n", "m": 2, "keys": pubs2})),
            bytes.fromhex(ms_tx["txid"]))]
        ok9, p9 = chain.validate_tx(foreign_ms, tmp, height=2, confirmations=0,
                                    utxo=dict(ms_utxo), forkid=TEST_FORKID)
        check("pq: another wallet's policy key does not answer this policy",
              not ok9 and reasons.has_code(p9, reasons.TX_PQ_MISSING), p9[:2])

        # a plain key id is an m-of-n owner label, not a payout address
        plain = crypto.key_id_from_public(ed_pub)
        check("pq: a plain key id is refused as a payout address",
              not chain.is_address(plain)
              and bool(chain.policy_problems(
                  {"type": "p2pkh", "address": plain})))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def join_tests():
    print("\n--- 61. The most-work chain wins; nothing is configured ---")
    from dftnet.master import peer_http, sync

    tmp = tempfile.mkdtemp(prefix="join_")
    try:
        info = {"element": "Cu", "height": 3, "head_sha256": "c" * 64,
                "forkid": "a" * 64}

        class _Resp:
            def raise_for_status(self):
                return None

            def json(self):
                return info

        class _Bad:
            def mark(self, peer, cooldown):
                return None

        old_get = peer_http.get
        peer_http.get = lambda url, client=None: _Resp()
        calls: dict = {}
        try:
            def run(cfg, local=(0, None), observe=None, reorg=None):
                calls.clear()

                def _reorg(peer, ancestor, remote):
                    calls["reorg"] = (int(ancestor), int(remote))
                    return {"accepted": 2, "errors": []}

                def _observe(peer, remote, head, **kw):
                    calls["observe"] = kw.get("expected_forkid")
                    return observe or {"ok": True, "better": False,
                                       "ancestor": 0, "work": 1,
                                       "local_work": 1}

                return sync.sync_from_peer(
                    "http://peer", cfg=cfg, client=lambda: None,
                    fetch_block=lambda p, s: None,
                    accept_block=lambda *a: (False, ["no data"]),
                    verify_budget_error=RuntimeError,
                    local_head=lambda: local,
                    bad_peer=lambda *a: None,
                    prune_mempool=lambda: None,
                    sync_stage=lambda *a, **k: None,
                    reorg_from_peer=reorg or _reorg,
                    fork_limits=(8, 1 << 20, 1.0),
                    tr=lambda text, **k: text, bad_cooldown=1.0,
                    bad_peers=_Bad(),
                    observe_fork=_observe if observe is not None else None)

            # A real block 1 defines the identity on disk; the peer advertises
            # another one.
            real_dir = os.path.join(tmp, "Cu")
            os.makedirs(real_dir, exist_ok=True)
            wfn = os.path.join(real_dir, "s.wfn")
            with open(wfn, "wb") as f:
                f.write(b"x" * 1200)
            sha, rel = chain.store_blob(real_dir, wfn)
            addr = v2_addr(b"\x11" * 32)
            cb = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
            chain.write_block(real_dir, "Cu", 2, sha, rel, [cb],
                              dft=block_dft(real_dir),
                              cp2k_version="x", cp2k_build="",
                              cp2k_params=dict(chain.consensus.CP2K_PROFILE))
            identity = chain.forkid(real_dir)
            empty_dir = os.path.join(tmp, "empty")
            os.makedirs(empty_dir, exist_ok=True)

            fresh = {"element": "Cu", "output_dir": empty_dir,
                     "genesis_id": "f" * 64}
            res = run(fresh)
            check("join: an empty chain accepts only the consensus genesis",
                  bool(res.get("ignored")) and "reorg" not in calls,
                  res.get("errors"))

            family = {"element": "Cu", "output_dir": real_dir}
            # Another genesis, lighter: ignored, the peer is not quarantined.
            res = run(family, local=(1, identity),
                      observe={"ok": True, "better": False, "ancestor": 0,
                               "work": 1, "local_work": 2})
            check("join: a foreign genesis is kept out",
                  bool(res.get("ignored")) and "reorg" not in calls,
                  res.get("errors"))
            check("join: a foreign genesis is not even ranked by work",
                  calls.get("observe") is None, calls.get("observe"))

            # Another genesis, heavier: still ignored - the genesis is
            # consensus, so there is no "most work" contest from height 0.
            res = run(family, local=(1, identity),
                      observe={"ok": True, "better": True, "ancestor": 0,
                               "work": 7, "local_work": 2})
            check("join: a heavier foreign genesis is still ignored",
                  bool(res.get("ignored")) and "reorg" not in calls,
                  (res.get("accepted"), calls.get("reorg")))

            # No pin and no foreign-genesis adoption: the consensus anchor wins.
            res = run({"element": "Cu", "output_dir": empty_dir,
                       "genesis_id": "f" * 64},
                      observe={"ok": True, "better": True, "ancestor": 0,
                               "work": 9, "local_work": 1})
            check("join: a config cannot pin the chain any more",
                  bool(res.get("ignored")), res.get("errors"))
        finally:
            peer_http.get = old_get
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def node_identity_tests():
    print("\n--- 68. Node identity: the network key does not follow a wallet ---")
    import asyncio

    from dftnet.transport import http as secure_http
    from dftnet.transport import identity as node_identity
    from dftnet.transport import secure

    tmp = tempfile.mkdtemp(prefix="nodeid_")
    try:
        mpath = node_identity.path_for(tmp, "master")
        seed = node_identity.load_or_create(mpath)
        mode = stat.S_IMODE(os.stat(mpath).st_mode)
        check("node identity: a 32-byte node key is created once",
              len(seed) == 32 and node_identity.load_or_create(mpath) == seed)
        check("node identity: the file is private (0600)", mode & 0o077 == 0, oct(mode))
        w1 = node_identity.path_for(tmp, "worker", "worker 1")
        w2 = node_identity.path_for(tmp, "worker", "worker_1")
        check("node identity: a path per role and name",
              w1 != w2 and w1 == node_identity.path_for(tmp, "worker", "worker 1"))

        pub = secure.transport_public(seed)
        hello = secure.hello_payload(seed)
        wallet_seed = os.urandom(32)
        check("node identity: hello is self-signed by the node key",
              secure.verify_hello(hello) is None)
        check("node identity: hello publishes no wallet key",
              hello["ed"] != crypto.public_key_from_seed(wallet_seed).hex())

        # The point of the split: any wallet may be assigned to any role, and
        # restarting the master with another wallet keeps its network identity.
        saved_wallet = main.CONFIG.get("wallet")
        saved_root = main.CONFIG.get("results_root")
        try:
            main.CONFIG["results_root"] = tmp
            main.CONFIG["wallet"] = None
            k_no_wallet = main._transport_seed()
            main.CONFIG["wallet"] = types.SimpleNamespace(latest_key=lambda: None)
            k_empty_wallet = main._transport_seed()
            main.CONFIG["wallet"] = types.SimpleNamespace(
                latest_key=lambda: {"address": "x"},
                private_seed=lambda addr: os.urandom(32))
            k_other_wallet = main._transport_seed()
        finally:
            main.CONFIG["wallet"] = saved_wallet
            main.CONFIG["results_root"] = saved_root
        check("node identity: the master key is available without a wallet",
              len(k_no_wallet) == 32, len(k_no_wallet))
        check("node identity: the master key ignores the wallet",
              k_empty_wallet == k_no_wallet == k_other_wallet)
        check("node identity: the master key is the one on disk",
              k_no_wallet == node_identity.load(node_identity.path_for(tmp, "master")))
        check("node identity: a wallet change does not move the TOFU pin",
              secure.transport_public(k_other_wallet) == pub)
        trust = os.path.join(tmp, "worker_trust.json")
        secure.TrustStore(trust).pin("http://127.0.0.1:8000", pub.hex())
        check("node identity: what workers pin is the node key",
              secure.TrustStore(trust).get("http://127.0.0.1:8000") == pub.hex())

        # One wallet may drive both ends (a master and a worker on one wallet):
        # the envelope must still open when both sides use the same node key.
        priv, own = secure.transport_keypair(seed)
        env = secure.seal_request(seed, own, "POST", "/register-worker",
                                  body=b'{"name": "w"}')
        opened = secure.open_request(priv, own, env, "/register-worker",
                                     secure.ReplayGuard())
        check("node identity: one wallet can drive both ends of an envelope",
              opened[1] == "POST" and opened[4] == b'{"name": "w"}', opened[4])

        bad = os.path.join(tmp, "node", "broken.json")
        with open(bad, "w", encoding="utf-8") as f:
            f.write('{"v": 99, "seed": "' + "00" * 32 + '"}')
        try:
            node_identity.load_or_create(bad)
            refused = False
        except node_identity.IdentityError:
            refused = True
        check("node identity: a bad file is refused, not silently regenerated",
              refused)

        # the route learns the node key from the envelope, not from the body
        node_seed = os.urandom(32)
        seen = {}

        async def app_capture(scope, receive, send):
            seen.update(scope)
            await send({"type": "http.response.start", "status": 200,
                        "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})

        mid = secure_http.SecureASGIMiddleware(
            app_capture, seed_provider=lambda: node_seed)
        x_pub = secure.transport_public(node_seed)
        env = secure.seal_request(node_seed, x_pub, "POST", "/register-worker",
                                  body=b"{}")
        raw = json.dumps(env).encode()

        async def receive():
            return {"type": "http.request", "body": raw, "more_body": False}

        async def send(_msg):
            return None

        scope = {"type": "http", "method": "POST", "path": "/register-worker",
                 "query_string": b"", "client": ("127.0.0.1", 1234),
                 "headers": [(b"x-secure", b"1"),
                             (b"content-length", str(len(raw)).encode())]}
        asyncio.run(mid(scope, receive, send))
        check("node identity: the route sees the key the envelope proved",
              seen.get("secure_from") == x_pub.hex(), seen.get("secure_from"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def wallet_dir_tests():
    print("\n--- 69. Master CLI: --wallet-dir for a second master ---")
    saved_argv = list(sys.argv)
    try:
        sys.argv = ["main.py", "--wallet", "master", "--results-dir", "results2"]
        plain = startup.get_args()
        sys.argv = ["main.py", "--wallet", "master", "--wallet-dir", "/tmp/shared"]
        args = startup.get_args()
    finally:
        sys.argv = saved_argv
    check("--wallet-dir is parsed", args.wallet_dir == "/tmp/shared", args.wallet_dir)
    check("--results-dir is still parsed", str(plain.results_dir) == "results2")
    check("the wallet dir is optional", plain.wallet_dir is None, plain.wallet_dir)

    class FakeWallet:
        name = "master"

        def keys(self):
            return [{"id": 1}]

        def latest_key(self):
            return {"id": 1, "address": "dft1qexample"}

    seen = {}
    real_open, real_wallet = wallet_store.open_wallets, wallet_store.open_wallet

    def fake_open(dirpath):
        seen["dir"] = dirpath
        return object()

    def fake_wallet(conn, name, password):
        seen["name"], seen["password"] = name, password
        return FakeWallet()

    wallet_store.open_wallets, wallet_store.open_wallet = fake_open, fake_wallet
    try:
        ctx = types.SimpleNamespace(
            cfg={"wallet_dir": "/results/wallets"},
            args=types.SimpleNamespace(wallet="master", wallet_dir="/shared/wallets"),
            password=lambda: "secret")
        startup.configure_payout(ctx)
        check("configure_payout uses --wallet-dir", seen.get("dir") == "/shared/wallets", seen)
        check("the wallet name and password are unchanged",
              seen.get("name") == "master" and seen.get("password") == "secret")
        ctx2 = types.SimpleNamespace(
            cfg={"wallet_dir": "/results/wallets"},
            args=types.SimpleNamespace(wallet="master", wallet_dir=None),
            password=lambda: "secret")
        startup.configure_payout(ctx2)
        check("without the flag the results wallet store is used",
              seen.get("dir") == "/results/wallets", seen)
    finally:
        wallet_store.open_wallets, wallet_store.open_wallet = real_open, real_wallet


TEST_GROUPS = (
    pq_tests,
    worker_tests,
    queue_tests,
    restart_tests,
    master_state_tests,
    identity_tests,
    chain_tests,
    wire_tests,
    audit11_tests,
    audit12_tests,
    audit14_tests,
    audit15_tests,
    audit16_tests,
    audit17_tests,
    frames_drop_orphan_tests,
    wallet_tests,
    worker_registry_tests,
    peer_tests,
    busy_tests,
    session_takeover_tests,
    lease_tests,
    master_geometry_tests,
    ready_binding_tests,
    money_int_tests,
    dft_units_tests,
    audit3_tests,
    audit4_tests,
    audit5_tests,
    transport_ticket_tests,
    worker_profile_tests,
    audit5_d_tests,
    ready_quota_v2_tests,
    chain_index_tests,
    chain_utxo_index_tests,
    audit6_tests,
    audit6_batch3_tests,
    cluster_settings_tests,
    config_help_tests,
    audit7_tests,
    audit8_tests,
    worker_multi_master_tests,
    elements_catalog_tests,
    state_storage_tests,
    reward_format_tests,
    build_tests,
    rfc8032_tests,
    mempool_policy_tests,
    audit18_tests,
    wfn_limits_tests,
    format_vector_tests,
    peer_budget_tests,
    audit19_tests,
    wave_a_tests,
    wave_b_tests,
    wave_c_tests,
    policy_tests,
    address_tests,
    htlc_tests,
    gossip_tests,
    audit20_tests,
    sync_smoke_tests,
    registration_guard_tests,
    startup_smoke_tests,
    e_iso_block1_tests,
    reorg_v17_tests,
    paths_tests,
    cp2k_parsers_tests,
    schedule_v17_tests,
    forks_tests,
    utxo_commit_tests,
    join_tests,
    node_identity_tests,
    wallet_dir_tests,
)


def group_names() -> list[str]:
    """Test group names as they appear in --list and --only."""
    return [fn.__name__.removesuffix("_tests") for fn in TEST_GROUPS]


def _run_tests(only: set[str] | None = None) -> int:
    """Run every group, or only the ones named in `only`."""
    selected = [fn for fn in TEST_GROUPS
                if only is None or fn.__name__.removesuffix("_tests") in only]
    if not selected:
        print("no test group matches: " + ", ".join(sorted(only or ())))
        print("available: " + ", ".join(group_names()))
        return 2
    # CP2K is not needed: state acceptance is checked by master_state_tests
    for fn in selected:
        fn()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print("\n" + "=" * 60)
    print(f"TOTAL: {passed}/{len(RESULTS)} checks passed"
          + ("" if only is None else f" (groups: {', '.join(sorted(only))})"))
    failed = [n for n, ok, _ in RESULTS if not ok]
    if failed:
        print("FAILED: " + "; ".join(failed))
    print("=" * 60)
    return 0 if not failed else 1


def _parse_args(argv: list[str]) -> tuple[bool, set[str] | None] | None:
    """--list, --only a,b: returns (listing, names) or None on a bad flag."""
    listing, only = False, None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--list":
            listing = True
        elif arg.startswith("--only="):
            only = {s.strip() for s in arg.split("=", 1)[1].split(",") if s.strip()}
        elif arg == "--only":
            i += 1
            if i >= len(argv):
                print("--only needs a value, e.g. --only peer,reorg")
                return None
            only = {s.strip() for s in argv[i].split(",") if s.strip()}
        else:
            print(f"unknown option {arg!r}; try --list or --only name,name")
            return None
        i += 1
    return listing, only


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
