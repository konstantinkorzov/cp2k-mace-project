#!/usr/bin/env python3
"""A missing .wfn must re-queue verification, not stop the master.

A structurally synced chain has blocks without state files, while
`dft_status.json` may still claim them verified: `migrate()` marks the prefix
verified when the status file is missing (an old chain or a copy without it),
and the GC deletes blobs of rolled-back blocks while their records stay. The
startup chain check then refused to start:

    [Master] FAIL chain is damaged:
      - 000133_Cu_5.zip: no state file blobs/<sha>.wfn

The check now demotes exactly those blocks and lets the lazy verifier fetch the
state again; genuine damage (hash, transactions, geometry) is still reported.

Run: python3 test/test_blob_recovery.py
"""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet import chain  # noqa: E402
from dftnet.chain import schedule as chain_schedule  # noqa: E402
from dftnet.master import blocks as block_assembly  # noqa: E402
from dftnet.master import dft_status  # noqa: E402
from dftnet.protocol import consensus  # noqa: E402

TOTAL = 0
FAILED = 0


def check(name, cond, detail=""):
    """One assertion with a readable line."""
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def make_chain(dir_path, count=2):
    """A real chain with stored blobs (no CP2K)."""
    os.makedirs(dir_path, exist_ok=True)
    address = ("dft1qf07kl36v5kngrlqt7wdx0uemj93zyseygandtuvvqwuv3s0qmv"
               "3x8jv0v8")
    paths = {}
    prev = chain.ZERO_HASH
    for seq in range(1, count + 1):
        wfn = os.path.join(dir_path, f"s{seq}.wfn")
        with open(wfn, "wb") as f:
            f.write(b"x" * (1200 + seq))
        sha, rel = chain.store_blob(dir_path, wfn)
        cb = chain.make_coinbase(seq, address, chain.COINBASE_VALUE)
        want_n = chain_schedule.expected_n_at(dir_path, seq - 1, 1)
        header = {"prev_id": prev, "nonce": seq, "n_atoms": 2,
                  "dim": consensus.dim_for_height(seq - 1, 2.56, 1,
                                                  n_atoms=want_n),
                  "atom_diameter": 2.56, "system": "Cu",
                  "composition": {"Cu": 1}}
        path = chain.write_block(
            dir_path, "Cu", 2, sha, rel, [cb],
            cp2k_version="test", cp2k_build="",
            cp2k_params=dict(consensus.CP2K_PROFILE),
            dft={"energy_ev": -1.0 - seq,
                 "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                 "geometry": chain.expected_geometry(header).tolist(),
                 "species": ["Cu", "Cu"]},
            nonce=seq, atom_diameter=2.56, composition={"Cu": 1})
        paths[seq] = path
        prev = chain.read_header(path).get("block_id") or chain.ZERO_HASH
    return paths


def test_missing_state_demotes():
    """A verified block without its .wfn demotes and the chain stays intact."""
    print("--- 1. a missing state file re-queues verification")
    with tempfile.TemporaryDirectory() as tmp:
        dir_path = os.path.join(tmp, "Cu")
        paths = make_chain(dir_path, 2)
        head = chain.read_header(paths[2])
        block2 = head.get("block_id")
        blob = os.path.join(dir_path, head.get("state_path") or "")
        check("the blob exists before the test", os.path.exists(blob), blob)
        os.remove(blob)

        status = dft_status.DftStatus(dir_path)
        status.mark(1, chain.read_header(paths[1]).get("block_id"), True)
        status.mark(2, block2, True, source="peer")
        check("the stale record says verified", status.is_verified(2, block2))

        cfg = {"output_dir": dir_path, "element": "Cu",
               "dft_status": status, "composition": {"Cu": 1},
               "formula_size": 1, "n_valence": 11, "charge": 0,
               "multiplicity": 0}
        result = block_assembly.check_chain_integrity(cfg, chain,
                                                      tr=lambda s: s)
        check("the chain is intact, the master can start",
              result.get("ok") is True, result.get("problems", [])[:3])
        check("the block without a state is demoted",
              status.is_verified(2, block2) is False, status.get(2))
        check("the demotion says why", "state file is missing"
              in str((status.get(2) or {}).get("reason")), status.get(2))


def test_drop_above():
    """A rollback forgets the records of the blocks it removed."""
    print("--- 2. a rollback drops the records above it")
    with tempfile.TemporaryDirectory() as tmp:
        status = dft_status.DftStatus(os.path.join(tmp, "Cu"))
        for seq in (1, 2, 3):
            status.mark(seq, f"id{seq}", True)
        removed = status.drop_above(1)
        check("two records were removed", removed == 2, removed)
        check("the kept record survives", status.is_verified(1, "id1"))
        check("the removed ones are gone",
              status.get(2) == {} and status.get(3) == {}, status.blocks)


def main():
    """Run the checks; the exit code is the verdict."""
    test_missing_state_demotes()
    test_drop_above()
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
