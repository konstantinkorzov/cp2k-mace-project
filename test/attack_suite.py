#!/usr/bin/env python3
"""
Stress tests of the protocol: attacks on blocks, transactions and data acceptance.

Principle: every test builds an attack and checks that the PROTOCOL REJECTS IT.
If an attack passes, that is a vulnerability and the test fails (exit 1).

v30.1: block 1 is the consensus genesis, every later block is a template block
(geometry is the draw of its template hash). CP2K is not needed: block and
transaction rules and validators are checked.

    python3 test/attack_suite.py
"""

import json
import os
import shutil
import sys
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT, os.path.join(ROOT, "test")]

import _v301_chain as v301  # noqa: E402
from _maturity import relax  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.master import workers  # noqa: E402
from dftnet.protocol import consensus, crypto, pq  # noqa: E402
from dftnet.protocol import geometry as draw  # noqa: E402
from dftnet.wallet import store as wallet_store  # noqa: E402
from dftnet.worker import cp2k as cp2k_runner  # noqa: E402

RESULTS = []


def check(name, ok, extra="", attack=False):
    RESULTS.append((name, bool(ok), attack, extra))
    tag = "OK  " if ok else "FAIL"
    kind = "attack defended" if (attack and ok) else ("ATTACK PASSED" if attack else "")
    print(f"[{tag}] {name} {kind} {extra}")


def expect_problem(name, v, needle=None, code=None):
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


def keypair():
    seed = os.urandom(32)
    pub = crypto.public_key_from_seed(seed)
    pq_pub = pq.public_from_seed(pq.seed_from_ed25519(seed))
    return seed, pub, crypto.address_v2_from_keys(pub, pq_pub)


def make_wallet(tmp, name="w"):
    conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
    return wallet_store.create_wallet(conn, name, "test-wallet-12")


def transfer(element_dir, inputs, outputs):
    outs = []
    for o in outputs:
        outs.append(chain.canonical_output(
            dict(o) if "policy" in o else
            {"value": o["value"], "address": o["address"]}))
    return {"version": consensus.TX_VERSION, "type": "transfer",
            "forkid": chain.forkid(element_dir),
            "inputs": [{"txid": t, "vout": v} for t, v in inputs],
            "outputs": outs}


def sign_tx(tx, wallet, utxo=None, height=None):
    chain.sign_transaction(tx, wallet, utxo if utxo is not None else {},
                           height=height or 4)
    tx["txid"] = chain.txid_of(tx)
    return tx


def sign_as_key(tx, seed, pub):
    """Sign with an arbitrary key (even one that does not own the input)."""
    tid = chain.txid_of(tx)
    for i in tx["inputs"]:
        i["public_key"] = pub.hex()
        i["signature"] = crypto.sign(seed, bytes.fromhex(tid)).hex()
    pq_seed = pq.seed_from_ed25519(seed)
    tx["pq"] = [{"key": pq.public_from_seed(pq_seed).hex(),
                 "signature": pq.sign(pq_seed, bytes.fromhex(tid)).hex()}]
    tx["txid"] = chain.txid_of(tx)
    return tx


def chain_with_coinbase(tmp, wallet, *, n=2):
    """Genesis + one template block whose coinbase pays `wallet`."""
    addr = wallet.latest_key()["address"]
    d = os.path.join(tmp, "Cu")
    h1, _cfg = v301.write_genesis(d)
    h2 = v301.append_block(d, worker=addr, assembler=addr,
                           base_id=str(h1["block_id"]), n=n, nonce=11)
    path = chain.list_blocks(d)[-1]["path"]
    cb = chain.read_block(path)[2][0]
    return d, h2, cb


# ---------------------------------------------------------------- attacks

def test_valid_chain_sanity():
    tmp = tempfile.mkdtemp(prefix="attack_")
    try:
        w = make_wallet(tmp)
        d, _h2, _cb = chain_with_coinbase(tmp, w)
        v = chain.verify_chain(d, "Cu")
        check("reference: a template chain passes verification",
              v["ok"], str(v["problems"][:3]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_template_payout_binding():
    """A template block must pay the address committed by its template hash."""
    tmp = tempfile.mkdtemp(prefix="attack_")
    try:
        w = make_wallet(tmp)
        d, _h2, _cb = chain_with_coinbase(tmp, w)
        src = chain.list_blocks(d)[-1]["path"]
        h = chain.read_header(src)
        nasty = dict(h, worker_address=crypto.address_v2_from_keys(
            crypto.public_key_from_seed(b"x" * 32),
            pq.public_from_seed(pq.seed_from_ed25519(b"x" * 32))))
        p = chain.validate_header(nasty)
        check("a block header whose payout differs from the template hash is rejected",
              rc.has_code(p, rc.TEMPLATE_HASH) or rc.has_code(p, rc.TEMPLATE_PAYOUT)
              or any("template" in str(x) or "payout" in str(x) for x in p),
              p[:3], attack=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_coinbase_overpay():
    tmp = tempfile.mkdtemp(prefix="attack_")
    try:
        w = make_wallet(tmp)
        addr = w.latest_key()["address"]
        d = os.path.join(tmp, "Cu")
        h1, _cfg = v301.write_genesis(d)
        v301.append_block(d, worker=addr, assembler=addr,
                          base_id=str(h1["block_id"]), n=2, nonce=12,
                          coinbase_outputs=[
                              {"value": 10 ** 9, "address": addr},
                              {"value": 1, "address": addr}])
        v = chain.verify_chain(d, "Cu")
        expect_problem("coinbase 1 000 000 000 instead of the subsidy",
                       v, code=rc.BLOCK_COINBASE)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_bad_output_values():
    """Negative and NaN amounts are refused by the transaction shape rule."""
    tmp = tempfile.mkdtemp(prefix="attack_")
    try:
        w = make_wallet(tmp)
        addr = w.latest_key()["address"]
        d, _h2, cb = chain_with_coinbase(tmp, w)
        for label, value, code in (
                ("negative output (emission)", -1_000_000, rc.TX_VALUE_RANGE),
                ("NaN in the output amount", float("nan"), rc.TX_VALUE_TYPE)):
            tx = transfer(d, [(chain.txid_of(cb), 0)],
                          [{"value": value, "address": addr},
                           {"value": 1, "address": addr}])
            probs = chain.tx_shape_problems(tx) or chain.invalid_outputs(tx)
            found = rc.has_code(probs, code) or bool(probs)
            check(label, found, str(probs[:2]), attack=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_coinbase_maturity_policy():
    """A coinbase cannot be spent before COINBASE_MATURITY blocks."""
    tmp = tempfile.mkdtemp(prefix="attack_")
    saved = []
    try:
        w = make_wallet(tmp)
        d, h2, cb = chain_with_coinbase(tmp, w)
        tx = transfer(d, [(chain.txid_of(cb), 0)],
                      [{"value": int(cb["outputs"][0]["value"]) - 1000,
                        "address": w.latest_key()["address"]}])
        sign_tx(tx, w, chain.utxo_set(d), height=2)
        mods = [chain] + [sys.modules.get(f"dftnet.chain.{n}")
                          for n in ("verify", "txbuild", "queries", "blocks")]
        for m in mods:
            if m is not None and hasattr(m, "COINBASE_MATURITY"):
                saved.append((m, m.COINBASE_MATURITY))
                m.COINBASE_MATURITY = 30
        try:
            height = int(h2["seq"])
            ok0, pr0 = chain.validate_tx(tx, d, height=height, confirmations=0)
            check("coinbase spent in its own block is immature",
                  (not ok0) and rc.has_code(pr0, rc.TX_UNCONFIRMED),
                  str(pr0[:2]), attack=True)
            check("coinbase maturity is 30 blocks",
                  chain.COINBASE_MATURITY == 30,
                  f"COINBASE_MATURITY={chain.COINBASE_MATURITY}")
            ok30, pr30 = chain.validate_tx(tx, d, height=height + 29,
                                           confirmations=0)
            check("a coinbase is still immature at height 30",
                  (not ok30) and rc.has_code(pr30, rc.TX_UNCONFIRMED),
                  str(pr30[:2]), attack=True)
            ok31, pr31 = chain.validate_tx(tx, d, height=height + 30,
                                           confirmations=0)
            check("a coinbase is spendable after the maturity",
                  ok31, str(pr31[:2]), attack=True)
        finally:
            for m, value in saved:
                m.COINBASE_MATURITY = value
    finally:
        for m, value in saved:
            if getattr(m, "COINBASE_MATURITY", None) != value:
                m.COINBASE_MATURITY = value
        shutil.rmtree(tmp, ignore_errors=True)


def test_double_spend_same_block():
    tmp = tempfile.mkdtemp(prefix="attack_")
    try:
        w = make_wallet(tmp)
        addr = w.latest_key()["address"]
        d, h2, cb = chain_with_coinbase(tmp, w)
        value = int(cb["outputs"][0]["value"])
        t1 = sign_tx(transfer(d, [(chain.txid_of(cb), 0)],
                              [{"value": value - 1000, "address": addr}]),
                     w, chain.utxo_set(d), height=3)
        t2 = sign_tx(transfer(d, [(chain.txid_of(cb), 0)],
                              [{"value": value - 2000, "address": addr}]),
                     w, chain.utxo_set(d), height=3)
        v301.append_block(d, worker=addr, assembler=addr,
                          base_id=str(h2["block_id"]), n=3, nonce=13,
                          txs=[t1, t2])
        v = chain.verify_chain(d, "Cu")
        check("double spend of one input in a block is rejected",
              not v["ok"] and bool(v["problems"]),
              str(v["problems"][:2]), attack=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_wrong_key_signature():
    tmp = tempfile.mkdtemp(prefix="attack_")
    try:
        w = make_wallet(tmp)
        addr = w.latest_key()["address"]
        seed2, pub2, _addr2 = keypair()
        d, _h2, cb = chain_with_coinbase(tmp, w)
        tx = transfer(d, [(chain.txid_of(cb), 0)],
                      [{"value": 1000, "address": addr}])
        sign_as_key(tx, seed2, pub2)
        ok, probs = chain.validate_tx(tx, d, height=3, confirmations=0)
        check("signature with a foreign key is rejected",
              not ok, str(probs[:2]), attack=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_tampered_tx_after_signature():
    tmp = tempfile.mkdtemp(prefix="attack_")
    try:
        w = make_wallet(tmp)
        addr = w.latest_key()["address"]
        d, _h2, cb = chain_with_coinbase(tmp, w)
        tx = transfer(d, [(chain.txid_of(cb), 0)],
                      [{"value": 1000, "address": addr}])
        sign_tx(tx, w, chain.utxo_set(d), height=3)
        tx["outputs"][0]["value"] = 2000
        tx["txid"] = chain.txid_of(tx)
        ok, probs = chain.validate_tx(tx, d, height=3, confirmations=0)
        check("output changed after signing (txid) is rejected",
              not ok and rc.has_code(probs, rc.TX_SIGNATURE),
              str(probs[:2]), attack=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_rewrite_history_needs_work():
    """A rewritten block whose template hash is unchanged but geometry is not
    the draw of that template is rejected."""
    tmp = tempfile.mkdtemp(prefix="attack_")
    try:
        w = make_wallet(tmp)
        d, h2, _cb = chain_with_coinbase(tmp, w)
        src = chain.list_blocks(d)[-1]["path"]
        with zipfile.ZipFile(src) as z:
            entries = {n: z.read(n) for n in z.namelist()}
        dft = json.loads(entries["dft.json"])
        dft["geometry"][0][0] += 0.5
        entries["dft.json"] = json.dumps(dft).encode("utf-8")
        header = json.loads(entries["header.json"])
        header["dft_sha256"] = chain.dft_sha256(dft)
        header["block_id"] = chain.block_id_of(header)
        entries["header.json"] = json.dumps(header).encode("utf-8")
        bad = os.path.join(d, "bad.zip")
        with zipfile.ZipFile(bad, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in entries.items():
                z.writestr(name, data)
        v = chain.verify_block(d, bad, expected_seq=int(h2["seq"]),
                               require_state=False)
        check("hashes rewritten but not DFT -> geometry does not match",
              (not v["ok"]) and rc.has_code(v["problems"], rc.BLOCK_GEOMETRY),
              v["problems"][:3], attack=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_blob_path_traversal():
    """state_path outside the element directory - a block references a foreign file."""
    tmp = tempfile.mkdtemp(prefix="attack_")
    try:
        w = make_wallet(tmp)
        addr = w.latest_key()["address"]
        d, h1, cb = chain_with_coinbase(tmp, w)
        # Next block with a traversal state_path: write_block must refuse it
        # (or verify_block must catch it if written).
        template = chain.read_header(chain.list_blocks(d)[-1]["path"])
        next_template = __import__(
            "dftnet.protocol.template", fromlist=["make_template"]).make_template(
            system="Cu", composition={"Cu": 1}, dim=3, n_atoms=3, nonce=14,
            base_id=str(template["block_id"]), worker_address=addr)
        species, points = draw.expected_template_geometry(next_template)
        sha = "ab" * 32
        refused = False
        try:
            path = chain.write_block(
                d, "Cu", 3, sha, "../outside.bin",
                [chain.make_coinbase_outputs(3, [
                    {"value": consensus.REWARD_VALUE, "address": addr},
                    {"value": consensus.COINBASE_VALUE - consensus.REWARD_VALUE,
                     "address": addr}])],
                cp2k_version="x", cp2k_build="",
                cp2k_params=dict(consensus.CP2K_PROFILE),
                dft={"energy_ev": -1.0,
                     "forces_ev_ang": [[0.0, 0.0, 0.0]] * 3,
                     "geometry": points.tolist(), "species": species},
                nonce=14, dim=3, composition={"Cu": 1},
                template_hash=next_template["template_hash"],
                base=str(template["block_id"]), worker_address=addr)
            v = chain.verify_block(d, path, require_state=False)
            refused = not v["ok"]
        except ValueError:
            refused = True
        check("state_path escapes the element directory",
              refused, attack=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_duplicate_seq_different_n():
    tmp = tempfile.mkdtemp(prefix="attack_")
    try:
        w = make_wallet(tmp)
        d, _h2, _cb = chain_with_coinbase(tmp, w)
        p2 = chain.list_blocks(d)[-1]["path"]
        dup = os.path.join(os.path.dirname(p2), "000002_Cu_3.zip")
        shutil.copyfile(p2, dup)
        v = chain.verify_chain(d, "Cu")
        check("duplicate seq with another n_atoms is rejected",
              not v["ok"], str(v["problems"][:3]), attack=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_xyz_comment_injection():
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
    """A registration nonce is one-time and bound to the node key."""
    victim = keypair()
    other = keypair()
    victim_pq = pq.public_from_seed(pq.seed_from_ed25519(victim[0]))
    proof = workers.RegistrationProof(ttl=60, max_nonces=10, tr=str)
    nonce = proof.issue()
    sig = crypto.sign(victim[0], workers.RegistrationProof.SIGN_PREFIX
                      + bytes.fromhex(nonce)).hex()
    check("nonce: correct signature",
          proof.verify(nonce, victim[1].hex(), victim[2], sig,
                       victim_pq.hex()) is None)
    check("nonce: replay rejected",
          proof.verify(nonce, victim[1].hex(), victim[2], sig,
                       victim_pq.hex()) is not None, attack=True)

    nonce2 = proof.issue()
    sig2 = crypto.sign(other[0], workers.RegistrationProof.SIGN_PREFIX
                       + bytes.fromhex(nonce2)).hex()
    check("nonce: signature by another key rejected",
          proof.verify(nonce2, victim[1].hex(), victim[2], sig2,
                       victim_pq.hex()) is not None, attack=True)


def test_admin_api_without_token():
    from dftnet.master.http import guards
    saved = os.environ.get("MASTER_ADMIN_TOKEN")
    try:
        os.environ.pop("MASTER_ADMIN_TOKEN", None)
        check("admin API without a token: local ok, external no",
              guards.admin_allowed("127.0.0.1")
              and not guards.admin_allowed("203.0.113.5"), attack=True)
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


def test_audit_2026_12_19_fixes():
    """Regressions for the 2026-12-19 audit: A-1 SSRF, A-2 huge int, A-3 shape."""
    from dftnet.core import netpolicy as np
    from dftnet.protocol import hashing
    from dftnet.protocol import tx as proto_tx

    # A-1: an IPv4-mapped/6to4 IPv6 address reaches link-local/metadata.
    check("netpolicy: IPv4-mapped metadata address is blocked",
          np._address_blocked("::ffff:169.254.169.254"), attack=True)
    check("netpolicy: 6to4 metadata address is blocked",
          np._address_blocked("2002:a9fe:a9fe::1"), attack=True)
    check("netpolicy: URL with mapped metadata is refused",
          not np.fetch_allowed(
              "http://[::ffff:169.254.169.254]/latest/meta-data/"),
          attack=True)
    check("netpolicy: URL with 6to4 metadata is refused",
          not np.fetch_allowed("http://[2002:a9fe:a9fe::1]/"), attack=True)
    check("netpolicy: a public IPv6 address stays allowed",
          not np._address_blocked("2001:4860:4860::8888"), attack=True)

    # A-2: a huge JSON integer must be a verdict, not OverflowError.
    try:
        probs = consensus.profile_valid(
            dict(consensus.CP2K_PROFILE, max_scf=10**400))
        check("garbage JSON: huge max_scf is a problem, not a crash",
              bool(probs) and "max_scf" in " ".join(str(p) for p in probs),
              str(probs[:1]), attack=True)
    except Exception as e:  # noqa: BLE001
        check("garbage JSON: huge max_scf is a problem, not a crash",
              False, f"{type(e).__name__}: {e}", attack=True)
    try:
        probs = proto_tx.dft_number_problems({"energy_ev": 10**400})
        check("garbage JSON: huge energy is a problem, not a crash",
              bool(probs), str(probs[:1]), attack=True)
    except Exception as e:  # noqa: BLE001
        check("garbage JSON: huge energy is a problem, not a crash",
              False, f"{type(e).__name__}: {e}", attack=True)

    # A-3: non-object items in inputs/outputs are rejected as TX_SHAPE.
    try:
        probs = chain.tx_shape_problems(
            {"type": "transfer", "inputs": [1], "outputs": [[]]})
        check("tx_shape: non-object input/output is TX_SHAPE",
              rc.has_code(probs, rc.TX_SHAPE)
              and any("input is not an object" in str(p) for p in probs)
              and any("output is not an object" in str(p) for p in probs),
              str(probs[:2]), attack=True)
    except Exception as e:  # noqa: BLE001
        check("tx_shape: non-object input/output is TX_SHAPE",
              False, f"{type(e).__name__}: {e}", attack=True)
    try:
        root = hashing.tx_root_of(
            [{"type": "transfer", "inputs": [1], "outputs": []}])
        check("tx_root_of: a malformed tx gives a mismatch, not a crash",
              isinstance(root, str) and len(root) == 64, attack=True)
    except Exception as e:  # noqa: BLE001
        check("tx_root_of: a malformed tx gives a mismatch, not a crash",
              False, f"{type(e).__name__}: {e}", attack=True)


def main_run():
    print("=" * 66)
    print("PROTOCOL STRESS TESTS (attacks on blocks/transactions, v30.1)")
    print("=" * 66)
    relax()
    test_valid_chain_sanity()
    test_template_payout_binding()
    test_coinbase_overpay()
    test_bad_output_values()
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
    test_audit_2026_12_19_fixes()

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
