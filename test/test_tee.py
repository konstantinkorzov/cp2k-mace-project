#!/usr/bin/env python3
"""Tee must flush the console stream, not only its own log file.

The panel shows a master's stdout file and reads it by offset. stdout is
block-buffered when it is a pipe or a file, so without an explicit flush the
"Master log" in the panel stayed frozen at the startup output while the master
issued tasks and accepted blocks (those lines only reached logs/master.log).

No CP2K, no network. Run: python3 test/test_tee.py
"""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from master.runtime import Tee  # noqa: E402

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


class Recording:
    """A console stream that counts flushes and keeps what it was given."""

    def __init__(self):
        self.text = ""
        self.flushes = 0

    def write(self, data):
        self.text += str(data)

    def flush(self):
        self.flushes += 1

    def isatty(self):
        return False


def main():
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "master.log")
        console = Recording()
        tee = Tee(path, console)

        tee.write("[Master] OK n3_t00001: frame accepted\n")

        check("the console got the line", console.text.endswith("frame accepted\n"), console.text)
        check("the console was flushed", console.flushes >= 1, str(console.flushes))
        with open(path, encoding="utf-8") as f:
            check("the log file got the line",
                  f.read() == "[Master] OK n3_t00001: frame accepted\n")

        tee.write("one more\n")
        check("every line flushes the console", console.flushes >= 2, str(console.flushes))
        check("flush() still works", callable(tee.flush))
        tee.flush()

    print()
    print(f"TOTAL: {TOTAL - FAILED}/{TOTAL} checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
