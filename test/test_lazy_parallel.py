#!/usr/bin/env python3
"""Lazy verification runs as a POOL, bounded by the node's own limit.

During a sync the master upgrades structurally accepted blocks to DFT-verified
ones in the background. One block at a time is the desktop default (a single
CP2K run already eats the node), but a cluster that allows several CP2K runs
(`cluster.limits.verify_max_concurrent`, auto = min(cores/8, RAM_GB/7)) must not
verify them one by one. Covered here:
  * with parallel=3 three blocks are recomputed at the same time;
  * no block is verified twice, genesis is verified by the rule, not CP2K;
  * parallel=1 stays strictly sequential (the desktop default);
  * a busy slot (an acceptance run took it) is retried in seconds and is NOT
    recorded as a failed block - a busy node must not "reject" a good chain.

No CP2K, no network: the wiring is a fake that sleeps and says "matched".
Run: python3 test/test_lazy_parallel.py
"""

import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master import dft_status, health, lazy_verify, memory, verification  # noqa: E402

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


class FakeWiring:
    """A peer recompute that "matches" after a short pause."""

    def __init__(self, delay=0.2, busy=False, system=False):
        self.delay = delay
        self.busy = busy
        self.system = system
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.calls: dict[int, int] = {}

    def accept(self, peer, seq, prev, data, *, verify_dft=True,
               charge=False, write=False):
        with self.lock:
            self.calls[seq] = self.calls.get(seq, 0) + 1
        if self.busy:
            raise verification.Busy("master is busy verifying (at most 1)")
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            time.sleep(self.delay)
            if self.system:
                return False, ["system: CP2K was killed by signal 9 "
                               "(SIGKILL) during verification"]
            return True, []
        finally:
            with self.lock:
                self.active -= 1


def make_chain(tmp, n):
    """n fake blocks with real files (the verifier opens the path)."""
    blocks = []
    for seq in range(1, n + 1):
        path = os.path.join(tmp, f"block-{seq}.zip")
        with open(path, "wb") as f:
            f.write(b"x")
        blocks.append({"seq": seq, "block_id": f"id{seq}", "path": path,
                       "system": "Cu"})
    return blocks


def wait_until(predicate, timeout=10.0):
    """Poll a predicate (the pool runs in background threads)."""
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def make_verifier(tmp, blocks, fake, parallel):
    """A verifier whose chain list and wiring are the fakes."""
    status = dft_status.DftStatus(tmp)
    # An absent status file means "this is an old, fully verified chain" for
    # EVERY height - a fresh temp dir would make the wait below trivially true.
    status.mark(1, "id1", True, source=None)
    cfg = {"output_dir": tmp, "dft_status": status}
    lazy_verify.chain_mod.list_blocks = lambda _element_dir: blocks
    verifier = lazy_verify.LazyVerifier(
        cfg, chain=None, wiring=lambda: fake, peers=lambda: ["http://peer:8000"],
        interval=1, parallel=parallel)
    return verifier, status


def test_pool():
    """Three slots verify three blocks at once, each exactly once."""
    print("--- 1. a pool of three verifies in parallel")
    with tempfile.TemporaryDirectory() as tmp:
        blocks = make_chain(tmp, 6)
        fake = FakeWiring()
        verifier, status = make_verifier(tmp, blocks, fake, parallel=lambda: 3)
        check("the pool size is the node limit", verifier.limit() == 3,
              verifier.limit())
        verifier.wake()
        done = wait_until(lambda: all(
            status.is_verified(i, f"id{i}") for i in range(2, 7)))
        check("all blocks are verified", done, status.blocks)
        check("three CP2K runs were active at the same time",
              fake.max_active >= 3, fake.max_active)
        check("no block was verified twice",
              all(c == 1 for c in fake.calls.values()), fake.calls)
        check("genesis is verified by the rule, not by CP2K",
              1 not in fake.calls and status.is_verified(1, "id1"), fake.calls)


def test_sequential():
    """The desktop default (one slot) stays one block at a time."""
    print("--- 2. one slot stays sequential")
    with tempfile.TemporaryDirectory() as tmp:
        blocks = make_chain(tmp, 4)
        fake = FakeWiring(delay=0.05)
        verifier, status = make_verifier(tmp, blocks, fake, parallel=lambda: 1)
        verifier.wake()
        done = wait_until(lambda: all(
            status.is_verified(i, f"id{i}") for i in range(2, 5)))
        check("all blocks are verified", done)
        check("never more than one run at a time", fake.max_active == 1,
              fake.max_active)


def test_busy_is_not_a_verdict():
    """A slot held by acceptance is retried, not recorded as a bad block."""
    print("--- 3. a busy slot is not a verdict on the block")
    with tempfile.TemporaryDirectory() as tmp:
        blocks = make_chain(tmp, 3)
        fake = FakeWiring(busy=True)
        verifier, status = make_verifier(tmp, blocks, fake, parallel=lambda: 1)
        verifier._verify(2, blocks)
        check("the busy block has no 'not verified' record",
              status.get(2) == {}, status.get(2))
        wait = verifier._next_try.get(2, 0) - time.time()
        check("the retry is seconds away, not the 300 s backoff",
              0 < wait <= verifier.BUSY_RETRY_SEC, wait)
        check("a busy answer is not counted toward the drop limit",
              2 not in verifier._transient_tries, verifier._transient_tries)


def test_system_failure_is_transient():
    """An OOM/SIGKILL during lazy verification must not drop the chain."""
    print("--- 3b. a killed CP2K is a system failure, not a bad block")
    with tempfile.TemporaryDirectory() as tmp:
        blocks = make_chain(tmp, 4)
        fake = FakeWiring(system=True)
        verifier, status = make_verifier(tmp, blocks, fake, parallel=lambda: 1)
        check("the system refusal is not a proven lie",
              verifier._proven_lie(
                  ["system: CP2K was killed by signal 9 (SIGKILL)"]) is False)
        check("a block mismatch is still a proven lie",
              verifier._proven_lie(["DFT check: energy differs"]) is True)
        saved = lazy_verify.chain_mod.truncate_chain
        truncated = []

        def fake_truncate(element_dir, keep):
            truncated.append(keep)
            return [], []

        lazy_verify.chain_mod.truncate_chain = fake_truncate
        try:
            verifier._verify(2, blocks)
        finally:
            lazy_verify.chain_mod.truncate_chain = saved
        check("the chain tail is not rolled back on OOM",
              truncated == [], truncated)
        check("the block is marked unverified, not proven bad",
              status.is_verified(2, "id2") is False, status.get(2))
        check("it is scheduled for a retry with backoff",
              verifier._next_try.get(2, 0) > time.time(),
              (verifier._transient_tries, verifier._next_try))
        check("a system failure is not counted toward the drop limit",
              2 not in verifier._transient_tries,
              verifier._transient_tries)
        recovered = []
        verifier._recover = lambda *a, **k: recovered.append(a) or True
        for _ in range(verifier.MAX_TRANSIENT_TRIES + 3):
            with verifier._state_lock:
                verifier._next_try[2] = 0
            verifier._verify(2, blocks)
        check("repeated OOM/timeouts never add up to a reset",
              recovered == [] and 2 not in verifier._transient_tries,
              (recovered, verifier._transient_tries))
        check("the block files are still on disk",
              all(os.path.exists(b["path"]) for b in blocks))


def test_full_verification_stops_the_counter():
    """A fully verified chain is reset only by a heavier fork, not by a counter."""
    print("--- 3d. a fully verified chain refuses a lazy reset ---")
    with tempfile.TemporaryDirectory() as tmp:
        blocks = make_chain(tmp, 4)
        fake = FakeWiring(system=True, delay=0.0)
        verifier, status = make_verifier(tmp, blocks, fake, parallel=lambda: 1)
        for b in blocks[1:]:
            status.mark(int(b["seq"]), b["block_id"], True, source=None)
        with verifier._state_lock:
            verifier._transient_tries[2] = 11
            verifier._next_try[2] = 0
        check("a fully verified chain leaves nothing to claim",
              verifier._claim(blocks) is None)
        check("the stale error counter stops after full verification",
              not verifier._transient_tries, verifier._transient_tries)
        saved_load = lazy_verify.branch_backup.load
        saved_restore = lazy_verify.branch_backup.restore
        calls = []
        lazy_verify.branch_backup.load = lambda out: {
            "ancestor": 1, "old_height": 4, "blocks": []}
        lazy_verify.branch_backup.restore = (
            lambda *a, **k: calls.append(1) or {"ok": True, "height": 4})
        try:
            ok = verifier._recover(2, "system: CP2K killed")
        finally:
            lazy_verify.branch_backup.load = saved_load
            lazy_verify.branch_backup.restore = saved_restore
        check("a fully verified chain never restores the old backup",
              ok is False and not calls, (ok, calls))
        status.mark(2, "id2", True, source=None)
        verifier._verify(2, blocks)
        check("a late failure does not demote an already verified block",
              status.is_verified(2, "id2") is True
              and 2 not in verifier._transient_tries,
              (status.get(2), verifier._transient_tries))


def test_older_block_retried_after_backoff():
    """An older block that failed transiently returns to the random pool (B-3)."""
    print("--- 3c. a transiently failed older block is retried after backoff")
    with tempfile.TemporaryDirectory() as tmp:
        blocks = make_chain(tmp, 40)
        fake = FakeWiring(system=True, delay=0.0)
        verifier, status = make_verifier(tmp, blocks, fake, parallel=lambda: 1)
        # All verified except seq 2 (older than the 30-block window).
        for b in blocks[2:]:
            status.mark(int(b["seq"]), b["block_id"], True, source=None)
        seq = verifier._claim(blocks)
        check("the only unverified older block is picked", seq == 2, seq)
        verifier._verify(2, blocks)
        with verifier._state_lock:
            verifier._inflight.discard(2)
        check("a transient failure leaves the random pool",
              2 not in verifier._random_tried, verifier._random_tried)
        verifier._next_try[2] = 0
        check("after the backoff the block is selectable again",
              verifier._claim(blocks) == 2, verifier._next_try)


def test_fresh_tail_priority():
    """Fresh blocks are retried quickly; old history waits while they exist."""
    print("--- 3e. the fresh tail has priority over old history")
    with tempfile.TemporaryDirectory() as tmp:
        blocks = make_chain(tmp, 40)
        fake = FakeWiring(system=True, delay=0.0)
        verifier, status = make_verifier(tmp, blocks, fake, parallel=lambda: 1)
        # Everything verified except one old block (2) and the fresh tail
        # (39, 40 - inside the last-30 window of a 40-block chain).
        for b in blocks[1:]:
            seq = int(b["seq"])
            if seq not in (2, 39, 40):
                status.mark(seq, b["block_id"], True, source=None)
        check("the window starts 30 blocks below the head",
              verifier._fresh_floor(40) == 11
              and verifier._is_fresh(11, blocks)
              and not verifier._is_fresh(10, blocks),
              verifier._fresh_floor(40))
        # A fresh block in backoff: old history must NOT be picked instead.
        with verifier._state_lock:
            verifier._next_try[40] = time.time() + 60
            verifier._next_try[39] = time.time() + 60
        check("no old block is picked while a fresh block waits in backoff",
              verifier._claim(blocks) is None, verifier._claim(blocks))
        # A fresh block in flight, the other ready -> the ready fresh one.
        with verifier._state_lock:
            verifier._next_try[40] = 0
            verifier._next_try[39] = 0
            verifier._inflight.add(40)
        check("a fresh block is preferred newest-first",
              verifier._claim(blocks) == 39)
        with verifier._state_lock:
            verifier._inflight.discard(40)
            verifier._inflight.discard(39)
        # Fresh system failure: short backoff, old failure: the long one.
        verifier._verify(40, blocks)
        fresh_wait = verifier._next_try.get(40, 0) - time.time()
        check("a fresh system failure is retried in seconds",
              0 < fresh_wait <= verifier.FRESH_BACKOFF_SEC,
              (fresh_wait, verifier.FRESH_BACKOFF_SEC))
        check("the fresh retry is not counted toward the drop limit",
              40 not in verifier._transient_tries,
              verifier._transient_tries)
        with verifier._state_lock:
            verifier._next_try[39] = time.time() + 60
        check("the fresh block in backoff still blocks old history",
              verifier._claim(blocks) is None, verifier._next_try)
        verifier._verify(2, blocks)
        old_wait = verifier._next_try.get(2, 0) - time.time()
        check("an old system failure keeps the long backoff",
              old_wait > verifier.FRESH_BACKOFF_SEC + 30, old_wait)
        # Once the fresh tail is verified, old history is worked again.
        status.mark(39, "id39", True, source=None)
        status.mark(40, "id40", True, source=None)
        with verifier._state_lock:
            verifier._next_try[2] = 0
        check("old history is claimed again after the fresh tail",
              verifier._claim(blocks) == 2)


def test_system_failure_wait_trust():
    """Repeated system failures stop local CP2K; a trusted claim ends the wait."""
    print("--- 3f. system failures stop local CP2K; trusted claim ends the wait")
    with tempfile.TemporaryDirectory() as tmp:
        blocks = make_chain(tmp, 3)
        fake = FakeWiring(delay=0.0, system=True)
        verifier, status = make_verifier(tmp, blocks, fake, parallel=lambda: 1)
        verifier.SYSTEM_FAILURE_LIMIT = 3
        events = []
        orig_event = lazy_verify.log.event
        lazy_verify.log.event = lambda message="", *a, **k: events.append(
            (str(message), k.get("event")))
        try:
            for _ in range(3):
                verifier._verify(2, blocks)
        finally:
            lazy_verify.log.event = orig_event
        check("after 3 system failures the block waits for a trusted claim",
              status.waiting_trust(2, "id2") is True
              and int((status.get(2) or {}).get("system_failures") or 0) == 3,
              status.get(2))
        check("the give-up is logged as verify.wait_trust",
              any(ev == "verify.wait_trust" and "trusted master" in msg
                  for msg, ev in events), events[-3:])
        calls_before = dict(fake.calls)
        status.mark(3, "id3", True, source="local")
        check("the lazy verifier does not claim a wait-for-trust block",
              verifier._claim(blocks) is None and fake.calls == calls_before,
              (fake.calls, calls_before))
        status.mark_trusted(2, "id2", source="trusted:10.0.0.5",
                            reason="cp2k claim of a trusted master")
        check("a trusted master's claim marks it verified and ends the wait",
              status.is_verified(2, "id2") is True
              and status.waiting_trust(2, "id2") is False
              and status.cp2k_verified(2, "id2") is False,
              status.get(2))

        st = dft_status.DftStatus(os.path.join(tmp, "w"))
        st.mark(1, "id1", True, source="local")
        for _ in range(3):
            st.mark_system_failure(2, "id2", "system: timeout 600 s", limit=3)
        pair = [{"seq": 1, "block_id": "id1"},
                {"seq": 2, "block_id": "id2"}]
        w = health.wait_trust_warning({"trusted_masters": []}, st, pair)
        check("a wait-for-trust block gives a red warning (no trusted masters called out)",
              w is not None and w.get("level") == "error"
              and "no trusted masters" in w["text"].lower()
              and w["vars"].get("seqs") == "2", w)
        w2 = health.wait_trust_warning({"trusted_masters": ["10.0.0.5"]},
                                       st, pair)
        check("with a trusted master configured the warning is shorter",
              w2 is not None and "no trusted masters" not in w2["text"].lower(),
              w2)
        low = memory.low_memory_warning(23, 600,
                                        capacity_probe=lambda: 8 * memory.GiB)
        check("a small node gets a low-RAM red warning",
              low is not None and low.get("id") == "low_memory"
              and low["vars"].get("n") == 23
              and low["vars"].get("have") == "8.0", low)
        fits = memory.low_memory_warning(23, 600,
                                         capacity_probe=lambda: 16 * memory.GiB)
        check("a node whose RAM fits needs no warning", fits is None, fits)
        pair_big = [{"seq": 1, "block_id": "id1", "n_atoms": 2},
                    {"seq": 2, "block_id": "id2", "n_atoms": 23}]
        ids = [x.get("id") for x in health.master_warnings(
            {"output_dir": tmp, "trusted_masters": ["10.0.0.5"],
             "cutoff": 600}, status=st, blocks=pair_big,
            capacity_probe=lambda: 8 * memory.GiB)]
        check("the master warnings list carries both kinds",
              ids == ["low_memory", "wait_trust"], ids)


def test_wait_trust_probe_and_env():
    """wait-for-trust is a pause: probe due or host change resumes CP2K."""
    print("--- 3g. wait-for-trust probes and resets when RAM/timeout changes")
    with tempfile.TemporaryDirectory() as tmp:
        blocks = make_chain(tmp, 3)
        fake = FakeWiring(delay=0.0, system=True)
        verifier, status = make_verifier(tmp, blocks, fake, parallel=lambda: 1)
        verifier.SYSTEM_FAILURE_LIMIT = 3
        verifier.WAIT_TRUST_PROBE_SEC = 1800
        verifier.WAIT_TRUST_PROBE_FRESH_SEC = 300
        verifier.WAIT_TRUST_PROBE_MAX_SEC = 6 * 3600
        ram = [8 * memory.GiB]
        verifier.cfg["capacity_probe"] = lambda: ram[0]
        status.mark(3, "id3", True, source="local")
        for _ in range(3):
            verifier._verify(2, blocks)
        rec = status.get(2) or {}
        check("wait-for-trust keeps a future probe time and the host env",
              status.waiting_trust(2, "id2") is True
              and float(rec.get("next_probe_at") or 0) > time.time()
              and (rec.get("fail_env") or {}).get("ram_bytes")
              == 8 * memory.GiB,
              rec)
        calls = fake.calls.get(2, 0)
        with verifier._state_lock:
            verifier._next_try[2] = time.time() + 60
        check("a paused block is not claimed before its probe",
              verifier._claim(blocks) is None
              and fake.calls.get(2, 0) == calls,
              (verifier._next_try, status.get(2)))
        # More RAM: the env fingerprint changes -> immediate local retry.
        ram[0] = 24 * memory.GiB
        got = verifier._claim(blocks)
        check("more RAM resets wait-for-trust and allows a local retry",
              got == 2 and status.waiting_trust(2, "id2") is False
              and (status.get(2) or {}).get("system_failures") is None,
              (got, status.get(2)))
        with verifier._state_lock:
            verifier._inflight.discard(2)
        # 3 failures again under the new env, then the probe becomes due.
        for _ in range(3):
            verifier._verify(2, blocks)
        with status.lock:
            status.blocks["2"]["next_probe_at"] = time.time() - 1
            status._save()
        with verifier._state_lock:
            verifier._next_try[2] = time.time() - 1
        got2 = verifier._claim(blocks)
        check("a due probe re-enables local CP2K after wait-for-trust",
              got2 == 2 and status.waiting_trust(2, "id2") is True,
              (got2, status.get(2)))
        with verifier._state_lock:
            verifier._inflight.discard(2)
        # A failed probe keeps the wait and doubles the next probe delay.
        old_due = float((status.get(2) or {}).get("next_probe_at") or 0)
        verifier._verify(2, blocks)
        rec3 = status.get(2) or {}
        check("a failed probe keeps wait-for-trust and backs off",
              status.waiting_trust(2, "id2") is True
              and int(rec3.get("system_failures") or 0) == 4
              and float(rec3.get("next_probe_at") or 0) > old_due,
              rec3)
        # A successful probe verifies the block and ends the wait.
        ok_fake = FakeWiring(delay=0.0)
        verifier.wiring = lambda: ok_fake
        verifier._verify(2, blocks)
        check("a successful probe verifies the block and ends the wait",
              status.is_verified(2, "id2") is True
              and status.waiting_trust(2, "id2") is False
              and ok_fake.calls.get(2, 0) == 1,
              (status.get(2), ok_fake.calls))


def test_limits():
    """0/None mean one run; a typo cannot spawn an army of threads."""
    print("--- 4. the limit is clamped")
    cfg = {"output_dir": "/tmp", "dft_status": None}
    one = lazy_verify.LazyVerifier(cfg, None, lambda: None, parallel=None)
    check("no setting means one run", one.limit() == 1, one.limit())
    zero = lazy_verify.LazyVerifier(cfg, None, lambda: None, parallel=lambda: 0)
    check("zero means one run", zero.limit() == 1, zero.limit())
    huge = lazy_verify.LazyVerifier(cfg, None, lambda: None,
                                    parallel=lambda: 10_000)
    cap = lazy_verify.LazyVerifier.MAX_POOL
    check("a typo is capped at MAX_POOL", huge.limit() == cap, huge.limit())


def main():
    """Run the checks; the exit code is the verdict."""
    test_pool()
    test_sequential()
    test_busy_is_not_a_verdict()
    test_system_failure_is_transient()
    test_full_verification_stops_the_counter()
    test_older_block_retried_after_backoff()
    test_fresh_tail_priority()
    test_system_failure_wait_trust()
    test_wait_trust_probe_and_env()
    test_limits()
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
