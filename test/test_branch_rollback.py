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

        # A restart finds the previous process's `verifying` slot still on
        # disk. It must not block the new branch's progress for ever.
        fresh = forks.ForkStore()
        fresh.progress(tmp, peer=peer, ancestor=1, tip_seq=60,
                       tip_block_id="cand-old", status="verifying",
                       verify_done=4, verify_total=30)
        after_restart = forks.ForkStore()
        blocked = after_restart.progress(tmp, peer=peer, ancestor=1,
                                         tip_seq=70, tip_block_id="cand-new",
                                         status="verifying", verify_done=0,
                                         verify_total=30)
        check("a stale verifying candidate blocks a new one before cleanup",
              blocked is None, blocked)
        cleared = after_restart.clear_stale_verifying(tmp)
        check("startup drops stale live-state candidates",
              cleared == 1 and not after_restart.list(tmp),
              (cleared, after_restart.list(tmp)))
        got_new = after_restart.progress(tmp, peer=peer, ancestor=1,
                                         tip_seq=70, tip_block_id="cand-new",
                                         status="verifying", verify_done=2,
                                         verify_total=30)
        check("progress of the new branch is recorded after cleanup",
              bool(got_new) and got_new.get("status") == "verifying"
              and got_new.get("verify_done") == 2, got_new)

        # A failed row left by an interrupted run (system error/SIGTERM
        # during an update) is stale garbage on restart, not a verdict.
        stale_dir = os.path.join(tmp, "Cu-stale-failed")
        stale = forks.ForkStore()
        stale.progress(stale_dir, peer=peer, ancestor=1, tip_seq=80,
                       tip_block_id="cand-fail", status="failed",
                       reason="block 911: system: timeout 600 s")
        cleared_failed = stale.clear_stale_verifying(stale_dir)
        check("startup drops a stale failed candidate left by a restart",
              cleared_failed == 1 and not stale.list(stale_dir),
              (cleared_failed, stale.list(stale_dir)))

        # Re-observing the same tip after a system failure turns it into
        # a retry, not a permanent failed row.
        retry_dir = os.path.join(tmp, "Cu-retry")
        rs = forks.ForkStore()
        rs.progress(retry_dir, peer=peer, ancestor=1, tip_seq=80,
                    tip_block_id="cand-r", status="failed",
                    reason="block 911: system: timeout 600 s")
        rec = rs.record(retry_dir, "fk", {
            "peer": peer, "ancestor": 1, "tip_seq": 80,
            "tip_block_id": "cand-r", "work": 1, "local_work": 1,
            "local_verified": 1, "headers": [], "status": "seen",
        })
        check("a fresh observation resets a stale failed row to retry",
              rec.get("status") == "seen" and "reason" not in rec, rec)

        # A peer that extends its branch to a new tip replaces the old row
        # (the old tip of the same peer above the same ancestor is gone).
        replace_dir = os.path.join(tmp, "Cu-replace")
        rp = forks.ForkStore()
        rp.record(replace_dir, "fk", {
            "peer": "push:10.0.0.5", "ancestor": 902, "tip_seq": 912,
            "tip_block_id": "old-tip", "work": 99809,
            "local_work": 90806, "local_verified": 90806,
            "headers": [], "status": "failed",
            "reason": "block 911: system: gap diagonalization exited with code -15",
        }, now=100.0)
        rp.record(replace_dir, "fk", {
            "peer": "push:10.0.0.5", "ancestor": 902, "tip_seq": 913,
            "tip_block_id": "new-tip", "work": 109070,
            "local_work": 90806, "local_verified": 90806,
            "headers": [{"seq": 912, "block_id": "old-tip"},
                        {"seq": 913, "block_id": "new-tip"}],
            "status": "seen",
        }, now=101.0)
        check("a new tip of the same peer/ancestor replaces the old branch",
              [b.get("tip_block_id") for b in rp.list(replace_dir)]
              == ["new-tip"], rp.list(replace_dir))

        # A system/busy progress retry must not fabricate a zero-work ghost
        # candidate when the branch is no longer in the store.
        ghost_dir = os.path.join(tmp, "Cu-ghost")
        ghost = forks.ForkStore()
        ghost_res = ghost.progress(
            ghost_dir, peer="http://push:123.101.99.227",
            ancestor=902, tip_seq=920, tip_block_id="ghost-tip",
            status="seen", reason="block 920: system: timeout 600 s")
        check("a seen system retry creates no zero-work ghost candidate",
              ghost_res is None and ghost.list(ghost_dir) == [],
              (ghost_res, ghost.list(ghost_dir)))

        # The push: label and the normalized http://push: label must be the
        # same candidate owner, otherwise a lighter observation cannot
        # clean up the branch.
        norm_dir = os.path.join(tmp, "Cu-norm")
        norm = forks.ForkStore()
        norm.record(norm_dir, "fk", {
            "peer": "http://push:123.101.99.227", "ancestor": 902,
            "tip_seq": 919, "tip_block_id": "t919", "work": 0,
            "local_work": 0, "local_verified": 0, "headers": [],
            "status": "seen",
        }, now=10.0)
        removed_norm = norm.forget(norm_dir,
                                   peer="push:123.101.99.227",
                                   ancestor=902)
        check("forget matches push: with the normalized http:// peer",
              removed_norm == 1 and norm.list(norm_dir) == [],
              (removed_norm, norm.list(norm_dir)))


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


def checks_for_tail_failure_keeps_verified_prefix():
    """A bad tail block must not throw away the verified prefix above ancestor."""
    print("--- 2b. a tail failure keeps the verified prefix, drops only the tail ---")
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
                old_blocks.append({"seq": 1, "name": name, "path": path,
                                   "block_id": "old1", "n_atoms": 3})
            else:
                op = os.path.join(orphan, name)
                with open(op, "wb") as f:
                    f.write(f"old{seq}".encode())
                old_blocks.append({"seq": seq, "name": name,
                                   "orphan_path": op, "block_id": f"old{seq}",
                                   "n_atoms": 3})
        status = DftStatus(elem)
        for b in old_blocks:
            status.mark(b["seq"], b["block_id"], True, source="local")
        branch_backup.save(
            elem, ancestor=1, old_height=3, peer="http://old:8000",
            removed=[b for b in old_blocks if b["seq"] > 1], status=status)
        new_blocks = [{"seq": 1, "name": "000001_Cu_5.zip",
                       "path": os.path.join(blocks_dir, "000001_Cu_5.zip"),
                       "block_id": "old1", "n_atoms": 5}]
        for seq in range(2, 7):
            name = f"{seq:06d}_Cu_5.zip"
            path = os.path.join(blocks_dir, name)
            with open(path, "wb") as f:
                f.write(f"new{seq}".encode())
            new_blocks.append({"seq": seq, "name": name, "path": path,
                               "block_id": f"new{seq}", "n_atoms": 5})
            status.mark(seq, f"new{seq}", seq <= 5,
                        source="http://peer:8000")
        cfg = {"output_dir": elem, "dft_status": status}
        chain = FakeLeakChain(elem, new_blocks)
        from dftnet.master import blobs as blobs_mod
        saved_app_blobs = blobs_mod.app_blobs

        class _Blobs:
            def mark_unused(self, _rel):
                return None

        blobs_mod.app_blobs = lambda: _Blobs()
        try:
            verifier = lazy_verify.LazyVerifier(
                cfg, chain, wiring=lambda: NoLockWiring(),
                peers=lambda: ["http://peer:8000"], parallel=1)
            ok = verifier._recover(6, "DFT check: core_hamiltonian differs")
        finally:
            blobs_mod.app_blobs = saved_app_blobs
        check("a bad tail block triggers recovery", ok is True)
        check("the verified prefix is kept, the tail is truncated",
              chain.truncated == [5] and chain.restored == [],
              (chain.truncated, chain.restored))
        check("the chain still ends at the verified block 5",
              [int(b["seq"]) for b in chain.blocks] == [1, 2, 3, 4, 5],
              [b.get("seq") for b in chain.blocks])
        check("the old lighter branch was not restored",
              status.is_verified(5, "new5") is True
              and status.is_verified(1, "old1") is True
              and status.is_verified(2, "old2") is False,
              status.blocks)
        check("the now-unneeded rollback copy is cleared",
              branch_backup.load(elem) is None)


def checks_for_saved_branch_expiry():
    """The saved old branch is forgotten once the adopted chain is verified."""
    print("--- 2c. the saved old branch expires when the new chain is earned ---")
    from dftnet.master import blobs as blobs_mod

    def make_saved(elem):
        blocks_dir = os.path.join(elem, "blocks")
        os.makedirs(blocks_dir, exist_ok=True)
        orphan = os.path.join(elem, "orphan", "old")
        os.makedirs(orphan, exist_ok=True)
        old = []
        for seq in (1, 2, 3):
            name = f"{seq:06d}_Cu_3.zip"
            if seq == 1:
                path = os.path.join(blocks_dir, name)
                with open(path, "wb") as f:
                    f.write(b"old1:3")
                old.append({"seq": 1, "name": name, "path": path,
                            "block_id": "old1", "n_atoms": 3})
            else:
                op = os.path.join(orphan, name)
                with open(op, "wb") as f:
                    f.write(f"old{seq}:3".encode())
                old.append({"seq": seq, "name": name,
                            "orphan_path": op, "block_id": f"old{seq}",
                            "n_atoms": 3, "state_path": "blobs/s.wfn"})
        status = DftStatus(elem)
        for b in old:
            status.mark(b["seq"], b["block_id"], True, source="local")
        branch_backup.save(
            elem, ancestor=1, old_height=3, peer="http://old:8000",
            removed=[b for b in old if b["seq"] > 1], status=status)
        return status

    def new_chain(elem, status, n_atoms, verified_upto, last):
        blocks_dir = os.path.join(elem, "blocks")
        os.makedirs(blocks_dir, exist_ok=True)
        blocks = [{"seq": 1, "name": "000001_Cu_3.zip",
                   "path": os.path.join(blocks_dir, "000001_Cu_3.zip"),
                   "block_id": "old1", "n_atoms": n_atoms}]
        for seq in range(2, last + 1):
            name = f"{seq:06d}_Cu_{n_atoms}.zip"
            path = os.path.join(blocks_dir, name)
            with open(path, "wb") as f:
                f.write(f"new{seq}:{n_atoms}".encode())
            blocks.append({"seq": seq, "name": name, "path": path,
                           "block_id": f"new{seq}", "n_atoms": n_atoms})
            status.mark(seq, f"new{seq}", seq <= verified_upto,
                        source="peer")
        return blocks

    class WorkChain(FakeLeakChain):
        """A chain whose header carries n_atoms encoded in the file name."""

        def read_block(self, path):
            try:
                with open(path, "rb") as f:
                    raw = f.read().decode()
            except OSError:
                return {}, None, [], []
            n = int(raw.rsplit(":", 1)[-1]) if ":" in raw else 0
            return {"state_path": "blobs/s.wfn", "n_atoms": n}, None, [], []

    saved_app_blobs = blobs_mod.app_blobs
    released = []

    class _Blobs:
        def mark_unused(self, rel, owner=None):
            released.append(rel)

        def mark_used(self, rel, owner=None):
            return None

    blobs_mod.app_blobs = lambda: _Blobs()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            elem = os.path.join(tmp, "Cu")
            status = make_saved(elem)
            # Lighter verified prefix (2 x 2^3 = 16) than the saved branch
            # (2 x 3^3 = 54): the old branch is still a real rollback target.
            light = new_chain(elem, status, 2, 3, 4)
            cfg = {"output_dir": elem, "dft_status": status}
            chain = WorkChain(elem, light)
            verifier = lazy_verify.LazyVerifier(
                cfg, chain, wiring=lambda: NoLockWiring(),
                peers=lambda: ["http://peer:8000"], parallel=1)
            check("a lighter verified prefix keeps the saved branch",
                  verifier._drop_saved_branch(light) is False
                  and branch_backup.load(elem) is not None,
                  (branch_backup.metadata(elem), status.blocks))
            status.mark(4, "new4", True, source="local")
            check("a fully verified adopted chain drops the saved old branch",
                  verifier._drop_saved_branch(light) is True
                  and branch_backup.load(elem) is None
                  and forks.app_forks().summary(elem, 4, "h" * 64)
                  .get("rollback") is None,
                  (branch_backup.metadata(elem), released))
            check("dropping the saved branch releases its pinned states",
                  released == ["blobs/s.wfn"], released)

        with tempfile.TemporaryDirectory() as tmp:
            elem = os.path.join(tmp, "Cu")
            status = make_saved(elem)
            # Heavier verified prefix (2 x 5^3 = 250 >= 54) while the tail is
            # still unverified: _recover would keep the prefix, so the old
            # branch can never be restored.
            heavy = new_chain(elem, status, 5, 4, 5)
            cfg = {"output_dir": elem, "dft_status": status}
            chain = WorkChain(elem, heavy)
            verifier = lazy_verify.LazyVerifier(
                cfg, chain, wiring=lambda: NoLockWiring(),
                peers=lambda: ["http://peer:8000"], parallel=1)
            check("an unverified tail above an earned prefix still drops it",
                  verifier._drop_saved_branch(heavy) is True
                  and branch_backup.load(elem) is None,
                  branch_backup.metadata(elem))

        with tempfile.TemporaryDirectory() as tmp:
            elem = os.path.join(tmp, "Cu")
            blocks_dir = os.path.join(elem, "blocks")
            os.makedirs(blocks_dir, exist_ok=True)
            orphan = os.path.join(elem, "orphan", "old")
            os.makedirs(orphan, exist_ok=True)
            status = DftStatus(elem)
            status.mark(1, "g", True, source="local")
            op = os.path.join(orphan, "000002_Cu_3.zip")
            with open(op, "wb") as f:
                f.write(b"old2")
            branch_backup.save(
                elem, ancestor=1, old_height=2, peer="http://old:8000",
                removed=[{"seq": 2, "name": "000002_Cu_3.zip",
                          "orphan_path": op, "block_id": "old2",
                          "n_atoms": 3}], status=status)
            chain_blocks = []
            for seq in (1, 2, 3):
                name = f"{seq:06d}_Cu_5.zip"
                path = os.path.join(blocks_dir, name)
                with open(path, "wb") as f:
                    f.write(f"new{seq}".encode())
                chain_blocks.append({"seq": seq, "name": name, "path": path,
                                     "block_id": f"new{seq}", "n_atoms": 5})
                status.mark(seq, f"new{seq}", seq >= 3, source="peer")
            # Block 2 is unverified at/below the ancestor: _recover would
            # restore the old branch, so the backup must stay.
            cfg = {"output_dir": elem, "dft_status": status}
            verifier = lazy_verify.LazyVerifier(
                cfg, WorkChain(elem, chain_blocks),
                wiring=lambda: NoLockWiring(),
                peers=lambda: ["http://peer:8000"], parallel=1)
            check("an unverified block at the fork keeps the saved branch",
                  verifier._drop_saved_branch(chain_blocks) is False
                  and branch_backup.load(elem) is not None,
                  branch_backup.metadata(elem))
    finally:
        blobs_mod.app_blobs = saved_app_blobs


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


def checks_for_long_branch_observer():
    print("--- 2b. a long branch returns its header ancestor, not a timeout ---")
    import _v301_chain as v301

    from dftnet import chain as chain_mod
    with tempfile.TemporaryDirectory() as tmp:
        elem = os.path.join(tmp, "Cu")
        v301.write_genesis(elem, name="Cu")
        genesis = chain_mod.read_header(chain_mod.list_blocks(elem)[0]["path"])
        gid = str(genesis["block_id"])

        def fetch_header(peer, seq):
            if int(seq) == 1:
                return {"block_id": gid, "seq": 1}
            return {"block_id": f"{int(seq):064x}", "seq": int(seq)}

        got = forks.observe_peer_tip(
            cfg={"output_dir": elem, "element": "Cu"},
            chain=chain_mod, peer="http://peer:8000", remote=70,
            peer_head="f" * 64, fetch_header=fetch_header)
        check("a span > 64 returns long_branch with the common ancestor",
              got.get("long_branch") is True and got.get("ancestor") == 1,
              got)


def checks_for_saved_blob_pinning():
    print("--- 5. a saved branch keeps its state blobs through GC and restart ---")
    import _v301_chain as v301

    from dftnet import chain as chain_mod
    from dftnet.master import blobs as blobs_mod
    from dftnet.master import blocks as block_assembly
    addr = ("dft1qf07kl36v5kngrlqt7wdx0uemj93zyseygandtuvvqwuv3s0qmv"
            "3x8jv0v8")
    with tempfile.TemporaryDirectory() as tmp:
        elem = os.path.join(tmp, "Cu")
        v301.write_genesis(elem, name="Cu")
        for seq in (2, 3):
            v301.append_block(elem, worker=addr, assembler=addr,
                              n=2 if seq == 2 else 3,
                              dim=3, nonce=seq, energy=-1.0 - seq)
        blocks = chain_mod.list_blocks(elem)
        names = {int(b["seq"]): b["name"] for b in blocks}
        heads = {int(b["seq"]): chain_mod.read_header(b["path"])
                 for b in blocks}
        states = [str(heads[s].get("state_path")) for s in (2, 3)]
        blobs_dir = os.path.join(elem, "blobs")
        check("fixture: the old branch has its state files",
              all(os.path.exists(os.path.join(elem, s)) for s in states),
              states)
        status = DftStatus(elem)
        for seq in (1, 2, 3):
            status.mark(seq, str(heads[seq]["block_id"]), True, source="local")
        removed = [{"seq": int(b["seq"]), "name": b["name"],
                    "orphan_path": b["path"], "block_id": b["block_id"]}
                   for b in blocks if int(b["seq"]) > 1]
        book = blobs_mod.Blobs()
        saved_app_blobs = blobs_mod.app_blobs
        blobs_mod.app_blobs = lambda: book
        try:
            # The switch unmarks the rolled-back states first (as sync does).
            for rel in states:
                book.mark_unused(rel)
            manifest = branch_backup.save(
                elem, ancestor=1, old_height=3, peer="http://peer:8000",
                removed=removed, status=status)
            saved_states = [b.get("state_path") for b in manifest["blocks"]]
            check("the manifest keeps the state_path of every saved block",
                  saved_states == states, saved_states)
            check("save() pins the saved states in the blob book",
                  all(rel in book.used for rel in states), sorted(book.used))
            gone = book.gc(blobs_dir, 10 ** 9, pending_sec=0, orphan_sec=0)
            check("the GC keeps the states pinned by the rollback copy",
                  gone == 0
                  and all(os.path.exists(os.path.join(elem, s))
                          for s in states), gone)

            # Restart: blobs.used is rebuilt from the active chain only.
            book2 = blobs_mod.Blobs()
            blobs_mod.app_blobs = lambda: book2
            pinned = branch_backup.pin_saved(elem)
            check("after a restart pin_saved() pins the saved states again",
                  pinned == states
                  and all(rel in book2.used for rel in states), pinned)
            gone2 = book2.gc(blobs_dir, 10 ** 9, pending_sec=0, orphan_sec=0)
            check("the GC after a restart leaves the saved states alive",
                  gone2 == 0
                  and all(os.path.exists(os.path.join(elem, s))
                          for s in states), gone2)

            # The new branch fails: the lazy verifier restores the saved one.
            new_blocks = []
            for seq in (1, 2, 3):
                name = names[seq]
                path = os.path.join(elem, "blocks", name)
                if seq > 1:
                    with open(path, "wb") as f:
                        f.write(f"new{seq}".encode())
                new_blocks.append({"seq": seq, "name": name, "path": path,
                                   "block_id": f"new{seq}"})
            chain = FakeLeakChain(elem, new_blocks)
            cfg = {"output_dir": elem, "element": "Cu", "dft_status": status}
            res = branch_backup.restore(cfg, chain)
            check("the saved branch is restored", res.get("ok") is True, res)
            check("the restored states stay pinned after the backup is cleared",
                  all(rel in book2.used for rel in states), sorted(book2.used))
            gone3 = book2.gc(blobs_dir, 10 ** 9, pending_sec=0, orphan_sec=0)
            check("the GC keeps the states of the restored chain",
                  gone3 == 0
                  and all(os.path.exists(os.path.join(elem, s))
                          for s in states), gone3)
            cfg_int = {"output_dir": elem, "element": "Cu",
                       "dft_status": status, "composition": {"Cu": 1},
                       "formula_size": 1, "n_valence": 11, "charge": 0,
                       "multiplicity": 0}
            chk = block_assembly.check_chain_integrity(
                cfg_int, chain_mod, tr=lambda s: s)
            check("the restored verified chain passes the startup check",
                  chk.get("ok") is True
                  and status.is_verified(2, str(heads[2]["block_id"]))
                  and status.is_verified(3, str(heads[3]["block_id"])),
                  (chk.get("problems", [])[:2], status.blocks))

            # An abandoned rollback copy releases its pins instead of leaking.
            elem2 = os.path.join(tmp, "Abandoned")
            os.makedirs(os.path.join(elem2, "blocks"), exist_ok=True)
            fake = os.path.join(elem2, "blocks", "000002_Cu_2.zip")
            with open(fake, "wb") as f:
                f.write(b"fake")
            book3 = blobs_mod.Blobs()
            blobs_mod.app_blobs = lambda: book3
            branch_backup.save(
                elem2, ancestor=1, old_height=2, peer="http://peer:8000",
                removed=[{"seq": 2, "name": "000002_Cu_2.zip",
                          "orphan_path": fake, "block_id": "b2",
                          "state_path": "blobs/old.wfn"}], status=None)
            check("an explicit state_path is pinned too",
                  "blobs/old.wfn" in book3.used, sorted(book3.used))
            branch_backup.clear(elem2)
            check("clear() releases the pins of an abandoned rollback copy",
                  "blobs/old.wfn" not in book3.used, sorted(book3.used))
        finally:
            blobs_mod.app_blobs = saved_app_blobs


def checks_for_pending_and_hopeless():
    """pending counts only heights above the fork; hopeless waits allow a reorg."""
    print("--- 2e. pending above the fork and hopeless system failures ---")
    with tempfile.TemporaryDirectory() as tmp:
        elem = os.path.join(tmp, "Cu")
        blocks_dir = os.path.join(elem, "blocks")
        os.makedirs(blocks_dir, exist_ok=True)
        orphan = os.path.join(elem, "orphan", "old")
        os.makedirs(orphan, exist_ok=True)
        op = os.path.join(orphan, "000004_Cu_3.zip")
        with open(op, "wb") as f:
            f.write(b"old4")
        status = DftStatus(elem)
        chain_blocks = []
        for seq in range(1, 7):
            name = f"{seq:06d}_Cu_3.zip"
            path = os.path.join(blocks_dir, name)
            with open(path, "wb") as f:
                f.write(f"b{seq}".encode())
            chain_blocks.append({"seq": seq, "name": name, "path": path,
                                 "block_id": f"id{seq}", "n_atoms": 3})
            status.mark(seq, f"id{seq}", True, source="peer")
        # Block 2 is below the ancestor (3) and unverified; 4..6 verified.
        status.mark(2, "id2", False, source="peer",
                    reason="system: CP2K exited with code -9")
        branch_backup.save(elem, ancestor=3, old_height=4,
                           peer="http://old:8000",
                           removed=[{"seq": 4, "name": "000004_Cu_3.zip",
                                     "orphan_path": op, "block_id": "id4"}],
                           status=status)
        cfg = {"output_dir": elem, "dft_status": status}
        chain = FakeLeakChain(elem, chain_blocks)
        check("an unverified block below the ancestor does not hold pending",
              branch_backup.pending(cfg, chain) is False)
        # An unverified block ABOVE the ancestor holds pending.
        status.mark(6, "id6", False, source="peer",
                    reason="system: timeout 600 s while verifying the state")
        check("an unverified block above the ancestor holds pending",
              branch_backup.pending(cfg, chain) is True)
        check("a system-failed tail is a hopeless wait",
              branch_backup.pending_hopeless(cfg, chain) is True)
        status.mark(6, "id6", False, source="peer",
                    reason="DFT check: energy differs")
        check("a real verdict on the tail keeps the wait",
              branch_backup.pending(cfg, chain) is True
              and branch_backup.pending_hopeless(cfg, chain) is False)
        status.mark(6, "id6", False, source="peer")
        check("a never-tried tail block keeps the wait too",
              branch_backup.pending_hopeless(cfg, chain) is False)
        status.mark(6, "id6", False, source="peer",
                    reason="system: CP2K exited with code -9")
        called = []
        orig_impl = sync._reorg_from_peer_impl
        saved_chain = sync.chain_handle

        def fake_impl(peer, ancestor, remote, **kw):
            called.append((peer, ancestor, remote))
            return {"accepted": 0, "errors": [], "probe": True}

        sync._reorg_from_peer_impl = fake_impl
        sync.chain_handle = chain
        try:
            res = sync.reorg_from_peer("http://peer:8000", 3, 40, cfg=cfg)
        finally:
            sync._reorg_from_peer_impl = orig_impl
            sync.chain_handle = saved_chain
        check("the reorg guard lets a branch through when the wait is hopeless",
              res.get("probe") is True and called, res)
        status.mark(6, "id6", False, source="peer",
                    reason="DFT check: energy differs")
        called.clear()
        sync._reorg_from_peer_impl = fake_impl
        sync.chain_handle = chain
        try:
            res2 = sync.reorg_from_peer("http://peer:8000", 3, 40, cfg=cfg)
        finally:
            sync._reorg_from_peer_impl = orig_impl
            sync.chain_handle = saved_chain
        check("a real verdict on the old tail still blocks the next long reorg",
              res2.get("busy") is True and not called, res2)


def main():
    checks_for_candidate_store()
    checks_for_reorg_and_restore()
    checks_for_tail_failure_keeps_verified_prefix()
    checks_for_saved_branch_expiry()
    checks_for_pending_and_hopeless()
    checks_for_reorg_locked_backup()
    checks_for_long_slot()
    checks_for_long_branch_observer()
    checks_for_saved_blob_pinning()
    print(f"\nRESULT: {TOTAL - FAILED}/{TOTAL} PASS")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
