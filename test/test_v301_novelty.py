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

from dftnet import chain  # noqa: E402
from dftnet.chain import novelty  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.protocol import consensus, crypto, pq  # noqa: E402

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
    os.makedirs(d)
    wfn = os.path.join(tmp, "s.wfn")
    with open(wfn, "wb") as f:
        f.write(b"x" * 1200)
    sha, rel = chain.store_blob(d, wfn)
    hdr = {"prev_id": chain.ZERO_HASH, "nonce": 1, "n_atoms": 2,
           "dim": consensus.dim_for_height(0), "atom_diameter": 2.56,
           "system": "Cu", "composition": {"Cu": 1}}
    path = chain.write_block(
        d, "Cu", 2, sha, rel,
        [chain.make_coinbase_outputs(1, [{"value": chain.COINBASE_VALUE,
                                          "address": payable(0x11)}])],
        cp2k_version="audit", cp2k_build="",
        cp2k_params=dict(consensus.CP2K_PROFILE),
        dft={"energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
             "geometry": chain.expected_geometry(hdr).tolist(),
             "species": ["Cu", "Cu"]},
        nonce=1, atom_diameter=2.56, composition={"Cu": 1})
    h1 = chain.read_block(path)[0]
    state = novelty.prefix_state(d)
    check("a v30-only chain has no template counts", state["counts"] == {})
    check("the chain still verifies", chain.verify_chain(d)["ok"])
    self_state = novelty.prefix_state(d, exclude_id=h1["block_id"])
    check("excluding a block leaves the prefix empty",
          self_state["counts"] == {} and self_state["buckets"] == {})


def main():
    tmp = tempfile.mkdtemp(prefix="v301_novelty_")
    try:
        rule_tests()
        prefix_tests(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
