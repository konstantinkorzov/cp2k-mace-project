"""One unfinished template job, persisted atomically across restarts.

A finished result already lives in the outbox; this store covers the long
part before that: the template the worker is computing right now. A stop of
the worker (crash, container restart, OOM) used to lose the offer and every
minute of CP2K spent on it - the restarted worker asked for a new draw. The
job file keeps the unsigned offer and the physics that came with it, so the
next process can ask the masters whether the offer is still relevant and
continue the same CP2K project from its own -RESTART.wfn.

Writes are atomic (tmp + durable replace): a reader never sees a half-written
job, and a broken file is reported and ignored (the worker asks for fresh
work instead of crashing on it).
"""

import copy
import json
import os
import threading
import time

from ..core import durable, log


class PendingJob:
    """Single-slot durable store of the template currently being computed."""

    SCHEMA = 1

    def __init__(self, path: str | None = None) -> None:
        """Attach the store to a file (memory only when path is None)."""
        self.path = str(path) if path else None
        self._lock = threading.Lock()
        self._item: dict | None = None
        self._load()

    def get(self) -> dict | None:
        """A copy of the saved job, or None when there is none."""
        with self._lock:
            return copy.deepcopy(self._item) if isinstance(self._item, dict) else None

    def save(self, *, template: dict, cfg: dict | None = None,
             master: str = "", worker_address: str = "") -> None:
        """Write the job of one template (replaces any older job)."""
        now = time.time()
        item = {
            "schema": self.SCHEMA,
            "template": template,
            "cfg": cfg if isinstance(cfg, dict) else None,
            "master": str(master or ""),
            "worker_address": str(worker_address or ""),
            "started_at": now,
            "updated_at": now,
        }
        with self._lock:
            self._item = item
            self._save()

    def update(self, **fields) -> None:
        """Change fields of a saved job (a no-op when there is none)."""
        with self._lock:
            if not isinstance(self._item, dict):
                return
            self._item.update(fields)
            self._item["updated_at"] = time.time()
            self._save()

    def clear(self) -> None:
        """Forget the job and remove its file."""
        with self._lock:
            self._item = None
            if not self.path or not os.path.exists(self.path):
                return
            try:
                os.remove(self.path)
            except OSError as e:
                log.event(f"[Worker] the saved job file is not removed: {e}",
                          event="template.job_clear_failed", level="warn",
                          path=self.path)

    def _save(self) -> None:
        """Write the job atomically; a failure is logged, not raised."""
        path = self.path
        if not path or not isinstance(self._item, dict):
            return
        tmp = path + ".tmp"
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._item, f, ensure_ascii=False,
                          separators=(",", ":"))
            durable.atomic_replace(tmp, path)
        except OSError as e:
            log.event(f"[Worker] the saved job is not written: {e}",
                      event="template.job_save_failed", level="error", path=path)

    def _load(self) -> None:
        """Read the job; a broken file is reported and starts empty."""
        path = self.path
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, ValueError) as e:
            log.event(f"[Worker] the saved job is unreadable, starting empty: {e}",
                      event="template.job_broken", level="error", path=path)
            return
        if not isinstance(payload, dict) or payload.get("schema") != self.SCHEMA:
            log.event("[Worker] the saved job has another schema, starting empty",
                      event="template.job_schema", level="warn", path=path)
            return
        template = payload.get("template")
        if not isinstance(template, dict) or not template.get("template_hash"):
            log.event("[Worker] the saved job carries no template, starting empty",
                      event="template.job_broken", level="warn", path=path)
            return
        self._item = payload
