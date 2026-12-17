"""Content-addressed storage of state files (blobs/<sha256>.wfn).

The name and hash always refer to the uncompressed file; on disk the blob may be
gzip-compressed. A gzip bomb is rejected before unpacking.
"""

import gzip
import hashlib
import os
import shutil

from ..core import durable
from .paths import blob_path, blobs_dir, sha256_file


class BlobTooBig(ValueError):
    """The blob unpacks beyond the state limit (gzip bomb)."""


def store_blob(element_dir: str, wfn_path: str, compress: bool = True) -> tuple[str, str]:
    """
    Stores the state file in blobs/<sha256>.wfn (deduplicated by content).

    The name and `state_sha256` refer to the UNCOMPRESSED file: this way the hash
    can be checked by anyone who downloaded the blob. On disk the file may be
    gzip-compressed (magic 1f 8b) - compression is used only if it saves at least
    5%: a wfn is dense floats, the gain is small, and 3% is not worth the complexity.

    :return: (sha256 of the uncompressed file, path relative to the element directory)
    """
    sha = sha256_file(wfn_path)
    rel = f"blobs/{sha}.wfn"
    dst = os.path.join(blobs_dir(element_dir), f"{sha}.wfn")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.exists(dst):
        return sha, rel

    if compress:
        tmp = dst + f".{os.getpid()}.tmp"
        try:
            with open(wfn_path, "rb") as src, gzip.open(tmp, "wb", compresslevel=6) as out:
                shutil.copyfileobj(src, out, 1 << 20)
            raw_size = os.path.getsize(wfn_path)
            if os.path.getsize(tmp) < raw_size * 0.95:
                durable.atomic_replace(tmp, dst)
                return sha, rel
        except Exception:  # noqa: BLE001
            pass
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    # Copy via a temporary file + os.replace: a half-written blob under the sha256
    # name must not be shown as ready (audit 10, L1).
    tmp = dst + f".{os.getpid()}.tmp"
    try:
        shutil.copyfile(wfn_path, tmp)
        durable.atomic_replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return sha, rel


def _is_gzip(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(2) == b"\x1f\x8b"
    except OSError:
        return False


def gzip_isize(path: str) -> int | None:
    """Uncompressed size from the gzip ISIZE trailer (mod 2^32).

    Lets a bomb be rejected BEFORE unpacking: 64 MiB compressed can give tens of
    GiB, and then `blob_sha256`/`materialize_blob` would eat CPU and disk.
    """
    try:
        if os.path.getsize(path) < 18:
            return None
        with open(path, "rb") as f:
            f.seek(-4, os.SEEK_END)
            return int.from_bytes(f.read(4), "little")
    except OSError:
        return None


def _blob_size_guard(path: str, rel: str, max_bytes: int | None) -> None:
    if max_bytes is None or not _is_gzip(path):
        return
    hint = gzip_isize(path)
    if hint is not None and int(max_bytes) > 0 and hint > int(max_bytes):
        raise BlobTooBig(f"blob {rel} unpacks to {hint} bytes, "
                         f"while the state limit is {int(max_bytes)}")


def state_digest(path: str, max_bytes: int | None = None) -> str:
    """sha256 of the UNCOMPRESSED content of a state file (gzip aware).

    The blob name always refers to the unpacked file, while on disk it may be
    gzip-compressed (store_blob, 5 % threshold). A peer downloading a blob gets
    the file AS STORED, so it must hash the unpacked content with the same cap:
    hashing the raw bytes made every compressed blob look like a sha mismatch
    (found by the two-node run).

    max_bytes is the unpacking cap (usually `consensus.max_state_bytes(n)`):
    without it a peer blob could be a gzip bomb.
    """
    h = hashlib.sha256()
    opener = gzip.open if _is_gzip(path) else open
    total = 0
    with opener(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            total += len(chunk)
            if max_bytes is not None and total > int(max_bytes):
                raise BlobTooBig(f"state exceeds the limit "
                                 f"{int(max_bytes)} bytes while hashing")
            h.update(chunk)
    return h.hexdigest()


def blob_sha256(element_dir: str, rel: str, max_bytes: int | None = None) -> str:
    """sha256 of the UNCOMPRESSED blob content (streamed, not loaded into memory)."""
    path = blob_path(element_dir, rel)
    _blob_size_guard(path, rel, max_bytes)
    try:
        return state_digest(path, max_bytes)
    except BlobTooBig:
        raise BlobTooBig(f"blob {rel} exceeds the state limit "
                         f"{max_bytes} bytes while hashing") from None


def materialize_blob(element_dir: str, rel: str, dst_path: str,
                     max_bytes: int | None = None) -> str:
    """
    Unpacks the blob into a plain file `dst_path` (for CP2K, which needs the path
    to an uncompressed -RESTART.wfn). Returns dst_path.

    max_bytes is the unpacking cap: a partially written file is deleted, and the
    BlobTooBig exception means the blob is not ours.
    """
    src = blob_path(element_dir, rel)
    if not _is_gzip(src):
        return src
    _blob_size_guard(src, rel, max_bytes)
    total = 0
    try:
        with gzip.open(src, "rb") as fi, open(dst_path, "wb") as fo:
            for chunk in iter(lambda: fi.read(1 << 20), b""):
                total += len(chunk)
                if max_bytes is not None and total > int(max_bytes):
                    raise BlobTooBig(f"blob {rel} exceeds the state limit "
                                     f"{int(max_bytes)} bytes while unpacking")
                fo.write(chunk)
    except Exception:
        try:
            os.remove(dst_path)
        except OSError:
            pass
        raise
    return dst_path
