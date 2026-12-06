"""Chain identity: the system name and the forkid fixed by the first block.

A chain of Cu and another chain of Cu are two different chains. The name is not
an identity: it is a human label (it names the results directory and the header
field `system`), and every chain of the same element shares it. The identity is
the `block_id` of block 1 - the hash of the very block that defines the chain
(diameter, chemistry, nonce, time). Nothing is configured and nothing is
generated: two independently started chains differ because their block 1
differs.

Every transaction body carries that id as `forkid`, so a transfer signed on one
chain is invalid on another even when both compute Cu (audit 6e0b05f, M-01).
The genesis coinbase carries no forkid: block 1's own hash does not exist yet.
"""

import os
import re

from .paths import blocks_dir
from .queries import list_blocks
from .store import BLOCK_NAME_RE, read_header

FORKID_RE = re.compile(r"^[0-9a-f]{64}$")
FORKID_BYTES = 32

_CHAIN_NAMES: dict[str, str] = {}

# (path, mtime_ns, size) -> forkid of the first block
_CHAIN_IDS: dict[tuple, str | None] = {}


def is_forkid(value) -> bool:
    """Is it a well-formed forkid (64 lowercase hex)?"""
    return isinstance(value, str) and bool(FORKID_RE.match(value))


def forkid(element_dir: str) -> str | None:
    """Forkid of the chain: the `block_id` of block 1 (None - empty chain).

    The block that fixes the diameter, the chemistry profile and the build also
    defines the chain: its own hash is the forkid every transaction repeats. A
    block 1 without a well-formed `block_id` counts as "no identity".
    """
    blocks = list_blocks(element_dir)
    if not blocks:
        return None
    path = blocks[0]["path"]
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_mtime_ns, st.st_size)
    if key in _CHAIN_IDS:
        return _CHAIN_IDS[key]
    try:
        value = read_header(path).get("block_id")
    except Exception:  # noqa: BLE001 - a broken first block has no identity
        value = None
    value = value if is_forkid(value) else None
    _CHAIN_IDS[key] = value
    return value


def reset_chain_name(element_dir: str) -> None:
    """Forget the cached chain name (after clearing the directory)."""
    _CHAIN_NAMES.pop(os.path.abspath(str(element_dir)), None)


def chain_name(element_dir: str) -> str:
    """Chain name - the system fixed by the first block.

    One key store per node, so the address is one across all chains. The name is
    a label: since v18 it is NOT what binds a transaction to a chain (that is
    the `forkid`), but it still decides the header field `system`, the block file
    name and the results directory.

    The name is taken from the block file name (`NNNNNN_<system>_<n>.zip`), not
    from the directory: the directory is storage, while the system is written
    into the header and block_id. While the chain is empty - the directory name
    (for the master that is results/<system>). The result is cached: the chain
    system never changes.
    """
    key = os.path.abspath(str(element_dir))
    cached = _CHAIN_NAMES.get(key)
    if cached:
        return cached
    value = None
    try:
        with os.scandir(blocks_dir(str(element_dir))) as it:
            for entry in it:
                m = BLOCK_NAME_RE.match(entry.name)
                if m:
                    value = m.group(2)
                    break
    except OSError:
        pass
    if not value:
        # While the chain is empty the name is temporary: do NOT cache it, otherwise
        # the first block with another system would leave the directory name in cache forever.
        return os.path.basename(os.path.normpath(str(element_dir)))
    _CHAIN_NAMES[key] = value
    return value
