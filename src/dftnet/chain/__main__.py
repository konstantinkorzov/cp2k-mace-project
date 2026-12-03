"""Verify the block chain of one element directory.

    python3 -m dftnet.chain results/Cu

Exit code 0 when the chain is intact, 1 when it is not: the tool is meant to be
used from a script or a CI step, not only read by eye. The report is JSON, so
`used_blobs` (a set) is printed as a sorted list - it used to raise
`TypeError: Object of type set is not JSON serializable` on every call.
"""

import argparse
import json
import os

from . import verify_chain


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Verify the block chain of an element")
    ap.add_argument("element_dir", help="element directory, e.g. results/Cu")
    args = ap.parse_args(argv)
    element = os.path.basename(os.path.normpath(args.element_dir))
    result = verify_chain(args.element_dir, element)
    report = dict(result)
    report["used_blobs"] = sorted(result.get("used_blobs") or ())
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
