"""Blob lifecycle: which state files blocks reference, and the disk sweeper.

A state file is written to results/<system>/blobs/ before any block points at
it. Until a block references it, it is "pending": we wait pending_sec before
deleting, because a parallel sync may be about to reference it. Files nobody
ever referenced and that are older than orphan_sec are garbage from a rejected
block - without this sweep one peer burns the disk (audit 15, H-01).

The directory and the limits are passed on every call; the object only keeps
the bookkeeping (the very same set/dict objects are aliased in main.py).
"""

import os
import threading
import time

from ..core import log


class Blobs:
    """Used/pending bookkeeping plus the sweep."""

    def __init__(self) -> None:
        self.used: set = set()             # "blobs/<name>" referenced by a block
        self.pending: dict = {}            # "blobs/<name>" -> time delete was asked
        self.lock = threading.Lock()

    def mark_used(self, rel: str | None) -> None:
        """The block references the file: the GC must keep it."""
        if rel:
            with self.lock:
                self.used.add(str(rel))
                self.pending.pop(str(rel), None)

    def mark_unused(self, rel: str | None) -> None:
        """The block that referenced the file is gone (reorg)."""
        if rel:
            with self.lock:
                self.used.discard(str(rel))

    def schedule_delete(self, rel: str | None) -> None:
        """Do not delete at once: the block may have been written by a parallel
        sync (M-04), so we allow pending_sec and check `used` in the GC."""
        if rel:
            with self.lock:
                self.pending[str(rel)] = time.time()

    def gc(self, blobs_dir: str, max_bytes: int, pending_sec: float,
           orphan_sec: float) -> int:
        """Delete unreferenced blobs; returns how many files went away.

                pending_sec protects a file that a parallel sync is about to
                reference, orphan_sec the garbage of a rejected block.
                """
        now = time.time()
        with self.lock:
            used = set(self.used)
            pending = dict(self.pending)
        removed = 0
        total = 0
        try:
            names = os.listdir(blobs_dir)
        except OSError:
            return 0
        for name in names:
            p = os.path.join(blobs_dir, name)
            try:
                st = os.stat(p)
            except OSError:
                continue
            rel = f"blobs/{name}"
            total += st.st_size
            if rel in used:
                continue
            ts = pending.get(rel)
            if ts is not None:
                if now - ts < pending_sec:
                    continue
            elif now - st.st_mtime < orphan_sec:
                continue
            try:
                os.remove(p)
                removed += 1
                with self.lock:
                    self.pending.pop(rel, None)
            except OSError:
                pass
        if total > max_bytes:
            log.event(f"[Blobs] WARN {total // (1024 ** 2)} MB > "
                      f"{max_bytes // (1024 ** 2)} MB (used ones are not deleted)",
                      event="blobs.over_budget", level="warn",
                      bytes=total, limit=max_bytes)
        if removed:
            log.event(f"[Blobs] gc: removed unused states: {removed}",
                      event="blobs.gc", removed=removed)
        return removed

    def size(self, blobs_dir: str) -> int:
        """Total bytes of the blob directory."""
        total = 0
        try:
            with os.scandir(blobs_dir) as it:
                for e in it:
                    try:
                        total += e.stat().st_size
                    except OSError:
                        pass
        except OSError:
            return 0
        return total

    def gc_loop(self, dir_fn, max_bytes: int, pending_sec: float,
                orphan_sec: float, interval: float = 120.0) -> None:
        """Sweep every interval seconds (background thread)."""
        while True:
            time.sleep(interval)
            try:
                self.gc(dir_fn(), max_bytes, pending_sec, orphan_sec)
            except Exception as e:  # noqa: BLE001
                log.event(f"[Blobs] gc: {e}", event="blobs.gc_failed",
                          level="warn")


# The process-wide instance: one master, one blob bookkeeping. Tests and
# diagnostics reach it through app_blobs() instead of poking attributes of main.
_APP_BLOBS = Blobs()


def app_blobs() -> Blobs:
    """The single master blob bookkeeping (created on import of this module)."""
    return _APP_BLOBS
