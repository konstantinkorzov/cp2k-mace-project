"""Blob lifecycle: which state files blocks reference, and the disk sweeper.

A state file is written to results/<system>/blobs/ before any block points at
it. Until a block references it, it is "pending": we wait pending_sec before
deleting, because a parallel sync may be about to reference it. Files nobody
ever referenced and that are older than orphan_sec are garbage from a rejected
block - without this sweep one peer burns the disk (audit 15, H-01).

A push keeps its state in a private temp file and publishes it only after the
block is accepted, so a refused push leaves nothing for this sweep (audit
2026-12-09, H-02).

The directory and the limits are passed on every call; the object only keeps
the bookkeeping (the very same set/dict objects are aliased in main.py).
"""

import os
import re
import threading
import time

import requests

from .. import chain
from ..core import durable, log, netpolicy
from ..protocol import consensus


class Blobs:
    """Used/pending bookkeeping plus the sweep.

    A state file can be referenced by more than one owner: the active chain
    and a saved rollback branch (or another reference). `used` is the union;
    `_owners` maps a path to its owners so that releasing one owner (e.g. the
    rollback backup is cleared) never unpins a file the active chain still
    needs. `mark_unused(rel)` without an owner releases the chain owner.
    """

    def __init__(self) -> None:
        self.used: set = set()             # "blobs/<name>" referenced by a block
        self._owners: dict[str, set[str]] = {}   # rel -> set of owner tags
        self.pending: dict = {}            # "blobs/<name>" -> time delete was asked
        self.lock = threading.Lock()

    def mark_used(self, rel: str | None, owner: str = "chain") -> None:
        """The owner references the file: the GC must keep it."""
        if rel:
            key = str(rel)
            tag = str(owner or "chain")
            with self.lock:
                self._owners.setdefault(key, set()).add(tag)
                self.used.add(key)
                self.pending.pop(key, None)

    def mark_unused(self, rel: str | None, owner: str = "chain") -> None:
        """The owner no longer references the file (reorg, cleared backup).

        The file stays used while another owner still references it.
        """
        if rel:
            key = str(rel)
            tag = str(owner or "chain")
            with self.lock:
                owners = self._owners.get(key)
                if owners is not None:
                    owners.discard(tag)
                    if not owners:
                        self._owners.pop(key, None)
                        self.used.discard(key)
                elif key in self.used:
                    # A path inserted directly into `used` (old callers/tests)
                    # has no owner record: releasing it drops the mark.
                    self.used.discard(key)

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
                    self._owners.pop(rel, None)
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


def missing_used(blobs: "Blobs", blobs_dir: str) -> int:
    """Referenced state files not on disk ("blocks without a blob").

    `blobs.used` is the set of state paths the local chain references; a block
    synced structurally (or a blob pruned on another node) leaves the path in
    the set without the file. The lazy verifier re-downloads and re-verifies
    such blocks; this counter is the monitoring signal for it.
    """
    with blobs.lock:
        used = list(blobs.used)
    missing = 0
    for rel in used:
        name = os.path.basename(str(rel))
        if not name or not os.path.exists(os.path.join(blobs_dir, name)):
            missing += 1
    return missing


def fetch_blob(blobs: "Blobs", peer: str, sha: str, n_atoms: int | None = None, *,
               cfg: dict, max_bytes: int) -> str | None:
    """Download a state file from `peer`, or ask another configured peer.

    A peer that synced a block structurally may no longer have its state file
    (pruned, or not replicated yet): `/chain/blob/<sha>` answers 404 ("I do
    not have blob X") and the next configured peer is asked. Every candidate
    still has its stream checked against the sha256, so a lying peer cannot
    plant another state; the path or None is returned.
    """
    tried: list[str] = []
    candidates = [peer, *(cfg.get("peers") or [])]
    for candidate in candidates:
        p = str(candidate or "").strip().rstrip("/")
        if not p or p in tried:
            continue
        tried.append(p)
        path = _fetch_from(blobs, p, sha, n_atoms, cfg=cfg, max_bytes=max_bytes)
        if path is not None:
            return path
    return None


def _fetch_from(blobs: "Blobs", peer: str, sha: str, n_atoms: int | None, *,
                cfg: dict, max_bytes: int) -> str | None:
    """Download a state file as a STREAM into blobs/<sha>.wfn; its path or None.

    The blob is never collected in memory whole: on a 500-atom cluster that is
    0.6 GB per acceptance (`.part` + rename, as for a block). `sha` must be 64
    hex - the file name is built from it, otherwise "../../x" would write
    outside the element directory. Redirects are refused: otherwise a peer
    redirects the node to any internal address, the response lands in blobs/
    and is served outside via /chain/blob (audit-19, H-01).
    """
    if not re.fullmatch(r"[0-9a-f]{64}", str(sha or "")):
        return None
    # A worker/peer supplies the address, the request is made by us: the name
    # may resolve to link-local/metadata (audit 2026-12-05, F-08).
    if not netpolicy.fetch_allowed(str(peer)):
        return None
    limit = consensus.max_state_bytes(n_atoms or 2)
    # Hard directory quota: when it runs out an honest block will be rejected,
    # but the disk is not burned - the GC frees unreferenced blobs (audit-16, L-04).
    used_bytes = blobs.size(chain.blobs_dir(cfg["output_dir"]))
    if used_bytes >= max_bytes:
        log.event(f"[Blobs] budget {max_bytes // (1024**2)} MB exhausted - "
                  f"not downloading the blob",
                  event="blobs.budget_exhausted", level="warn")
        return None
    dst = os.path.join(chain.blobs_dir(cfg["output_dir"]), f"{sha}.wfn")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    part = dst + ".part"
    try:
        element = str(cfg.get("element") or "")
        params = {"element": element} if element else None
        with requests.get(f"{peer}/chain/blob/{sha}", timeout=120, stream=True,
                          allow_redirects=False, params=params) as r:
            if r.status_code != 200:
                return None
            declared = r.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > limit:
                return None
            total = 0
            with open(part, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    total += len(chunk)
                    if total > limit:
                        raise ValueError("blob is larger than the limit")
                    f.write(chunk)
        # Publish after the check; the blob is served AS STORED (gzip): hash unpacked.
        if chain.state_digest(part, limit) != sha:
            raise ValueError("downloaded state sha256 does not match")
        durable.atomic_replace(part, dst)
        return dst
    except Exception:  # noqa: BLE001
        try:
            if os.path.exists(part):
                os.remove(part)
        except OSError:
            pass
        return None
