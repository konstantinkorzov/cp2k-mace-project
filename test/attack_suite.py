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


def test_audit_2026_12_19_round2():
    """Regressions for the second 2026-12-19 audit: A-1..A-9."""
    from dftnet.core import netpolicy
    from dftnet.master import acceptance as acc
    from dftnet.master import templates as mt
    from dftnet.master.template_service import TemplateService
    from dftnet.protocol import block as block_mod
    from dftnet.protocol import geometry_v8, geometry_v9, geometry_v301
    from dftnet.protocol import template as tpl
    from dftnet.worker import client as wclient
    from dftnet.worker import masters as wm

    # A-9: NAT64 and IPv4-compatible forms embed link-local IPv4.
    check("netpolicy: NAT64 metadata address is blocked",
          netpolicy._address_blocked("64:ff9b::a9fe:a9fe"), attack=True)
    check("netpolicy: local-use NAT64 metadata is blocked",
          netpolicy._address_blocked("64:ff9b:1::a9fe:a9fe"), attack=True)
    check("netpolicy: IPv4-compatible metadata is blocked",
          netpolicy._address_blocked("::a9fe:a9fe"), attack=True)
    check("netpolicy: IPv6 loopback is not a metadata address",
          not netpolicy._address_blocked("::1"), attack=True)

    # A-1: worker gossip must resolve the address before learning/contacting.
    class _Resp:
        def __init__(self, body, status=200):
            self._b, self.status_code, self.text = body, status, str(body)

        def json(self):
            return self._b

    class _Http:
        def __init__(self):
            self.calls = []

        def get(self, url, params=None, timeout=None, **_kw):
            self.calls.append(url)
            if url.endswith("/chain/height"):
                return _Resp({"height": 1})
            if url.endswith("/get_masters"):
                return _Resp({"masters": ["http://evil.example:8000"]})
            return _Resp({})

    class _Log:
        def info(self, *_a):
            pass

        def warning(self, *_a):
            pass

        def debug(self, *_a):
            pass

    orig_fetch = netpolicy.fetch_allowed

    def fake_fetch(url, resolver=None):
        if "evil.example" in str(url):
            return False
        if "good.example" in str(url):
            return True
        return orig_fetch(url, resolver=resolver)

    saved_checked = wm._SELF_CHECKED
    try:
        netpolicy.fetch_allowed = fake_fetch
        wm._SELF_CHECKED = True
        lst = ["http://good.example:8000"]
        h = _Http()
        wm.refresh_masters(lst, _Log(), h)
        check("worker gossip: a DNS link-local master is not learned or contacted",
              "http://evil.example:8000" not in lst
              and not any("evil.example" in u for u in h.calls),
              (lst, h.calls), attack=True)
    finally:
        netpolicy.fetch_allowed = orig_fetch
        wm._SELF_CHECKED = saved_checked

    try:
        wclient._CHECKED_REQUESTS.get(
            "http://[::ffff:169.254.169.254]/x", timeout=1)
        refused = False
    except ValueError:
        refused = True
    check("worker requests: a mapped metadata URL is refused before the call",
          refused, attack=True)

    # A-2: malformed claims are a shape problem before CP2K.
    base_seed = b"\x22" * 32
    addr = crypto.address_v2_from_keys(
        crypto.public_key_from_seed(base_seed),
        pq.public_from_seed(pq.seed_from_ed25519(base_seed)))
    BASE = "ab" * 32
    t = tpl.make_template(system="Cu", composition={"Cu": 1}, dim=3, n_atoms=4,
                          nonce=91, base_id=BASE, worker_address=addr)
    result = {"template": t, "state_sha256": "ab" * 32,
              "geometry": [[0.0, 0.0, 0.0]] * 4,
              "species": ["Cu"] * 4}
    bad_energy = dict(result, energy_ev=10 ** 400)
    bad_iso = dict(result, e_isolated_atom={"Cu": 10 ** 400})
    bad_forces = dict(result, forces_ev_ang=[[10 ** 400, 0.0, 0.0]] * 4)
    check("result_shape: huge energy_ev is TEMPLATE_SHAPE",
          rc.has_code(mt.result_shape_problems(bad_energy), rc.TEMPLATE_SHAPE),
          attack=True)
    check("result_shape: huge e_isolated_atom is TEMPLATE_SHAPE",
          rc.has_code(mt.result_shape_problems(bad_iso), rc.TEMPLATE_SHAPE),
          attack=True)
    check("result_shape: huge forces are TEMPLATE_SHAPE",
          rc.has_code(mt.result_shape_problems(bad_forces), rc.TEMPLATE_SHAPE),
          attack=True)

    head = {"nao": 5, "columns": 10, "size": 100}
    res = {"energy_ev": -1.0, "scf": {"steps": 1}, "first_step": {}}
    info = {"nao": 5, "n_occ": 10, "nelec": 10}
    try:
        acc.report_run(head, res, info, e_claim=10 ** 400, e_bind=None,
                       tol_energy_ev=0.1, scf_limit=3)
        check("report_run: a huge telemetry claim does not raise", True,
              attack=True)
    except Exception as e:  # noqa: BLE001
        check("report_run: a huge telemetry claim does not raise", False,
              f"{type(e).__name__}: {e}", attack=True)
    got, why = acc.check_isolated_atoms(
        {"composition": {"Cu": 1}, "e_isolated_atom_by_element": {"Cu": -1.0}},
        {"Cu": 10 ** 400}, tol=0.1)
    check("check_isolated_atoms: huge value is a problem, not OverflowError",
          got is None and why and "finite" in why, why, attack=True)
    try:
        acc.mean_iso({"Cu": 10 ** 400}, {"Cu": 1})
        mean_ok = False
    except ValueError:
        mean_ok = True
    except OverflowError:
        mean_ok = False
    check("mean_iso: huge value is refused without OverflowError", mean_ok,
          attack=True)
    probs, _ = acc.recompute_mismatch(
        {"energy_ev": 10 ** 400},
        {"energy_ev": 1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]],
         "props": {"homo_lumo_gap_ev": 1.0, "magnetic_moment": 0.0}},
        e_iso=-1.0, expected_n=1, tol_energy_ev=0.5, tol_prop={},
        tol_force_ev_ang=0.1, e_iso_by_element={"Cu": -1.0},
        composition={"Cu": 1})
    check("recompute_mismatch: huge energy is a problem, not OverflowError",
          bool(probs), probs[:1], attack=True)

    # A-3 / A-8: every geometry generator rejects huge and NaN coordinates.
    class _Queue:
        fingerprints = lambda self: []  # noqa: E731
        # TemplateService._queued_item iterates queue.items() (a real
        # templates.ResultQueue has it); the stale stub stopped the suite in
        # the middle (audit 2026-12-29, A-3).
        items = lambda self: []  # noqa: E731

    rules = {"counts": {}, "floor_n": 2, "formula_size": 1,
             "allowed_bases": {BASE}, "known": [], "head_id": BASE,
             "composition": {"Cu": 1}, "dim": 3}
    svc = TemplateService(cfg={"element": "Cu"}, queue=_Queue(),
                          rules=lambda: rules, verifier=lambda r: {"valid": True},
                          assemble=lambda i: None, multiplicity_fn=lambda n: 1)
    species7, points7 = geometry_v301.expected_template_geometry(t)
    geo_bad = points7.tolist()
    geo_bad[0][0] = 10 ** 400
    body = {"template": t, "geometry": geo_bad, "species": species7,
            "state_sha256": "ab" * 32, "energy_ev": -1.0}
    out = svc.accept(body, "w")
    check("TemplateService: a huge coordinate is rejected with BLOCK_GEOMETRY",
          out.get("status") == "rejected"
          and rc.has_code(out.get("problems") or [], rc.BLOCK_GEOMETRY),
          out, attack=True)
    for gv, mod in ((7, geometry_v301), (8, geometry_v8), (9, geometry_v9)):
        tt = tpl.make_template(system="Cu", composition={"Cu": 1}, dim=3,
                               n_atoms=4, nonce=91, base_id=BASE,
                               worker_address=addr, geom_version=gv)
        sp, pts = mod.expected_template_geometry(tt)
        huge = pts.tolist()
        huge[0][0] = 10 ** 400
        nan = pts.tolist()
        nan[0][0] = float("nan")
        check(f"geometry v{gv}: a huge coordinate is BLOCK_GEOMETRY",
              rc.has_code(mod.template_geometry_problems(tt, huge, sp),
                          rc.BLOCK_GEOMETRY), attack=True)
        check(f"geometry v{gv}: a NaN coordinate is BLOCK_GEOMETRY",
              rc.has_code(mod.template_geometry_problems(tt, nan, sp),
                          rc.BLOCK_GEOMETRY), attack=True)

    # A-4: non-object tx items are a coded verdict.
    try:
        _, probs_tx = verify_mod_check_txs([42])
        check("_check_txs: a non-object tx item is TX_SHAPE",
              rc.has_code(probs_tx, rc.TX_SHAPE), probs_tx[:2], attack=True)
    except Exception as e:  # noqa: BLE001
        check("_check_txs: a non-object tx item is TX_SHAPE", False,
              f"{type(e).__name__}: {e}", attack=True)

    # A-5: Infinity in composition is a coded header problem.
    hdr = {"version": 30, "seq": 2, "system": "Cu", "n_atoms": 2, "dim": 3,
           "composition": {"Cu": float("inf")},
           "chemistry": {"Cu": {"basis": "DZVP-MOLOPT-SR-GTH",
                                "potential": "GTH-PBE-q11", "valence": 11}},
           "charge": 0, "multiplicity": 1, "atom_diameter": "2.560",
           "prev_id": "ab" * 32, "created_at": "2026-12-18T00:00:00Z",
           "state_sha256": "cd" * 32,
           "state_path": "blobs/" + "cd" * 32 + ".wfn",
           "cp2k_version": "x", "cp2k_build": "b",
           "cp2k_params": dict(consensus.CP2K_PROFILE), "tx_root": "ef" * 32,
           "utxo_root": "ef" * 32, "nonce": 1, "dft_sha256": "aa" * 32,
           "geom_version": 8, "block_id": "bb" * 32,
           "template_hash": "cc" * 32, "base": "dd" * 32,
           "worker_address": addr}
    try:
        hp = block_mod.validate_header(hdr)
        check("validate_header: Infinity in composition is BLOCK_COMPOSITION",
              rc.has_code(hp, rc.BLOCK_COMPOSITION), hp[:2], attack=True)
    except Exception as e:  # noqa: BLE001
        check("validate_header: Infinity in composition is BLOCK_COMPOSITION",
              False, f"{type(e).__name__}: {e}", attack=True)

    # A-6: dft.json huge/Infinity values are DFT_NUMBER problems.
    dft = {"seq": 3, "e_isolated_atom": {"Cu": 10 ** 400},
           "energy_ev": 1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]],
           "geometry": [[0.0, 0.0, 0.0]], "species": ["Cu"]}
    dh = {"seq": 3, "n_atoms": 1, "composition": {"Cu": 1},
          "atom_diameter": "2.560"}
    try:
        dp = verify_mod_dft_problems(dh, dft)
        check("_dft_problems: a huge isolated-atom value is DFT_NUMBER",
              rc.has_code(dp, rc.DFT_NUMBER), dp[:2], attack=True)
    except Exception as e:  # noqa: BLE001
        check("_dft_problems: a huge isolated-atom value is DFT_NUMBER", False,
              f"{type(e).__name__}: {e}", attack=True)
    dft_inf = dict(dft, e_isolated_atom=None, charge=float("inf"))
    try:
        dp2 = verify_mod_dft_problems(dict(dh, charge=0), dft_inf)
        check("_dft_problems: Infinity charge is a coded problem",
              bool(dp2), dp2[:2], attack=True)
    except Exception as e:  # noqa: BLE001
        check("_dft_problems: Infinity charge is a coded problem", False,
              f"{type(e).__name__}: {e}", attack=True)

    # A-7: raw huge coordinates are refused by check_coords.
    try:
        ok_c, why_c = geometry_v301.check_coords(
            [[10 ** 400, 0.0, 0.0], [1.0, 2.0, 3.0]], 2, 0.6)
        check("check_coords: a huge raw coordinate is refused, not OverflowError",
              ok_c is False, why_c, attack=True)
    except Exception as e:  # noqa: BLE001
        check("check_coords: a huge raw coordinate is refused, not OverflowError",
              False, f"{type(e).__name__}: {e}", attack=True)


def test_audit_2026_12_19_round3():
    """Regressions for the third 2026-12-19 audit: A-1..A-5."""
    import socket
    import threading
    import time

    import requests

    from dftnet.master import peer_http, peerloop
    from dftnet.master import sync as msync
    from dftnet.master import templates as mt
    from dftnet.master.template_service import TemplateService
    from dftnet.protocol import tx as proto_tx
    from dftnet.transport import selfinfo
    from dftnet.worker import client as wclient
    from dftnet.worker import masters as wm

    # A-4: invalid_outputs is a verdict function for every input type.
    try:
        bad = [None, True, False, 0, 1, -1, 2 ** 63, 10 ** 400, 1.5,
               "", "x", [], [1]]
        ok = all(rc.has_code(proto_tx.invalid_outputs(x), rc.TX_SHAPE)
                 for x in bad)
        check("invalid_outputs: a non-dict tx is TX_SHAPE, not an exception",
              ok, attack=True)
    except Exception as e:  # noqa: BLE001
        check("invalid_outputs: a non-dict tx is TX_SHAPE, not an exception",
              False, f"{type(e).__name__}: {e}", attack=True)

    # A-1: worker requests never follow redirects.
    class _R:
        status_code = 302
        text = "redirect"
        content = b"redirect"

    calls = []
    orig_get, orig_post = wclient.requests.get, wclient.requests.post
    wclient.requests.get = lambda url, **kw: (calls.append((url, kw)), _R())[1]
    wclient.requests.post = lambda url, **kw: (calls.append((url, kw)), _R())[1]
    try:
        r = wclient._CHECKED_REQUESTS.get("http://127.0.0.1:9/x", timeout=1)
        r2 = wclient._CHECKED_REQUESTS.post("http://127.0.0.1:9/x",
                                            timeout=1, json={})
        check("worker _CheckedRequests GET/POST refuse redirects",
              r.status_code == 302 and r2.status_code == 302
              and len(calls) == 2
              and all(kw.get("allow_redirects") is False for _u, kw in calls),
              calls, attack=True)
    except Exception as e:  # noqa: BLE001
        check("worker _CheckedRequests GET/POST refuse redirects", False,
              f"{type(e).__name__}: {e}", attack=True)
    finally:
        wclient.requests.get, wclient.requests.post = orig_get, orig_post

    class _HResp:
        status_code = 200
        text = "{}"

        def json(self):
            return {}

    seen_kw = []
    class _H:
        def get(self, url, **kw):
            seen_kw.append(kw)
            return _HResp()

    old_identity = selfinfo.identity()
    try:
        selfinfo.set_identity("aa" * 32)
        wm._SELF_CHECKED = True
        wm._is_self("http://127.0.0.1:9", _H())
        check("worker gossip/master GETs pass allow_redirects=False",
              bool(seen_kw) and all(kw.get("allow_redirects") is False
                                    for kw in seen_kw),
              seen_kw, attack=True)
    finally:
        selfinfo.set_identity(old_identity)

    # A-2: the O(n^2) draw/fingerprint of issue() runs outside _lock.
    seed = b"\x22" * 32
    addr = crypto.address_v2_from_keys(
        crypto.public_key_from_seed(seed),
        pq.public_from_seed(pq.seed_from_ed25519(seed)))
    rules = {"counts": {}, "floor_n": 2, "formula_size": 1,
             "allowed_bases": {"ab" * 32}, "known": [], "head_id": "ab" * 32,
             "composition": {"Cu": 1}, "dim": 3}
    svc = TemplateService(cfg={"element": "Cu"}, queue=mt.ResultQueue(),
                          rules=lambda: rules, verifier=lambda r: {"valid": True},
                          assemble=lambda i: None, multiplicity_fn=lambda n: 1)
    orig_issue_check = mt.issue_check

    def slow_issue_check(template, **kw):
        time.sleep(0.3)
        return orig_issue_check(template, **kw)

    mt.issue_check = slow_issue_check
    box = {}

    def _run_issue():
        box["out"] = svc.issue(addr, roll=0)

    th = threading.Thread(target=_run_issue)
    th.start()
    time.sleep(0.05)
    got_lock = svc._lock.acquire(timeout=0.1)
    if got_lock:
        svc._lock.release()
    th.join(5)
    mt.issue_check = orig_issue_check
    check("issue(): the slow draw/fingerprint does not hold the service lock",
          got_lock and box.get("out", {}).get("status") == "ok",
          (got_lock, box.get("out")), attack=True)

    # A-3: malformed /chain/height answers are verdicts, never exceptions.
    class _Resp:
        status_code = 200

        def __init__(self, body):
            self._b = body

        def raise_for_status(self):
            pass

        def json(self):
            return self._b

    orig_peer_get = peer_http.get
    try:
        for body in ({"element": "Cu", "height": "abc"},
                     ["not", "an", "object"]):
            peer_http.get = lambda *a, _b=body, **k: _Resp(_b)
            try:
                res = msync.sync_from_peer(
                    "http://peer:8000",
                    cfg={"element": "Cu", "output_dir": "/tmp/nope"},
                    client=lambda: None,
                    fetch_block=lambda *a: None,
                    accept_block=lambda *a: (False, []),
                    verify_budget_error=RuntimeError,
                    local_head=lambda: (1, "x"),
                    bad_peer=lambda *a: None,
                    prune_mempool=lambda r: None, sync_stage=None,
                    reorg_from_peer=lambda *a: {"accepted": 0, "errors": []},
                    fork_limits=(1, 1, 1), tr=lambda s, **k: s,
                    bad_cooldown=10)
                ok = res.get("ok") is False and bool(res.get("errors"))
            except Exception as e:  # noqa: BLE001
                ok, res = False, f"{type(e).__name__}: {e}"
            check("sync_from_peer: malformed /chain/height is a verdict",
                  ok, res, attack=True)
        loop = object.__new__(peerloop.PeerLoop)
        loop.cfg = {"element": "Cu", "peers": ["http://peer:8000"]}
        loop.client = lambda: None

        class _Bad:
            def bad(self, *a, **k):
                return False

        loop.bad_peers = _Bad()
        peer_http.get = lambda *a, **k: _Resp(["not", "an", "object"])
        try:
            heights = loop.peer_heights()
        except Exception as e:  # noqa: BLE001
            heights = f"{type(e).__name__}: {e}"
        check("peer_heights: a JSON array answer is ignored",
              heights == [], heights, attack=True)
        quarantined = []
        loop.bad_peer = lambda p, why: quarantined.append((p, why))

        def _boom(_peer):
            raise RuntimeError("boom")

        loop.sync_one = _boom
        try:
            out = loop.sync_all_peers()
            ok = (isinstance(out, list) and len(out) == 1
                  and out[0].get("ok") is False and quarantined)
        except Exception as e:  # noqa: BLE001
            ok, out = False, f"{type(e).__name__}: {e}"
        check("sync_all_peers: one crashing peer is quarantined, not fatal",
              ok, (out, quarantined), attack=True)
    finally:
        peer_http.get = orig_peer_get

    # A-5: DNS rebinding is checked at connect time (pinned resolution).
    orig_gai = socket.getaddrinfo

    def fake_gai(host, port, *a, **kw):
        if host == "rebind-audit.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                     ("169.254.169.254", int(port or 80)))]
        return orig_gai(host, port, *a, **kw)

    socket.getaddrinfo = fake_gai
    try:
        try:
            requests.get("http://rebind-audit.example:80/latest/meta-data/",
                         timeout=1)
            blocked, detail = False, "connected"
        except Exception as e:  # noqa: BLE001
            blocked = ("blocked by netpolicy" in str(e)
                       or "resolved address" in str(e))
            detail = f"{type(e).__name__}: {str(e)[:120]}"
        check("DNS pinning: a rebinding answer is refused at connect",
              blocked, detail, attack=True)
    finally:
        socket.getaddrinfo = orig_gai


def test_audit_2026_12_19_round4():
    """Regressions for the fourth 2026-12-19 audit: F-1..F-7."""
    import base64
    import tempfile
    import threading
    import time

    from dftnet.master import acceptance as acc
    from dftnet.master import blobs, peerloop
    from dftnet.master import branch_backup as bb
    from dftnet.master import frames as frames_mod
    from dftnet.master import lazy_verify as lv
    from dftnet.master import templates as mt
    from dftnet.master.template_service import TemplateService
    from dftnet.protocol import fingerprint as fp_mod
    from dftnet.protocol import template as tpl
    from dftnet.transport import secure
    from dftnet.worker import cp2k as cp2k_runner

    seed = b"\x22" * 32
    addr = crypto.address_v2_from_keys(
        crypto.public_key_from_seed(seed),
        pq.public_from_seed(pq.seed_from_ed25519(seed)))
    BASE = "ab" * 32

    # F-1: task_cfg must not let config.json multiplicity=0 overwrite the rule.
    fe_comp = {"Fe": 1}
    fe_cfg = {"element": "Fe", "composition": fe_comp,
              "chemistry": cp2k_runner.chemistry_for(fe_comp),
              "charge": 0, "multiplicity": 0, "formula_size": 1,
              "potential": "x"}
    fe_svc = TemplateService(
        cfg=fe_cfg, queue=mt.ResultQueue(), rules=lambda: {},
        verifier=lambda r: {"valid": True}, assemble=lambda i: None, charge=0,
        multiplicity_fn=lambda n: acc.effective_multiplicity(n, fe_cfg))
    check("F-1: Fe3 task_cfg multiplicity is 13 with config multiplicity 0",
          fe_svc.task_cfg(3).get("multiplicity") == 13,
          fe_svc.task_cfg(3).get("multiplicity"), attack=True)
    cuo_comp = {"Cu": 1, "O": 1}
    cuo_cfg = {"element": "CuO", "composition": cuo_comp,
               "chemistry": cp2k_runner.chemistry_for(cuo_comp),
               "charge": 0, "multiplicity": 0, "formula_size": 2,
               "potential": "x"}
    cuo_svc = TemplateService(
        cfg=cuo_cfg, queue=mt.ResultQueue(), rules=lambda: {},
        verifier=lambda r: {"valid": True}, assemble=lambda i: None, charge=0,
        multiplicity_fn=lambda n: acc.effective_multiplicity(n, cuo_cfg))
    check("F-1: CuO n=4 task_cfg multiplicity is 3 with config multiplicity 0",
          cuo_svc.task_cfg(4).get("multiplicity") == 3,
          cuo_svc.task_cfg(4).get("multiplicity"), attack=True)
    rules = {"counts": {}, "floor_n": 3, "formula_size": 1,
             "allowed_bases": {BASE}, "known": [], "head_id": BASE,
             "composition": fe_comp, "dim": 3}
    offer_svc = TemplateService(
        cfg=fe_cfg, queue=mt.ResultQueue(), rules=lambda: rules,
        verifier=lambda r: {"valid": True}, assemble=lambda i: None, charge=0,
        multiplicity_fn=lambda n: acc.effective_multiplicity(n, fe_cfg))
    offer = offer_svc.issue(addr, roll=0)
    check("F-1: an issued Fe template carries consensus multiplicity 13",
          offer.get("status") == "ok"
          and offer.get("cfg", {}).get("multiplicity") == 13,
          offer.get("cfg", {}).get("multiplicity"), attack=True)

    # F-2: peer recompute uses the header spin state/charge/composition/chemistry.
    captured = {}

    class _FakeChain:
        @staticmethod
        def materialize_blob(element_dir, rel, dst, max_bytes=None):
            with open(dst, "wb") as f:
                f.write(b"wfn")
            return dst

    def _capture(coords, raw, run_cfg):
        captured.update(run_cfg)
        return {"valid": True}

    header = {"cp2k_params": dict(consensus.CP2K_PROFILE),
              "state_path": "blobs/" + "ab" * 32 + ".wfn",
              "multiplicity": 13, "charge": 2,
              "composition": fe_comp,
              "chemistry": cp2k_runner.chemistry_for(fe_comp)}
    acc.peer_recompute(
        fe_cfg, _FakeChain,
        {"geometry": [[0, 0, 0]] * 3, "species": ["Fe"] * 3},
        header, element_dir="/tmp", expected_n=3, verify=_capture)
    check("F-2: peer recompute carries header multiplicity/charge/composition",
          captured.get("multiplicity") == 13 and captured.get("charge") == 2
          and captured.get("composition") == fe_comp,
          {k: captured.get(k) for k in ("multiplicity", "charge", "composition")},
          attack=True)

    # F-3: ReplayGuard: an attacker key cannot evict another sender's nonce.
    guard = secure.ReplayGuard(max_entries=3)
    ts = int(time.time())

    def _nonce(i):
        return base64.b64encode(i.to_bytes(12, "big")).decode()

    check("F-3: victim's first envelope is accepted",
          guard.check("b" * 64, _nonce(1), ts) is None)
    for i in range(10, 20):
        guard.check("a" * 64, _nonce(i), ts)
    check("F-3: attacker flood does not reopen a victim replay",
          guard.check("b" * 64, _nonce(1), ts) == "envelope: replay", attack=True)
    # A cache made only of known senders refuses a stranger rather than evicting
    # a live known nonce; with known_provider a stranger is an arbitrary key
    # the node does not know (audit 2026-12-19, A-11).
    guard2 = secure.ReplayGuard(max_entries=2, max_per_sender=2,
                                known_provider=lambda s: s != "c" * 64)
    guard2.check("b" * 64, _nonce(1), ts)
    guard2.check("a" * 64, _nonce(2), ts)
    check("F-3: a cache full of known senders refuses a stranger",
          guard2.check("c" * 64, _nonce(3), ts) == "envelope: replay cache is full",
          attack=True)

    # F-4: pump re-checks a queued item with its stored fingerprint, no redraw.
    t8 = tpl.make_template(system="Cu", composition={"Cu": 1}, dim=3,
                           n_atoms=4, nonce=71, base_id=BASE,
                           worker_address=addr, geom_version=8)
    sp8, pts8 = draw.expected_template_geometry(t8)
    fp8 = fp_mod.fingerprint_of(pts8.tolist(), sp8, 0, 1)
    rules4 = {"counts": {}, "floor_n": 2, "formula_size": 1,
              "allowed_bases": {BASE}, "head_id": BASE, "known": [],
              "composition": {"Cu": 1}, "dim": 3}
    svc4 = TemplateService(cfg={"element": "Cu", "composition": {"Cu": 1}},
                           queue=mt.ResultQueue(), rules=lambda: rules4,
                           verifier=lambda r: {"valid": True},
                           assemble=lambda item: "/tmp/fake_block.zip",
                           charge=0, multiplicity_fn=lambda n: 1)
    result8 = {"geometry": pts8.tolist(), "species": sp8,
               "state_sha256": "ab" * 32, "energy_ev": -1.0}
    svc4.queue.add(t8, result8, fp8,
                   {"valid": True, "state_sha256": "ab" * 32})
    orig_geom = mt.result_geometry_problems

    def _no_redraw(*a, **k):
        raise AssertionError("geometry redraw inside pump")

    mt.result_geometry_problems = _no_redraw
    try:
        pumped = svc4.pump()
        check("F-4: pump uses the stored fingerprint and does not redraw",
              bool(pumped) and pumped[0].get("status") == "written",
              pumped, attack=True)
    except Exception as e:  # noqa: BLE001
        check("F-4: pump uses the stored fingerprint and does not redraw",
              False, f"{type(e).__name__}: {e}", attack=True)
    finally:
        mt.result_geometry_problems = orig_geom

    # F-5: validate_tx rejects non-object input/output items as TX_SHAPE.
    bad_tx = {"version": 8, "type": "transfer", "inputs": [1], "outputs": [],
              "forkid": "ab" * 32}
    try:
        ok, probs = chain.validate_tx(bad_tx, "/tmp/nope", height=2,
                                      confirmations=0, utxo={},
                                      forkid="ab" * 32)
        check("F-5: validate_tx with non-object input is TX_SHAPE",
              (not ok) and rc.has_code(probs, rc.TX_SHAPE), probs[:2], attack=True)
    except Exception as e:  # noqa: BLE001
        check("F-5: validate_tx with non-object input is TX_SHAPE", False,
              f"{type(e).__name__}: {e}", attack=True)

    # F-6: non-iterable masters gossip is ignored, never an exception.
    loop = object.__new__(peerloop.PeerLoop)
    try:
        loop.absorb_worker_masters(5, "w")
        ok = True
    except Exception as e:  # noqa: BLE001
        ok, detail = False, f"{type(e).__name__}: {e}"
    check("F-6: non-iterable masters gossip is ignored", ok,
          "" if ok else detail, attack=True)

    # F-7: lazy _recover truncates under chain_lock and releases blobs/frames.
    lock_entries, marked, dropped_frames, status_dropped = [], [], [], []
    tmp = tempfile.mkdtemp(prefix="lazy_recover_")
    try:
        class _Lock:
            def __enter__(self):
                lock_entries.append(1)

            def __exit__(self, *a):
                pass

        class _Wiring:
            chain_lock = _Lock()

        class _Status:
            def is_verified(self, seq, bid):
                return seq <= 2

            def drop_above(self, keep):
                status_dropped.append(keep)

        class _BlobBook:
            def mark_unused(self, path):
                marked.append(path)

        old_load = bb.load
        old_list = lv.chain_mod.list_blocks
        old_trunc = lv.chain_mod.truncate_chain
        old_read = lv.chain_mod.read_block
        old_drop = frames_mod.drop_orphan
        old_app = blobs.app_blobs
        try:
            bb.load = lambda out: None
            lv.chain_mod.list_blocks = lambda out: [
                {"seq": 1, "block_id": "a" * 64},
                {"seq": 2, "block_id": "b" * 64},
                {"seq": 3, "block_id": "c" * 64}]
            lv.chain_mod.truncate_chain = lambda out, keep: (
                [{"seq": 3, "orphan_path": "/tmp/orphan3"}], [])
            lv.chain_mod.read_block = lambda path: (
                {"state_path": "blobs/" + "aa" * 32 + ".wfn"}, {}, [], [])
            frames_mod.drop_orphan = lambda removed, cfg, ch: (
                dropped_frames.append(len(removed)) or len(removed))
            blobs.app_blobs = lambda: _BlobBook()
            v = object.__new__(lv.LazyVerifier)
            v.cfg = {"output_dir": tmp, "frames_dir": tmp,
                     "verified_ids_file": tmp + "/ids.txt"}
            v.status = _Status()
            v.wiring = lambda: _Wiring()
            v.chain = None
            v._recover_lock = threading.Lock()
            v._state_lock = threading.Lock()
            v._transient_tries = {}
            v._next_try = {}
            v._random_tried = set()
            v._blocks = []
            v._last_recover = 0.0
            recovered = v._recover(3, "proven lie")
            check("F-7: lazy _recover holds chain_lock and cleans blobs/frames",
                  recovered is True and bool(lock_entries) and bool(marked)
                  and bool(dropped_frames) and status_dropped == [2],
                  (recovered, lock_entries, marked, dropped_frames,
                   status_dropped), attack=True)
        finally:
            bb.load = old_load
            lv.chain_mod.list_blocks = old_list
            lv.chain_mod.truncate_chain = old_trunc
            lv.chain_mod.read_block = old_read
            frames_mod.drop_orphan = old_drop
            blobs.app_blobs = old_app
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_audit_2026_12_19_round5():
    """Regressions for the fifth 2026-12-19 audit round: A-11..A-15."""
    import base64
    import importlib
    import time

    from dftnet.chain import novelty, utxo_commit
    from dftnet.core import netpolicy
    from dftnet.protocol import tx as tx_mod
    from dftnet.transport import secure

    cv = importlib.import_module("dftnet.chain.verify")
    ts = int(time.time())

    def _nonce(i):
        return base64.b64encode(i.to_bytes(12, "big")).decode()

    # A-11: a flood of arbitrary keys must not freeze the replay cache for a
    # known sender (pinned peer / registered worker).
    victim = "b" * 64
    guard = secure.ReplayGuard(max_entries=20, max_per_sender=5,
                               known_provider=lambda s: s == victim)
    flood_ok = True
    for k in range(4):
        for i in range(5):
            if guard.check(f"{k:064x}", _nonce(k * 100 + i), ts) is not None:
                flood_ok = False
    check("A-11: a stranger flood fills only its bounded share",
          flood_ok and len(guard._unknown_seen) <= guard.unknown_max,
          (len(guard._unknown_seen), guard.unknown_max), attack=True)
    check("A-11: a known sender is still accepted after the flood",
          guard.check(victim, _nonce(1), ts) is None, attack=True)
    check("A-11: the known sender's replay is still refused",
          guard.check(victim, _nonce(1), ts) == "envelope: replay",
          attack=True)
    for i in range(100, 160):
        guard.check("9" * 64, _nonce(i), ts)
    check("A-11: a second stranger flood cannot evict a known nonce",
          guard.check(victim, _nonce(1), ts) == "envelope: replay",
          attack=True)

    seed_v = b"\x44" * 32
    priv_v, pub_v = secure.transport_keypair(seed_v)
    env = secure.seal_request(seed_v, pub_v, "GET", "/work/height")
    g2 = secure.ReplayGuard(max_entries=20, max_per_sender=5,
                            known_provider=lambda s: s == pub_v.hex())
    for k in range(4):
        for i in range(5):
            g2.check(f"{k:064x}", _nonce(k * 100 + i), ts)
    try:
        got = secure.open_request(priv_v, pub_v, env, "/work/height", g2)
        first_ok = got[0] == pub_v.hex()
    except ValueError:
        first_ok = False
    try:
        secure.open_request(priv_v, pub_v, env, "/work/height", g2)
        replay_refused = False
    except ValueError as e:
        replay_refused = "replay" in str(e)
    check("A-11: a known sender's envelope opens, its replay is refused",
          first_ok and replay_refused, attack=True)

    # A-12: verdict functions return coded problems on non-list containers.
    cb = {"version": consensus.TX_VERSION, "type": "coinbase",
          "inputs": [{"coinbase": "block-000002"}], "outputs": True,
          "txid": "ab" * 32, "height": 2}
    try:
        _fee, probs = cv._check_txs([cb], {}, "t", height=2, n_atoms=2)
        ok, extra = rc.has_code(probs, rc.TX_SHAPE), [str(p) for p in probs][:2]
    except Exception as e:  # noqa: BLE001
        ok, extra = False, f"{type(e).__name__}: {e}"
    check("A-12: coinbase outputs=True is TX_SHAPE, not an exception",
          ok, extra, attack=True)
    tr = {"version": consensus.TX_VERSION, "type": "transfer", "inputs": True,
          "outputs": [{"value": 1, "address": "x"}], "txid": "ab" * 32}
    try:
        _fee, probs = cv._check_txs([tr], {}, "t", height=2, n_atoms=2)
        ok, extra = rc.has_code(probs, rc.TX_SHAPE), [str(p) for p in probs][:2]
    except Exception as e:  # noqa: BLE001
        ok, extra = False, f"{type(e).__name__}: {e}"
    check("A-12: transfer inputs=True is TX_SHAPE, not an exception",
          ok, extra, attack=True)
    try:
        ok = tx_mod.sum_outputs({"outputs": True}) == 0
        extra = ""
    except Exception as e:  # noqa: BLE001
        ok, extra = False, f"{type(e).__name__}: {e}"
    check("A-12: sum_outputs on outputs=True is 0, not an exception",
          ok, extra, attack=True)
    try:
        w, bad = tx_mod.witness_problems(
            {"type": "p2pkh", "address": "x"},
            {"witness": [{"key": "aa" * 32, "signature": "bb" * 64}]},
            "zz", 2)
        ok, extra = bool(w) and bad == 0, [str(p) for p in w][:2]
    except Exception as e:  # noqa: BLE001
        ok, extra = False, f"{type(e).__name__}: {e}"
    check("A-12: witness_problems with a non-hex txid is a verdict",
          ok, extra, attack=True)
    try:
        probs, _fp = novelty.block_problems({"n_atoms": "abc"}, {},
                                            counts={}, buckets={})
        ok, extra = bool(probs), [str(p) for p in probs][:2]
    except Exception as e:  # noqa: BLE001
        ok, extra = False, f"{type(e).__name__}: {e}"
    check("A-12: novelty.block_problems with n_atoms='abc' is a verdict",
          ok, extra, attack=True)

    # A-13: a malformed leaf of a peer snapshot is a refusal, not a crash.
    bad_fields = (("addresses", 5), ("addresses", "x"), ("value", None),
                  ("height", "q"), ("coinbase", 1))
    verdicts = []
    for field, value in bad_fields:
        doc = {"entries": [{"key": "ab" * 32 + ":0", "addresses": ["x"],
                            "value": 1, "address": "", "policy": {},
                            "height": 1, "coinbase": False}],
               "utxo_root": "0" * 64, "count": 1}
        doc["entries"][0][field] = value
        try:
            v = utxo_commit.verify_snapshot(doc)
            verdicts.append(v.get("ok") is False and bool(v.get("problems")))
        except Exception as e:  # noqa: BLE001
            verdicts.append(f"{type(e).__name__}: {e}")
    check("A-13: verify_snapshot on malformed addresses/value/height/coinbase "
          "is a verdict, not an exception",
          all(x is True for x in verdicts), verdicts, attack=True)

    # A-15: env proxies cannot bypass the pinned DNS adapter.
    netpolicy.install_pinned_requests()
    import requests
    sess = requests.Session()
    adapter = sess.get_adapter("http://example.test")
    proxy_blocked = False
    try:
        adapter.proxy_manager_for("http://127.0.0.1:3128")
    except ValueError:
        proxy_blocked = True
    check("A-15: the pinned session ignores env proxies and refuses proxies",
          sess.trust_env is False and proxy_blocked,
          (sess.trust_env, proxy_blocked), attack=True)


def test_audit_2026_12_29():
    """Regressions for the 2026-12-29 independent audit: A-2 strict version."""
    base = {"type": "transfer", "inputs": [], "outputs": [],
            "forkid": "ab" * 32}
    for bad in (8.0, True, "8", None):
        probs = chain.tx_shape_problems(dict(base, version=bad))
        check(f"A-2: tx version {bad!r} is TX_SHAPE",
              rc.has_code(probs, rc.TX_SHAPE)
              and any("version" in str(p) for p in probs),
              [str(p) for p in probs][:2], attack=True)
    ok_probs = chain.tx_shape_problems(
        dict(base, version=consensus.TX_VERSION))
    check("A-2: integer TX_VERSION still passes the shape check",
          not any("version" in str(p) for p in ok_probs),
          [str(p) for p in ok_probs][:2])


def verify_mod_check_txs(txs, retries=0):
    """Import shim: _check_txs lives in chain.verify."""
    from importlib import import_module
    return import_module("dftnet.chain.verify")._check_txs(txs, {}, "t")


def verify_mod_dft_problems(header, dft, retries=0):
    """Import shim: _dft_problems lives in chain.verify."""
    from importlib import import_module
    v = import_module("dftnet.chain.verify")
    return v._dft_problems(header, dft, deep=False)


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
    test_audit_2026_12_19_round2()
    test_audit_2026_12_19_round3()
    test_audit_2026_12_19_round4()
    test_audit_2026_12_19_round5()
    test_audit_2026_12_29()

    broken = [r for r in RESULTS if not r[1]]
    print("\n" + "=" * 66)
    print(f"TOTAL: {len(RESULTS) - len(broken)}/{len(RESULTS)} checks passed")
    if broken:
        print("\nBROKEN (the protocol accepted an attack or did not reject it):")
        for name, _, is_attack, extra in broken:
            print(f"  x {name} {extra}")
    print("=" * 66)
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main_run())
