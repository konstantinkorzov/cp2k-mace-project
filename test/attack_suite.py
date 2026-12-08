#!/usr/bin/env python3
"""
Stress tests of the protocol: attacks on blocks, transactions and data acceptance.

Principle: every test builds an attack and checks that the PROTOCOL REJECTS IT.
If an attack passes, that is a vulnerability and the test fails (exit 1).

    python3 test/attack_suite.py

CP2K is not needed: block/transaction rules and validators are checked.
"""

import json
import os
import shutil
import sys
import tempfile
import zipfile

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
# Modules are laid out by role: master/, worker/, wallet/ inside src.
for _pkg in ("master", "worker", "wallet"):
    sys.path.insert(0, os.path.join(ROOT, "src", _pkg))

from dftnet import chain  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.master import workers  # noqa: E402
from dftnet.protocol import crypto  # noqa: E402
from dftnet.worker import cp2k as cp2k_runner  # noqa: E402


class _StateProxy:
    """Lazy access to the master state singleton (the same object main holds)."""

    def __getattr__(self, name):
        if name == "MEMPOOL":
            from dftnet.master.mempool import app_mempool
            return app_mempool().txs
        from dftnet.master.state import app_state
        return getattr(app_state(), name)


master_state = _StateProxy()


RESULTS = []


def check(name, ok, extra="", attack=False):
    RESULTS.append((name, bool(ok), attack, extra))
    tag = "OK  " if ok else "FAIL"
    kind = "attack defended" if (attack and ok) else ("ATTACK PASSED" if attack else "")
    print(f"[{tag}] {name} {kind} {extra}")


def new_element():
    """Element directory named Cu (verify_block compares the directory name)."""
    d = os.path.join(tempfile.mkdtemp(prefix="attack_"), "Cu")
    os.makedirs(d, exist_ok=True)
    return d


def make_state(element_dir, data=b"fake-wfn-state" * 200):
    p = os.path.join(element_dir, "state.wfn")
    with open(p, "wb") as f:
        f.write(data)
    return chain.store_blob(element_dir, p)


def make_dft(element_dir, n_atoms=2, nonce=0, energy=-42.0):
    """Geometry follows from (prev_id, nonce); dim - by height (v6)."""
    seq = chain.next_seq(element_dir)
    prev = chain.previous_hash(element_dir, seq)
    geom = chain.expected_geometry({
        "prev_id": prev, "nonce": nonce, "n_atoms": n_atoms,
        "dim": chain.consensus.dim_for_height(seq - 1),
        "atom_diameter": 2.0, "composition": {"Cu": 1},
    })
    return {"energy_ev": energy,
            "forces_ev_ang": [[0.0, 0.0, 0.0]] * n_atoms,
            "geometry": np.asarray(geom).tolist()}


CP2K = {"cp2k_version": "2024.3",
        "cp2k_build": cp2k_runner.CP2K_BUILD_CPU,
        "cp2k_params": dict(chain.consensus.CP2K_PROFILE)}


def write_block(element_dir, txs, dft=None, sha=None, rel=None, n_atoms=2, nonce=0):
    sha = sha or make_state(element_dir)[0]
    rel = rel or f"blobs/{sha}.wfn"
    return chain.write_block(element_dir, "Cu", n_atoms, sha, rel, txs,
                             dft=dft or make_dft(element_dir, n_atoms, nonce),
                             nonce=nonce, **CP2K)


def keypair():
    from dftnet.protocol import pq
    seed = os.urandom(32)
    pub = crypto.public_key_from_seed(seed)
    pq_pub = pq.public_from_seed(pq.seed_from_ed25519(seed))
    return seed, pub, crypto.address_v2_from_keys(pub, pq_pub)


def sign_tx(tx, seed, pub):
    from dftnet.protocol import pq
    tid = chain.txid_of(tx)
    for i in tx["inputs"]:
        i["public_key"] = pub.hex()
        i["signature"] = crypto.sign(seed, bytes.fromhex(tid)).hex()
    pq_seed = pq.seed_from_ed25519(seed)
    tx["pq"] = [{"key": pq.public_from_seed(pq_seed).hex(),
                 "signature": pq.sign(pq_seed, bytes.fromhex(tid)).hex()}]
    tx["txid"] = chain.txid_of(tx)
    return tx


def transfer(element_dir, inputs, outputs):
    """A transfer with CANONICAL outputs and the chain identity of element_dir.

    There used to be neither a chain tag nor a canonical output shape: the block
    was rejected as "transaction from another chain"/"not a system name" BEFORE
    the money rules, and regressions of the rules were not caught (audit-20,
    L-02). The tag is the chain_id of the chain (v18), not the element name.
    """
    outs = []
    for o in outputs:
        outs.append(chain.canonical_output(
            dict(o) if "policy" in o else
            {"value": o["value"], "address": o["address"]}))
    return {"version": chain.consensus.TX_VERSION, "type": "transfer",
            "forkid": chain.forkid(element_dir),
            "inputs": [{"txid": t, "vout": v} for t, v in inputs],
            "outputs": outs}


def expect_problem(name, v, needle=None, code=None):
    """The attack is rejected by the expected rule, not by a side refusal.

    Without a reason check the test "passed" on a foreign refusal: money was not
    checked at all (audit-20, L-02). A code (TODO 1.3) is preferred where one
    exists: the wording may change, the code may not.
    """
    probs = v.get("problems") if isinstance(v, dict) else None
    raw = list(probs or [])
    if code is not None:
        found = rc.has_code(raw, code)
        detail = f"no code {code} in {rc.codes_of(raw)[:4]}"
    else:
        probs = [str(p) for p in raw]
        found = any(needle in p for p in probs)
        detail = f"no {needle!r} in {probs[:3]}"
    check(name, found, "" if found else detail, attack=True)


# ---------------------------------------------------------------- attacks

def test_valid_chain_sanity():
    d = new_element()
    try:
        seed, pub, addr = keypair()
        cb = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
        write_block(d, [cb])
        v = chain.verify_chain(d, "Cu")
        check("reference: a correct chain passes verification", v["ok"], str(v["problems"][:3]))
    finally:
        shutil.rmtree(os.path.dirname(d), ignore_errors=True)


def test_coinbase_overpay():
    d = new_element()
    try:
        _, _, addr = keypair()
        cb = chain.make_coinbase(1, addr, 10 ** 9)
        write_block(d, [cb])
        v = chain.verify_chain(d, "Cu")
        expect_problem("coinbase 1 000 000 instead of 50+fees", v,
                       code=rc.BLOCK_COINBASE)
    finally:
        shutil.rmtree(os.path.dirname(d), ignore_errors=True)


def test_negative_output_inflation():
    """An output with a negative amount plus a large positive one = emission."""
    d = new_element()
    try:
        seed, pub, addr = keypair()
        cb = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
        write_block(d, [cb])
        tx = sign_tx(transfer(d, [(chain.txid_of(cb), 0)],
                              [{"value": -1_000_000, "address": addr},
                               {"value": chain.COINBASE_VALUE + 1_000_000, "address": addr}]), seed, pub)
        write_block(d, [chain.make_coinbase(2, addr, chain.COINBASE_VALUE), tx])
        v = chain.verify_chain(d, "Cu")
        expect_problem("negative output (emission 1 000 000)", v,
                       code=rc.TX_VALUE_RANGE)
    finally:
        shutil.rmtree(os.path.dirname(d), ignore_errors=True)


def test_nan_output():
    d = new_element()
    try:
        seed, pub, addr = keypair()
        cb = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
        write_block(d, [cb])
        tx = sign_tx(transfer(d, [(chain.txid_of(cb), 0)],
                              [{"value": float("nan"), "address": addr},
                               {"value": chain.COINBASE_VALUE, "address": addr}]), seed, pub)
        write_block(d, [chain.make_coinbase(2, addr, chain.COINBASE_VALUE), tx])
        v = chain.verify_chain(d, "Cu")
        expect_problem("NaN in the output amount", v, code=rc.TX_VALUE_TYPE)
    finally:
        shutil.rmtree(os.path.dirname(d), ignore_errors=True)


def test_coinbase_maturity_policy():
    """A coinbase cannot be spent in the block that created it (maturity is consensus)."""
    d = new_element()
    try:
        seed, pub, addr = keypair()
        cb = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
        write_block(d, [cb])
        tx = sign_tx(transfer(d, [(chain.txid_of(cb), 0)],
                              [{"value": 40_000_000, "address": addr}]), seed, pub)
        ok, probs = chain.validate_tx(tx, d, height=1, confirmations=0)
        # A coinbase needs COINBASE_MATURITY (the message says "not confirmed");
        # with confirmations=0 there is no such message for an ordinary input.
        check("coinbase spent in its own block (height=1)",
              (not ok) and rc.has_code(probs, rc.TX_UNCONFIRMED),
              str(probs[:2]), attack=True)
        # maturity is a consensus constant, not a config setting
        check("coinbase maturity is 30 blocks",
              chain.COINBASE_MATURITY == 30,
              f"COINBASE_MATURITY={chain.COINBASE_MATURITY}")
        ok30, probs30 = chain.validate_tx(tx, d, height=30, confirmations=0)
        check("a coinbase is still immature at height 30",
              (not ok30) and rc.has_code(probs30, rc.TX_UNCONFIRMED),
              str(probs30[:2]), attack=True)
        ok31, probs31 = chain.validate_tx(tx, d, height=31, confirmations=0)
        check("a coinbase is spendable at height 31",
              ok31, str(probs31[:2]), attack=True)
    finally:
        shutil.rmtree(os.path.dirname(d), ignore_errors=True)


def test_double_spend_same_block():
    d = new_element()
    try:
        seed, pub, addr = keypair()
        cb = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
        write_block(d, [cb])
        t1 = sign_tx(transfer(d, [(chain.txid_of(cb), 0)],
                              [{"value": 49_900_000, "address": addr}]), seed, pub)
        t2 = sign_tx(transfer(d, [(chain.txid_of(cb), 0)],
                              [{"value": 49_800_000, "address": addr}]), seed, pub)
        write_block(d, [chain.make_coinbase(2, addr, chain.COINBASE_VALUE), t1, t2])
        v = chain.verify_chain(d, "Cu")
        expect_problem("double spend of one input in a block", v,
                       code=rc.TX_UNKNOWN_INPUT)
    finally:
        shutil.rmtree(os.path.dirname(d), ignore_errors=True)


def test_wrong_key_signature():
    d = new_element()
    try:
        seed_a, pub_a, addr_a = keypair()
        seed_b, pub_b, _ = keypair()
        cb = chain.make_coinbase(1, addr_a, 50.0)
        write_block(d, [cb])
        tx = sign_tx(transfer(d, [(chain.txid_of(cb), 0)],
                              [{"value": 40_000_000, "address": addr_a}]), seed_b, pub_b)
        write_block(d, [chain.make_coinbase(2, addr_a, 50.0), tx])
        v = chain.verify_chain(d, "Cu")
        expect_problem("signature with a foreign key", v,
                       code=rc.TX_PQ_MISSING)
    finally:
        shutil.rmtree(os.path.dirname(d), ignore_errors=True)


def test_tampered_tx_after_signature():
    d = new_element()
    try:
        seed, pub, addr = keypair()
        cb = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
        write_block(d, [cb])
        tx = sign_tx(transfer(d, [(chain.txid_of(cb), 0)],
                              [{"value": 40_000_000, "address": addr}]), seed, pub)
        tx["outputs"][0]["value"] = 49_900_000        # the amount was changed after signing
        write_block(d, [chain.make_coinbase(2, addr, chain.COINBASE_VALUE), tx])
        v = chain.verify_chain(d, "Cu")
        expect_problem("output changed after signing (txid)", v,
                       code=rc.TX_SIGNATURE)
    finally:
        shutil.rmtree(os.path.dirname(d), ignore_errors=True)


def test_rewrite_history_needs_work():
    """A block rewritten with all hashes recomputed but without a new DFT is rejected.

    The attacker edits the dft of the first block, recomputes block_id and prev_id
    of the second, but keeps the old geometry/wfn. The hashes agree, while the
    geometry does not follow from the new seed(prev_id, nonce) - the block is rejected.
    """
    d = new_element()
    try:
        _seed, _pub, addr = keypair()
        cb1 = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
        p1 = write_block(d, [cb1])
        cb2 = chain.make_coinbase(2, addr, chain.COINBASE_VALUE)
        p2 = write_block(d, [cb2])

        def rewrite(path, mutate):
            with zipfile.ZipFile(path) as z:
                entries = {n: z.read(n) for n in z.namelist()}
            mutate(entries)
            with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
                for name, data in entries.items():
                    z.writestr(name, data)

        new_id = {}

        def tamper_first(entries):
            header = json.loads(entries["header.json"])
            dft = json.loads(entries["dft.json"])
            dft["energy_ev"] = float(dft["energy_ev"]) + 1.0
            entries["dft.json"] = json.dumps(dft).encode("utf-8")
            header["dft_sha256"] = chain.dft_sha256(dft)
            header["block_id"] = chain.block_id_of(header)
            new_id["id"] = header["block_id"]
            entries["header.json"] = json.dumps(header).encode("utf-8")

        rewrite(p1, tamper_first)

        def reparent_second(entries):
            header = json.loads(entries["header.json"])
            header["prev_id"] = new_id["id"]
            header["block_id"] = chain.block_id_of(header)
            entries["header.json"] = json.dumps(header).encode("utf-8")

        rewrite(p2, reparent_second)

        v = chain.verify_chain(d, "Cu")
        check("hashes rewritten but not DFT -> geometry does not match",
              (not v["ok"]) and rc.has_code(v["problems"], rc.BLOCK_GEOMETRY),
              v["problems"][:3])
    finally:
        shutil.rmtree(os.path.dirname(d), ignore_errors=True)


def test_blob_path_traversal():
    """state_path outside the element directory - the block references a foreign file."""
    d = new_element()
    try:
        outside = os.path.join(os.path.dirname(d), "outside.bin")
        with open(outside, "wb") as f:
            f.write(b"not-a-wfn" * 10)
        sha = chain.sha256_file(outside)
        _, _, addr = keypair()
        path = chain.write_block(d, "Cu", 2, sha, "../outside.bin",
                                 [chain.make_coinbase(1, addr, 50.0)],
                                 dft=make_dft(d), **CP2K)
        v = chain.verify_block(d, path)
        check("state_path escapes the element directory", not v["ok"],
              str(v["problems"][:3]), attack=True)
    finally:
        shutil.rmtree(os.path.dirname(d), ignore_errors=True)


def test_duplicate_seq_different_n():
    """A second block with the same seq (another n_atoms) - a name collision."""
    d = new_element()
    try:
        seed, pub, addr = keypair()
        cb = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
        p1 = write_block(d, [cb])
        dup = os.path.join(os.path.dirname(p1), "000001_Cu_3.zip")
        shutil.copyfile(p1, dup)
        v = chain.verify_chain(d, "Cu")
        check("duplicate seq with another n_atoms", not v["ok"], str(v["problems"][:3]), attack=True)
    finally:
        shutil.rmtree(os.path.dirname(d), ignore_errors=True)


def test_xyz_comment_injection():
    """struct_id lands in the XYZ comment without escaping (ready path)."""
    coords = [[0.0, 0.0, 0.0], [0.0, 0.0, 3.0]]
    forces = [[0.0, 0.0, 0.0]] * 2
    cfg = {"lattice_str": "20 0 0 0 20 0 0 0 20", "species": ["Cu", "Cu"],
           "element": "Cu"}
    rec = cp2k_runner.build_xyz_record(coords, -42.0, forces, 2, 3,
                                       "x\n3\nEvil 0 0 0", cfg)
    lines = rec.strip().splitlines()
    check("newline injection into struct_id (dataset corruption)",
          len(lines) == 4, f"lines {len(lines)} instead of 4", attack=True)


def test_worker_registration_nonce():
    """Registration without a nonce signature must not give away a worker_id."""
    try:
        import main  # noqa: F401
    except Exception as e:  # noqa: BLE001
        check("registration: import main", False, str(e))
        return

    master_state.registered_workers.clear()
    master_state.worker_by_identity.clear()
    victim = keypair()
    victim_id = main._register_worker("victim", victim[2], victim[1].hex(),
                                      verified=True)["worker_id"]
    # the attacker claims the same address without a signature
    attack_id = main._register_worker("evil", victim[2], victim[1].hex())["worker_id"]
    check("a foreign address without a signature does not take a worker_id",
          attack_id != victim_id and victim_id in master_state.registered_workers,
          f"{attack_id} vs {victim_id}")

    # nonce: a correct signature is ok, a replay is rejected, a foreign key is rejected
    from dftnet.protocol import pq
    victim_pq = pq.public_from_seed(pq.seed_from_ed25519(victim[0]))
    nonce = workers.app_proof().issue()
    sig = crypto.sign(victim[0], workers.RegistrationProof.SIGN_PREFIX + bytes.fromhex(nonce)).hex()
    check("nonce: correct signature", workers.app_proof().verify(
        nonce, victim[1].hex(), victim[2], sig, victim_pq.hex()) is None)
    check("nonce: replay rejected",
          workers.app_proof().verify(nonce, victim[1].hex(), victim[2], sig,
                                     victim_pq.hex()) is not None)

    nonce2 = workers.app_proof().issue()
    other = keypair()
    sig2 = crypto.sign(other[0], workers.RegistrationProof.SIGN_PREFIX + bytes.fromhex(nonce2)).hex()
    check("nonce: signature by another key rejected",
          workers.app_proof().verify(nonce2, victim[1].hex(), victim[2], sig2,
                                     victim_pq.hex()) is not None)

    master_state.registered_workers.clear()
    master_state.worker_by_identity.clear()


def test_admin_api_without_token():
    """Admin API when MASTER_ADMIN_TOKEN is not set."""
    try:
        import main  # noqa: F401
    except Exception as e:  # noqa: BLE001
        check("admin: import main", False, str(e))
        return
    from dftnet.master.http import guards
    saved = os.environ.get("MASTER_ADMIN_TOKEN")
    try:
        os.environ.pop("MASTER_ADMIN_TOKEN", None)
        check("admin API without a token: local ok, external no",
              guards.admin_allowed("127.0.0.1")
              and not guards.admin_allowed("203.0.113.5"),
              attack=True)
        os.environ["MASTER_ADMIN_TOKEN"] = "s3cret-token"
        check("admin API with a token: external with the right token",
              guards.admin_allowed("203.0.113.5", "s3cret-token"), attack=True)
        check("admin API with a token: no token and a wrong one are rejected",
              not guards.admin_allowed("203.0.113.5")
              and not guards.admin_allowed("203.0.113.5", "bad"), attack=True)
        check("admin API: local without a token is still allowed",
              guards.admin_allowed("127.0.0.1"), attack=True)
    finally:
        if saved is None:
            os.environ.pop("MASTER_ADMIN_TOKEN", None)
        else:
            os.environ["MASTER_ADMIN_TOKEN"] = saved


def main_run():
    print("=" * 66)
    print("PROTOCOL STRESS TESTS (attacks on blocks/transactions)")
    print("=" * 66)
    test_valid_chain_sanity()
    test_coinbase_overpay()
    test_negative_output_inflation()
    test_nan_output()
    test_coinbase_maturity_policy()
    test_double_spend_same_block()
    test_wrong_key_signature()
    test_tampered_tx_after_signature()
    test_rewrite_history_needs_work()
    test_blob_path_traversal()
    test_duplicate_seq_different_n()
    test_xyz_comment_injection()
    test_worker_registration_nonce()
    test_admin_api_without_token()

    broken = [r for r in RESULTS if not r[1]]
    print("\n" + "=" * 66)
    print(f"TOTAL: {len(RESULTS) - len(broken)}/{len(RESULTS)} checks passed")
    if broken:
        print("\nBROKEN (the protocol accepted an attack or did not reject it):")
        for name, _, is_attack, extra in broken:
            print(f"  ✗ {name} {extra}")
    print("=" * 66)
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main_run())
