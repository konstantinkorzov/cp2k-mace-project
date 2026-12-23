#!/usr/bin/env python3
"""Joining a real chain with a newborn chain (the NAT/join case).

A master that mined a block or two on its own and then meets the network has
its divergence at the very bottom: the peer's "branch" is its WHOLE chain, which
is longer than the reorg window, so the bounded reorg refused it and quarantined
an honest peer ("branch 111 blocks > 64"). These tests pin the join path:

  * a stub chain (<= NEWBORN_MAX_BLOCKS) is rolled back to the common ancestor
    and the SAME catch-up pass continues block by block;
  * the peer must prove itself first - its first block above the ancestor is
    checked structurally, and a failed/absent block keeps our chain intact;
  * an adult chain is NOT reset: it still gets the bounded-reorg refusal;
  * the rolled-back transactions go back to the mempool, the blobs are released.

No network, no CP2K. Run: python3 test/test_newborn_sync.py
"""

import os
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

import time  # noqa: E402

from dftnet.master import sync  # noqa: E402
from dftnet.protocol.block import format_block_time  # noqa: E402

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


class Resp:
    def __init__(self, body):
        self.status_code = 200
        self._body = body
        self.content = b"{}"

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


class Patches:
    """Everything the reset touches outside the module, in one place."""

    def __init__(self, head_created=None):
        self.head_created = head_created
        self.truncated = []
        self.requeued = []
        self.quarantined = []
        self.dropped = []
        self.unmarked = []
        self.precheck_calls = []
        self.precheck_error = None
        self.block = b"BLK"
        self.removed = [{"seq": 2, "orphan_path": "/tmp/orphan/2.zip"}]
        self.txs = [{"type": "transfer", "txid": "aa" * 32}]
        self._saved = {}

    def __enter__(self):
        p = self
        self._saved = {
            "fetch_block": sync.peer_http.fetch_block,
            "precheck": sync.reorg.precheck_branch,
            "truncate": sync.chain_handle.truncate_chain,
            "read_block": sync.chain_handle.read_block,
            "app_blobs": sync.blobs_mod.app_blobs,
            "drop_orphan": sync.frames.drop_orphan,
            "list_blocks": sync.chain_handle.list_blocks,
            "read_block_bytes": sync.chain_handle.read_block_bytes,
            "tail_structure": sync._tail_structure_problems,
        }

        def precheck(cfg, chain, peer, ancestor, branch, **kw):
            p.precheck_calls.append((ancestor, [seq for seq, _ in branch]))
            if p.precheck_error is not None:
                raise RuntimeError(p.precheck_error)

        def truncate(element_dir, keep):
            p.truncated.append(keep)
            return p.removed, p.txs

        class Blobs:
            def mark_unused(self, rel):
                p.unmarked.append(rel)

            def mark_used(self, rel):
                pass

            def schedule_delete(self, rel):
                pass

        def fetch(peer, seq, limit_bytes=None, **kw):
            if p.block is None:
                return None
            return f"B{seq}".encode()

        def read_block_bytes(data):
            seq = data.decode()[1:]
            return ({"block_id": f"b{seq}", "n_atoms": 5}, {}, [], [])

        sync.peer_http.fetch_block = fetch
        sync.chain_handle.read_block_bytes = read_block_bytes
        sync._tail_structure_problems = lambda cfg, seq, prev, data: []
        sync.reorg.precheck_branch = precheck
        sync.chain_handle.truncate_chain = truncate
        sync.chain_handle.read_block = lambda path: (
            {"state_path": "blobs/s.wfn"}, None, [], [])
        sync.blobs_mod.app_blobs = lambda: Blobs()
        sync.frames.drop_orphan = lambda removed, cfg, chain: p.dropped.append(
            len(removed)) or len(removed)
        if p.head_created is not None:
            sync.chain_handle.list_blocks = lambda element_dir: [
                {"seq": 1, "block_id": "g1", "created_at": p.head_created}]
        return self

    def __exit__(self, *_exc):
        s = self._saved
        sync.peer_http.fetch_block = s["fetch_block"]
        sync.reorg.precheck_branch = s["precheck"]
        sync.chain_handle.truncate_chain = s["truncate"]
        sync.chain_handle.read_block = s["read_block"]
        sync.blobs_mod.app_blobs = s["app_blobs"]
        sync.frames.drop_orphan = s["drop_orphan"]
        sync.chain_handle.list_blocks = s["list_blocks"]
        sync.chain_handle.read_block_bytes = s["read_block_bytes"]
        sync._tail_structure_problems = s["tail_structure"]
        return False


def _good_branch_check(peer, seq, prev, data, *, forkid=None):
    return True, []


def reorg(local, ancestor, remote, *, bad, requeued, tmp, branch_check=None):
    return sync.reorg_from_peer(
        "http://peer:8000", ancestor, remote,
        cfg={"output_dir": tmp, "element": "Cu"},
        busy=threading.Event(), chain_lock=threading.RLock(),
        bad_peer=lambda peer, why: bad.append(why),
        local_head=lambda: (local, "id" * 32),
        requeue_orphan_txs=requeued.extend, prune_mempool=lambda r: None,
        sync_stage=lambda r: None, block_max_bytes=1 << 20,
        max_blocks=64, max_bytes=1 << 22, deadline_sec=10.0,
        tr=lambda text: text, trf=lambda text, **kw: text.format(**kw),
        fetch_blob=lambda peer, sha, n=None: None,
        branch_check=branch_check or _good_branch_check)


def main():
    print("--- 1. a newborn chain is reset, not refused ---")
    with tempfile.TemporaryDirectory() as tmp:
        bad, requeued = [], []
        with Patches() as p:
            res = reorg(2, 1, 100, bad=bad, requeued=requeued, tmp=tmp)
        check("the peer is not quarantined", bad == [], bad)
        check("the answer is a reset", res.get("reset") is True
              and res.get("errors") == [], res)
        check("the chain is rolled back to the ancestor", p.truncated == [1],
              p.truncated)
        check("the whole branch and the proof prefix were prechecked",
              p.precheck_calls == [(1, list(range(2, 101))), (1, [2])],
              p.precheck_calls)
        check("the verified tip is carried to the catch-up pass",
              res.get("verified_tail") == [(100, "b100")],
              res.get("verified_tail"))
        check("the transactions of the stub are requeued",
              requeued == p.txs, requeued)
        check("the state blob of the stub is released",
              p.unmarked == ["blobs/s.wfn"], p.unmarked)
        check("the frames of the stub are dropped", p.dropped == [1], p.dropped)

    print("--- 2. the peer must prove itself ---")
    with tempfile.TemporaryDirectory() as tmp:
        bad, requeued = [], []
        with Patches() as p:
            p.precheck_error = "block 2: tx_root does not match"
            res = reorg(2, 1, 100, bad=bad, requeued=requeued, tmp=tmp)
        check("a broken first block keeps the chain", p.truncated == [],
              p.truncated)
        check("it is an error, not a reset", not res.get("reset")
              and res.get("errors"), res)
        check("the lying peer is quarantined", len(bad) == 1, bad)
    with tempfile.TemporaryDirectory() as tmp:
        bad, requeued = [], []
        with Patches() as p:
            p.block = None
            res = reorg(2, 1, 100, bad=bad, requeued=requeued, tmp=tmp)
        check("a missing first block keeps the chain", p.truncated == [],
              p.truncated)
        check("the answer is an error", not res.get("reset") and res["errors"],
              res)

    print("--- 3. an adult chain follows the same work rule, no fixed window ---")
    with tempfile.TemporaryDirectory() as tmp:
        bad, requeued = [], []
        with Patches() as p:
            res = reorg(100, 1, 200, bad=bad, requeued=requeued, tmp=tmp)
        check("the long branch wins by verified work and is applied",
              res.get("reset") is True and res.get("errors") == [], res)
        check("the old chain is rolled back to the common ancestor",
              p.truncated == [1], p.truncated)
        check("the peer is not quarantined", bad == [], bad)
        check("the whole branch was structurally prechecked first",
              p.precheck_calls[0] == (1, list(range(2, 201))),
              p.precheck_calls[:1])

    print("--- 4. the catch-up continues in the same pass ---")
    state = {"local": 2}
    ids = {1: "g1", 2: "own2"}
    accepted = []
    calls = []

    def fake_reorg(peer, ancestor, remote):
        calls.append((ancestor, remote))
        state["local"] = ancestor          # the stub is gone
        return {"accepted": 0, "errors": [], "reset": True}

    def accept(peer, seq, head_id, data):
        # Our own block 2 is not the peer's block 2: every peer block above it
        # conflicts with our tip until the stub is rolled back.
        if head_id == "own2":
            return False, ["prev_id does not match"]
        accepted.append(seq)
        state["local"] = seq
        ids[seq] = f"p{seq}"
        return True, []

    saved = (sync.peer_http.get, sync.reorg.find_fork_ancestor,
             sync.chain_handle.forkid)
    try:
        sync.peer_http.get = lambda url, **kw: Resp(
            {"element": "Cu", "height": 5, "head_sha256": "pe" * 32,
             "forkid": "f" * 64})
        sync.chain_handle.forkid = lambda element_dir: "f" * 64
        sync.reorg.find_fork_ancestor = lambda *a, **kw: 1
        with tempfile.TemporaryDirectory() as tmp:
            res = sync.sync_from_peer(
                "http://peer:8000",
                cfg={"output_dir": tmp, "element": "Cu", "genesis_id": None},
                client=lambda: None,
                fetch_block=lambda p, s: f"blk-{s}".encode(),
                accept_block=accept, verify_budget_error=RuntimeError,
                local_head=lambda: (state["local"], ids.get(state["local"], "")),
                bad_peer=lambda p, why: None,
                prune_mempool=lambda r: None, sync_stage=lambda r: None,
                reorg_from_peer=fake_reorg, fork_limits=(64, 1 << 20, 5.0),
                tr=lambda t: t, bad_cooldown=300)
        check("the reset was asked for once", calls == [(1, 5)], calls)
        check("the pass then accepted the peer's blocks 2..5",
              accepted == [2, 3, 4, 5], accepted)
        check("the result is not an error", res["ok"] and res["errors"] == [],
              res)
    finally:
        (sync.peer_http.get, sync.reorg.find_fork_ancestor,
         sync.chain_handle.forkid) = saved

    print("--- 5. a height written by another pass is not a lie ---")
    # The start-up catch-up and the ping loop may run at once; the second one
    # gets "a block with seq N already exists". That block is in OUR chain and
    # the peer told the truth - quarantining it would cost a joining node its
    # only peer.
    state = {"local": 1}
    said = []
    saved_get = sync.peer_http.get
    try:
        sync.peer_http.get = lambda url, **kw: Resp(
            {"element": "Cu", "height": 3, "head_sha256": "pe" * 32,
             "forkid": "f" * 64})
        old_forkid = sync.chain_handle.forkid
        sync.chain_handle.forkid = lambda element_dir: "f" * 64  # noqa: E731

        def race_accept(peer, seq, head_id, data):
            if seq == 2:
                state["local"] = 2          # the other pass wrote it
                return False, ["a block with seq 2 already exists"]
            state["local"] = seq
            return True, []

        try:
            with tempfile.TemporaryDirectory() as tmp:
                res = sync.sync_from_peer(
                    "http://peer:8000",
                    cfg={"output_dir": tmp, "element": "Cu", "genesis_id": None},
                    client=lambda: None,
                    fetch_block=lambda p, s: f"blk-{s}".encode(),
                    accept_block=race_accept, verify_budget_error=RuntimeError,
                    local_head=lambda: (state["local"], "h"),
                    bad_peer=lambda p, why: said.append(why),
                    prune_mempool=lambda r: None, sync_stage=lambda r: None,
                    reorg_from_peer=lambda *a: {"accepted": 0, "errors": []},
                    fork_limits=(64, 1 << 20, 5.0), tr=lambda t: t,
                    bad_cooldown=300)
        finally:
            sync.chain_handle.forkid = old_forkid
        check("the peer is not quarantined for our own race", said == [], said)
        check("the pass continues and accepts the rest", res["accepted"] == 2,
              res)
        check("and reports no error", res["errors"] == [], res)
    finally:
        sync.peer_http.get = saved_get

    print("--- 6. a reset that is not needed ---")
    with tempfile.TemporaryDirectory() as tmp:
        bad, requeued = [], []
        with Patches() as p:
            res = reorg(1, 1, 100, bad=bad, requeued=requeued, tmp=tmp)
        check("already at the ancestor: no rollback", p.truncated == [],
              p.truncated)
        check("no block is fetched for the proof", p.precheck_calls == [],
              p.precheck_calls)
        check("the caller is told to just catch up", res.get("reset") is True,
              res)

    print("--- 7. stale and live chains follow the same work rule ---")
    old_stamp = format_block_time(int(time.time()) - 10 * 3600)
    with tempfile.TemporaryDirectory() as tmp:
        bad, requeued = [], []
        with Patches(head_created=old_stamp) as p:
            res = reorg(100, 1, 200, bad=bad, requeued=requeued, tmp=tmp)
        check("the silent node is not quarantined", bad == [], bad)
        check("the answer is a reset when the branch wins by work",
              res.get("reset") is True, res)
        check("the old chain is kept in orphan/", p.truncated == [1],
              p.truncated)
        check("the whole branch and the proof prefix were prechecked",
              p.precheck_calls == [(1, list(range(2, 201))), (1, [2])],
              p.precheck_calls)
        check("its transactions go back to the pool", requeued == p.txs)
    with tempfile.TemporaryDirectory() as tmp:
        bad, requeued = [], []
        with Patches(head_created=format_block_time(int(time.time()))) as p:
            res = reorg(100, 1, 200, bad=bad, requeued=requeued, tmp=tmp)
        check("a LIVE chain follows the same work rule", res.get("reset")
              is True and p.truncated == [1], (res, p.truncated))
        check("the peer is not quarantined", bad == [], bad)

    print("--- 8. the staleness clock ---")
    with tempfile.TemporaryDirectory() as tmp:
        cfg = {"output_dir": tmp, "element": "Cu"}

        class Chain:
            def __init__(self, stamp):
                self.stamp = stamp

            def list_blocks(self, element_dir):
                return [{"seq": 1, "created_at": self.stamp}]

        check("an old block is stale",
              sync.head_is_stale(cfg, Chain(old_stamp), 6 * 3600) is True)
        check("a fresh block is not",
              sync.head_is_stale(cfg, Chain(format_block_time(int(time.time()))),
                                 6 * 3600) is False)
        check("an unreadable time is not stale",
              sync.head_is_stale(cfg, Chain("not-a-time"), 6 * 3600) is False)
        check("0 disables the check",
              sync.head_is_stale(cfg, Chain(old_stamp), 0) is False)
        check("an empty chain is not stale",
              sync.head_is_stale(cfg, type("C", (), {
                  "list_blocks": lambda self, d: []})(), 6 * 3600) is False)

    print(f"\nRESULT: {TOTAL - FAILED}/{TOTAL} PASS")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
