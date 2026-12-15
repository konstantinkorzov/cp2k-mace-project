#!/usr/bin/env python3
"""The local DFT-verification status used by the two-phase sync.

No chain, no CP2K: the map, migration and head gate are pure file/local logic.
"""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master.dft_status import RECENT_WINDOW, DftStatus  # noqa: E402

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


def main():
    with tempfile.TemporaryDirectory() as d:
        blocks = [{"seq": 1, "block_id": "a" * 64},
                  {"seq": 2, "block_id": "b" * 64}]
        st = DftStatus(d)
        check("a missing status file means legacy/verified",
              st.is_verified(2, "b" * 64) is True)
        st.migrate(blocks)
        check("migration creates the status and keeps the chain verified",
              os.path.exists(os.path.join(d, "dft_status.json"))
              and st.is_verified(1, "a" * 64)
              and st.head_verified(blocks) is True)

        st.mark(2, "b" * 64, False, source="http://peer:8000")
        check("a structural block marks the head unverified",
              st.is_verified(2, "b" * 64) is False
              and st.head_verified(blocks) is False)
        check("the source is remembered for lazy verification",
              st.source(2) == "http://peer:8000")

        st2 = DftStatus(d)
        check("the status survives a restart",
              st2.is_verified(2, "b" * 64) is False
              and st2.source(2) == "http://peer:8000",
              st2.get(2))

        st.mark(2, "b" * 64, True, source="http://peer:8000")
        check("a verified head opens the task gate",
              st.head_verified(blocks) is True)

    print("--- the task gate requires the last 30 blocks ---")
    check("the window is 30", RECENT_WINDOW == 30, RECENT_WINDOW)
    with tempfile.TemporaryDirectory() as d:
        long_blocks = [{"seq": i, "block_id": f"{i:064x}"}
                       for i in range(1, 36)]
        st = DftStatus(d)
        for i in range(6, 36):       # floor = 35 - 30 + 1 = 6
            st.mark(i, f"{i:064x}", True)
        check("the last 30 verified blocks open the gate even when older ones are pending",
              st.window_verified(long_blocks) is True)
        st.mark(19, f"{19:064x}", False)
        check("one unverified block inside the window closes the gate",
              st.window_verified(long_blocks) is False)
        check("the single-head check alone still sees the verified head",
              st.head_verified(long_blocks) is True)
        st.mark(19, f"{19:064x}", True)
        check("the window reopens when the gap is verified",
              st.window_verified(long_blocks) is True)

    with tempfile.TemporaryDirectory() as d:
        short = [{"seq": i, "block_id": f"{i:064x}"}
                 for i in range(1, 11)]
        st = DftStatus(d)
        st.mark(1, f"{1:064x}", False)     # genesis is verified by the rule
        for i in range(2, 11):
            st.mark(i, f"{i:064x}", True)
        check("a chain shorter than 30 requires every block after genesis",
              st.window_verified(short) is True)
        st.mark(4, f"{4:064x}", False)
        check("a missing block inside a short chain closes the gate",
              st.window_verified(short) is False)

    print(f"\n{TOTAL - FAILED}/{TOTAL} passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
