#!/usr/bin/env python3
"""Regression checks for the independent audit at HEAD 6e0b05f (v30.1 only).

C-01: the v17 epoch step must keep n_atoms a multiple of the formula.
D3:   PBE-D3(BJ) is consensus data, not a local option.
M-01: two chains of one element are different chains (forkid = genesis id).

No CP2K, no network. Run: python3 test/test_audit_fixes.py
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT, os.path.join(ROOT, "test")]

from _maturity import relax  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.protocol import consensus, crypto  # noqa: E402
from dftnet.worker import cp2k_input  # noqa: E402

import _v301_chain as v301  # noqa: E402

RESULTS = []


def check(name, ok, extra=""):
    RESULTS.append(bool(ok))
    print(f"[{'OK ' if ok else 'FAIL'}] {name} {extra}")


def c01():
    unit = 5                       # Al2O3
    boot = consensus.bootstrap_height(unit)
    sched = consensus.Schedule(unit)
    t = 1_700_000_000
    for h in range(boot):
        sched.record(t, consensus.expected_n_atoms(h, unit))
        t += 600
    sizes = [sched.n_at(h) for h in range(boot, boot + 3)]
    check("C-01: v17 sizes stay a multiple of the formula",
          all(n % unit == 0 for n in sizes), sizes)


def m01(tmp):
    """M-01: the forkid of a chain is its genesis block_id (tx v4+)."""
    from dftnet.protocol import pq
    e = "Cu"
    seed = bytes(range(32))
    pub = crypto.public_key_from_seed(seed)
    pq_pub = pq.public_from_seed(pq.seed_from_ed25519(seed))
    addr = crypto.address_v2_from_keys(pub, pq_pub)

    def make_chain(name, diameter):
        d = os.path.join(tmp, name)
        v301.write_genesis(d, name=e, atom_diameter=diameter)
        v301.append_block(d, worker=addr, assembler=addr, name=e, n=2,
                          dim=3, nonce=11, atom_diameter=diameter)
        cb = chain.read_block(chain.list_blocks(d)[-1]["path"])[2][0]
        return d, cb

    a, cb_a = make_chain("a", 2.56)
    b, cb_b = make_chain("b", 2.0)
    id_a, id_b = chain.forkid(a), chain.forkid(b)
    check("M-01: two chains of one element have different identities",
          bool(id_a) and bool(id_b) and id_a != id_b, (id_a, id_b))
    h_a = chain.read_header(chain.list_blocks(a)[0]["path"])
    check("M-01: the header stores no identity, its block_id is the identity",
          "chain_id" not in h_a and "forkid" not in h_a
          and h_a.get("block_id") == id_a)
    check("M-01: an element name is not a chain identity",
          any("forkid" in p for p in chain.tx_shape_problems(
              {"version": consensus.TX_VERSION, "type": "coinbase",
               "forkid": "Cu", "inputs": [{"coinbase": "block-000001"}],
               "outputs": [{"value": 1, "policy": {"type": "p2pkh",
                                                   "address": addr}}]})))

    tx = chain.make_transfer([{"txid": chain.txid_of(cb_a), "vout": 0}],
                             [{"value": 1_000, "address": addr}],
                             forkid=id_a)
    tid = chain.txid_of(tx)
    for i in tx["inputs"]:
        i["public_key"] = pub.hex()
        i["signature"] = crypto.sign(seed, bytes.fromhex(tid)).hex()
    pq_seed = pq.seed_from_ed25519(seed)
    tx["pq"] = [{"key": pq.public_from_seed(pq_seed).hex(),
                 "signature": pq.sign(pq_seed, bytes.fromhex(tid)).hex()}]
    tx["txid"] = chain.txid_of(tx)

    ok_a, pr_a = chain.validate_tx(tx, a, height=100, confirmations=0)
    check("M-01: the transfer passes on its own chain", ok_a, pr_a[:2])
    ok_b, pr_b = chain.validate_tx(tx, b, height=100, confirmations=0)
    check("M-01: the same signed transfer is rejected on the other chain",
          (not ok_b) and rc.has_code(pr_b, rc.TX_FORKID), pr_b[:2])
    check("M-01: and it does not pass through the block gate",
          bool(chain._check_txs([chain.make_coinbase(2, addr), tx], {}, "t",
                                 height=2, n_atoms=2, forkid=id_b)[1]))

    cb_b = chain.make_coinbase(2, addr, forkid=id_a)
    check("M-01: the block gate refuses a coinbase of another chain",
          rc.has_code(chain._check_txs([cb_b], {}, "t", height=2, n_atoms=2,
                                       forkid=id_b)[1], rc.TX_FORKID))

    raised = ""
    try:
        v301.append_block(b, worker=addr, assembler=addr, name=e, n=2,
                          dim=3, nonce=13, txs=[tx], atom_diameter=2.0)
    except ValueError as err:
        raised = str(err)
    check("M-01: a block with a transaction of another chain is not written",
          "another chain" in raised, raised)


def d3():
    """v26: PBE-D3(BJ) is consensus data, not a local option."""
    profile = consensus.CP2K_PROFILE
    check("v26: the profile carries D3(BJ)",
          profile.get("dftd3") is True
          and profile.get("dftd3_type") == "DFTD3(BJ)"
          and profile.get("dftd3_reference") == "PBE"
          and profile.get("dftd3_r_cutoff") == 15.0,
          {k: v for k, v in profile.items() if k.startswith("dftd3")})
    check("v26: a different damping is a different profile",
          bool(consensus.profile_mismatch(dict(profile, dftd3_type="DFTD3"))),
          consensus.profile_mismatch(dict(profile, dftd3_type="DFTD3"))[:2])
    cfg = {"element": "Cu", "composition": {"Cu": 1}, "charge": 0,
           "multiplicity": 1, "potential": cp2k_input.get_potential("Cu"),
           "atom_diameter": 2.56}
    text = cp2k_input.render_cp2k_input("d3_regression",
                                       [[0.0, 0.0, 0.0], [2.56, 0.0, 0.0]], cfg)
    check("v26: the CP2K input contains &VDW_POTENTIAL",
          "&VDW_POTENTIAL" in text and "TYPE DFTD3(BJ)" in text
          and "REFERENCE_FUNCTIONAL PBE" in text, "")


def main():
    relax()
    c01()
    d3()
    tmp = tempfile.mkdtemp(prefix="audit_m01_")
    try:
        m01(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    passed = sum(RESULTS)
    print("\n" + "=" * 60)
    print(f"TOTAL: {passed}/{len(RESULTS)} checks passed")
    print("=" * 60)
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
