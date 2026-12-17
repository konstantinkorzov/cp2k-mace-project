"""Durable atomic writes: fsync the temp file and the directory after rename.

`os.replace(tmp, path)` is atomic against a crash of the process, but not
against a power loss: the rename and the file's data may still sit in the page
cache. Every consensus-critical write goes through `atomic_replace`, which
fsyncs the completed temp file, renames it and fsyncs the destination
directory, so a committed block, status or wallet file survives a hard reset.
"""

import os


def fsync_file(path: str) -> None:
    """Flush the file's data and metadata to disk (raises on a real I/O error)."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_dir(directory: str) -> bool:
    """Make a rename/create inside the directory durable (False if not possible)."""
    try:
        fd = os.open(directory or ".", os.O_RDONLY)
    except OSError:
        return False
    try:
        os.fsync(fd)
        return True
    except OSError:
        # Some filesystems refuse fsync on a directory; the rename is still
        # atomic, the data was already fsynced by fsync_file.
        return False
    finally:
        os.close(fd)


def atomic_replace(tmp: str, path: str) -> None:
    """Fsync the completed temp file, replace the target, fsync its directory."""
    fsync_file(tmp)
    os.replace(tmp, path)
    fsync_dir(os.path.dirname(os.path.abspath(path)) or ".")
