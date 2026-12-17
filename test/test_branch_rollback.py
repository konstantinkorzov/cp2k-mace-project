#!/usr/bin/env python3
"""Long reorg: one visible candidate, saved verified branch, rollback on fake.

A branch longer than the 30-block window keeps the old chain active while its
last 30 blocks pass CP2K. Covered here:
  * the panel candidate records live progress (verifying, checked k / N) and
    only one branch may be `verifying` at a time;
  * a second long reorg is refused while one is running or while the switched
    branch still has unverified blocks;
  * the old verified branch is copied with its DFT records before the switch
    (blocks and status survive the apply);
  * a lazy verifier proving the new branch false restores the saved verified
    branch and discards the fake one without CP2K re-verification.

No CP2K, no network. Run: python3 test/test_branch_rollback.py
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master import branch_backup, forks, lazy_verify, sync  # noqa: E402
from dftnet.master.dft_status import DftStatus  # noqa: E402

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


class NoLockWiring:
    """A wiring stand-in with no chain lock (the restore runs in the test)."""

    chain_lock = None


class FakeLeakChain:
    """A minimal chain for restore: truncate current, restore old blocks."""

    def __init__(self, element_dir, blocks):
        self.element_dir = element_dir
        self.blocks = list(blocks)
        self.old_blocks: list[dict] = []
        self.truncated: list[int] = []
        self.restored: list[list[int]] = []
        os.makedirs(os.path.join(element_dir, "blocks"), exist_ok=True)

    def list_blocks(self, _element_dir):
        return list(self.blocks)

    def truncate_chain(self, element_dir, ancestor):
        self.truncated.append(int(ancestor))
        removed = [b for b in self.blocks if int(b["seq"]) > int(ancestor)]
        self.blocks = [b for b in self.blocks if int(b["seq"]) <= int(ancestor)]
        return removed, []

    def restore_blocks(self, items):
        self.restored.append([int(b["seq"]) for b in items])
        blocks_dir = os.path.join(self.element_dir, "blocks")
        os.makedirs(blocks_dir, exist_ok=True)
        for item in items:
            dst = os.path.join(blocks_dir, item["name"])
            shutil.copy2(item["orphan_path"], dst)
            self.old_blocks.append({
                "seq": int(item["seq"]), "name": item["name"],
                "path": dst, "block_id": f"old{int(item['seq'])}"})
        self.blocks = list(self.old_blocks)

    def read_block(self, _path):
        return {"state_path": "blobs/s.wfn"}, None, [], []


def checks_for_candidate_store():
    print("--- 1. one visible verifying candidate and its progress ---")
    forks.app_forks().reset()
    with tempfile.TemporaryDirectory() as tmp:
        store = forks.app_forks()
        peer = "http://peer:8000"
        store.record(tmp, "f" * 64, {
            "peer": peer, "ancestor": 1, "tip_seq": 40,
            "tip_block_id": "cand-a", "work": 500, "local_work": 100,
            "local_verified": 100, "headers": [], "status": "seen"},
            now=1000)
        got = store.progress(tmp, peer=peer, ancestor=1, tip_seq=40,
                             tip_block_id="cand-a", status="verifying",
                             verify_done=3, verify_total=30)
        check("the candidate carries live progress",
              got and got.get("status") == "verifying"
              and got.get("verify_done") == 3
              and got.get("verify_total") == 30, got)
        other = store.progress(tmp, peer=peer, ancestor=1, tip_seq=50,
                               tip_block_id="cand-b", status="verifying",
                               verify_done=0, verify_total=30)
        check("a second branch cannot be verifying at the same time",
              other is None, other)
        summary = store.summary(tmp, 20, "h" * 64)
        row = summary["branches"][0]
        check("the panel summary ships the progress fields",
              row.get("verify_done") == 3 and row.get("verify_total") == 30,
              row)
        check("the summary allows one unverified long branch",
              summary["limits"]["unverified_long_branches"] == 1,
              summary.get("limits"))
        check("there is no rollback copy before the switch",
              summary.get("rollback") is None, summary.get("rollback"))
        check("forget removes the failed candidate",
              store.forget(tmp, tip_block_id="cand-a") == 1
              and not store.list(tmp), store.list(tmp))


def checks_for_reorg_and_restore():
    print("--- 2. the old verified branch is saved and restored on a fake ---")
    with tempfile.TemporaryDirectory() as tmp:
        elem = os.path.join(tmp, "Cu")
        blocks_dir = os.path.join(elem, "blocks")
        os.makedirs(blocks_dir, exist_ok=True)
        orphan = os.path.join(elem, "orphan", "old")
        os.makedirs(orphan, exist_ok=True)
        old_blocks = []
        for seq in (1, 2, 3):
            name = f"{seq:06d}_Cu_3.zip"
            if seq == 1:
                path = os.path.join(blocks_dir, name)
                with open(path, "wb") as f:
                    f.write(b"old1")
                old_blocks.append({"seq": 1, "name": name,
                                   "path": path, "block_id": "old1"})
            else:
                op = os.path.join(orphan, name)
                with open(op, "wb") as f:
                    f.write(f"old{seq}".encode())
                old_blocks.append({"seq": seq, "name": name,
                                   "orphan_path": op, "block_id": f"old{seq}"})

        status = DftStatus(elem)
        for b in old_blocks:
            status.mark(b["seq"], b["block_id"], True, source="local")
        manifest = branch_backup.save(
            elem, ancestor=1, old_height=3, peer="http://old:8000",
            removed=[b for b in old_blocks if b["seq"] > 1], status=status)
        check("the backup manifest lists the old blocks and status",
              manifest.get("old_height") == 3
              and len(manifest.get("blocks") or []) == 2
              and manifest.get("status", {}).get("2", {}).get("verified") is True,
              manifest)
        meta = branch_backup.metadata(elem)
        check("the panel gets the saved branch metadata",
              meta and meta.get("old_height") == 3 and meta.get("blocks") == 2,
              meta)
        summary = forks.app_forks().summary(elem, 6, "h" * 64)
        check("ForkStore.summary exposes the rollback copy",
              summary.get("rollback", {}).get("old_height") == 3,
              summary.get("rollback"))

        new_blocks = [{"seq": 1, "name": "000001_Cu_3.zip",
                       "path": os.path.join(blocks_dir, "000001_Cu_3.zip"),
                       "block_id": "old1"}]
        for seq in range(2, 7):
            name = f"{seq:06d}_Cu_4.zip"
            path = os.path.join(blocks_dir, name)
            with open(path, "wb") as f:
                f.write(f"new{seq}".encode())
            new_blocks.append({"seq": seq, "name": name, "path": path,
                               "block_id": f"new{seq}"})
            status.mark(seq, f"new{seq}", seq >= 4, source="http://peer:8000")
        cfg = {"output_dir": elem, "dft_status": status}
        chain = FakeLeakChain(elem, new_blocks)
        check("the active new branch is pending while older blocks are unverified",
              branch_backup.pending(cfg, chain) is True)
        from dftnet.master import blobs as blobs_mod
        saved_app_blobs = blobs_mod.app_blobs
        released = []

        class _Blobs:
            def mark_unused(self, rel):
                released.append(rel)

        blobs_mod.app_blobs = lambda: _Blobs()
        try:
            verifier = lazy_verify.LazyVerifier(
                cfg, chain, wiring=lambda: NoLockWiring(),
                peers=lambda: ["http://peer:8000"], parallel=1)
            ok = verifier._recover(2, "DFT check: energy differs")
        finally:
            blobs_mod.app_blobs = saved_app_blobs
        check("the discarded branch releases its state blobs (A-7)",
              bool(released) and all(r == "blobs/s.wfn" for r in released),
              released[:3])
        check("a proven fake triggers the saved-branch restore", ok is True)
        check("the fake branch is discarded above the common ancestor",
              chain.truncated == [1], chain.truncated)
        check("the saved verified blocks are restored",
              chain.restored == [[2, 3]], chain.restored)
        check("the old verified status is back without CP2K",
              all(status.is_verified(seq, f"old{seq}") for seq in (1, 2, 3))
              and status.window_verified(chain.blocks) is True,
              status.blocks)
        check("the fake block ids are gone from the status",
              status.is_verified(2, "new2") is False
              and status.is_verified(6, "new6") is False, status.blocks)
        check("the rollback copy is cleared after the restore",
              branch_backup.load(elem) is None
              and not branch_backup.pending(cfg, chain))
        check("the restored chain has the old head",
              chain.blocks[-1].get("block_id") == "old3", chain.blocks)


def checks_for_reorg_locked_backup():
    print("--- 3. applying a branch keeps the old blocks and status ---")

    class RealishChain:
        def __init__(self, elem, blocks):
            self.elem = elem
            self.blocks = list(blocks)
            self.restored = []
            self.orphan = os.path.join(elem, "orphan", "apply")
            os.makedirs(os.path.join(elem, "blocks"), exist_ok=True)

        def list_blocks(self, _d):
            return list(self.blocks)

        def truncate_chain(self, elem, ancestor):
            os.makedirs(self.orphan, exist_ok=True)
            removed = []
            keep = []
            for b in self.blocks:
                if int(b["seq"]) <= int(ancestor):
                    keep.append(b)
                    continue
                dst = os.path.join(self.orphan, b["name"])
                shutil.move(b["path"], dst)
                removed.append({**b, "orphan_path": dst})
            self.blocks = keep
            return removed, []

        def read_header(self, path):
            for b in self.blocks:
                if b["path"] == path:
                    return {"block_id": b["block_id"], "n_atoms": 2}
            return {"block_id": "old1", "n_atoms": 2}

        def read_block(self, _path):
            return {"state_path": "blobs/s.wfn"}, None, [], []

        def read_block_bytes(self, data):
            seq = int(data.decode()[1:])
            return ({"block_id": f"new{seq}", "n_atoms": 3}, {}, [], [])

        def restore_blocks(self, removed):
            self.restored.append([b["seq"] for b in removed])

    with tempfile.TemporaryDirectory() as tmp:
        elem = os.path.join(tmp, "Cu")
        blocks_dir = os.path.join(elem, "blocks")
        os.makedirs(blocks_dir, exist_ok=True)
        old = []
        for seq in (1, 2, 3):
            name = f"{seq:06d}_Cu_3.zip"
            path = os.path.join(blocks_dir, name)
            with open(path, "wb") as f:
                f.write(f"old{seq}".encode())
            old.append({"seq": seq, "name": name, "path": path,
                        "block_id": f"old{seq}"})
        status = DftStatus(elem)
        for b in old:
            status.mark(b["seq"], b["block_id"], True, source="local")
        chain = RealishChain(elem, old)
        dropped = []
        saved_drop = sync.frames.drop_orphan
        sync.frames.drop_orphan = lambda removed, cfg, ch: (
            dropped.append(len(removed)) or 0)
        try:
            res = sync.reorg_locked(
                "http://peer:8000", 1, 3, elem,
                [(2, b"N2"), (3, b"N3")],
                cfg={"output_dir": elem, "dft_status": status},
                chain=chain, blobs=None,
                store_block=lambda peer, seq, data: (
                    chain.blocks.append({
                        "seq": seq, "name": f"{seq:06d}_Cu_3.zip",
                        "path": os.path.join(blocks_dir,
                                             f"{seq:06d}_Cu_3.zip"),
                        "block_id": f"new{seq}"}) or []),
                local_head=lambda: (chain.blocks[-1]["seq"]
                                    if chain.blocks else 0, "h"),
                requeue_orphan_txs=lambda txs: None,
                deadline_sec=5, trf=str,
                branch_work=1000, ancestor_block_id="old1",
                branch_verified=True, verified_from=3)
        finally:
            sync.frames.drop_orphan = saved_drop
        check("the branch is applied", res.get("accepted") == 2, res)
        backup = branch_backup.load(elem)
        check("the old branch is saved before the switch",
              backup and backup.get("old_height") == 3
              and [b["block_id"] for b in backup["blocks"]]
              == ["old2", "old3"], backup)
        check("the old DFT records are in the snapshot",
              backup.get("status", {}).get("2", {}).get("verified") is True
              and backup["status"]["2"].get("block_id") == "old2",
              backup.get("status"))
        check("the old frames are not dropped when a rollback copy exists",
              dropped == [], dropped)
        check("only the verified tail window is marked verified",
              status.is_verified(2, "new2") is False
              and status.is_verified(3, "new3") is True, status.blocks)
        check("the active chain is pending while an older block is unverified",
              branch_backup.pending(
                  {"output_dir": elem, "dft_status": status}, chain) is True)


def checks_for_long_slot():
    print("--- 4. a second unverified long branch is refused ---")
    with tempfile.TemporaryDirectory() as tmp:
        check("the long-branch slot is acquired once",
              sync._LONG_SLOT.acquire(blocking=False))
        try:
            res = sync.reorg_from_peer(
                "http://peer:8000", 1, 40,
                cfg={"output_dir": tmp, "element": "Cu"})
        finally:
            sync._LONG_SLOT.release()
        check("a concurrent long branch is refused as busy",
              res.get("busy") is True and res.get("accepted") == 0,
              res)

        elem = os.path.join(tmp, "Cu")
        blocks_dir = os.path.join(elem, "blocks")
        os.makedirs(blocks_dir, exist_ok=True)
        old_path = os.path.join(elem, "orphan", "old")
        os.makedirs(old_path, exist_ok=True)
        src = os.path.join(blocks_dir, "000002_Cu_3.zip")
        with open(src, "wb") as f:
            f.write(b"old2")
        dst = os.path.join(old_path, "000002_Cu_3.zip")
        shutil.move(src, dst)
        status = DftStatus(elem)
        status.mark(1, "old1", True)
        status.mark(2, "old2", True)
        branch_backup.save(elem, ancestor=1, old_height=2,
                           peer="http://old:8000",
                           removed=[{"seq": 2, "name": "000002_Cu_3.zip",
                                     "orphan_path": dst,
                                     "block_id": "old2"}],
                           status=status)
        status.mark(2, "new2", False)       # the new branch is still pending
        cfg = {"output_dir": elem, "element": "Cu", "dft_status": status}

        class Chain:
            def list_blocks(self, _d):
                return [{"seq": 1, "block_id": "old1"},
                        {"seq": 2, "block_id": "new2"}]

        saved = sync.chain_handle
        sync.chain_handle = Chain()
        try:
            res = sync.reorg_from_peer(
                "http://peer:8000", 1, 40, cfg=cfg)
        finally:
            sync.chain_handle = saved
        check("a long branch waits while the previous branch is unverified",
              res.get("busy") is True
              and "previous long branch" in str(res.get("reason")), res)


def main():
    checks_for_candidate_store()
    checks_for_reorg_and_restore()
    checks_for_reorg_locked_backup()
    checks_for_long_slot()
    print(f"\nRESULT: {TOTAL - FAILED}/{TOTAL} PASS")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
