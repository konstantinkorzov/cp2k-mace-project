"""Verify the block chain of one element directory.

    python3 -m dftnet.chain results/Cu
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
    print(json.dumps(verify_chain(args.element_dir, element), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
