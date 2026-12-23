#!/usr/bin/env python3
"""Work-gated branch choice: local master policy (owner decision 2026-12-19).

The rules pinned here:
  * a branch is ranked by CP2K-VERIFIED work `n_atoms^3`, and only over the
    segment ABOVE THE COMMON ANCESTOR (the common prefix cancels); the local
    side counts only its verified work;
  * the peer branch is verified from the TIP DOWNWARD (1030, 1029, ...) until
    its verified work exceeds ours above the ancestor; then the branch is
    active and lazy verification continues to the end;
  * there is no absolute reorg window: a newborn chain (one own block after
    genesis), a stale chain and an adult chain follow the same work rule;
  * a longer but lighter branch never wins - it is refused before any CP2K;
  * a NEW node with no history syncs structurally (no CP2K per block), verifies
    the tail first and opens tasks only when the tail window is verified;
  * a fake huge prefix + 30 valid tail blocks: the switch can happen on the
    verified tail (the branch is provisional), the old branch is saved, and a
    proven lie in the prefix during lazy verification rolls back to it;
  * a state blob the peer refuses to serve is a PEER fault: the peer is
    quarantined, the failure is counted BY BRANCH (not per seq), and after
    MAX_TRANSIENT_TRIES branch faults the unverified tail is dropped.

No CP2K, no network: CP2K is a fake wiring that records the calls.
Run: python3 test/test_work_gated_branch.py
"""

import os
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master import branch_backup, lazy_verify, sync  # noqa: E402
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

    def __init__(self, local_height, local_n=2, branch_n=5):
        self.local = local_height
        self.local_n = local_n
        self.branch_n = branch_n
        self.ids = {s: local_id(s) for s in range(1, local_height + 1)}
        self.truncated = []
        self.restored = []

    def list_blocks(self, _element_dir):
        return [{"seq": s, "path": f"b{s}", "block_id": self.ids[s]}
                for s in sorted(self.ids)]

    def read_header(self, path):
        seq = int(str(path)[1:])
        return {"block_id": self.ids[seq], "n_atoms": self.local_n}

    def previous_hash(self, _element_dir, seq):
        if seq <= 1:
            return "0" * 64
        return self.ids.get(seq - 1) or branch_id(seq - 1)

    def forkid(self, _element_dir):
        return "f" * 64

    def read_block_bytes(self, data):
        seq = seq_of(data)
        return ({"block_id": branch_id(seq), "n_atoms": self.branch_n},
                {}, [], [])

    def truncate_chain(self, _element_dir, ancestor):
        self.truncated.append(ancestor)
        removed = [{"seq": s, "name": f"{s:06d}_fake.zip",
                    "block_id": self.ids[s], "path": f"b{s}",
                    "orphan_path": f"orphan/b{s}"}
                   for s in sorted(self.ids) if s > int(ancestor)]
        self.ids = {s: v for s, v in self.ids.items() if s <= ancestor}
        self.local = int(ancestor)
        return removed, []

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

    def __init__(self, tmp, local_height, status=None, local_n=2, branch_n=5):
        self.tmp = tmp
        self.chain = FakeChain(local_height, local_n=local_n,
                               branch_n=branch_n)
        self.status = status
        self.precheck_calls = []
        self.bad = []
        self._saved = {}

    def __enter__(self):
        p = self
        self._saved = {
            "chain_handle": sync.chain_handle,
            "precheck": sync.reorg.precheck_branch,
            "fetch_block": sync.peer_http.fetch_block,
            "app_blobs": sync.blobs_mod.app_blobs,
            "drop_orphan": sync.frames.drop_orphan,
            "tail_structure": sync._tail_structure_problems,
        }

        def precheck(cfg, chain, peer, ancestor, branch, **kw):
            p.precheck_calls.append((ancestor, [seq for seq, _ in branch]))

        def fetch(peer, seq, limit_bytes=None, **kw):
            return data_for(seq)

        sync.chain_handle = p.chain
        sync._tail_structure_problems = lambda cfg, seq, prev, data: []
        sync.reorg.precheck_branch = precheck
        sync.peer_http.fetch_block = fetch
        sync.blobs_mod.app_blobs = lambda: FakeBlobs()
        sync.frames.drop_orphan = lambda removed, cfg, chain: 0
        return self

    def __exit__(self, *_exc):
        s = self._saved
        sync.chain_handle = s["chain_handle"]
        sync.reorg.precheck_branch = s["precheck"]
        sync.peer_http.fetch_block = s["fetch_block"]
        sync.blobs_mod.app_blobs = s["app_blobs"]
        sync.frames.drop_orphan = s["drop_orphan"]
        sync._tail_structure_problems = s["tail_structure"]
        return False


def run_reorg(env, *, local, ancestor, remote, branch_check, status=None,
              bad=None):
    stored = []
    bad_list = bad if bad is not None else env.bad

    def store(peer, seq, data):
        stored.append(seq)
        env.chain.ids[seq] = branch_id(seq)
        env.chain.local = max(env.chain.local, int(seq))
        return []

    res = sync.reorg_from_peer(
        "http://peer:8000", ancestor, remote,
        cfg={"output_dir": env.tmp, "element": "Cu", "dft_status": status},
        busy=threading.Event(), chain_lock=threading.RLock(),
        bad_peer=lambda peer, why: bad_list.append(why),
        local_head=lambda: (env.chain.local, branch_id(env.chain.local)),
        requeue_orphan_txs=lambda txs: None,
        prune_mempool=lambda r: None, sync_stage=lambda r: None,
        block_max_bytes=1 << 20, max_blocks=64, max_bytes=1 << 22,
        deadline_sec=10.0, deep_deadline_sec=60.0,
        tr=lambda text: text, trf=lambda text, **kw: text.format(**kw),
        fetch_blob=lambda *a, **k: None,
        branch_check=branch_check, store_block=store)
    return res, stored


class FakeWiring:
    """A peer recompute that records calls and can quarantine peers."""

    def __init__(self, verdict=None):
        self.verdict = verdict or (lambda peer, seq: (True, []))
        self.calls = []
        self.bad = []

    def bad_peer(self, peer, why):
        self.bad.append((peer, why))

    def accept(self, peer, seq, prev, data, *, verify_dft=True,
               charge=False, write=False):
        self.calls.append(seq)
        return self.verdict(peer, seq)


def _block_dicts(chain, upto):
    return [{"seq": s, "block_id": (local_id(1) if s == 1 else branch_id(s)),
             "path": f"b{s}"} for s in range(1, upto + 1)]


def main():
    print("--- 1. fake huge prefix + valid tail: provisional switch, rollback ---")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        for s in range(1, 5):
            status.mark(s, local_id(s), True, source="local")
        with Env(tmp, 4, status, local_n=2, branch_n=5) as env:
            calls = []

            def tail_ok_prefix_fake(peer, seq, prev, data, *, forkid=None):
                calls.append(seq)
                if seq < 110:       # the fake huge prefix
                    return False, ["DFT check: energy differs"]
                return True, []

            res, stored = run_reorg(
                env, local=4, ancestor=1, remote=120,
                branch_check=tail_ok_prefix_fake, status=status)
        # Our verified work above genesis = 3 * 2^3 = 24; the branch tip
        # (5^3 = 125) already beats it -> early switch on the verified tip.
        check("the switch is early on the verified tip", calls == [120], calls)
        check("the switch is a reset: the caller catches up structurally",
              res.get("reset") is True and res.get("errors") == []
              and res.get("verified_tail")
              == [(120, branch_id(120))], res)
        check("the old chain was rolled back to the ancestor",
              env.chain.truncated == [1], env.chain.truncated)
        check("the verified tip is carried to the catch-up pass",
              res.get("verified_tail") == [(120, branch_id(120))],
              res.get("verified_tail"))
        for seq in (2, 60, 109):
            check(f"prefix block {seq} stays unverified for lazy checks",
                  status.is_verified(seq, branch_id(seq)) is False,
                  status.get(seq))
        backup = branch_backup.load(tmp)
        check("the old branch is saved for rollback",
              backup is not None and int(backup.get("ancestor") or 0) == 1,
              backup)
        # A proven lie in the prefix during lazy verification rolls back.
        fake = FakeWiring(lambda peer, seq: (
            False, ["DFT check: energy differs"]))
        verifier = lazy_verify.LazyVerifier(
            {"output_dir": tmp, "dft_status": status}, None,
            wiring=lambda: fake, peers=lambda: ["http://peer:8000"],
            parallel=lambda: 1)
        recovered = []
        verifier._recover = lambda seq, text: recovered.append((seq, text))
        blocks = _block_dicts(env.chain, 120)
        for b in blocks:
            b["path"] = os.path.join(tmp, f"blk-{b['seq']}.zip")
            with open(b["path"], "wb") as f:
                f.write(b"zip")
        verifier._verify(110, blocks)
        check("a proven prefix lie triggers the rollback",
              len(recovered) == 1 and recovered[0][0] == 110, recovered)
        check("the rollback text names the mismatch",
              "energy differs" in recovered[0][1], recovered)

    print("--- 2. work is compared above the common ancestor only ---")
    with tempfile.TemporaryDirectory() as tmp:
        # Alice: 50 blocks (n=5 -> 125 each); common ancestor 30. Her verified
        # work above the ancestor = 20 * 125 = 2500 (blocks 1..30 cancel).
        # Bob: blocks 31..1030 with n=2 -> 8 each. He needs 313 of them
        # (313 * 8 = 2504 > 2500) to win. Descending from 1030 -> 718.
        status = DftStatus(tmp)
        for s in range(1, 51):
            status.mark(s, local_id(s), True, source="local")
        with Env(tmp, 50, status, local_n=5, branch_n=2) as env:
            calls = []

            def good(peer, seq, prev, data, *, forkid=None):
                calls.append(seq)
                return True, []

            res, _stored = run_reorg(
                env, local=50, ancestor=30, remote=1030,
                branch_check=good, status=status)
        check("the long branch is applied after the work threshold",
              res.get("reset") is True and res.get("errors") == [], res)
        check("CP2K checked the branch from the tip downward",
              len(calls) == 313 and calls[0] == 1030 and calls[-1] == 718,
              (len(calls), calls[:3], calls[-3:]))
        check("exactly the blocks above the ancestor were in the verified tail",
              [(seq, bid) for seq, bid in res.get("verified_tail", [])][:2]
              == [(1030, branch_id(1030)), (1029, branch_id(1029))]
              and len(res.get("verified_tail", [])) == 313,
              res.get("verified_tail", [])[:2])
        check("the chain was rolled back to the common ancestor",
              env.chain.truncated == [30], env.chain.truncated)

    print("--- 3. a longer but lighter branch never wins (no CP2K) ---")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        for s in range(1, 51):
            status.mark(s, local_id(s), True, source="local")
        with Env(tmp, 50, status, local_n=5, branch_n=2) as env:
            calls = []

            def good(peer, seq, prev, data, *, forkid=None):
                calls.append(seq)
                return True, []

            res, stored = run_reorg(
                env, local=50, ancestor=30, remote=60,
                branch_check=good, status=status)
        # Branch above ancestor 30: 30 blocks * 8 = 240 <= our verified 2500.
        check("the branch is refused as lighter",
              res.get("not_heavier") is True and res.get("accepted") == 0, res)
        check("no CP2K run was spent on it", calls == [], calls)
        check("nothing was truncated or stored",
              env.chain.truncated == [] and stored == [],
              (env.chain.truncated, stored[:3]))

    print("--- 4. newborn with one own block joins by verified work ---")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        status.mark(1, local_id(1), True, source="local")
        status.mark(2, local_id(2), True, source="local")
        with Env(tmp, 2, status, local_n=10, branch_n=5) as env:
            calls = []

            def good(peer, seq, prev, data, *, forkid=None):
                calls.append(seq)
                return True, []

            res, _stored = run_reorg(
                env, local=2, ancestor=1, remote=120,
                branch_check=good, status=status)
        # Our one block: 10^3 = 1000. Bob's blocks: 5^3 = 125 each; 9 of
        # them (120..112) give 1125 > 1000, the first 8 only tie (1000).
        check("the newborn chain switches to the peer chain",
              res.get("reset") is True, res)
        check("the peer branch is verified from the tip until our work is beaten",
              calls == list(range(120, 111, -1)), calls)
        check("the verified tail is carried to the catch-up pass",
              len(res.get("verified_tail", [])) == 9
              and res["verified_tail"][0] == (120, branch_id(120))
              and res["verified_tail"][-1] == (112, branch_id(112)),
              res.get("verified_tail", [])[:2])
        check("the newborn chain is rolled back to the ancestor",
              env.chain.truncated == [1], env.chain.truncated)

    print("--- 5. newborn with one block vs a lighter branch: stays ---")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        status.mark(1, local_id(1), True, source="local")
        status.mark(2, local_id(2), True, source="local")
        with Env(tmp, 2, status, local_n=10, branch_n=2) as env:
            calls = []

            def good(peer, seq, prev, data, *, forkid=None):
                calls.append(seq)
                return True, []

            res, _stored = run_reorg(
                env, local=2, ancestor=1, remote=120,
                branch_check=good, status=status)
        # 119 blocks * 8 = 952 <= 1000: even all verified, it cannot win.
        check("a longer but lighter peer chain does not replace the newborn",
              res.get("not_heavier") is True and res.get("accepted") == 0, res)
        check("no CP2K was spent on the lighter branch", calls == [], calls)
        check("the newborn chain is untouched",
              env.chain.truncated == [], env.chain.truncated)

    print("--- 6. a new node with no history syncs structurally, tail first ---")
    saved = (sync.peer_http.get, sync.chain_handle.forkid)
    accepted = []
    state = {"local": 1}
    try:
        class Resp:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {"element": "Cu", "height": 120,
                        "head_sha256": branch_id(120), "forkid": "f" * 64}

        sync.peer_http.get = lambda url, **kw: Resp()
        sync.chain_handle.forkid = lambda element_dir: "f" * 64

        def accept(peer, seq, head_id, data):
            accepted.append(seq)
            state["local"] = seq
            return True, []

        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            res = sync.sync_from_peer(
                "http://peer:8000",
                cfg={"output_dir": tmp, "element": "Cu", "genesis_id": None},
                client=lambda: None,
                fetch_block=lambda p, s: data_for(s),
                accept_block=accept, verify_budget_error=RuntimeError,
                local_head=lambda: (state["local"],
                                    local_id(state["local"])),
                bad_peer=lambda p, why: None,
                prune_mempool=lambda r: None, sync_stage=lambda r: None,
                reorg_from_peer=lambda *a, **k: calls.append(a) or {},
                fork_limits=(64, 1 << 20, 5.0), tr=lambda t: t,
                bad_cooldown=300)
        check("the new node catches up structurally, without CP2K per block",
              res["ok"] and accepted == list(range(2, 121))
              and calls == [], (res, len(accepted), calls))
        check("no reorg was needed for a new node", calls == [], calls)
        # Lazy verification takes the tail newest-first; the task gate is
        # closed until the whole last-30 window is verified.
        status = DftStatus(tmp)
        status.mark(1, local_id(1), True)
        blocks = _block_dicts(None, 120)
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
                status.mark(seq, branch_id(seq), True)
        check("the lazy verifier starts from the newest blocks",
              picked == [120, 119, 118], picked)
        check("a few verified blocks do not open the task gate",
              status.window_verified(blocks) is False)
        for seq in range(91, 121):
            status.mark(seq, branch_id(seq), True)
        check("the tail window is verified without checking old history",
              status.window_verified(blocks) is True
              and status.is_verified(2, branch_id(2)) is False,
              status.blocks.get("2"))
    finally:
        sync.peer_http.get, sync.chain_handle.forkid = saved

    print("--- 7. missing state blob is a peer fault, counted by branch ---")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        status.mark(1, local_id(1), True)
        fake = FakeWiring(lambda peer, seq: (
            False, ["peer did not give blob abcd..."]))
        verifier = lazy_verify.LazyVerifier(
            {"output_dir": tmp, "dft_status": status}, None,
            wiring=lambda: fake, peers=lambda: ["http://peer:8000"],
            parallel=lambda: 1)
        recovered = []
        verifier._recover = lambda seq, text: recovered.append((seq, text))
        blocks = _block_dicts(None, 120)
        for b in blocks:
            b["path"] = os.path.join(tmp, f"blk-{b['seq']}.zip")
            with open(b["path"], "wb") as f:
                f.write(b"zip")
        verifier._verify(120, blocks)
        check("the peer that withheld the blob is quarantined",
              len(fake.bad) == 1 and fake.bad[0][0] == "http://peer:8000",
              fake.bad)
        tip = branch_id(120)
        check("one branch fault is recorded under the branch tip",
              verifier._blob_branch_tries.get(tip) == 1,
              verifier._blob_branch_tries)
        check("the missing blob is not counted per seq",
              verifier._transient_tries == {}, verifier._transient_tries)
        # The window is huge: each attempt hits a different old block of the
        # same branch. Per-seq counters would never reach the limit; the
        # branch counter does.
        for i in range(1, verifier.MAX_TRANSIENT_TRIES):
            seq = 2 + i
            verifier._branch_blob_fault(
                seq, blocks[seq - 1], ["peer did not give blob abcd..."],
                ["http://peer:8000"], branch_key=tip)
        check("after MAX_TRANSIENT_TRIES branch faults the tail is dropped",
              len(recovered) == 1 and recovered[0][0] >= 2, recovered)
        check("the branch counter reached the limit",
              verifier._blob_branch_tries.get(tip)
              == verifier.MAX_TRANSIENT_TRIES,
              verifier._blob_branch_tries)

    print("--- 8. reorg with a withheld blob keeps the chain, quarantines ---")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        for s in range(1, 5):
            status.mark(s, local_id(s), True, source="local")
        with Env(tmp, 4, status, local_n=2, branch_n=5) as env:
            bad = []

            def no_blob(peer, seq, prev, data, *, forkid=None):
                return False, ["peer did not give blob abcd..."]

            res, stored = run_reorg(
                env, local=4, ancestor=1, remote=120,
                branch_check=no_blob, status=status, bad=bad)
        check("the chain is untouched when the blob is withheld",
              env.chain.truncated == [] and stored == [], env.chain.truncated)
        check("the answer is an error, not a reset",
              not res.get("reset") and bool(res.get("errors")), res)
        check("the withholding peer is quarantined as a blob fault",
              len(bad) == 1 and "state blob" in str(bad[0]), bad)

    print(f"\nRESULT: {TOTAL - FAILED}/{TOTAL} PASS")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
