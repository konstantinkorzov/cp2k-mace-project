#!/usr/bin/env python3
"""Wallet names are file names: dots-only names are refused (audit F-04).

"." and ".." matched the old regex (dots are allowed inside a name) and gave
`wallets/...wallet.json`. Nothing ever left the wallets/ directory - separators
were already forbidden - but the name confused listings and backups.

No CP2K, no network. Run: python3 test/test_wallet_name.py
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.wallet.file import WalletError, check_name  # noqa: E402

TOTAL = 0
FAILED = 0


def check(label, name, ok):
    global TOTAL, FAILED
    TOTAL += 1
    try:
        got = check_name(name)
    except WalletError:
        got = None
    if (got is not None) == ok:
        print(f"  PASS {label}: {name!r}")
    else:
        FAILED += 1
        print(f"  FAIL {label}: {name!r} -> {got!r}, expected "
              f"{'accepted' if ok else 'refused'}")


def main():
    for good in ("wallet", "a", "a.b", "w_1", "x-y", "master", "worker"):
        check("accepted", good, True)
    for bad in ("", ".", "..", "...", "a/b", "a b", "/etc/passwd", "a" * 65):
        check("refused", bad, False)

    print()
    print(f"TOTAL: {TOTAL - FAILED}/{TOTAL} checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
