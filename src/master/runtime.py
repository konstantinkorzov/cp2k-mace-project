#!/usr/bin/env python3
"""
Process runtime helpers for the master: tee logging and status/pid files.

Kept free of global state: every path is a parameter, so the module can be
used by tests and by a second master in another results directory.
"""

import json
import os
import sys
import time

from i18n import tr


class Tee:
    """Writes to the original stream and to a log file at the same time."""

    def __init__(self, path: str, stream):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # Append, not truncate: the launcher writes a header with the command
        # line (the panel matches a role to its log by that line in the first
        # 4 KB), and a restart must not wipe it - the panel then showed an old
        # logs/processes/master-N.log instead of the live log.
        self.file = open(path, "a", encoding="utf-8", buffering=1)
        self.stream = stream

    def write(self, data):
        self.stream.write(data)
        # Flush the console as well. It is block-buffered when stdout is a
        # pipe/file, and the panel reads that file by offset: without this the
        # "Master log" stayed frozen at the startup output (~8 KiB) while the
        # master issued tasks and accepted blocks - the lines only reached
        # logs/master.log.
        self.stream.flush()
        self.file.write(data)
        self.file.flush()

    def flush(self):
        self.stream.flush()
        self.file.flush()

    def isatty(self):
        return getattr(self.stream, "isatty", lambda: False)()


_original_stdout = sys.stdout
_original_stderr = sys.stderr


def install_tee(log_file: str, results_root: str | None = None) -> None:
    """Redirect stdout/stderr to a log file (keeping the console)."""
    if results_root:
        os.makedirs(results_root, exist_ok=True)
    sys.stdout = Tee(log_file, _original_stdout)
    sys.stderr = Tee(log_file, _original_stderr)


def restore_std() -> None:
    sys.stdout = _original_stdout
    sys.stderr = _original_stderr


def write_status(status_file: str, state: str, exit_code=None, extra=None,
                 started_at: float | None = None) -> None:
    data = {
        "state": state,
        "pid": os.getpid(),
        "started_at": started_at if started_at is not None else time.time(),
        "updated_at": time.time(),
        "exit_code": exit_code,
    }
    if extra:
        data.update(extra)
    try:
        with open(status_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:  # noqa: BLE001
        print(f"[status] {tr('failed to write')} {status_file}: {e}")


def write_pid(pid_file: str) -> None:
    try:
        with open(pid_file, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception as e:  # noqa: BLE001
        print(f"[pid] {tr('failed to write')} {pid_file}: {e}")


def remove_pid(pid_file: str) -> None:
    try:
        if os.path.exists(pid_file):
            os.remove(pid_file)
    except Exception:  # noqa: BLE001
        pass
