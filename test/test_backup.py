#!/usr/bin/env python3
"""Backup script: archive contents, checksum, permissions and temp excludes.

Run: python3 test/test_backup.py
"""

import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "backup.sh")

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
    tmp = tempfile.mkdtemp(prefix="backup-test-")
    try:
        os.makedirs(os.path.join(tmp, "scripts"))
        shutil.copy2(SCRIPT, os.path.join(tmp, "scripts", "backup.sh"))
        os.makedirs(os.path.join(tmp, "src"))
        os.makedirs(os.path.join(tmp, "results", "Cu", "blocks"))
        os.makedirs(os.path.join(tmp, "results", "node"))
        with open(os.path.join(tmp, "src", "config.json"), "w") as f:
            f.write('{"system": {"name": "Cu"}}\n')
        with open(os.path.join(tmp, "src", "worker.json"), "w") as f:
            f.write("{}\n")
        with open(os.path.join(tmp, "results", "Cu", "blocks",
                               "000001_Cu_2.zip"), "wb") as f:
            f.write(b"PK\x05\x06" + b"\0" * 18)
        with open(os.path.join(tmp, "results", "node", "master-a.json"),
                  "w") as f:
            f.write('{"key": "x"}\n')
        with open(os.path.join(tmp, "results", "Cu", "partial.tmp"),
                  "w") as f:
            f.write("temp")
        out = os.path.join(tmp, "backups")
        proc = subprocess.run(
            ["bash", os.path.join(tmp, "scripts", "backup.sh"),
             "--out", out], capture_output=True, text=True, timeout=60)
        check("backup.sh exits 0", proc.returncode == 0, proc.stderr)
        archives = [n for n in os.listdir(out) if n.endswith(".tar.gz")]
        check("one archive is written", len(archives) == 1, archives)
        if len(archives) == 1:
            archive = os.path.join(out, archives[0])
            with tarfile.open(archive, "r:gz") as tar:
                names = tar.getnames()
            check("archive has the chain, node key, configs and results",
                  "results/Cu/blocks/000001_Cu_2.zip" in names
                  and "results/node/master-a.json" in names
                  and "src/config.json" in names
                  and "src/worker.json" in names, names)
            check("archive skips *.tmp files",
                  not any(n.endswith(".tmp") for n in names), names)
            mode = stat.S_IMODE(os.stat(archive).st_mode)
            check("archive is private (0600)", mode == 0o600, oct(mode))
            sha_file = archive + ".sha256"
            ok_sha = False
            if os.path.exists(sha_file):
                with open(sha_file, encoding="utf-8") as f:
                    want = f.read().split()[0]
                with open(archive, "rb") as f:
                    got = hashlib.sha256(f.read()).hexdigest()
                ok_sha = want == got
            check("sha256 file matches the archive", ok_sha,
                  archive + ".sha256")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print()
    print(f"RESULT: {'PASS' if FAILED == 0 else 'FAIL'} ({TOTAL - FAILED}/{TOTAL})")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
