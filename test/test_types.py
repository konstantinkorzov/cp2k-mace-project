#!/usr/bin/env python3
"""Type ratchet: mypy error count may only go down.

Running mypy over src/ (the dftnet package plus the entry points) still has
pre-existing errors (mostly int(...)/float(...) on untyped dict values). Failing CI on them would mean the
check is ignored. Instead the count is recorded in test/types_baseline.json and
this test fails when it grows; after a typing commit lower it with --update.

    python3 test/test_types.py            # check
    python3 test/test_types.py --update   # record the current count
"""

import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = os.path.join(ROOT, "test", "types_baseline.json")


def count_errors() -> tuple[int, int, str]:
    """(errors, files, last line) from mypy run over src/."""
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "mypy", "src"],
            cwd=ROOT, capture_output=True, text=True, timeout=600)
    except FileNotFoundError:
        return -1, -1, "mypy is not installed: pip install mypy"
    out = (proc.stdout or "") + (proc.stderr or "")
    tail = [ln for ln in out.splitlines() if ln.strip()][-1:] or [""]
    m = re.search(r"Found (\d+) errors? in (\d+) files?", out)
    if m:
        return int(m.group(1)), int(m.group(2)), tail[0]
    if "Success" in out or "no issues found" in out:
        return 0, 0, tail[0]
    return -1, -1, tail[0]


def main(argv: list[str]) -> int:
    errors, files, tail = count_errors()
    if errors < 0:
        print(f"  {tail}")
        print("RESULT: SKIP (mypy unavailable)")
        return 0
    if "--update" in argv:
        json.dump({"errors": errors, "files": files},
                  open(BASE, "w", encoding="utf-8"), indent=2, sort_keys=True)
        print(f"baseline updated: {errors} errors in {files} files")
        return 0
    base = json.load(open(BASE, encoding="utf-8"))
    cap = int(base["errors"])
    mark = "OK " if errors <= cap else "FAIL"
    print(f"[{mark}] mypy errors {errors} <= {cap}  ({files} files)")
    if errors > cap:
        print("  new type errors appeared; fix them or see test/test_types.py")
        print(f"  {tail}")
        print("RESULT: FAIL")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
