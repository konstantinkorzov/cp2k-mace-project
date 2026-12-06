#!/usr/bin/env python3
"""Regression checks for the independent audit at HEAD 6e0b05f.

C-01: the v17 epoch step must keep n_atoms a multiple of the formula.
H-01: the light client must use the v17 schedule, not the v16 staircase.
L-01: the single-block gate must refuse a mid-chain composition change.
M-01: two chains of one element are different chains (chain_id, v18/tx v4).
No CP2K, no network.

Run: python3 test/test_audit_fixes.py
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from mace_pipeline.light import client as light  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.core.elements import chemistry_for  # noqa: E402
from dftnet.protocol import consensus, crypto  # noqa: E402
from dftnet.protocol.block import format_block_time  # noqa: E402
from dftnet.protocol.geometry import assign_species, expected_geometry  # noqa: E402
from dftnet.protocol.hashing import (
    block_id_of,
    dft_sha256,
    geometry_seed,
    tx_root_of,  # noqa: E402
)
from dftnet.worker import cp2k_input  # noqa: E402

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


def l01(tmp):
    e = "Cu"
    d = os.path.join(tmp, "Cu")
    os.makedirs(d, exist_ok=True)

    def state():
        wfn = os.path.join(tempfile.mkdtemp(prefix="wfn_"), "s.wfn")
        with open(wfn, "wb") as f:
            f.write(b"x" * 1200)
        return chain.store_blob(d, wfn)

    def block(seq, comp, nonce):
        sha, rel = state()
        h = {"prev_id": chain.previous_hash(d, seq), "nonce": nonce,
             "n_atoms": 2, "dim": consensus.dim_for_height(seq - 1),
             "atom_diameter": 2.56, "system": e, "composition": comp}
        return chain.write_block(
            d, e, 2, sha, rel,
            [chain.make_coinbase_outputs(
                seq, [{"value": chain.COINBASE_VALUE,
                       "address": "dft156pw0e2sd3cj5zellphjx4lqy2vxu7aaqzvyree8c84gge9dlr2sd9shmh"}])],
            cp2k_version="audit", cp2k_build="",
            cp2k_params=dict(consensus.CP2K_PROFILE),
            dft={"energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                 "geometry": chain.expected_geometry(h).tolist(),
                 "species": [e, e]},
            nonce=nonce, atom_diameter=2.56, composition=comp)

    block(1, {e: 1}, 1)
    p2 = block(2, {e: 2}, 2)
    v = chain.verify_block(d, p2, expected_seq=2)
    check("L-01: the block gate refuses a composition change",
          not v["ok"] and any("composition" in p for p in v["problems"]),
          v["problems"][:1])


def h01():
    e, unit = "Cu", 1
    boot = consensus.bootstrap_height(unit)
    sched = consensus.Schedule(unit)
    t = 1_700_000_000
    for h in range(boot):
        sched.record(t, consensus.expected_n_atoms(h, unit))
        t += 600
    n17 = sched.n_at(boot)
    seq = boot + 1
    hdr = {
        "version": consensus.BLOCK_VERSION, "seq": seq, "system": e,
        "chain_id": "ab" * 32,
        "composition": {e: 1}, "chemistry": chemistry_for({e: 1}),
        "charge": 0, "multiplicity": 2, "n_atoms": n17,
        "dim": consensus.dim_for_height(seq - 1, 2.56, 1, n_atoms=n17),
        "atom_diameter": "2.560", "prev_id": "ab" * 32,
        "created_at": format_block_time(t), "state_sha256": "cd" * 32,
        "state_path": "blobs/" + "cd" * 32 + ".wfn", "cp2k_version": "2026.2",
        "cp2k_build": "", "cp2k_params": dict(consensus.CP2K_PROFILE),
        "tx_root": tx_root_of([]), "nonce": 7, "dft_sha256": "",
        "geom_version": consensus.GEOM_VERSION,
    }
    dft = {"energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * n17,
           "geometry": expected_geometry(hdr).tolist(),
           "species": assign_species(n17, {"composition": {e: 1}},
                                     seed=geometry_seed(hdr["prev_id"], hdr["nonce"]))}
    hdr["dft_sha256"] = dft_sha256(dft)
    hdr["block_id"] = block_id_of(hdr)

    with_sched = light.verify_block(hdr, dft, [], expected_seq=seq,
                                    expected_prev=hdr["prev_id"], element=e,
                                    expected_n_atoms=n17)
    without = light.verify_block(hdr, dft, [], expected_seq=seq,
                                 expected_prev=hdr["prev_id"], element=e)
    check("H-01: the client accepts the schedule size the master issues",
          with_sched == [], with_sched[:1])
    check("H-01: without the schedule the client still rejects (guard works)",
          any("schedule" in p for p in without), without[:1])


def m01(tmp):
    """M-01: two chains of one element are different chains.

    Before v18 the only chain tag in a transaction was `chain` - the element
    name, which every chain of that element shares. A transfer signed on one Cu
    chain was therefore valid on another Cu chain: same body, same txid, same
    signature, same UTXO. The identity is now `chain_id` - 32 bytes fixed by
    block 1 - and it is in the header (block_id) and in the body (txid, hence
    the signature).
    """
    from dftnet.protocol import pq
    e = "Cu"
    seed = bytes(range(32))
    pub = crypto.public_key_from_seed(seed)
    pq_pub = pq.public_from_seed(pq.seed_from_ed25519(seed))
    addr = crypto.address_v2_from_keys(pub, pq_pub)

    def make_chain(name, nonce):
        d = os.path.join(tmp, name)
        os.makedirs(d, exist_ok=True)
        wfn = os.path.join(tempfile.mkdtemp(prefix="wfn_"), "s.wfn")
        with open(wfn, "wb") as f:
            f.write(b"x" * 1200)
        sha, rel = chain.store_blob(d, wfn)
        h = {"prev_id": chain.ZERO_HASH, "nonce": nonce, "n_atoms": 2,
             "dim": consensus.dim_for_height(0),
             "atom_diameter": 2.56, "system": e, "composition": {e: 1}}
        cb = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
        chain.write_block(
            d, e, 2, sha, rel, [cb], cp2k_version="audit", cp2k_build="",
            cp2k_params=dict(consensus.CP2K_PROFILE),
            dft={"energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                 "geometry": chain.expected_geometry(h).tolist(),
                 "species": [e, e]},
            nonce=nonce, atom_diameter=2.56, composition={e: 1})
        return d, cb

    a, cb_a = make_chain("a", 11)
    b, cb_b = make_chain("b", 12)
    id_a, id_b = chain.chain_id(a), chain.chain_id(b)
    check("M-01: two chains of one element have different identities",
          bool(id_a) and bool(id_b) and id_a != id_b, (id_a, id_b))
    h_a = chain.read_header(chain.list_blocks(a)[0]["path"])
    check("M-01: block 1 carries the zero tag, its block_id is the identity",
          h_a.get("chain_id") == chain.ZERO_HASH and h_a.get("block_id") == id_a)
    check("M-01: the identity is the block_id, not a stored field",
          chain.block_id_of(dict(h_a, chain_id="ab" * 32))
          != h_a["block_id"])
    check("M-01: an element name is not a chain identity",
          any("chain_id" in p for p in chain.tx_shape_problems(
              {"version": consensus.TX_VERSION, "type": "coinbase",
               "chain_id": "Cu", "inputs": [{"coinbase": "block-000001"}],
               "outputs": [{"value": 1, "policy": {"type": "p2pkh",
                                                   "address": addr}}]})))

    # A signed transfer of chain A, spending the coinbase of chain A.
    tx = chain.make_transfer([{"txid": chain.txid_of(cb_a), "vout": 0}],
                             [{"value": 1_000, "address": addr}],
                             chain_id=id_a)
    tid = chain.txid_of(tx)
    for i in tx["inputs"]:
        i["public_key"] = pub.hex()
        i["signature"] = crypto.sign(seed, bytes.fromhex(tid)).hex()
    pq_seed = pq.seed_from_ed25519(seed)
    tx["pq"] = [{"key": pq.public_from_seed(pq_seed).hex(),
                 "signature": pq.sign(pq_seed, bytes.fromhex(tid)).hex()}]
    tx["txid"] = chain.txid_of(tx)

    ok_a, pr_a = chain.validate_tx(tx, a, height=2, confirmations=0)
    check("M-01: the transfer passes on its own chain", ok_a, pr_a[:2])
    ok_b, pr_b = chain.validate_tx(tx, b, height=2, confirmations=0)
    check("M-01: the same signed transfer is rejected on the other chain",
          (not ok_b) and rc.has_code(pr_b, rc.TX_CHAIN), pr_b[:2])
    check("M-01: and it does not pass through the block gate",
          bool(chain._check_txs([chain.make_coinbase(2, addr), tx], {}, "t",
                                 height=2, n_atoms=2, chain_id=id_b)[1]))

    # A block of chain A is not a block of chain B (a peer cannot append it):
    # the append path passes the identity it expects, and the block carries
    # another one.
    v = chain.verify_block(b, chain.list_blocks(a)[0]["path"], expected_seq=2,
                           chain_id=id_b)
    check("M-01: the block gate refuses a block of another chain",
          (not v["ok"]) and rc.has_code(v["problems"], rc.BLOCK_CHAIN_ID),
          v["problems"][:2])

    # Assembling a block of chain B with a transaction of chain A is refused
    # before anything is written: the master must not publish such a block.
    wfn = os.path.join(tempfile.mkdtemp(prefix="wfn_"), "s.wfn")
    with open(wfn, "wb") as f:
        f.write(b"y" * 1200)
    sha, rel = chain.store_blob(b, wfn)
    raised = ""
    try:
        chain.write_block(
            b, e, 2, sha, rel,
            [chain.make_coinbase(2, addr, chain.COINBASE_VALUE), tx],
            cp2k_version="audit", cp2k_build="",
            cp2k_params=dict(consensus.CP2K_PROFILE),
            nonce=13, atom_diameter=2.56, composition={e: 1})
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
    c01()
    h01()
    d3()
    tmp = tempfile.mkdtemp(prefix="audit_fix_")
    try:
        l01(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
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
