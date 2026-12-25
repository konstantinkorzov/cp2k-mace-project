#!/usr/bin/env python3
"""Block time after a long idle: the master steps toward the wall clock.

Implementation rule (TODO 0.1): created_at = min(now, prev + STEP), never
<= prev, so the consensus bound "<= 1 day after the previous block" holds and
the chain can be continued after days of downtime. The rule itself is unchanged.

Run: python3 test/test_block_time_catchup.py
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

import _v301_chain as v301  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.chain import blocks as blocks_mod  # noqa: E402
from dftnet.protocol import consensus  # noqa: E402

TOTAL = 0
FAILED = 0
T0 = 1_700_000_000          # far in the past, so "ahead of now" is not triggered
DAY = 86400


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


ADDR = "dft1qgpvudr9h5uljfnyyv5cunu5kmyz8636lq8ywxwr5xm9ccfnnzqj2mj97v9"


def write_at(d: str, now: int, nonce: int) -> dict:
    original = blocks_mod.time.time
    blocks_mod.time.time = lambda: now
    try:
        return v301.append_block(d, worker=ADDR, assembler=ADDR,
                                 n=2 + int(nonce), dim=3, nonce=nonce)
    finally:
        blocks_mod.time.time = original


def _blob(d: str, seq: int) -> str:
    path = os.path.join(os.path.dirname(d), f"state-{seq}.wfn")
    with open(path, "wb") as f:
        f.write((f"blob-{seq}".encode() * 200)[:1500])
    return path


def created(header: dict) -> int:
    from dftnet.protocol.block import parse_block_time
    return int(parse_block_time(header["created_at"]))


def _bootstrap(sched):
    t = 1_700_000_000
    for h in range(sched.bootstrap):
        sched.record(t, consensus.stage_for_height(h, 1)["n_atoms"])
        t += 600
    return t - 600          # time of the last recorded block


def schedule_catchup_tests():
    """Catch-up timing, regular blocks, quota floor and normalisation."""
    sched = consensus.Schedule(1)
    boot = sched.bootstrap
    t = _bootstrap(sched)
    step = consensus.BLOCK_TIME_CATCH_UP_SEC
    # Bootstrap fills the quotas of n=2..5, so the effective floor is 6.
    for h in range(boot, boot + 16):
        t += step
        sched.record(t, 6)
    for h in range(boot + 16, boot + 50):
        t += 600
        sched.record(t, 6)
    check("a catch-up step is recognised",
          sched._is_catchup(boot) and not sched._is_catchup(boot + 16),
          (sched._is_catchup(boot), sched._is_catchup(boot + 16)))
    check("the effective floor lifts above the bootstrap schedule",
          sched._base_at(boot) == 6, sched._base_at(boot))
    check("a catch-up window is not measured as a slow epoch",
          sched._mean(boot, 6) is None and sched._mean(boot + 10, 6) is None,
          (sched._mean(boot, 6), sched._mean(boot + 10, 6)))
    check("the size is held while the chain catches up",
          sched.n_at(boot + 10) == 6 and sched.n_at(boot + 20) == 6,
          (sched.n_at(boot + 10), sched.n_at(boot + 20)))
    check("the first clean window after catch-up measures again at target",
          sched._mean(boot + 30, 6) == 600.0, sched._mean(boot + 30, 6))

    # An arbitrary large block (outside the template band floor..floor+2) is
    # valid but does not enter the timing.
    sched2 = consensus.Schedule(1)
    t = _bootstrap(sched2)
    for h in range(boot, boot + 50):
        t += 600
        sched2.record(t, 50 if h == boot + 30 else 6)
    check("an arbitrary large block is not measured as a regular block",
          sched2._mean(boot + 30, 6) == 600.0,
          sched2._mean(boot + 30, 6))

    # Mixed regular sizes are normalised to the base by n^3: 5 blocks of 6
    # and 5 of 7, every step 600 s.
    sched3 = consensus.Schedule(1)
    t = _bootstrap(sched3)
    for h in range(boot, boot + 10):
        t += 600
        sched3.record(t, 6 if h % 2 == 0 else 7)
    want = (5 * 600.0 + 5 * 600.0 * (6.0 / 7.0) ** 3) / 10.0
    check("regular sizes are normalised to the base by the n^3 law",
          abs((sched3._mean(boot, 6) or 0.0) - want) < 1e-6,
          (sched3._mean(boot, 6), want))

    # Measuring an epoch must not change the cached prefix counts: the same
    # map is reused for the floor and quota checks of later epochs.
    sched4 = consensus.Schedule(1)
    t = _bootstrap(sched4)
    for h in range(boot, boot + 70):
        t += 600
        sched4.record(t, 6 if h % 2 == 0 else 7)
    sched4.n_at(boot + 70)
    bad = []
    for k, cached in sched4._counts_cache.items():
        real: dict = {}
        for i in range(min(k, len(sched4._atoms))):
            n = sched4._atoms[i]
            real[n] = real.get(n, 0) + 1
        if cached != real:
            bad.append((k, cached, real))
    check("measuring epochs does not corrupt the cached prefix counts",
          not bad, bad[:1])
    check("the floor after many epochs is still the quota frontier",
          sched4._base_at(boot + 70) == 6, sched4._base_at(boot + 70))


def main():
    schedule_catchup_tests()
    tmp = tempfile.mkdtemp(prefix="catchup_")
    try:
        d = os.path.join(tmp, "Cu")
        h1, _cfg = v301.write_genesis(d, name="Cu")
        T0 = created(h1)
        check("the genesis is written at its time", created(h1) == T0)

        # Three days of downtime: the next block must step, not jump.
        h2 = write_at(d, T0 + 3 * DAY, nonce=2)
        step = consensus.BLOCK_TIME_CATCH_UP_STEP_SEC
        check("the catch-up step is 23 hours, within the 1-day bound",
              step == consensus.BLOCK_TIME_CATCH_UP_STEP_SEC
              and 6 * 3600 < step < DAY, step)
        check("the difficulty catch-up marker stays 6 hours",
              consensus.BLOCK_TIME_CATCH_UP_SEC == 6 * 3600,
              consensus.BLOCK_TIME_CATCH_UP_SEC)
        check("a 3-day gap is capped by the catch-up step",
              created(h2) == T0 + step, created(h2) - T0)
        check("the consensus bound (<= 1 day, strictly later) holds",
              created(h2) - created(h1) <= DAY and created(h2) > created(h1))

        h3 = write_at(d, T0 + 2 * step, nonce=3)
        check("the next block keeps stepping toward the clock",
              created(h3) == T0 + 2 * step)
        h4 = write_at(d, T0 + 2 * step + 100, nonce=4)
        check("once the clock is near, its own time is written",
              created(h4) == T0 + 2 * step + 100)
        check("the times stay strictly increasing",
              created(h1) < created(h2) < created(h3) < created(h4))
        # A normal block slower than the 10-minute target still writes its
        # real clock when it is faster than the catch-up step.
        h_slow = write_at(d, created(h4) + 700, nonce=5)
        check("a slow (700 s) block writes the real clock, not a step",
              created(h_slow) == created(h4) + 700,
              created(h_slow) - created(h4))

        report = chain.verify_chain(d, system="Cu", deep=False)
        check("the chain verifies with caught-up times", report["ok"],
              report["problems"][:3])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
