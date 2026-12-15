#!/usr/bin/env python3
"""v30.1 peer rules: the size quota and structural novelty over the prefix.

No CP2K: the rules are values plus the real chain files for the prefix view.

Run: python3 test/test_v301_novelty.py
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

import _v301_chain as v301  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.chain import novelty  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.protocol import crypto, pq  # noqa: E402
from dftnet.protocol import fingerprint as fpmod  # noqa: E402
from dftnet.protocol import geometry_v301 as draw  # noqa: E402
from dftnet.protocol import template as tpl  # noqa: E402

TOTAL = 0
FAILED = 0


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def payable(seed_byte: int) -> str:
    seed = bytes([seed_byte]) * 32
    return crypto.address_v2_from_keys(
        crypto.public_key_from_seed(seed),
        pq.public_from_seed(pq.seed_from_ed25519(seed)))


def block(dx: float = 0.0, n: int = 3) -> tuple[dict, dict]:
    geometry = [[0.0, 0.0, 0.0], [2.3 + dx, 0.0, 0.0], [4.6, 1.4, 0.0]][:n]
    header = {"charge": 0, "multiplicity": 1, "n_atoms": n}
    return header, {"geometry": geometry, "species": ["Cu"] * n}


def rule_tests():
    print("--- quota and novelty of one block ---")
    header, dft = block()
    mine = novelty.fingerprint_of_block(header, dft)
    check("a block gives a fingerprint", isinstance(mine, dict))

    probs, fp = novelty.block_problems(
        header, dft, counts={3: 27}, buckets={3: [mine]})
    check("a structure already in the prefix is refused",
          rc.has_code(probs, rc.TEMPLATE_DUPLICATE), probs)
    check("the fingerprint is returned even when refused", fp == mine)

    probs, _ = novelty.block_problems(
        header, dft, counts={3: 27}, buckets={})
    check("a new structure under the quota is accepted", probs == [], probs)

    other, odft = block(dx=0.5)
    probs, _ = novelty.block_problems(
        other, odft, counts={3: 27}, buckets={3: [mine]})
    check("a 0.5 A different structure is new", probs == [], probs)

    probs, _ = novelty.block_problems(
        header, dft, counts={3: 28}, buckets={})
    check("the 29th result of a size is over the quota",
          rc.has_code(probs, rc.QUOTA), probs)

    small = ({"charge": 0, "multiplicity": 1, "n_atoms": 2},
             {"geometry": [[0.0, 0.0, 0.0], [2.3, 0.0, 0.0]],
              "species": ["Cu", "Cu"]})
    probs, _ = novelty.block_problems(
        small[0], small[1], counts={2: 9}, buckets={})
    check("size 2 quota is 10, the 10th result fits", probs == [], probs)
    probs, _ = novelty.block_problems(
        small[0], small[1], counts={2: 10}, buckets={})
    check("the 11th result of size 2 does not", rc.has_code(probs, rc.QUOTA))


def prefix_tests(tmp: str):
    print("--- the prefix view and the chain gate ---")
    d = os.path.join(tmp, "Cu")
    h1, _cfg = v301.write_genesis(d, name="Cu")
    h2 = v301.append_block(d, worker=payable(0x22),
                           assembler=payable(0x11), n=2, dim=3, nonce=1)
    state = novelty.prefix_state(d)
    check("the template block is counted", state["counts"] == {2: 1}, state)
    check("the chain still verifies", chain.verify_chain(d)["ok"])
    self_state = novelty.prefix_state(d, exclude_id=h2["block_id"])
    check("excluding the block leaves the prefix empty",
          self_state["counts"] == {} and self_state["buckets"] == {})
    check("the genesis is not a computed result", h1["seq"] == 1)


def reorg_prefix_tests(tmp: str):
    print("--- reorg precheck: novelty follows the branch prefix ---")
    d = os.path.join(tmp, "reorg", "Cu")
    h1, _cfg = v301.write_genesis(d, name="Cu")
    # Two dimers from different nonces whose Cu-Cu distances differ < 0.1 A:
    # the chain itself would refuse the second as a duplicate, but the test
    # writes it as the LOCAL tail that a reorg is about to discard.
    h2 = v301.append_block(d, worker=payable(0x22), assembler=payable(0x11),
                           n=2, dim=2, nonce=1)
    blocks = chain.list_blocks(d)
    p2 = [b["path"] for b in blocks if b["seq"] == 2][0]
    h2r, d2r, _t2, _n2 = chain.read_block(p2)
    fp2 = novelty.fingerprint_of_block(h2r, d2r)
    collide = None
    for nonce in range(2, 200):
        cand = tpl.make_template(
            system="Cu", composition={"Cu": 1}, dim=2, n_atoms=2,
            nonce=nonce, base_id=h2["block_id"],
            worker_address=payable(0x22))
        species, points = draw.expected_template_geometry(cand)
        fp = fpmod.fingerprint_of(points.tolist(), list(species), 0, 1)
        if fpmod.same_structure(fp, fp2):
            collide = cand
            break
    if collide is None:
        raise SystemExit("no colliding dimer nonce found")
    v301.append_block(d, worker=payable(0x22), assembler=payable(0x11),
                      n=2, dim=2, nonce=int(collide["nonce"]),
                      template=collide)
    blocks = chain.list_blocks(d)
    p2 = [b["path"] for b in blocks if b["seq"] == 2][0]
    full = novelty.prefix_state(d)
    check("the local chain holds both colliding dimers",
          full["counts"] == {2: 2} and len(full["buckets"].get(2, [])) == 2,
          full)
    before2 = novelty.prefix_state_before(d, 2)
    before3 = novelty.prefix_state_before(d, 3)
    check("prefix before seq 2 is the genesis only",
          before2["counts"] == {} and before2["buckets"] == {}, before2)
    check("prefix before seq 3 holds only block 2",
          before3["counts"] == {2: 1}, before3)
    branch_prefix = novelty.prefix_state_before(d, 2)
    novelty.prefix_add_block(branch_prefix,
                             chain.read_block(p2)[0], chain.read_block(p2)[1])
    check("prefix_add_block extends a branch prefix",
          branch_prefix["counts"] == {2: 1}, branch_prefix)
    # The bug: verify_block on block 2 uses the local chain (exclude_id drops
    # block 2 itself, the colliding local block 3 remains) and rejects it.
    v_local = chain.verify_block(
        d, p2, expected_seq=2, expected_prev=h1["block_id"],
        require_state=False)
    check("without a branch prefix the local tail rejects block 2",
          not v_local["ok"]
          and any("repeats an earlier block" in str(p)
                  for p in v_local["problems"]), v_local["problems"])
    v_branch = chain.verify_block(
        d, p2, expected_seq=2, expected_prev=h1["block_id"],
        require_state=False, novelty_prefix={"counts": {}, "buckets": {}})
    check("with the branch prefix (ancestor 1) block 2 is accepted",
          v_branch["ok"], v_branch["problems"])
    check("the local blocks were not changed by the check",
          [b["seq"] for b in chain.list_blocks(d)] == [1, 2, 3])


def main():
    tmp = tempfile.mkdtemp(prefix="v301_novelty_")
    try:
        rule_tests()
        prefix_tests(tmp)
        reorg_prefix_tests(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
