"""Filesystem layout of one chain (results/<element>)."""

import hashlib
import os
import time


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def now_iso() -> str:
    """ISO 8601 UTC: '2026-11-25T10:45:00Z' - parsed by JS/Python/C++ out of the box."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def blocks_dir(element_dir: str) -> str:
    return os.path.join(element_dir, "blocks")


def blobs_dir(element_dir: str) -> str:
    return os.path.join(element_dir, "blobs")


def blob_path(element_dir: str, rel: str) -> str:
    return os.path.join(element_dir, str(rel))
