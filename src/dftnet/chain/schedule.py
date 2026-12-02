"""Block times and the v17 atom-count schedule, read from the accepted chain.

The schedule is a pure function of the chain: every accepted block's time and
size. This module turns the chain on disk into the inputs of
`consensus.Schedule`, so the master issuing a task, a peer accepting a foreign
block and `verify_chain` all reach the same expected size from the same files.

Only header.json is read (no dft.json, no transactions): a block's time and
n_atoms are in the header, and the schedule needs them per height. Times are
cached by block_id, so a new block costs one header read and the rest of the
chain is not touched again.
"""

import os
import threading

from ..protocol import consensus
from ..protocol.block import parse_block_time
from . import index as chain_index
from .store import read_header

__all__ = ["block_times", "expected_n_at", "time_window_before"]

_LOCK = threading.Lock()
# (name, block_id) -> (created_at_sec, n_atoms). A rewritten block gets a new
# block_id (created_at is in it), so the key is enough to notice the change.
_TIMES: dict[str, dict[tuple[str, str], tuple[int, int]]] = {}


def block_times(element_dir) -> list[tuple[int, int]]:
    """(created_at_sec, n_atoms) for every accepted block, oldest first.

    An unreadable header gives time 0: such a chain is broken, and `verify_chain`
    reports the block itself; the schedule must not raise in the hot path.
    """
    blocks = chain_index.list_blocks(str(element_dir))
    key = os.path.abspath(str(element_dir))
    with _LOCK:
        cache = _TIMES.setdefault(key, {})
    out: list[tuple[int, int]] = []
    for b in blocks:
        ckey = (b["name"], str(b.get("block_id") or ""))
        rec = cache.get(ckey)
        if rec is None:
            try:
                header = read_header(b["path"])
            except Exception:  # noqa: BLE001
                header = {}
            created = parse_block_time(header.get("created_at"))
            rec = (int(created) if created is not None else 0,
                   int(b["n_atoms"]))
            with _LOCK:
                cache[ckey] = rec
        out.append(rec)
    return out


def expected_n_at(element_dir, height: int, formula_size: int = 1) -> int:
    """Schedule size for `height` (blocks already accepted) on this chain."""
    sched = consensus.Schedule(int(formula_size or 1))
    for created, n_atoms in block_times(element_dir):
        sched.record(created, n_atoms)
    return sched.n_at(int(height))


def time_window_before(element_dir, height: int) -> tuple[int | None, list[int]]:
    """(previous block time, last <=11 times) for the block at `height`.

    `height` is the number of blocks already accepted, i.e. the new block's
    seq - 1; the window is the median-time-past input.
    """
    times = [created for created, _n in
             block_times(element_dir)[:max(0, int(height))]]
    if not times:
        return None, []
    return times[-1], times[-consensus.V17_MTP_WINDOW:]
