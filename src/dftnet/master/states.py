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
