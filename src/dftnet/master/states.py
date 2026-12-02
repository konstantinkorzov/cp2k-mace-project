"""Uploaded state files: where they live and the inline base64 fallback.

A worker uploads the state file as a stream to /submit-state; the block builder
reads it back by its sha256. The legacy JSON path (wfn_b64) is still accepted
with a hard cap, because one large body costs the master several times the
state size (the string plus the decoded bytes).

The chain directory and the size limits are passed on every call.
"""

import base64
import hashlib
import os
import re
import time

from ..core import log


class UploadTooLarge(Exception):
    """The body exceeded the limit (state size or the quota remainder)."""

    def __init__(self, limit: int) -> None:
        self.limit = int(limit)
        super().__init__(f"limit {limit} bytes")


class UploadEmpty(Exception):
    """The worker sent no bytes at all."""


async def stream_to_incoming(chunks, incoming_dir: str, *,
                             limit: int) -> tuple[str, int]:
    """Write an uploaded state into incoming/ and return (sha256, size).

    The body is never held in memory: chunks go to a .part file, the hash is
    computed while writing, and the file gets its sha256 name only after the size
    is known to be within the limit. Any failure removes the .part file, so a
    refused upload costs no disk.
    """
    tmp = os.path.join(incoming_dir, f"{os.urandom(8).hex()}.part")
    h = hashlib.sha256()
    total = 0
    try:
        with open(tmp, "wb") as f:
            async for chunk in chunks:
                total += len(chunk)
                if total > limit:
                    raise UploadTooLarge(limit)
                h.update(chunk)
                f.write(chunk)
        if total == 0:
            raise UploadEmpty()
        sha = h.hexdigest()
        os.replace(tmp, os.path.join(incoming_dir, f"{sha}.wfn"))
        return sha, total
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

SHA_RE = re.compile(r"[0-9a-f]{64}")


def incoming_dir(chain_dir: str) -> str:
    """Directory of streamed uploads (created on demand)."""
    d = os.path.join(chain_dir, "incoming")
    os.makedirs(d, exist_ok=True)
    return d


def incoming_path(chain_dir: str, sha) -> str | None:
    """Path to a state uploaded via POST /submit-state (by sha256), if present."""
    sha = str(sha or "").strip().lower()
    if not SHA_RE.fullmatch(sha):
        return None
    path = os.path.join(incoming_dir(chain_dir), f"{sha}.wfn")
    return path if os.path.exists(path) else None


def decode_wfn_b64(payload: dict, max_bytes: int) -> bytes | None:
    """Decode the submitted state from the payload (legacy inline path)."""
    raw = payload.get("wfn_b64")
    if not raw or not isinstance(raw, str):
        return None
    if len(raw) > (max_bytes * 4) // 3 + 1024:
        log.event(f"[Master] ! wfn_b64 {len(raw)} chars > limit "
                  f"{max_bytes} bytes - /submit-state is required",
                  event="state.inline_too_large", level="warn", size=len(raw))
        return None
    try:
        data = base64.b64decode(raw, validate=False)
    except Exception:  # noqa: BLE001
        return None
    if len(data) > max_bytes:
        log.event(f"[Master] ! wfn_b64 {len(data)} bytes > limit "
                  f"{max_bytes} - /submit-state is required",
                  event="state.inline_too_large", level="warn", size=len(data))
        return None
    return data


def trim_incoming(cfg: dict, *, max_bytes: int, min_age: float,
                  now: float | None = None) -> int:
    """Delete OLD uploads until incoming/ fits max_bytes; returns how many went.

    Files younger than `min_age` are not touched: a state upload and
    submit-result are minutes apart, and evicting a fresh file breaks honest
    acceptance (audit 8, M3). Above the emergency threshold the disk wins and
    the oldest files go even if fresh (audit 10, M4).

    Args:
        cfg: the master config (chain directory).
        max_bytes: the directory limit for incoming/.
        min_age: seconds a file must live before it may be evicted.
        now: clock override for tests.
    """
    d = incoming_dir(cfg["output_dir"])
    now = time.time() if now is None else now
    files = []
    for name in os.listdir(d):
        p = os.path.join(d, name)
        try:
            mtime = os.path.getmtime(p)
            files.append((mtime, os.path.getsize(p), p))
        except OSError:
            pass
    total = sum(size for _m, size, _p in files)
    removed = 0
    for mtime, size, p in sorted(files):
        if total <= max_bytes:
            break
        if now - mtime < min_age:
            continue
        try:
            os.remove(p)
            total -= size
            removed += 1
        except OSError:
            pass
    if total > max_bytes:
        # Emergency mode: fresh files are not touched up to 2x the limit
        # (protection of honest acceptance); above that the disk wins and the
        # oldest go (audit 10, M4). The threshold is twice the limit, but not
        # closer than a gigabyte to it: with test/tiny limits "twice" would
        # mean deleting fresh files almost immediately (audit 8 test).
        hard = max(2 * max_bytes, max_bytes + 1024 ** 3)
        if total > hard:
            for mtime, size, p in sorted(files):
                if total <= max_bytes:
                    break
                if not os.path.exists(p):
                    continue
                try:
                    os.remove(p)
                    total -= size
                    removed += 1
                except OSError:
                    pass
            log.event(f"[Master] WARN incoming: emergency limit exceeded "
                      f"{hard // (1024 * 1024)} MB - evicted the oldest "
                      f"uploads (fresh ones too)",
                      event="incoming.emergency_evict", level="warn",
                      bytes=total, limit=max_bytes)
        if total > max_bytes:
            log.event(f"[Master] WARN incoming: {total // (1024 * 1024)} MB > limit "
                      f"{max_bytes // (1024 * 1024)} MB, but all files are fresh - "
                      f"not evicting",
                      event="incoming.over_limit", level="warn",
                      bytes=total, limit=max_bytes)
    return removed


def sweep_incoming(cfg: dict, *, max_age_sec: int, now: float | None = None) -> int:
    """Remove abandoned uploads older than max_age_sec; returns how many."""
    d = incoming_dir(cfg["output_dir"])
    now = time.time() if now is None else now
    removed = 0
    for name in os.listdir(d):
        p = os.path.join(d, name)
        try:
            if now - os.path.getmtime(p) > max_age_sec:
                os.remove(p)
                removed += 1
        except OSError:
            pass
    return removed
