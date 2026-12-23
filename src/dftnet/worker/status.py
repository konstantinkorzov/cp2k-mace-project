"""The worker's own status file: which system this process computes NOW.

The worker is a client without a port: the panel cannot ask it directly, and a
master knows only that some session holds a task (it may also be behind NAT or
an admin token). So the worker writes one small JSON per process,
``logs/workers/status/<pid>.json``, and the panel reads it by pid - the same pid
it already shows on the worker card.

The file is a convenience, never consensus: the master's verification decides a
block. Everything here is best effort - a failed write must not stop a
calculation (a read-only logs/ directory is not a reason to lose a task), so the
failures go to the shared sink at debug level instead of raising.
"""

from __future__ import annotations

import json
import os
import time

from ..core import durable
from ..core import log as applog

STALE_SEC = 7 * 24 * 3600   # status files of pids that died long ago


def status_dir(project_root: str) -> str:
    """Directory of the status files (next to ``logs/workers/<id>.log``)."""
    return os.path.join(project_root, "logs", "workers", "status")


def reset_flag_path(project_root: str, pid: int | None = None) -> str:
    """File the panel writes to ask this worker to drop its current task."""
    return os.path.join(status_dir(project_root),
                        f"{int(pid if pid is not None else os.getpid())}.reset")


def _alive(pid: int) -> bool:
    """Is this pid still running (signal 0 probes existence)?"""
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True          # exists, just not ours to signal
    except OSError:
        return False
    return True


class WorkerStatus:
    """The status file of this process, written only on a state change."""

    data: dict

    def __init__(self, project_root: str, name: str = "") -> None:
        self.path = os.path.join(status_dir(project_root), f"{os.getpid()}.json")
        self.data = {"pid": os.getpid(), "name": name, "state": "starting"}
        self._prune(project_root)
        self.write()

    def update(self, **fields: object) -> None:
        """Merge fields (worker_id, address, ...) and write the file."""
        self.data.update(fields)
        self.write()

    def working(self, **fields: object) -> None:
        """A task was issued: remember the system and the task, state=working."""
        self.data.update(fields)
        self.data["state"] = "working"
        self.write()

    def idle(self) -> None:
        """No task now: keep the last element for the card, drop live fields.

        Called on every loop iteration; writing only on the transition keeps a
        polling worker from rewriting the file every few seconds.
        """
        if self.data.get("state") == "idle":
            return
        last = self.data.get("element")
        if last:
            self.data["last_element"] = last
            self.data["last_struct_id"] = self.data.get("struct_id")
        for key in ("element", "struct_id", "n_atoms", "dim", "master",
                    "potential"):
            self.data.pop(key, None)
        self.data["state"] = "idle"
        self.write()

    def clear(self) -> None:
        """The process is going away: remove the file (best effort)."""
        try:
            os.remove(self.path)
        except OSError as e:
            self._note(f"worker status was not removed: {e}", "clear")

    def write(self) -> None:
        """Write atomically (tmp + replace); a failure does not stop the task."""
        self.data["updated_at"] = time.time()
        tmp = self.path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False)
            durable.atomic_replace(tmp, self.path)
        except OSError as e:
            self._note(f"worker status was not written: {e}", "write")

    def _prune(self, project_root: str) -> None:
        """Delete status files of pids that have been gone for STALE_SEC."""
        where = status_dir(project_root)
        try:
            names = sorted(os.listdir(where))
        except OSError as e:
            self._note(f"worker status directory was not read: {e}", "prune")
            return
        cutoff = time.time() - STALE_SEC
        for name in names:
            if name.endswith(".json"):
                self._drop_stale(os.path.join(where, name), cutoff)

    def _drop_stale(self, path: str, cutoff: float) -> None:
        """Remove one status file when its pid is gone and the file is old."""
        try:
            old = os.path.getmtime(path) < cutoff
            pid = int(os.path.basename(path).split(".")[0])
        except (OSError, ValueError) as e:
            self._note(f"stale worker status was not checked: {e}", "prune", path)
            return
        if not old or _alive(pid):
            return
        try:
            os.remove(path)
        except OSError as e:
            self._note(f"stale worker status was not removed: {e}", "prune", path)

    def _note(self, message: str, event: str, path: str = "") -> None:
        """One debug line: the status file is a convenience, not a result."""
        applog.event(message, event=f"worker.status.{event}", level="debug",
                     path=path or self.path)
