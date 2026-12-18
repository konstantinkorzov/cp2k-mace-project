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

import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"),
                os.path.join(ROOT, "src", "master"), ROOT]

import _v301_chain as v301  # noqa: E402
import startup as startup_mod  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.master import blobs as blobs_mod  # noqa: E402
from dftnet.master import blocks as block_assembly  # noqa: E402
from dftnet.master import (
    branch_backup,  # noqa: E402
    dft_status,  # noqa: E402
)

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
    """A real chain (genesis + template blocks) with stored blobs."""
    os.makedirs(dir_path, exist_ok=True)
    address = ("dft1qf07kl36v5kngrlqt7wdx0uemj93zyseygandtuvvqwuv3s0qmv"
               "3x8jv0v8")
    v301.write_genesis(dir_path, name="Cu")
    paths = {1: chain.list_blocks(dir_path)[0]["path"]}
    for seq in range(2, count + 1):
        # different sizes: identical templates would be a duplicate structure
        v301.append_block(dir_path, worker=address, assembler=address,
                          n=2 if seq == 2 else 3,
                          dim=3, nonce=seq, energy=-1.0 - seq)
        paths[seq] = chain.list_blocks(dir_path)[-1]["path"]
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


def test_startup_pins_saved_states():
    """A rollback copy survives a restart: startup pins its .wfn files."""
    print("--- 3. startup pins the saved branch states after a restart")
    with tempfile.TemporaryDirectory() as tmp:
        dir_path = os.path.join(tmp, "Cu")
        make_chain(dir_path, 3)
        blocks = chain.list_blocks(dir_path)
        heads = {int(b["seq"]): chain.read_header(b["path"]) for b in blocks}
        states = [str(heads[seq].get("state_path")) for seq in (2, 3)]
        stale = {"forkid": None, "branches": {"oldtip": {
            "peer": "http://peer:8000", "ancestor": 1, "tip_seq": 9,
            "tip_block_id": "oldtip", "status": "verifying",
            "verify_done": 1, "verify_total": 30}}}
        with open(os.path.join(dir_path, "forks.json"), "w",
                  encoding="utf-8") as f:
            json.dump(stale, f)
        blobs_dir = os.path.join(dir_path, "blobs")
        status = dft_status.DftStatus(dir_path)
        for seq in (1, 2, 3):
            status.mark(seq, str(heads[seq]["block_id"]), True, source="local")
        removed = [{"seq": int(b["seq"]), "name": b["name"],
                    "orphan_path": b["path"], "block_id": b["block_id"]}
                   for b in blocks if int(b["seq"]) > 1]
        saved_app_blobs = blobs_mod.app_blobs
        book = blobs_mod.Blobs()
        blobs_mod.app_blobs = lambda: book
        try:
            branch_backup.save(dir_path, ancestor=1, old_height=3,
                               peer="http://peer:8000", removed=removed,
                               status=status)
            # Restart: a fresh blob book, rebuilt by the startup gate.
            restarted = blobs_mod.Blobs()
            blobs_mod.app_blobs = lambda: restarted
            cfg = {**v301.genesis_cfg("Cu"), "output_dir": dir_path,
                   "dft_status": status}
            ctx = startup_mod.StartupContext(
                cfg=cfg, secure=False, bind="127.0.0.1",
                loopback_hosts={"127.0.0.1"}, blobs=restarted, state=object(),
                password=lambda: None, quarantine_sweep=lambda: 0)
            startup_mod.check_chain_at_startup(ctx)
            check("startup adds the saved states to the fresh blob book",
                  all(rel in restarted.used for rel in states),
                  sorted(restarted.used))
            gone = restarted.gc(blobs_dir, 10 ** 9, pending_sec=0,
                                orphan_sec=0)
            check("the first GC after a restart keeps the saved states",
                  gone == 0
                  and all(os.path.exists(os.path.join(dir_path, s))
                          for s in states), gone)
            with open(os.path.join(dir_path, "forks.json"),
                      encoding="utf-8") as f:
                after = json.load(f)
            check("startup clears a stale verifying candidate from forks.json",
                  after["branches"]["oldtip"]["status"] == "seen"
                  and after["branches"]["oldtip"]["verify_done"] == 0,
                  after["branches"]["oldtip"])
        finally:
            blobs_mod.app_blobs = saved_app_blobs


def main():
    """Run the checks; the exit code is the verdict."""
    test_missing_state_demotes()
    test_drop_above()
    test_startup_pins_saved_states()
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
