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

import functools
import hashlib
import json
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
            requeue=None,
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


class PlainTextResponse:
    def __init__(self, content=None, status_code=200, headers=None,
                 media_type="text/plain"):
        self.content = content
        self.status_code = status_code
        self.headers = headers or {}
        self.media_type = media_type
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
        check("the OT verify run leaves the virtual gap to the gap pass",
              res.get("gap") is None)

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
          a["pubkey_hash"][:12] + "...")
    check("different names give different ids", a["pubkey_hash"] != b["pubkey_hash"])
    check("every run gives a new pair",
          identity.make_identity("alpha")["pubkey_hash"] != a["pubkey_hash"])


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
        check("tx_fee(coinbase) - int 0", type(fee_cb) is int and fee_cb == 0, repr(fee_cb))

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
          wire.encode("\u00e9") == b"\x05\x02\xc3\xa9", wire.encode("\u00e9").hex())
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
         "## \u041f\u0440\u0438\u043c\u0435\u0440\u044b (\u044d\u0442\u0430\u043b\u043e\u043d\u043d\u044b\u0435 \u0432\u0435\u043a\u0442\u043e\u0440\u044b)"),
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
              key["address"][:12] + "...")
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

    global main, cp2k_runner, cp2k_run, identity, chain
    global app_cfg, bad_peers, state_q, quota, quotas, limits, VERIFY, peer_http, netpolicy, reorg, sync, mempool, peers, policy, admin_routes, chain_routes, worker_routes, guards, session_routes
    global crypto, consensus, wallet_store, wallet_file, wallet, money, reasons
    global gossip, peerloop, peer_loop, blocks, state_files, state_quota, blobs, acceptance, frames, verification, peer_blocks, peer_budget, rate, workers, master_busy
    global startup
    global tr, trf
    global TxSubmit, WorkerRegistration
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
        sync,
        verification,
        workers,
    )
    from dftnet.master import (
        busy as master_busy,
    )
    from dftnet.master import states as state_files
    from dftnet.master.http import (
        admin_routes,
        chain_routes,
        guards,
        session_routes,
        worker_routes,
    )
    from dftnet.master.http.app import TxSubmit, WorkerRegistration
    from dftnet.protocol import consensus, crypto
    from dftnet.wallet import core as wallet
    from dftnet.wallet import file as wallet_file
    from dftnet.wallet import store as wallet_store
    from dftnet.worker import cp2k as cp2k_runner
    from dftnet.worker import cp2k_run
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
        peer_http.fetch_block = lambda peer, seq, limit_bytes=None, **kw: blocks.get(seq)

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

    # The master's default branch fetch must accept the keyword that
    # sync.reorg_from_peer passes (`limit_bytes`). Without it a fork
    # observed by sync_from_peer raised TypeError and quarantined an
    # honest peer (live 2027-01-02, 5.175).
    captured = {}
    saved_fb = peer_http.fetch_block
    def _probe_fetch(peer, seq, **kw):
        captured["kw"] = kw
        return b"pb"
    peer_http.fetch_block = _probe_fetch
    saved_reorg = main.sync.reorg_from_peer
    def _fake_reorg(peer, ancestor, remote, **kw):
        fb = kw.get("fetch_block")
        captured["data"] = fb(peer, 2, limit_bytes=1024)
        return {"accepted": 0, "errors": []}
    main.sync.reorg_from_peer = _fake_reorg
    try:
        main.reorg_from_peer("http://peer:8000", 1, 2)
    finally:
        main.sync.reorg_from_peer = saved_reorg
        peer_http.fetch_block = saved_fb
    check("the master's default branch fetch accepts limit_bytes",
          captured.get("data") == b"pb"
          and int((captured.get("kw") or {}).get("limit_bytes") or 0)
          == 1024, captured)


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
        quarantine_sweep=lambda: 0)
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
        peer_http9.fetch_block = lambda p, s, limit_bytes=None, **kw: dict(branch9)[s]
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



def _v301_chain(tmp, *, worker, assembler, n=2, nonce=11, txs=None,
                coinbase_outputs=None, name="Cu", composition=None):
    """Genesis + one template block (v30.1 fixtures for feature tests)."""
    import _v301_chain as v301
    d = os.path.join(tmp, name)
    os.makedirs(d, exist_ok=True)
    if not chain.list_blocks(d):
        v301.write_genesis(d, name=name, composition=composition)
    blocks = chain.list_blocks(d)
    v301.append_block(d, worker=worker, assembler=assembler, name=name,
                      composition=composition, n=n, nonce=nonce,
                      base_id=str(blocks[-1]["block_id"]), txs=txs,
                      coinbase_outputs=coinbase_outputs)
    return chain.read_header(chain.list_blocks(d)[-1]["path"])


def _paid_transfer(d, wallet, policy, *, fee=None, height=None):
    """Spend the latest template coinbase into one output with `policy`."""
    fee = chain.DEFAULT_FEE if fee is None else int(fee)
    blocks = chain.list_blocks(d)
    cb = chain.read_block(blocks[-1]["path"])[2][0]
    out = cb["outputs"][0]
    tx = chain.make_transfer(
        [{"txid": chain.txid_of(cb), "vout": 0}],
        [{"value": int(out["value"]) - fee, "policy": policy}],
        forkid=chain.forkid(d))
    chain.sign_transaction(tx, wallet, chain.utxo_set(d),
                           height=int(height or (len(blocks) + 1)))
    tx["txid"] = chain.txid_of(tx)
    return tx


def utxo_commit_tests():
    print("\n--- 62. UTXO commitment: trie root, snapshots, proofs (v30.1) ---")
    import copy
    import zipfile

    from dftnet.core import reasons as rc9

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
        seed = bytes(range(32))
        addr = v2_addr(seed)
        h2 = _v301_chain(tmp, worker=addr, assembler=addr, nonce=1)
        d = os.path.join(tmp, "Cu")
        h1 = chain.read_header(chain.list_blocks(d)[0]["path"])
        after = chain.utxo_set(d, before_seq=3)
        check("utxo: the header carries a 64-hex root",
              isinstance(h2.get("utxo_root"), str)
              and len(h2["utxo_root"]) == 64, h2.get("utxo_root"))
        check("utxo: the root is the set after the block",
              chain.root_of(after) == h2["utxo_root"],
              (chain.root_of(after), h2["utxo_root"]))
        check("utxo: the root is computed in the canonical (txid, vout) order",
              chain.root_of(dict(reversed(list(after.items()))))
              == h2["utxo_root"])
        check("utxo: the genesis carries a comment root too",
              h1.get("utxo_root") is not None)

        snap = chain.snapshot(d, 2)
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
        prf = chain.proof(d, 2, key)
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

        probs = chain.validate_header({"version": chain.BLOCK_VERSION,
                                       "seq": 1, "utxo_root": "zz"})
        check("utxo: a non-hex root is a schema problem",
              rc9.has_code(probs, rc9.BLOCK_UTXO_ROOT), probs[:2])

        src = chain.list_blocks(d)[-1]["path"]
        bad = os.path.join(d, "tampered.zip")
        with zipfile.ZipFile(src) as zin, \
                zipfile.ZipFile(bad, "w", zipfile.ZIP_DEFLATED) as zout:
            for name in zin.namelist():
                data = zin.read(name)
                if name == "header.json":
                    header = json.loads(data)
                    header["utxo_root"] = "0" * 64
                    header["block_id"] = chain.block_id_of(header)
                    data = json.dumps(header).encode("utf-8")
                zout.writestr(name, data)
        v = chain.verify_block(d, bad, expected_seq=2, require_state=False)
        check("utxo: a block whose root is not its set is rejected",
              not v["ok"] and rc9.has_code(v["problems"],
                                           rc9.BLOCK_UTXO_ROOT),
              v["problems"][:2])

        fresh = chain.snapshot(d, 2)
        installed = chain.apply_snapshot(d, fresh, allow_unverified=True)
        check("utxo: a verified snapshot is installed",
              installed.get("ok")
              and installed.get("installed") == len(after), installed)
        check("utxo: the installed set is the chain's own set",
              chain.utxo_set(d, before_seq=3) == after)
        forged_doc = copy.deepcopy(fresh)
        forged_doc["entries"][0]["value"] += 1
        check("utxo: a forged snapshot is not installed",
              not chain.apply_snapshot(d, forged_doc,
                                       allow_unverified=True)["ok"])

        class _Unverified:
            def is_verified(self, seq, block_id):
                return False

        check("utxo: an unverified head needs the trust flag",
              not chain.apply_snapshot(d, fresh, status=_Unverified())["ok"])
        check("utxo: the trust flag overrides the gate",
              chain.apply_snapshot(d, fresh, status=_Unverified(),
                                   allow_unverified=True)["ok"])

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


def chain_index_tests():
    print("\n--- 45. D4a: block index (SQLite) ---")
    from dftnet.chain import index as chain_index

    tmp = tempfile.mkdtemp(prefix="index_")
    try:
        import _v301_chain as v301

        def add_block(seq, nonce, n_atoms=2, nxt=None):
            if seq == 1:
                v301.write_genesis(tmp)
                return chain.list_blocks(tmp)[0]["path"]
            last = chain.list_blocks(tmp)[-1]
            v301.append_block(tmp, worker=bech("a"), assembler=bech("a"),
                              base_id=str(last["block_id"]), n=n_atoms,
                              nonce=nonce)
            return chain.list_blocks(tmp)[-1]["path"]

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

        os.remove(p2)
        check("D4a: a removed block leaves the index",
              [b["seq"] for b in chain.list_blocks(tmp)] == [1])

        p2b = add_block(2, 13, nxt=b1["block_id"])
        b2b = chain.read_block(p2b)[0]
        check("D4a: a rewritten block is reindexed",
              chain.list_blocks(tmp)[-1]["block_id"] == b2b["block_id"],
              b2b["block_id"])

        with open(chain_index.db_path(tmp), "wb") as f:
            f.write(b"garbage" * 100)
        got = chain.list_blocks(tmp)
        check("D4a: a broken index does not break reading (fallback path)",
              [b["seq"] for b in got] == [1, 2], [b["seq"] for b in got])
        check("D4a: rebuild builds the index again",
              chain_index.rebuild(tmp) == {"blocks": 2}
              and [b["seq"] for b in chain.list_blocks(tmp)] == [1, 2])
        check("D4a: next_seq through the index", chain.next_seq(tmp) == 3)
        check("D4a: previous_hash through the index",
              chain.previous_hash(tmp, 3) == b2b["block_id"])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def chain_utxo_index_tests():
    print("\n--- 46. D4b: UTXO from the index vs files (parity) ---")
    from dftnet.chain import index as chain_index

    tmp = tempfile.mkdtemp(prefix="utxo_idx_")
    try:
        conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
        w = wallet_store.create_wallet(conn, "funder", WALLET_PW)
        addr = w.latest_key()["address"]
        d = os.path.join(tmp, "Cu")
        _v301_chain(tmp, worker=addr, assembler=addr, nonce=21)
        cb = chain.read_block(chain.list_blocks(d)[-1]["path"])[2][0]
        tx = _paid_transfer(d, w, {"type": "p2pkh", "address": bech("b")})
        _v301_chain(tmp, worker=addr, assembler=addr, nonce=22, txs=[tx])

        idx = chain.utxo_set(d)
        files = chain.utxo_set_files(d)
        check("D4b: the UTXO index matches the recomputation from files",
              idx == files, (len(idx), len(files)))
        check("D4b: the spent input is gone, new outputs exist",
              (chain.txid_of(cb), 0) not in idx
              and (tx["txid"], 0) in idx)

        before = chain.utxo_set(d, before_seq=3)
        before_files = chain.utxo_set_files(d, before_seq=3)
        check("D4b: before_seq gives the state before the block",
              before == before_files and (chain.txid_of(cb), 0) in before)

        p3path = chain.list_blocks(d)[-1]["path"]
        os.remove(p3path)
        idx2 = chain.utxo_set(d)
        check("D4b: after a rollback the index matches the files",
              idx2 == chain.utxo_set_files(d)
              and (chain.txid_of(cb), 0) in idx2)

        with chain.utxo_view(d) as view:
            key = (chain.txid_of(cb), 0)
            check("D4b: the view returns an output by key",
                  key in view and view[key]["value"] == int(cb["outputs"][0]["value"]))
            child = view.child()
            child.pop(key)
            check("D4b: changes in the child are not visible to the parent",
                  key in view)
            view.pop(key)
            check("D4b: pop in the view itself hides the output", key not in view)
        check("D4b: the index was not affected by pop in views",
              (chain.txid_of(cb), 0) in chain.utxo_set(d))

        agg = chain_index.balances_by_address(d)
        manual: dict[str, int] = {}
        for info in chain.utxo_set_files(d).values():
            for owner in (info.get("addresses") or [info.get("address")]):
                manual[owner] = manual.get(owner, 0) + int(info["value"])
        check("D4b: the SQL balance aggregate matches the manual one",
              agg == manual, agg)

        chain_index.rebuild(d)
        check("D4b: after rebuilding the index UTXO is the same",
              chain.utxo_set(d) == chain.utxo_set_files(d))

        import sqlite3
        con = sqlite3.connect(chain_index.db_path(d))
        con.execute("DELETE FROM blocks")
        con.commit()
        con.close()
        check("L3: utxo_set_files does not depend on the blocks table",
              len(chain.utxo_set_files(d)) == 2, len(chain.utxo_set_files(d)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def htlc_tests():
    print("\n--- 57. HTLC: hashlock + or (atomic swap, v30.1) ---")
    tmp = tempfile.mkdtemp(prefix="htlc_")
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
        treasury = bech("z")
        _v301_chain(tmp, worker=b_addr, assembler=treasury, nonce=9)
        tx = _paid_transfer(d, buyer, htlc)
        _v301_chain(tmp, worker=treasury, assembler=treasury, nonce=10,
                     txs=[tx])

        u = chain.utxo_set(d)
        key = (tx["txid"], 0)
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

        check("HTLC: without the secret the hashlock branch cannot be spent",
              not chain.build_wallet_transfer(
                  buyer, d, "", 1000, height=5, confirmations=0))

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
        shutil.rmtree(tmp, ignore_errors=True)


def policy_tests():
    print("\n--- 55. Transactions v2: policy, multisig, timelock (v30.1) ---")
    tmp = tempfile.mkdtemp(prefix="policy_")
    try:
        conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
        wallet = wallet_store.create_wallet(conn, "p3", WALLET_PW)
        wallet.add_key()
        wallet.add_key()
        keys = wallet.keys()
        pubs = [k["public_key"] for k in keys]
        owners = [k["address"] for k in keys]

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
            sub = os.path.join(tmp, name)
            os.makedirs(sub, exist_ok=True)
            d = os.path.join(sub, "Cu")
            _v301_chain(sub, worker=owners[0], assembler=bech("z"),
                        nonce=5, name="Cu")
            tx = _paid_transfer(d, wallet, policy)
            treasury = bech("z")
            _v301_chain(sub, worker=treasury, assembler=treasury,
                        nonce=6, name="Cu", txs=[tx])
            return d, tx

        ms = {"type": "m_of_n", "m": 2, "keys": pubs}
        d, mstx = make_chain("Ms", ms)
        utxo = chain.utxo_set(d)
        key = (mstx["txid"], 0)
        info = utxo[key]
        owners_v1 = [crypto.key_id_from_public(bytes.fromhex(p)) for p in pubs]
        check("UTXO: multisig owners are all three addresses",
              set(info.get("addresses") or []) == set(owners_v1),
              info.get("addresses"))
        check("balances: multisig is visible by each address",
              all(chain.balances(d).get(a, {}).get("total")
                  == int(mstx["outputs"][0]["value"]) for a in owners_v1))

        tx = chain.make_transfer([{"txid": key[0], "vout": 0}],
                                 [{"value": 1000, "address": owners[0]}],
                                 forkid=chain.forkid(d))
        chain.sign_transaction(tx, wallet, utxo)
        tx["txid"] = chain.txid_of(tx)
        check("2-of-3: the wallet assembled 2 signatures",
              len(tx["inputs"][0].get("witness") or []) == 2,
              len(tx["inputs"][0].get("witness") or []))
        ok, probs = chain.validate_tx(tx, d, height=4, confirmations=0)
        check("2-of-3: 2 signatures pass", ok, probs[:2])

        one = json.loads(json.dumps(tx))
        one["inputs"][0]["witness"] = one["inputs"][0]["witness"][:1]
        one["txid"] = chain.txid_of(one)
        ok1, probs1 = chain.validate_tx(one, d, height=4, confirmations=0)
        check("2-of-3: one signature is not enough",
              not ok1 and reasons.has_code(probs1, reasons.TX_SIGNATURE_COUNT),
              probs1[:2])

        dup = json.loads(json.dumps(tx))
        w = dup["inputs"][0]["witness"]
        w[1] = dict(w[0])
        dup["txid"] = chain.txid_of(dup)
        okd, probsd = chain.validate_tx(dup, d, height=4, confirmations=0)
        check("2-of-3: a repeated key does not count as a second signature",
              not okd, probsd[:2])

        tx_new = chain.build_wallet_transfer(
            wallet, d, "", 1000, confirmations=0,
            to_policy={"type": "p2pkh", "address": owners[1]})
        check("the wallet spends the 2-of-3 output and creates a payment",
              tx_new is not None)
        if tx_new is not None:
            ok_new, pr_new = chain.validate_tx(tx_new, d, height=4,
                                               confirmations=0)
            check("a payment from multisig passes verification", ok_new, pr_new[:2])

        tl = {"type": "timelock", "not_before": 5,
              "inner": {"type": "p2pkh", "address": owners[0]}}
        d2, tltx = make_chain("Tl", tl)
        k2 = (tltx["txid"], 0)
        check("timelock: the output is not available before the height",
              not chain.available_utxos(d2, {owners[0]}, confirmations=0, height=3))

        tx2 = chain.make_transfer([{"txid": k2[0], "vout": 0}],
                                  [{"value": 1000, "address": owners[0]}],
                                  forkid=chain.forkid(d2))
        chain.sign_transaction(tx2, wallet, chain.utxo_set(d2))
        tx2["txid"] = chain.txid_of(tx2)
        early, why = chain.validate_tx(tx2, d2, height=3, confirmations=0)
        check("timelock: spending before the height is rejected",
              not early and any("timelock" in p for p in why), why[:2])
        late, why2 = chain.validate_tx(tx2, d2, height=5, confirmations=0)
        check("timelock: spending at the height is allowed", late, why2[:2])

        old = json.loads(json.dumps(tx))
        old["version"] = 1
        old["txid"] = chain.txid_of(old)
        check("tx: version 1 is rejected",
              bool(chain.tx_shape_problems(old)),
              chain.tx_shape_problems(old)[:2])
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
        peer_http.get = lambda url, client=None, **kw: _Resp()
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

            real_dir = os.path.join(tmp, "Cu")
            import _v301_chain as v301
            addr = v2_addr(b"\x11" * 32)
            h1, _cfg = v301.write_genesis(real_dir)
            v301.append_block(real_dir, worker=addr, assembler=addr,
                              base_id=str(h1["block_id"]), n=2, nonce=7)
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
            res = run(family, local=(1, identity),
                      observe={"ok": True, "better": False, "ancestor": 0,
                               "work": 1, "local_work": 2})
            check("join: a foreign genesis is kept out",
                  bool(res.get("ignored")) and "reorg" not in calls,
                  res.get("errors"))
            check("join: a foreign genesis is not even ranked by work",
                  calls.get("observe") is None, calls.get("observe"))

            res = run(family, local=(1, identity),
                      observe={"ok": True, "better": True, "ancestor": 0,
                               "work": 7, "local_work": 2})
            check("join: a heavier foreign genesis is still ignored",
                  bool(res.get("ignored")) and "reorg" not in calls,
                  (res.get("accepted"), calls.get("reorg")))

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


def wave_c_tests():
    print("\n--- 54. Wave C: block cache, wallet, verification marker ---")
    tmp = tempfile.mkdtemp(prefix="wavec_")
    try:
        seed = os.urandom(32)
        addr = v2_addr(seed)
        d = os.path.join(tmp, "Cu")

        import _v301_chain as v301
        h1, _cfg = v301.write_genesis(d)
        p1 = chain.list_blocks(d)[0]["path"]
        v301.append_block(d, worker=addr, assembler=addr,
                          base_id=str(h1["block_id"]), n=2, nonce=32)
        b1 = chain.read_header(p1)

        check("H-02: previous_hash returns block_id of block 1",
              chain.previous_hash(d, 2) == b1["block_id"])

        from dftnet.wallet import core as wallet
        tip1, head1, amap1, vals1, entries1, _w1 = wallet._scan(d)
        tip2, head2, amap2, _v2, entries2, _w2 = wallet._scan(d)
        check("M-06: a repeated wallet scan comes from the cache",
              tip1 == tip2 == 2 and head1 == head2
              and amap2 is amap1 and entries2 is entries1)
        check("M-06: the scan knows block outputs",
              len(amap1) >= 2 and len(vals1) >= 2, (len(amap1), len(vals1)))

        chk = chain.verify_chain(d, "Cu")
        check("M-08: the chain is verified and the marker is written",
              chk["ok"] and chain.marker_matches(d, "Cu"), chk["problems"][:2])
        fast = chain.verify_chain(d, "Cu", deep=False)
        check("M-08: the fast marker check passes", fast["ok"],
              fast["problems"][:2])
        with open(p1, "r+b") as f:
            f.seek(40)
            f.write(b"XX")
        check("M-08: a changed block resets the marker",
              not chain.marker_matches(d, "Cu"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)



def mempool_policy_tests():
    print("\n--- 30. Mempool: fee eviction and block selection (v30.1) ---")
    tmp = tempfile.mkdtemp(prefix="mempool_")
    old_dir = app_cfg.get("output_dir")
    old_max = main.MEMPOOL_MAX_TX
    old_block = chain.MAX_TXS_PER_BLOCK
    try:
        import _v301_chain as v301
        d = os.path.join(tmp, "Cu")
        h, _cfg = v301.write_genesis(d)
        app_cfg["output_dir"] = d
        master_state.MEMPOOL.clear()
        main.MEMPOOL_MAX_TX = 3

        seed = os.urandom(32)
        pub = crypto.public_key_from_seed(seed)
        addr = v2_addr(seed)
        treasury = bech("z")

        coinbases = []
        for i in range(6):
            h = v301.append_block(d, worker=addr, assembler=treasury,
                                  base_id=str(h["block_id"]), n=2,
                                  nonce=100 + i)
            cb = chain.read_block(chain.list_blocks(d)[-1]["path"])[2][0]
            coinbases.append(cb)

        def make_tx(cb, fee):
            out = int(cb["outputs"][0]["value"]) - fee
            tx = chain.make_transfer(
                [{"txid": chain.txid_of(cb), "vout": 0}],
                [{"value": out, "address": addr}],
                forkid=chain.forkid(d))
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
        check("an expensive tx evicts a cheap one",
              submit(t400).get("status") == "accepted")
        check("the cheap (100k) tx is evicted",
              t100["txid"] not in master_state.MEMPOOL
              and len(master_state.MEMPOOL) == 3,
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

        chain.MAX_TXS_PER_BLOCK = 1
        utxo = chain.utxo_set(d)
        included, fee = mempool.for_block(mempool.app_mempool(), app_cfg)(utxo, 8, 1)
        check("the most expensive tx entered the block", len(included) == 1
              and included[0]["txid"] == t400["txid"],
              f"included {len(included)}")
        check("D1: block selection does not remove tx from the mempool",
              len(master_state.MEMPOOL) == 3,
              f"remaining {len(master_state.MEMPOOL)}")
        main._mempool_commit(included)
        check("the rest stayed in the mempool for the next block",
              len(master_state.MEMPOOL) == 2,
              f"remaining {len(master_state.MEMPOOL)}")
        check("the block fee is computed", fee == 400_000, fee)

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


def e_iso_block1_tests():
    print("\n--- 63. E_iso: per-element map and the first computed block ---")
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

    from dftnet.protocol import geometry as draw
    from dftnet.protocol import template as job_template
    n = 2
    worker = v2_addr(b"\x11" * 32)
    template = job_template.make_template(
        system="Cu", composition={"Cu": 1}, dim=3, n_atoms=n, nonce=0,
        base_id="ab" * 32, worker_address=worker)
    species, points = draw.expected_template_geometry(template)
    dft = {"geometry": points.tolist(),
           "forces_ev_ang": [[0.0, 0.0, 0.0]] * n,
           "species": species,
           "energy_ev": -10.0,
           "e_isolated_atom": {"Cu": -1.0},
           "e_isolated_atom_ev": -1.0,
           "e_binding_per_atom_ev": (-1.0 * n + 10.0) / n}
    header = {"seq": 2, "n_atoms": n, "system": "Cu",
              "composition": {"Cu": 1}, "dim": 3,
              "nonce": template["nonce"], "base": template["base_id"],
              "worker_address": worker,
              "template_hash": template["template_hash"],
              "prev_id": chain.ZERO_HASH,
              "dft_sha256": chain.dft_sha256(dft)}
    probs = chain._dft_problems(header, dft, deep=False)
    check("E_iso: the map in the first computed block (seq 2) passes",
          not probs, probs[:2])
    probs = chain._dft_problems(dict(header, seq=3), dft, deep=False)
    check("E_iso: the map outside the first computed block is refused",
          any("first computed block" in p for p in probs), probs[:2])
    wrong = dict(dft, e_isolated_atom={"O": -1.0})
    probs = chain._dft_problems(
        dict(header, dft_sha256=chain.dft_sha256(wrong)), wrong, deep=False)
    check("E_iso: a map that misses an element is refused",
          any("composition" in p for p in probs), probs[:2])
    bad = dict(dft, e_binding_per_atom_ev=0.0)
    probs = chain._dft_problems(
        dict(header, dft_sha256=chain.dft_sha256(bad)), bad, deep=False)
    check("E_iso: E_binding must follow from the map and E",
          any("e_binding" in p for p in probs), probs[:2])

    # worker side: the composite task runs one isolated atom per element
    from dftnet.worker import runner as runner_mod
    calls = []
    old_iso = cp2k_runner.calculate_isolated_atom_energy
    cp2k_runner.calculate_isolated_atom_energy = (
        lambda piece: calls.append(piece["element"]) or -1.5)
    wdir = tempfile.mkdtemp(prefix="iso_w_")
    try:
        m, prob = runner_mod.compute_isolated_atoms(
            [{"element": "Al", "potential": "x"},
             {"element": "O", "potential": "y"}],
            {"output_dir": wdir}, __import__("logging").getLogger("e_iso_test"))
    finally:
        cp2k_runner.calculate_isolated_atom_energy = old_iso
        shutil.rmtree(wdir, ignore_errors=True)
    check("E_iso: the composite task runs every element",
          prob is None and m == {"Al": -1.5, "O": -1.5}
          and calls == ["Al", "O"], (m, prob, calls))


TEST_GROUPS = (
    pq_tests,
    master_state_tests,
    identity_tests,
    wire_tests,
    audit12_tests,
    frames_drop_orphan_tests,
    wallet_tests,
    peer_tests,
    money_int_tests,
    dft_units_tests,
    ready_quota_v2_tests,
    cluster_settings_tests,
    config_help_tests,
    elements_catalog_tests,
    state_storage_tests,
    build_tests,
    rfc8032_tests,
    wfn_limits_tests,
    format_vector_tests,
    peer_budget_tests,
    wave_a_tests,
    wave_b_tests,
    address_tests,
    sync_smoke_tests,
    registration_guard_tests,
    startup_smoke_tests,
    paths_tests,
    cp2k_parsers_tests,
    forks_tests,
    node_identity_tests,
    wallet_dir_tests,
    utxo_commit_tests,
    chain_index_tests,
    chain_utxo_index_tests,
    htlc_tests,
    policy_tests,
    join_tests,
    wave_c_tests,
    mempool_policy_tests,
    e_iso_block1_tests,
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
