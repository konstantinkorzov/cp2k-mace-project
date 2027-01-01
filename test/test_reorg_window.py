#!/usr/bin/env python3
"""Reorg and task gates after the newborn-reset hole (c093490 regression).

The fast newborn reset used to roll an honest chain back before any CP2K check
of the offered branch. These tests pin the restored rule and the early switch
on VERIFIED work:

  * tasks are issued only when the last 30 blocks are CP2K-verified (one
    verified head is not enough; older heights stay random/lazy);
  * a reorg verifies the last RECENT_WINDOW blocks of the branch first
    (ascending), then older blocks at random; as soon as the verified work
    (n_atoms^3 of CP2K-checked blocks) strictly exceeds our verified work above
    the common ancestor, the branch is applied early - only the checked blocks
    are marked verified;
  * verification does NOT stop at the switch: the lazy verifier continues with
    the rest of the tail window (newest first) and then random older blocks
    until every block is checked; a proven lie restores the saved old branch;
  * with N < 30, when blocks are comparable the switch happens after block
    N+1 (height) is verified; with N > 30 the whole tail 30 is checked first
    and the random older blocks keep being checked until verified work > ours;
  * a branch whose checked prefix fails CP2K never truncates the active chain;
    a lie after the early switch stays unverified and is left to the lazy
    verifier with the old branch saved for rollback.

No CP2K, no network: CP2K is a fake wiring that records the calls.
Run: python3 test/test_reorg_window.py
"""

import os
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master import (branch_backup, dft_status, forks,  # noqa: E402
                           lazy_verify, sync)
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
        self.ids = {s: local_id(s)
                    for s in range(1, local_height + 1)}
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
            "tail_structure": sync._tail_structure_problems,
        }

        def precheck(cfg, chain, peer, ancestor, branch, **kw):
            p.precheck_calls.append((ancestor, [seq for seq, _ in branch]))

        def fetch(peer, seq, limit_bytes=None, **kw):
            p.fetch_calls.append(seq)
            return data_for(seq)

        sync.chain_handle = p.chain
        # The flow fixtures use a minimal in-memory chain: their CP2K/fake
        # focus is the reset flow. The structural gate has its own test below.
        sync._tail_structure_problems = lambda cfg, seq, prev, data: []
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
        sync._tail_structure_problems = s["tail_structure"]
        return False


def run_reorg(env, *, local, ancestor, remote, branch_check, store_block=None,
              status=None, fetch_claim=None, trusted=None):
    stored = []

    def store(peer, seq, data):
        stored.append(seq)
        env.chain.ids[seq] = branch_id(seq)
        env.chain.local = max(env.chain.local, int(seq))
        return []

    res = sync.reorg_from_peer(
        "http://peer:8000", ancestor, remote,
        cfg={"output_dir": env.tmp, "element": "Cu", "dft_status": status,
             "trusted_masters": list(trusted or [])},
        busy=threading.Event(), chain_lock=threading.RLock(),
        bad_peer=lambda peer, why: None,
        local_head=lambda: (env.chain.local, branch_id(env.chain.local)),
        requeue_orphan_txs=lambda txs: None,
        prune_mempool=lambda r: None, sync_stage=lambda r: None,
        block_max_bytes=1 << 20, max_blocks=64, max_bytes=1 << 22,
        deadline_sec=10.0, deep_deadline_sec=60.0,
        tr=lambda text: text, trf=lambda text, **kw: text.format(**kw),
        fetch_blob=lambda *a, **k: None,
        branch_check=branch_check, store_block=store_block or store,
        fetch_claim=fetch_claim)
    return res, stored


def main():
    print("--- 1. tail first, early switch on verified work, lazy continues ---")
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
        # Our verified work above ancestor 1 is 9 * 2^3 = 72; the first branch
        # block (5^3 = 125) already beats it, so the switch is early.
        check("the branch is applied", res.get("accepted") == 39,
              (res, stored[:3]))
        check("the chain was rolled back to the common ancestor",
              env.chain.truncated == [1], env.chain.truncated)
        check("all 39 branch blocks are stored", stored == list(range(2, 41)),
              stored[:5])
        check("the deep pass stops as soon as verified work beats ours",
              seqs == [40], seqs)
        check("the first checked block is the tip, chained to branch block 39",
              calls[0][1] == branch_id(39), calls[0])
        check("the checked block 40 is marked verified",
              status.is_verified(40, branch_id(40)) is True)
        for seq in (11, 20, 39):
            check(f"unchecked tail block {seq} stays unverified for lazy checks",
                  status.is_verified(seq, branch_id(seq)) is False,
                  status.get(seq))
        for seq in (2, 5, 10):
            check(f"older block {seq} stays unverified for random lazy checks",
                  status.is_verified(seq, branch_id(seq)) is False,
                  status.get(seq))
        blocks = [{"seq": s, "block_id": (local_id(1) if s == 1
                                          else branch_id(s))}
                  for s in range(1, 41)]
        check("the task gate stays closed while the tail window is unfinished",
              status.window_verified(blocks) is False)
        verifier = lazy_verify.LazyVerifier(
            {"output_dir": tmp, "dft_status": status}, None,
            wiring=lambda: None, peers=lambda: ["http://peer:8000"],
            parallel=lambda: 1)
        picked = []
        for _ in range(4):
            seq = verifier._claim(blocks)
            picked.append(seq)
            if seq is not None:
                verifier._inflight.discard(seq)
                status.mark(seq, blocks[seq - 1]["block_id"], True)
        check("the lazy verifier continues with the rest of the tail "
              "(newest first)", picked == [39, 38, 37, 36], picked)
        for seq in range(12, 41):
            status.mark(seq, branch_id(seq), True, source="http://peer:8000")
        picked = verifier._claim(blocks)
        check("only after the tail window does it pick older blocks at random",
              2 <= picked <= 11, picked)

    print("--- 1b. N < 30: tip downward until verified work beats ours ---")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        for s in range(1, 4):
            status.mark(s, local_id(s), True, source="local")
        with Env(tmp, 3, status, local_n=5, branch_n=5) as env:
            calls = []

            def check_equal(peer, seq, prev, data, *, forkid=None):
                calls.append(seq)
                return True, []

            res, stored = run_reorg(
                env, local=3, ancestor=1, remote=23,
                branch_check=check_equal, status=status)
        # Local verified work above ancestor = 2 * 125 = 250. Tip-down:
        # 23 gives 125 (not enough), 22 gives 250 (tie, kept ours), 21
        # gives 375 > 250 -> switch.
        check("the branch is applied", res.get("accepted") == 22, res)
        check("CP2K checked the tip downward 23, 22, 21 before the switch",
              calls == [23, 22, 21], calls)
        for seq in (21, 22, 23):
            check(f"block {seq} is marked verified",
                  status.is_verified(seq, branch_id(seq)) is True)
        for seq in (2, 12, 20):
            check(f"tail remainder block {seq} waits for the lazy verifier",
                  status.is_verified(seq, branch_id(seq)) is False)
        check("all branch blocks are stored", stored == list(range(2, 24)),
              stored[:3])

    print("--- 1c. N > 30: tip downward through tail and older until work > ours")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        for s in range(1, 41):
            status.mark(s, local_id(s), True, source="local")
        with Env(tmp, 40, status, local_n=5, branch_n=5) as env:
            calls = []

            def check_big(peer, seq, prev, data, *, forkid=None):
                calls.append(seq)
                return True, []

            res, _stored = run_reorg(
                env, local=40, ancestor=1, remote=64,
                branch_check=check_big, status=status)
        # Local verified work above ancestor = 39 * 125 = 4875. Descending
        # from 64: 39 blocks 64..26 give 4875 (tie), block 25 makes 5000.
        check("the branch is applied early", res.get("accepted") == 63, res)
        check("blocks are checked from the tip downward",
              calls == list(range(64, 24, -1)), calls[:5])
        check("exactly 40 blocks were verified before the switch",
              len(calls) == 40, len(calls))
        for seq in calls:
            check(f"block {seq} is marked verified",
                  status.is_verified(seq, branch_id(seq)) is True)
        unchecked = [s for s in range(2, 25) if s not in calls]
        check("23 older blocks remain for the lazy verifier", len(unchecked) == 23,
              len(unchecked))
        for seq in unchecked[:3]:
            check(f"unchecked older block {seq} stays unverified",
                  status.is_verified(seq, branch_id(seq)) is False)
        blocks = [{"seq": s, "block_id": (local_id(1) if s == 1
                                          else branch_id(s))}
                  for s in range(1, 65)]
        verifier = lazy_verify.LazyVerifier(
            {"output_dir": tmp, "dft_status": status}, None,
            wiring=lambda: None, peers=lambda: ["http://peer:8000"],
            parallel=lambda: 1)
        picked = verifier._claim(blocks)
        check("the lazy verifier keeps checking the remaining older blocks",
              picked is not None and 2 <= picked <= 24
              and not status.is_verified(picked, branch_id(picked)), picked)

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

    print("--- 3. a lie before the switch keeps the active chain untouched ---")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        for s in range(1, 11):
            status.mark(s, local_id(s), True, source="local")
        # Local verified work above ancestor = 9 * 125 = 1125; branch blocks
        # are also 125, so 10 blocks (40..31) are needed. A liar at block 35
        # is hit before the threshold.
        with Env(tmp, 10, status, local_n=5, branch_n=5) as env:
            calls = []

            def liar(peer, seq, prev, data, *, forkid=None):
                calls.append(seq)
                if seq == 35:
                    return False, ["DFT check: energy differs"]
                return True, []

            res, stored = run_reorg(
                env, local=10, ancestor=1, remote=40,
                branch_check=liar, status=status)
        check("the checked prefix was verified before any write",
              calls == [40, 39, 38, 37, 36, 35], calls)
        check("the active chain is not truncated",
              env.chain.truncated == [], env.chain.truncated)
        check("no branch block is stored", stored == [], stored)
        check("the answer is an error, not a reset",
              not res.get("reset") and bool(res.get("errors")), res)
        check("our verified blocks keep their status",
              all(status.is_verified(s, local_id(s))
                  for s in range(2, 11)), status.blocks)

    print("--- 3b. a lie after the early switch is left to the lazy verifier ---")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        for s in range(1, 11):
            status.mark(s, local_id(s), True, source="local")
        with Env(tmp, 10, status) as env:
            calls = []

            def late_liar(peer, seq, prev, data, *, forkid=None):
                calls.append(seq)
                if seq == 30:
                    return False, ["DFT check: energy differs"]
                return True, []

            res, stored = run_reorg(
                env, local=10, ancestor=1, remote=40,
                branch_check=late_liar, status=status)
        check("the early switch did not wait for block 30",
              calls == [40] and res.get("accepted") == 39, (calls, res))
        check("block 30 stays unverified for the lazy verifier",
              status.is_verified(30, branch_id(30)) is False)
        check("the old verified branch is saved for rollback",
              branch_backup.pending(
                  {"output_dir": tmp, "dft_status": status},
                  env.chain) is True)

    print("--- 4. a long rejoin verifies from the tip until work beats ours ---")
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
        # Local verified work = 2 * 2^3 = 16; the branch tip (5^3 = 125)
        # already beats it, so one block is verified before the switch.
        check("CP2K checked the tip first and stopped at the threshold",
              [seq for seq, _p in calls] == [100],
              [seq for seq, _p in calls][:5])
        check("the verified tip is carried to the catch-up pass",
              res.get("verified_tail") == [(100, branch_id(100))],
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

    print("--- 6. a reset tail must be structurally valid before CP2K ---")
    import io as _io
    import json as _json
    import zipfile as _zipfile

    import _v301_chain as _v301

    from dftnet import chain as _chain  # noqa: E402
    from dftnet.protocol import crypto as _crypto
    from dftnet.protocol import pq as _pq

    def _pay(seed_byte):
        seed = bytes([seed_byte]) * 32
        return _crypto.address_v2_from_keys(
            _crypto.public_key_from_seed(seed),
            _pq.public_from_seed(_pq.seed_from_ed25519(seed)))

    with tempfile.TemporaryDirectory() as tmp:
        edir = os.path.join(tmp, "Cu")
        _v301.write_genesis(edir, name="Cu")
        _v301.append_block(
            edir, worker=_pay(0x22), assembler=_pay(0x11),
            n=2, nonce=19, energy=-2.0)
        bpath = _chain.list_blocks(edir)[-1]["path"]
        good = open(bpath, "rb").read()
        prev_id = _chain.list_blocks(edir)[-2]["block_id"]
        cfg = {"element": "Cu", "output_dir": edir}
        check("an honest tail block passes the structural gate",
              sync._tail_structure_problems(cfg, 2, prev_id, good) == [],
              sync._tail_structure_problems(cfg, 2, prev_id, good)[:2])
        with _zipfile.ZipFile(_io.BytesIO(good)) as z:
            parts = {n: z.read(n) for n in z.namelist()}
        hdr = _json.loads(parts["header.json"])
        hdr["tx_root"] = "00" * 32
        hdr["utxo_root"] = "11" * 32
        parts["header.json"] = _json.dumps(hdr).encode()
        buf = _io.BytesIO()
        with _zipfile.ZipFile(buf, "w", _zipfile.ZIP_DEFLATED) as z:
            for name, data in parts.items():
                z.writestr(name, data)
        bad = buf.getvalue()
        probs = sync._tail_structure_problems(cfg, 2, prev_id, bad)
        check("a tampered tail tx_root/block_id is refused before CP2K",
              any("block_id" in str(p) or "tx_root" in str(p) for p in probs),
              probs[:3])
        probs = sync._tail_structure_problems(cfg, 2, "cd" * 32, good)
        check("a tail prev_id mismatch is refused before CP2K",
              any("prev_id" in str(p) for p in probs), probs[:3])

        # A forged coinbase with VALID block_id/tx_root/dft_sha256 must not
        # pass the reset tail gate either: the full structural precheck checks
        # transactions before CP2K and before any truncation (audit residual A-1).
        forged_out = [{"value": 1_000_000_000, "address": _pay(0x22)}]
        _v301.append_block(
            edir, worker=_pay(0x22), assembler=_pay(0x11),
            n=3, nonce=20, energy=-2.0, coinbase_outputs=forged_out)
        branch_data = {}
        for b in _chain.list_blocks(edir):
            with open(b["path"], "rb") as f:
                branch_data[int(b["seq"])] = f.read()
        victim_dir = os.path.join(tmp, "victim", "Cu")
        _, vcfg = _v301.write_genesis(victim_dir, name="Cu")
        from dftnet.protocol import consensus as _consensus
        cfg_v = dict(vcfg)
        cfg_v.update({"output_dir": victim_dir, "element": "Cu",
                      "charge": 0,
                      "cp2k_params": dict(_consensus.CP2K_PROFILE)})
        saved_fetch = sync.peer_http.fetch_block
        cp2k_calls = []

        def fake_branch_check(peer, seq, prev, data, *, forkid=None):
            cp2k_calls.append(seq)
            return True, []

        try:
            sync.peer_http.fetch_block = (
                lambda peer, seq, limit_bytes=None, **kw: branch_data.get(seq))
            tail_res = sync._verify_tail_before_reset(
                "http://peer:8000", 1, 3, cfg=cfg_v, busy=threading.Event(),
                block_max_bytes=1 << 20, branch_check=fake_branch_check,
                deep_deadline_sec=60.0, fetch_blob=lambda *a: None,
                bad_peer=lambda *a: None, tr=lambda t: t,
                trf=lambda t, **kw: t.format(**kw))
        finally:
            sync.peer_http.fetch_block = saved_fetch
        check("a forged coinbase tail block is refused before CP2K/reset",
              not tail_res.get("ok") and bool(tail_res.get("errors"))
              and cp2k_calls == [],
              (tail_res, cp2k_calls))

        # The peer must not swap the branch between the full precheck (A) and
        # the tail CP2K pass (B): the two requests for one height are compared
        # byte for byte before CP2K (audit 2026-12-18, B-1).
        from dftnet.protocol.hashing import block_id_of as _bid_of

        swap_dir = os.path.join(tmp, "swap", "Cu")
        _v301.write_genesis(swap_dir, name="Cu")
        _v301.append_block(swap_dir, worker=_pay(0x22), assembler=_pay(0x11),
                           n=2, nonce=31, energy=-2.0)
        _v301.append_block(swap_dir, worker=_pay(0x22), assembler=_pay(0x11),
                           n=3, nonce=32, energy=-2.0)

        def _rezip(raw, mutate):
            with _zipfile.ZipFile(_io.BytesIO(raw)) as z:
                parts = {n: z.read(n) for n in z.namelist()}
            hdr = _json.loads(parts["header.json"])
            mutate(hdr)
            hdr["block_id"] = _bid_of(hdr)
            parts["header.json"] = _json.dumps(hdr).encode()
            buf = _io.BytesIO()
            with _zipfile.ZipFile(buf, "w", _zipfile.ZIP_DEFLATED) as z:
                for name, data in parts.items():
                    z.writestr(name, data)
            return buf.getvalue(), hdr

        swap_A = {}
        for b in _chain.list_blocks(swap_dir):
            with open(b["path"], "rb") as f:
                swap_A[int(b["seq"])] = f.read()
        b2, h2s = _rezip(
            swap_A[2],
            lambda h: h.update({"created_at": "2099-01-01T00:00:00Z"}))

        def _mut3(h):
            h["prev_id"] = h2s["block_id"]
            h["created_at"] = "2099-01-01T00:00:00Z"

        b3, _h3s = _rezip(swap_A[3], _mut3)
        swap_B = {2: b2, 3: b3}
        seen_s: dict[int, int] = {}
        saved_fetch = sync.peer_http.fetch_block
        cp2k_swap: list[int] = []

        def swap_fetch(peer, seq, limit_bytes=None, **kw):
            seen_s[seq] = seen_s.get(seq, 0) + 1
            return swap_A[seq] if seen_s[seq] == 1 else swap_B[seq]

        def swap_check(peer, seq, prev, data, *, forkid=None):
            cp2k_swap.append(seq)
            return True, []

        try:
            sync.peer_http.fetch_block = swap_fetch
            swapped = sync._verify_tail_before_reset(
                "http://peer:8000", 1, 3, cfg=cfg_v, busy=threading.Event(),
                block_max_bytes=1 << 20, branch_check=swap_check,
                deep_deadline_sec=60.0, fetch_blob=lambda *a: None,
                bad_peer=lambda *a: None, tr=lambda t: t,
                trf=lambda t, **kw: t.format(**kw))
        finally:
            sync.peer_http.fetch_block = saved_fetch
        check("a branch swapped between precheck and tail is rejected "
              "before CP2K",
              not swapped.get("ok") and cp2k_swap == [],
              (swapped, cp2k_swap, seen_s))

        # A local system failure (OOM/timeout/cancel) in the tail pass is
        # not a verdict on the branch: no failed row, retry next cycle.
        forks.app_forks().reset(victim_dir)
        tail_calls_sys = []

        def sys_tail(peer, seq, prev, data, *, forkid=None):
            tail_calls_sys.append(seq)
            return False, ["system: timeout 600 s while verifying the state"]

        try:
            sync.peer_http.fetch_block = (
                lambda peer, seq, limit_bytes=None, **kw: swap_A.get(seq))
            tail_sys = sync._verify_tail_before_reset(
                "http://peer:8000", 1, 3, cfg=cfg_v, busy=threading.Event(),
                block_max_bytes=1 << 20, branch_check=sys_tail,
                deep_deadline_sec=60.0, fetch_blob=lambda *a: None,
                bad_peer=lambda *a: None, tr=lambda t: t,
                trf=lambda t, **kw: t.format(**kw))
        finally:
            sync.peer_http.fetch_block = saved_fetch
        tail_cands = forks.app_forks().list(victim_dir)
        check("a tail system failure is retryable, not a failed branch",
              not tail_sys.get("ok") and tail_calls_sys
              and any("system:" in str(e)
                      for e in tail_sys.get("errors") or [])
              and tail_cands
              and all(c.get("status") != "failed" for c in tail_cands),
              (tail_sys, tail_calls_sys, tail_cands))

    print("--- trust: the deep pass forwards a trusted master's CP2K claim")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        for s in range(1, 11):
            status.mark(s, local_id(s), True, source="local")
        with Env(tmp, 10, status) as env:
            seen = []
            asked = []

            def check_block(peer, seq, prev, data, *, forkid=None,
                            peer_verified=""):
                seen.append((seq, peer_verified))
                return True, []

            def fetch_claim(peer, seq):
                asked.append(int(seq))
                return branch_id(seq) if int(seq) == 40 else ""

            res, stored = run_reorg(
                env, local=10, ancestor=1, remote=40,
                branch_check=check_block, status=status,
                fetch_claim=fetch_claim, trusted=["peer"])
        check("the deep pass asks the trusted master for the block claim",
              res.get("accepted") == 39 and asked and asked[0] == 40
              and seen and seen[0] == (40, branch_id(40)),
              (res, seen[:2], asked[:2]))
        rec = status.get(40) or {}
        check("a claim-verified branch block is recorded as trusted, not local CP2K",
              status.is_verified(40, branch_id(40)) is True
              and status.is_trusted(40, branch_id(40)) is True
              and status.cp2k_verified(40, branch_id(40)) is False
              and str(rec.get("source")) == "trusted:peer", rec)
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        for s in range(1, 11):
            status.mark(s, local_id(s), True, source="local")
        with Env(tmp, 10, status) as env:
            seen2 = []

            def boom(peer, seq):
                raise AssertionError("claim must not be asked for an untrusted peer")

            def check_block2(peer, seq, prev, data, *, forkid=None,
                             peer_verified=""):
                seen2.append((seq, peer_verified))
                return True, []

            res2, _stored2 = run_reorg(
                env, local=10, ancestor=1, remote=40,
                branch_check=check_block2, status=status,
                fetch_claim=boom, trusted=[])
        check("an untrusted peer's deep pass asks for no claim",
              res2.get("accepted") == 39 and seen2
              and seen2[0] == (40, ""),
              (res2, seen2[:2]))

    print("--- system failure in the deep pass is a retry, not a failed branch")
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        for s in range(1, 11):
            status.mark(s, local_id(s), True, source="local")
        with Env(tmp, 10, status) as env:
            def sys_check(peer, seq, prev, data, *, forkid=None):
                return False, ["system: timeout 600 s while verifying the state"]

            res_sys, stored_sys = run_reorg(
                env, local=10, ancestor=1, remote=40,
                branch_check=sys_check, status=status)
        check("a deep-pass system failure does not switch the chain",
              res_sys.get("accepted") == 0 and not stored_sys, res_sys)
        check("the error keeps the system: marker for the push retry gate",
              any(": system:" in str(e)
                  for e in res_sys.get("errors") or []),
              res_sys.get("errors"))
        cands = forks.app_forks().list(tmp)
        check("the candidate stays for a retry, not as a failed verdict",
              bool(cands) and all(c.get("status") == "seen"
                                  and "system:" in str(c.get("reason") or "")
                                  for c in cands), cands)
        cleared_sys = forks.app_forks().clear_stale_verifying(tmp)
        check("a restart drops the retry candidate instead of leaving it",
              cleared_sys >= 1 and not forks.app_forks().list(tmp),
              (cleared_sys, forks.app_forks().list(tmp)))
    with tempfile.TemporaryDirectory() as tmp:
        status = DftStatus(tmp)
        for s in range(1, 11):
            status.mark(s, local_id(s), True, source="local")
        with Env(tmp, 10, status) as env:
            def verdict_check(peer, seq, prev, data, *, forkid=None):
                return False, ["energy mismatch 0.5 eV"]

            res_bad, _stored_bad = run_reorg(
                env, local=10, ancestor=1, remote=40,
                branch_check=verdict_check, status=status)
        check("a real mismatch is still failed and forgotten",
              res_bad.get("accepted") == 0
              and not forks.app_forks().list(tmp),
              (res_bad, forks.app_forks().list(tmp)))

    check("the window constant is 30 everywhere",
          dft_status.RECENT_WINDOW == 30
          and lazy_verify.LazyVerifier.RECENT_WINDOW == 30,
          (dft_status.RECENT_WINDOW, lazy_verify.LazyVerifier.RECENT_WINDOW))

    print(f"\nRESULT: {TOTAL - FAILED}/{TOTAL} PASS")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
