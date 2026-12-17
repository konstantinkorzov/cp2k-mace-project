#!/usr/bin/env python3
"""Durable atomic writes: atomic_replace fsyncs the file and the directory.

Run: python3 test/test_durable.py
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.core import durable  # noqa: E402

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
    tmp_dir = tempfile.mkdtemp(prefix="durable-")
    calls = {"n": 0}
    real_fsync = os.fsync

    def counting_fsync(fd):
        calls["n"] += 1
        return real_fsync(fd)

    try:
        src = os.path.join(tmp_dir, "block.zip.tmp")
        dst = os.path.join(tmp_dir, "block.zip")
        with open(src, "wb") as f:
            f.write(b"block bytes")
        os.fsync = counting_fsync
        durable.atomic_replace(src, dst)
        os.fsync = real_fsync
        with open(dst, "rb") as f:
            data = f.read()
        check("atomic_replace moves the content and removes the temp file",
              data == b"block bytes" and not os.path.exists(src), (data,))
        check("atomic_replace fsyncs the file and the directory",
              calls["n"] >= 2, calls["n"])

        # A missing temp file must fail loudly: the caller then keeps the old
        # target and does not report success.
        try:
            durable.atomic_replace(os.path.join(tmp_dir, "nope.tmp"),
                                   os.path.join(tmp_dir, "x.zip"))
            check("a missing temp file raises", False)
        except OSError:
            check("a missing temp file raises", True)
    finally:
        os.fsync = real_fsync
        shutil.rmtree(tmp_dir, ignore_errors=True)

    # The consensus-critical writes go through the durable helper.
    blocks_py = os.path.join(ROOT, "src", "dftnet", "chain", "blocks.py")
    with open(blocks_py, encoding="utf-8") as f:
        text = f.read()
    check("the block writer uses durable.atomic_replace",
          "durable.atomic_replace(" in text and "os.replace(" not in text)

    print()
    print(f"RESULT: {'PASS' if FAILED == 0 else 'FAIL'} ({TOTAL - FAILED}/{TOTAL})")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
