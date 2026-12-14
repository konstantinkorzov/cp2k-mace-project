#!/usr/bin/env python3
"""Reason codes: a verdict carries a stable code, not only a wording.

The step-by-step migration (TODO 1.3) started here: a `Problem` IS a string, so
every existing caller and every old substring check keeps working, and new code
asks for `.code`. These checks pin the codes of the paths the tests and the
routes use; a reworded message must not move them.

No CP2K, no network. Run: python3 test/test_reasons.py
"""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet import chain  # noqa: E402
from dftnet.chain.verify import _check_txs  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.protocol import consensus  # noqa: E402
from dftnet.protocol.block import tx_shape_problems  # noqa: E402
from dftnet.protocol.tx import dft_number_problems  # noqa: E402

RESULTS = []

ADDR = "dft1xjnvkynqtq49ycrch622llvkeyqz09nk5w308fru3gkcmm440y9q8v6wls"


def check(name, ok, extra=""):
    RESULTS.append(bool(ok))
    print(f"[{'OK ' if ok else 'FAIL'}] {name} {extra}")


def _tx(**kw):
    tx = {"version": consensus.TX_VERSION, "type": "transfer",
          "forkid": "11" * 32, "inputs": [], "outputs": []}
    tx.update(kw)
    return tx


def shape_and_outputs():
    probs = tx_shape_problems(_tx(inputs=5))
    check("TX_SHAPE: inputs that are not a list", rc.has_code(probs, rc.TX_SHAPE),
          rc.codes_of(probs))
    probs = tx_shape_problems(_tx(version=3))
    check("TX_SHAPE: an old transaction version", rc.has_code(probs, rc.TX_SHAPE),
          rc.codes_of(probs))
    probs = tx_shape_problems(_tx(pad="x"))
    check("TX_SHAPE: an unknown field", rc.has_code(probs, rc.TX_SHAPE),
          rc.codes_of(probs))
    for label, inp in (
            ("an unknown input field", {"pad": 1}),
            ("a branch that is not an integer", {"branch": "1"}),
            ("a witness item that is not an object", {"witness": ["x"]})):
        probs = tx_shape_problems(
            _tx(inputs=[dict({"txid": "a" * 64, "vout": 0}, **inp)]))
        check(f"TX_SHAPE: {label}", rc.has_code(probs, rc.TX_SHAPE),
              rc.codes_of(probs))

    pol = {"type": "p2pkh", "address": ADDR}
    cases = [
        ("TX_VALUE_RANGE: a negative amount", {"value": -1}, rc.TX_VALUE_RANGE),
        ("TX_VALUE_TYPE: a fractional amount", {"value": 1.5}, rc.TX_VALUE_TYPE),
        ("TX_VALUE_LIMIT: above MAX_OUTPUT_VALUE",
         {"value": consensus.MAX_OUTPUT_VALUE + 1}, rc.TX_VALUE_LIMIT),
    ]
    for name, out, code in cases:
        probs = chain.invalid_outputs(_tx(outputs=[dict(out, policy=pol)]))
        check(name, rc.has_code(probs, code), rc.codes_of(probs))
    probs = chain.invalid_outputs(_tx(outputs=[{"value": 1, "policy": {
        "type": "or", "branches": [pol, {"type": "or", "branches": [pol]}]}}]))
    check("TX_POLICY: a policy schema refusal",
          rc.has_code(probs, rc.TX_POLICY), rc.codes_of(probs))


def header():
    probs = chain.validate_header({"version": chain.BLOCK_VERSION - 1, "seq": 1})
    check("BLOCK_VERSION: an older header version",
          rc.has_code(probs, rc.BLOCK_VERSION), sorted(set(rc.codes_of(probs))))
    probs = chain.validate_header({"version": chain.BLOCK_VERSION, "seq": 1})
    check("BLOCK_HEADER_FIELDS: a header with a missing field set",
          rc.has_code(probs, rc.BLOCK_HEADER_FIELDS), rc.codes_of(probs))
    good = {"version": chain.BLOCK_VERSION, "seq": 1, "system": "Cu",
            "composition": {"Cu": 1}, "chemistry": {}, "charge": 0,
            "multiplicity": 1, "n_atoms": 2, "dim": 3, "atom_diameter": "2.560",
            "prev_id": "0" * 64, "created_at": "2026-01-01T00:00:00Z",
            "state_sha256": "a" * 64, "state_path": "blobs/" + "a" * 64 + ".wfn",
            "cp2k_version": "x", "cp2k_build": "b", "cp2k_params": {},
            "tx_root": "c" * 64, "nonce": 1, "dft_sha256": "", "geom_version": 3,
            "block_id": "d" * 64}
    probs = chain.validate_header(dict(good, chain_id="ab" * 32))
    check("BLOCK_HEADER_FIELDS: a legacy chain_id in the header",
          rc.has_code(probs, rc.BLOCK_HEADER_FIELDS), rc.codes_of(probs))
    probs = chain.validate_header(dict(good, atom_diameter=2.56))
    check("BLOCK_DIAMETER: a diameter as a JSON number",
          rc.has_code(probs, rc.BLOCK_DIAMETER), rc.codes_of(probs))
    probs = chain.validate_header(dict(good, composition={"Al": 2, "O": 3},
                                       n_atoms=2))
    check("BLOCK_SCHEDULE: n_atoms is not a multiple of the formula",
          rc.has_code(probs, rc.BLOCK_SCHEDULE), rc.codes_of(probs))
    probs = chain.validate_header(dict(good, nonce="1"))
    check("BLOCK_HEADER_FIELDS: a nonce that is not an integer",
          rc.has_code(probs, rc.BLOCK_HEADER_FIELDS), rc.codes_of(probs))


def transactions(tmp):
    from dftnet.wallet import store as wallet_store
    conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
    w = wallet_store.create_wallet(conn, "a", "test-wallet-12")
    addr = w.latest_key()["address"]
    pol = {"type": "p2pkh", "address": addr}
    tid = "ab" * 32
    utxo = {(tid, 0): {"value": 50_000_000, "address": addr,
                       "addresses": [addr], "policy": pol, "height": 2,
                       "coinbase": False}}

    def build(**kw):
        tx = {"version": consensus.TX_VERSION, "type": "transfer",
              "forkid": "cd" * 32,
              "inputs": [{"txid": tid, "vout": 0}],
              "outputs": [{"value": 40_000_000, "policy": pol}]}
        tx.update(kw)
        tx["txid"] = chain.txid_of(tx)
        return tx

    ok, probs = chain.validate_tx(build(), tmp, height=3, confirmations=0,
                                  utxo=dict(utxo), forkid="cd" * 32)
    check("TX_SIGNATURE: an input without a witness",
          (not ok) and rc.has_code(probs, rc.TX_NO_WITNESS), rc.codes_of(probs))

    bad = build()
    bad["inputs"][0]["witness"] = [{"key": "11" * 32, "signature": "22" * 64}]
    bad["txid"] = chain.txid_of(bad)
    ok, probs = chain.validate_tx(bad, tmp, height=3, confirmations=0,
                                  utxo=dict(utxo), forkid="cd" * 32)
    # A v2 address commits to both keys: a foreign Ed25519 key without the
    # matching PQ part is refused before the address comparison (TX_PQ_MISSING);
    # with the PQ part present it is TX_KEY_MISMATCH. Both are "this key cannot
    # spend", so the test accepts either - the honest-vs-forged distinction is
    # covered by pq_tests.
    check("TX_KEY_MISMATCH: a foreign key",
          (not ok) and (rc.has_code(probs, rc.TX_KEY_MISMATCH)
                        or rc.has_code(probs, rc.TX_PQ_MISSING)),
          rc.codes_of(probs))

    ok, probs = chain.validate_tx(build(), tmp, height=3, confirmations=0,
                                  utxo=dict(utxo), forkid="ee" * 32)
    check("TX_FORKID: a transaction of another chain",
          (not ok) and rc.has_code(probs, rc.TX_FORKID), rc.codes_of(probs))

    ok, probs = chain.validate_tx(build(), tmp, height=3, confirmations=0,
                                  utxo={}, forkid="cd" * 32)
    check("TX_UNKNOWN_INPUT: a spent or unknown output",
          (not ok) and rc.has_code(probs, rc.TX_UNKNOWN_INPUT), rc.codes_of(probs))

    big = build(outputs=[{"value": 60_000_000, "policy": pol}])
    ok, probs = chain.validate_tx(big, tmp, height=3, confirmations=0,
                                  utxo=dict(utxo), forkid="cd" * 32)
    check("TX_SUM: outputs above the inputs",
          (not ok) and rc.has_code(probs, rc.TX_SUM), rc.codes_of(probs))


def dft_and_history():
    probs = dft_number_problems({"dipole_debye": [1.0, 2.0]})
    check("DFT_NUMBER: a dipole that is not 3 numbers",
          rc.has_code(probs, rc.DFT_NUMBER), rc.codes_of(probs))
    probs = dft_number_problems({"e_isolated_atom": {}})
    check("DFT_NUMBER: an empty e_isolated_atom map",
          rc.has_code(probs, rc.DFT_NUMBER), rc.codes_of(probs))

    _, probs = _check_txs([], {}, "b0")
    check("BLOCK_COINBASE: a block with no coinbase",
          rc.has_code(probs, rc.BLOCK_COINBASE), rc.codes_of(probs))
    many = [{"type": "transfer"}] * (consensus.MAX_TXS_PER_BLOCK + 1)
    _, probs = _check_txs(many, {}, "b0")
    check("BLOCK_TX_COUNT: too many transfers in a block",
          rc.has_code(probs, rc.BLOCK_TX_COUNT), rc.codes_of(probs)[:6])


def compatibility():
    p = rc.problem(rc.TX_SUM, "sum of inputs 1 < sum of outputs 2")
    check("a Problem is still a string (old callers keep working)",
          isinstance(p, str) and "; ".join([p]) == str(p) and p.code == rc.TX_SUM)
    check("codes_of: plain strings count as OK",
          rc.codes_of(["plain", p]) == [rc.OK, rc.TX_SUM])


def main():
    shape_and_outputs()
    header()
    tmp = tempfile.mkdtemp(prefix="reasons_")
    try:
        transactions(tmp)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    dft_and_history()
    compatibility()
    passed = sum(RESULTS)
    print("\n" + "=" * 60)
    print(f"TOTAL: {passed}/{len(RESULTS)} checks passed")
    print("=" * 60)
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
