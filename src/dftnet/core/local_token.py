#!/usr/bin/env python3
"""The local worker's identifying token: a secret of this machine, not of the wire.

The master recognises its own worker's request over loopback (queue priority
and the local verification hold). It does NOT skip CP2K: every result, local
or remote, is verified by the master's CP2K verifier. Loopback alone is not
enough when a same-host TCP forwarder without X-Forwarded-* headers (nginx
without proxy_set_header, socat, an SSH tunnel, --network host) passes an
external client: it would arrive from 127.0.0.1 too. The token file in
<results>/node/local_worker.token is readable only on this machine (0600); the
worker sends it in X-Local-Token, which a forwarder cannot invent. A missing or
wrong token simply means "remote": the result is still verified with CP2K.
"""

import hmac
import os
import re
import secrets
import stat
from pathlib import Path

HEADER = "x-local-token"
FILENAME = "local_worker.token"
TOKEN_HEX_BYTES = 32
_TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")


class LocalTokenError(RuntimeError):
    """The token file exists but is unusable (fail closed, never regenerate)."""


def token_path(results_root: str) -> str:
    """Where the local worker token lives beside the node identity."""
    return os.path.join(str(results_root), "node", FILENAME)


def _valid(token: str) -> bool:
    """Is this a 64-hex (32 byte) token?"""
    return isinstance(token, str) and bool(_TOKEN_RE.match(token))


def read_token(path: str) -> str:
    """The token already on disk; "" when missing or malformed (fail closed).

    Refuses symlinks and non-regular files (O_NOFOLLOW): a token planted as a
    link to another readable file must never become the shared secret.
    """
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return ""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return ""
        with os.fdopen(fd, encoding="utf-8") as f:
            token = f.read().strip()
    except (OSError, UnicodeError):
        return ""
    return token if _valid(token) else ""


def ensure_token(results_root: str) -> str:
    """The token of this results root, created once (0600, atomic).

    A malformed existing file is an error, not a reason to generate a new
    token: a silent regeneration would drop the local worker's trust without
    a trace (same rule as the node identity).
    """
    path = token_path(results_root)
    if os.path.lexists(path):
        # A symlink or a non-regular file is an error here, not something to
        # follow or replace.
        token = read_token(path)
        if not token:
            raise LocalTokenError(f"local worker token {path} is malformed")
        return token
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    token = secrets.token_hex(TOKEN_HEX_BYTES)
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(token + "\n")
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)       # atomic: fails if somebody got there first
        except FileExistsError:
            existing = read_token(path)
            if not existing:
                raise LocalTokenError(
                    f"local worker token {path} is malformed") from None
            token = existing
        except OSError:
            token = _exclusive_write(path, token)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return token


def _exclusive_write(path: str, token: str) -> str:
    """Fallback for filesystems without hard links: O_EXCL creation."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        existing = read_token(path)
        if not existing:
            raise LocalTokenError(
                f"local worker token {path} is malformed") from None
        return existing
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token + "\n")
        f.flush()
        os.fsync(f.fileno())
    return token


def token_ok(expected: str, provided: str) -> bool:
    """Constant-time check; an empty expected token trusts nobody."""
    if not _valid(str(expected or "")):
        return False
    given = str(provided or "").strip()
    if not _valid(given):
        return False
    return hmac.compare_digest(str(expected), given)
