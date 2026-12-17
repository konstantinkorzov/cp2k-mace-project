#!/usr/bin/env python3
"""Reorg and task gates after the newborn-reset hole (c093490 regression).

The fast newborn reset used to roll an honest chain back before any CP2K check
of the offered branch. These tests pin the restored rule:

  * tasks are issued only when the last 30 blocks are CP2K-verified (one
    verified head is not enough; older heights stay random/lazy);
  * a normal reorg verifies the branch PREFIX from the common ancestor until
    its verified work exceeds the active chain's verified work, then switches;
    blocks above the verified prefix are applied structurally and left for the
    lazy verifier (the long newborn/stale reset path keeps its last-30 gate);
  * a branch whose tail window fails CP2K never truncates the active chain,
    including a short newborn fork and a long newborn/stale rejoin;
  * the lazy verifier checks the tail window first (newest first) and older
    heights at random afterwards.

No CP2K, no network: CP2K is a fake wiring that records the calls.
Run: python3 test/test_reorg_window.py
"""

import os
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master import dft_status, lazy_verify, sync  # noqa: E402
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


def branch_id(seq):
    return "p" + f"{seq:063d}"


def local_id(seq):
    return "l" + f"{seq:063d}"


def data_for(seq):
    return f"B{seq}".encode()


def seq_of(data):
    return int(data.decode()[1:])


class FakeChain:
    """The chain surface reorg_from_peer/reorg_locked touch, in memory."""

    def __init__(self, local_height):
        self.local = local_height
        self.ids = {s: local_id(s)
                    for s in range(1, local_height + 1)}
        self.truncated = []
        self.restored = []

    def list_blocks(self, _element_dir):
        return [{"seq": s, "path": f"b{s}", "block_id": self.ids[s]}
                for s in sorted(self.ids)]

    def read_header(self, path):
        seq = int(str(path)[1:])
        return {"block_id": self.ids[seq], "n_atoms": 2}

    def previous_hash(self, _element_dir, seq):
        if seq <= 1:
            return "0" * 64
        return self.ids.get(seq - 1) or branch_id(seq - 1)

    def forkid(self, _element_dir):
        return "f" * 64

    def read_block_bytes(self, data):
        seq = seq_of(data)
        return ({"block_id": branch_id(seq), "n_atoms": 5}, {}, [], [])

    def truncate_chain(self, _element_dir, ancestor):
        self.truncated.append(ancestor)
        self.ids = {s: v for s, v in self.ids.items() if s <= ancestor}
        self.local = int(ancestor)
        return [], []

    def restore_blocks(self, removed):
        self.restored.append(list(removed))

    def read_block(self, _path):
        return {"state_path": "blobs/s.wfn"}, None, [], []


class FakeBlobs:
    def mark_unused(self, _rel):
        pass

    def mark_used(self, _rel):
        pass

    def schedule_delete(self, _rel):
        pass


class Env:
    """Patch the module globals for one reorg call."""

    def __init__(self, tmp, local_height, status=None):
        self.tmp = tmp
        self.chain = FakeChain(local_height)
        self.status = status
        self.precheck_calls = []
        self.fetch_calls = []
        self.drop_calls = []
        self._saved = {}

    def __enter__(self):
        p = self
        self._saved = {
            "chain_handle": sync.chain_handle,
            "precheck": sync.reorg.precheck_branch,
            "fetch_block": sync.peer_http.fetch_block,
            "app_blobs": sync.blobs_mod.app_blobs,
            "drop_orphan": sync.frames.drop_orphan,
        }

        def precheck(cfg, chain, peer, ancestor, branch, **kw):
            p.precheck_calls.append((ancestor, [seq for seq, _ in branch]))

        def fetch(peer, seq, limit_bytes=None):
            p.fetch_calls.append(seq)
            return data_for(seq)

        sync.chain_handle = p.chain
        sync.reorg.precheck_branch = precheck
        sync.peer_http.fetch_block = fetch
        sync.blobs_mod.app_blobs = lambda: FakeBlobs()
        sync.frames.drop_orphan = lambda removed, cfg, chain: (
            p.drop_calls.append(len(removed)) or len(removed))
        return self

    def __exit__(self, *_exc):
        s = self._saved
        sync.chain_handle = s["chain_handle"]
        sync.reorg.precheck_branch = s["precheck"]
        sync.peer_http.fetch_block = s["fetch_block"]
        sync.blobs_mod.app_blobs = s["app_blobs"]
        sync.frames.drop_orphan = s["drop_orphan"]
        return False


def run_reorg(env, *, local, ancestor, remote, branch_check, store_block=None,
              status=None):
    stored = []

    def store(peer, seq, data):
        stored.append(seq)
        env.chain.ids[seq] = branch_id(seq)
        env.chain.local = max(env.chain.local, int(seq))
        return []

    res = sync.reorg_from_peer(
        "http://peer:8000", ancestor, remote,
        cfg={"output_dir": env.tmp, "element": "Cu", "dft_status": status},
        busy=threading.Event(), chain_lock=threading.RLock(),
        bad_peer=lambda peer, why: None,
        local_head=lambda: (env.chain.local, branch_id(env.chain.local)),
        requeue_orphan_txs=lambda txs: None,
        prune_mempool=lambda r: None, sync_stage=lambda r: None,
        block_max_bytes=1 << 20, max_blocks=64, max_bytes=1 << 22,
        deadline_sec=10.0, deep_deadline_sec=60.0,
        tr=lambda text: text, trf=lambda text, **kw: text.format(**kw),
        fetch_blob=lambda *a, **k: None,
        branch_check=branch_check, store_block=store_block or store)
    return res, stored


def main():
    print("--- 1. early switch: verified work > active work, rest lazy ---")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        for s in range(1, 11):
            status.mark(s, local_id(s), True, source="local")
        with Env(tmp, 10, status) as env:
            calls = []

            def check_block(peer, seq, prev, data, *, forkid=None):
                calls.append((seq, prev))
                return True, []

            res, stored = run_reorg(
                env, local=10, ancestor=1, remote=40,
                branch_check=check_block, status=status)
        seqs = [seq for seq, _prev in calls]
        check("the branch is applied", res.get("accepted") == 39,
              (res, stored[:3]))
        check("the chain was rolled back to the common ancestor",
              env.chain.truncated == [1], env.chain.truncated)
        check("all 39 branch blocks are stored", stored == list(range(2, 41)),
              stored[:5])
        # Local verified: 9 blocks x 2^3 = 72. First branch block (5^3 = 125)
        # already exceeds it, so the switch happens after one verified block.
        check("CP2K verifies the prefix only until its work exceeds ours",
              seqs == [2], seqs)
        check("the first checked block chains to the ancestor",
              calls[0][1] == local_id(1), calls[0])
        check("the verified prefix is marked verified",
              status.is_verified(2, branch_id(2)) is True)
        for seq in (3, 10, 40):
            check(f"tail block {seq} stays unverified for lazy checks",
                  status.is_verified(seq, branch_id(seq)) is False,
                  status.get(seq))
        blocks = [{"seq": s, "block_id": (local_id(1) if s == 1
                                          else branch_id(s))}
                  for s in range(1, 41)]
        check("the task gate stays closed until the tail is verified",
              status.window_verified(blocks) is False)
        verifier = lazy_verify.LazyVerifier(
            {"output_dir": tmp, "dft_status": status}, None,
            wiring=lambda: None, peers=lambda: ["http://peer:8000"],
            parallel=lambda: 1)
        picked = verifier._claim(blocks)
        check("the lazy verifier takes the unverified head first",
              picked == 40, picked)

    print("--- 1b. switch only after verified work exceeds the active chain ---")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        for s in range(1, 11):
            status.mark(s, local_id(s), True, source="local")
        with Env(tmp, 10, status) as env:
            calls = []

            def check_block(peer, seq, prev, data, *, forkid=None):
                calls.append(seq)
                return True, []

            # Branch blocks are n=2 (work 8) in the stand-in only when
            # read_block_bytes says so; patch it to return 2 atoms for the
            # "many small blocks" comparison: local work 72 needs 10 blocks.
            orig = env.chain.read_block_bytes

            def small(data):
                h, d, tx, n = orig(data)
                h = dict(h, n_atoms=2)
                return h, d, tx, n

            env.chain.read_block_bytes = small
            res, stored = run_reorg(
                env, local=10, ancestor=1, remote=40,
                branch_check=check_block, status=status)
        check("the prefix is verified until work > local verified work",
              calls == list(range(2, 12)), calls)
        check("only the verified prefix is marked verified",
              all(status.is_verified(s, branch_id(s)) for s in range(2, 12))
              and status.is_verified(12, branch_id(12)) is False)

    print("--- 2. the lazy verifier takes the tail window first ---")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        blocks = [{"seq": s, "block_id": local_id(s)} for s in range(1, 41)]
        status.mark(40, local_id(40), True)      # only the head is verified
        verifier = lazy_verify.LazyVerifier(
            {"output_dir": tmp, "dft_status": status}, None,
            wiring=lambda: None, peers=lambda: ["http://peer:8000"],
            parallel=lambda: 1)
        picked = []
        for _ in range(3):
            seq = verifier._claim(blocks)
            picked.append(seq)
            if seq is not None:
                verifier._inflight.discard(seq)
                status.mark(seq, blocks[seq - 1]["block_id"], True)
        check("with a verified head the newest tail blocks come first",
              picked == [39, 38, 37], picked)
        check("a single verified head does not open the task gate",
              status.window_verified(blocks) is False)

    print("--- 3. a malicious branch never rolls back the active chain ---")
    for label, local, remote in (("adult chain", 10, 40),
                                 ("short newborn fork", 3, 22)):
        with tempfile.TemporaryDirectory() as tmp:
            status = DftStatus(tmp)
            for s in range(1, local + 1):
                status.mark(s, local_id(s), True, source="local")
            with Env(tmp, local, status) as env:
                calls = []

                def liar(peer, seq, prev, data, *, forkid=None):
                    calls.append(seq)
                    if seq == 2:
                        return False, ["DFT check: energy differs"]
                    return True, []

                res, stored = run_reorg(
                    env, local=local, ancestor=1, remote=remote,
                    branch_check=liar, status=status)
            check(f"{label}: the verified prefix was checked before any write",
                  calls == [2], calls[:3])
            check(f"{label}: the active chain is not truncated",
                  env.chain.truncated == [], env.chain.truncated)
            check(f"{label}: no branch block is stored", stored == [], stored)
            check(f"{label}: the answer is an error, not a reset",
                  not res.get("reset") and bool(res.get("errors")), res)
            check(f"{label}: our verified blocks keep their status",
                  all(status.is_verified(s, local_id(s)) for s in range(2, local + 1)),
                  status.blocks)

    print("--- 4. a long rejoin verifies its last 30 before the reset ---")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        for s in range(1, 4):
            status.mark(s, local_id(s), True, source="local")
        with Env(tmp, 3, status) as env:
            calls = []

            def good(peer, seq, prev, data, *, forkid=None):
                calls.append((seq, prev))
                return True, []

            res, stored = run_reorg(
                env, local=3, ancestor=1, remote=100,
                branch_check=good, status=status)
        check("the long newborn branch takes the reset path",
              res.get("reset") is True, res)
        check("the old stub is rolled back to the ancestor",
              env.chain.truncated == [1], env.chain.truncated)
        check("CP2K checked only the last 30 blocks of the long branch",
              [seq for seq, _p in calls] == list(range(71, 101)),
              [seq for seq, _p in calls][:5])
        check("the verified tail is carried to the catch-up pass",
              res.get("verified_tail")
              == [(seq, branch_id(seq)) for seq in range(71, 101)],
              res.get("verified_tail", [])[:3])

    print("--- 5. a fake long branch cannot reset the chain ---")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        for s in range(1, 4):
            status.mark(s, local_id(s), True, source="local")
        with Env(tmp, 3, status) as env:
            def liar(peer, seq, prev, data, *, forkid=None):
                if seq == 100:
                    return False, ["DFT check: energy differs"]
                return True, []

            res, stored = run_reorg(
                env, local=3, ancestor=1, remote=100,
                branch_check=liar, status=status)
        check("the chain is not truncated by a fake long branch",
              env.chain.truncated == [], env.chain.truncated)
        check("nothing from the fake branch is stored", stored == [], stored)
        check("the answer is an error, not a reset",
              not res.get("reset") and bool(res.get("errors")), res)
        check("our blocks are still verified",
              all(status.is_verified(s, local_id(s)) for s in range(1, 4)),
              status.blocks)

    check("the window constant is 30 everywhere",
          dft_status.RECENT_WINDOW == 30
          and lazy_verify.LazyVerifier.RECENT_WINDOW == 30,
          (dft_status.RECENT_WINDOW, lazy_verify.LazyVerifier.RECENT_WINDOW))

    print(f"\nRESULT: {TOTAL - FAILED}/{TOTAL} PASS")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
