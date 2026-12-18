#!/usr/bin/env python3
"""Stale MPICH shared-memory segments must not fill /dev/shm.

CP2K is built against MPICH and leaves /dev/shm/mpich_shm_<pid_hex>_<rank>
(~1.1 MB) when a run is killed. Docker's default 64 MB fills after ~58 such
leftovers; then the next CP2K dies with SIGBUS (signal 7) in MPI_Init before
it reads its input. cleanup_stale_mpich_shm() removes the segment of a dead
PID and never touches a live CP2K/MPI process (several workers may share a
node).

No CP2K. Run: python3 test/test_shm_cleanup.py
"""

import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.worker import cp2k_run  # noqa: E402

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
    dead = 2147483647                       # no such process in /proc

    with tempfile.TemporaryDirectory() as d:
        def touch(name):
            with open(os.path.join(d, name), "wb") as f:
                f.write(b"x" * 16)

        print("--- 1. a dead PID's segments are removed, others are kept ---")
        touch(f"mpich_shm_{dead:x}_0")
        touch(f"mpich_shm_{dead:x}_1")
        touch("mpich_shm_notahash_0")
        touch("unrelated.bin")
        removed = cp2k_run.cleanup_stale_mpich_shm(d)
        left = sorted(os.listdir(d))
        check("two dead segments are removed", removed == 2, removed)
        check("only of the dead process", left == ["mpich_shm_notahash_0",
                                                    "unrelated.bin"], left)

        print("--- 2. a live CP2K/MPI process keeps its segment ---")
        live = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)", "cp2k"])
        real_alive = cp2k_run._cp2k_pid_alive

        def wait_cmdline(pid, marker=b"cp2k", timeout=5.0):
            """Wait for Popen's exec: until then /proc/<pid>/cmdline is the
            parent's command line and the live check would race (audit
            2026-12-19, A-11)."""
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    with open(f"/proc/{pid}/cmdline", "rb") as fh:
                        if marker in fh.read():
                            return True
                except OSError:
                    return False
                time.sleep(0.01)
            return False

        try:
            wait_cmdline(live.pid)
            check("the helper is seen as a CP2K process",
                  real_alive(live.pid))
            check("a dead PID is not alive",
                  real_alive(dead) is False)
            touch(f"mpich_shm_{live.pid:x}_0")
            touch(f"mpich_shm_{dead:x}_0")
            # Keep the cleanup test independent of other CP2K processes on
            # the host: the live pid is the one and only live CP2K here.
            cp2k_run._cp2k_pid_alive = lambda pid: pid == live.pid
            removed = cp2k_run.cleanup_stale_mpich_shm(d)
            check("only the stale segment is removed", removed == 1, removed)
            check("the live process segment is kept",
                  os.path.exists(os.path.join(d, f"mpich_shm_{live.pid:x}_0")))
        finally:
            live.terminate()
            live.wait(timeout=10)
            cp2k_run._cp2k_pid_alive = real_alive

        print("--- 3. after the process exits its segment is stale ---")
        saved_alive = cp2k_run._cp2k_pid_alive
        try:
            cp2k_run._cp2k_pid_alive = lambda _pid: False
            removed = cp2k_run.cleanup_stale_mpich_shm(d)
        finally:
            cp2k_run._cp2k_pid_alive = saved_alive
        check("the exited process segment is removed", removed == 1, removed)
        check("no stale mpich segments remain",
              not any(cp2k_run._MPICH_SHM_RE.match(n)
                      for n in os.listdir(d)), os.listdir(d))

        print("--- 4. a missing directory is harmless ---")
        check("a missing /dev/shm returns 0",
              cp2k_run.cleanup_stale_mpich_shm(
                  os.path.join(d, "does-not-exist")) == 0)

    print()
    print(f"TOTAL: {TOTAL - FAILED}/{TOTAL} checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
