#!/usr/bin/env python3
"""The password flag is refused by the entry points.

A wallet password on the command line is visible in `ps` and in
`/proc/<pid>/cmdline`, so `master/main.py` and `worker/template_worker.py` refuse it and
take `MASTER_PASSWORD`/`WORKER_PASSWORD` (env) or a prompt instead. `wallet.py`
does the same since it moved to files; `--password-stdin` and `--password-env`
stay.

No CP2K, no network. Run: python3 test/test_password_flag.py
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.core import cli  # noqa: E402

RESULTS = []


def check(name, ok, extra=""):
    RESULTS.append(bool(ok))
    print(f"[{'OK ' if ok else 'FAIL'}] {name} {extra}")


def _refused(argv, env_name="MASTER_PASSWORD"):
    try:
        cli.refuse_password_flag(env_name, argv)
    except SystemExit as e:
        return e.code == 2
    return False


def main():
    check("ordinary arguments pass", not _refused(["--port", "8000", "--wallet", "m"]))
    check("--password is refused", _refused(["--wallet", "m", "--password", "root"]))
    check("--password=... is refused", _refused(["--password=root"]))
    check("--password-stdin is not refused",
          not _refused(["--password-stdin"]))
    check("--password-env is not refused",
          not _refused(["--password-env", "WEBUI_WALLET_PASSWORD"]))
    code = 0
    try:
        cli.refuse_password_flag("WORKER_PASSWORD", ["--password", "x"])
    except SystemExit as e:
        code = e.code
    check("the exit code is 2", code == 2)
    passed = sum(RESULTS)
    print("\n" + "=" * 60)
    print(f"TOTAL: {passed}/{len(RESULTS)} checks passed")
    print("=" * 60)
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
