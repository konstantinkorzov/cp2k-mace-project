#!/usr/bin/env python3
"""Node network identity: a key of its own, not a wallet key.

The transport key of a node (X25519) and the key that signs /secure/hello
(Ed25519) are generated once on first start and kept in
`<results>/node/<role>-<name>.json` (mode 0600). They are NOT derived from a
wallet seed:

  * a wallet is a separate entity and is assigned to a role freely - the
    master can be restarted with another wallet, the same wallet may be used by
    a master and a worker, and neither changes the node's network identity;
  * otherwise every wallet change would look like node substitution: the TOFU
    record in `results/*_trust.json` would refuse the master until it is
    removed by hand;
  * /secure/hello publishes the node key instead of the wallet public key, so a
    stranger probing the port learns nothing about the node's wallet.

Layering: transport sits below wallet (test/test_imports.py), so this module
must not import dftnet.wallet or dftnet.protocol.crypto.
"""

import hashlib
import json
import os
import re
import threading
from pathlib import Path

IDENTITY_VERSION = 1
SEED_BYTES = 32
ROLE_RE = re.compile(r"^[a-z]+$")
_CACHE: dict[str, bytes] = {}
_LOCK = threading.Lock()


class IdentityError(RuntimeError):
    """The identity file exists but is not usable (fail closed, no regen)."""


def path_for(results_root: str, role: str, name: str | None = None) -> str:
    """Where the node key of `role` (master / wallet / worker) lives.

    The master and the wallet are one per results root; workers are told apart
    by their name (the same label the panel and the logs use). The name is
    sanitised for the filesystem and suffixed with a hash, so two names that
    differ only in punctuation get different files.
    """
    role = str(role or "").strip().lower()
    if not ROLE_RE.match(role):
        raise IdentityError(f"bad node role: {role!r}")
    base = os.path.join(results_root, "node")
    if role == "master":
        return os.path.join(base, "master.json")
    if role == "wallet":
        return os.path.join(base, "wallet.json")
    label = str(name or role)
    slug = re.sub(r"[^A-Za-z0-9._-]", "_", label)[:40] or "node"
    tag = hashlib.sha256(label.encode("utf-8")).hexdigest()[:8]
    return os.path.join(base, f"{role}-{slug}-{tag}.json")


def _parse(path: str, data) -> bytes:
    if not isinstance(data, dict) or data.get("v") != IDENTITY_VERSION:
        raise IdentityError(f"node identity {path}: unsupported format")
    try:
        seed = bytes.fromhex(str(data.get("seed") or ""))
    except ValueError:
        raise IdentityError(f"node identity {path}: seed is not hex") from None
    if len(seed) != SEED_BYTES:
        raise IdentityError(f"node identity {path}: seed must be {SEED_BYTES} bytes")
    return seed


def load(path: str) -> bytes:
    """Read the key of an existing node (no creation)."""
    with open(path, "r", encoding="utf-8") as f:
        return _parse(path, json.load(f))


def load_or_create(path: str) -> bytes:
    """The node seed: the value already on disk, or a fresh one written once.

    The result is cached per path: one process keeps one key for its lifetime,
    so /secure/hello and the peer client never disagree after a filesystem
    hiccup. A malformed file is an error, not a reason to generate a new key -
    a silent regeneration would drop every TOFU record and look like an attack.
    """
    with _LOCK:
        seed = _CACHE.get(path)
        if seed is None:
            seed = _create_if_missing(path)
            _CACHE[path] = seed
        return seed


def _create_if_missing(path: str) -> bytes:
    if os.path.exists(path):
        return load(path)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    # A temporary name of this process, linked into place atomically: two
    # simultaneous starts must end up with one key, not with two.
    tmp = f"{path}.tmp{os.getpid()}"
    seed = os.urandom(SEED_BYTES)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"v": IDENTITY_VERSION, "seed": seed.hex()}, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)       # atomic: fails if somebody got there first
        except FileExistsError:
            seed = load(path)        # the other process won; use its key
        except OSError:
            seed = _exclusive_write(path, seed)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return seed


def _exclusive_write(path: str, seed: bytes) -> bytes:
    """Fallback for filesystems without hard links: O_EXCL creation."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return load(path)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"v": IDENTITY_VERSION, "seed": seed.hex()}, f, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    return seed
