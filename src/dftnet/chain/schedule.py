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

__all__ = ["block_times", "expected_n_at", "floor_n_at", "size_counts",
           "dim_counts", "time_window_before"]

_LOCK = threading.Lock()
# (name, block_id) -> (created_at_sec, n_atoms). A rewritten block gets a new
# block_id (created_at is in it), so the key is enough to notice the change.
_TIMES: dict[str, dict[tuple[str, str], tuple[int, int]]] = {}
# (name, block_id) -> dim (0: not a template block). Same invalidation key.
_DIMS: dict[str, dict[tuple[str, str], int]] = {}
_DIMS_LOCK = threading.Lock()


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


def size_counts(element_dir, height: int | None = None) -> dict:
    """{n_atoms: results on the chain} up to `height` (all when None).

    v30.1 has one result per block, so the header's n_atoms is the count of
    that size. The quota rules use this map; a full verifier can maintain it
    incrementally, the files remain the source of truth.
    """
    blocks = chain_index.list_blocks(str(element_dir))
    stop = len(blocks) if height is None else max(0, int(height))
    counts: dict = {}
    for block in blocks[:stop]:
        n_atoms = int(block["n_atoms"])
        counts[n_atoms] = counts.get(n_atoms, 0) + 1
    return counts


def dim_counts(element_dir, height: int | None = None) -> dict:
    """{(n_atoms, dim): template blocks} up to `height` (all when None).

    The master's (n, dim) split is policy, not consensus: it steers which
    subspace is offered inside the global size quota. The header carries
    `dim`; the genesis (no template_hash) is skipped, exactly like the
    novelty counts, so the dim counts add up to `size_counts` in spirit.
    Headers are cached by (name, block_id), so a new block costs one read.
    """
    blocks = chain_index.list_blocks(str(element_dir))
    stop = len(blocks) if height is None else max(0, int(height))
    key = os.path.abspath(str(element_dir))
    with _DIMS_LOCK:
        cache = _DIMS.setdefault(key, {})
    counts: dict = {}
    for block in blocks[:stop]:
        ckey = (block["name"], str(block.get("block_id") or ""))
        dim = cache.get(ckey)
        if dim is None:
            try:
                header = read_header(block["path"])
            except Exception:  # noqa: BLE001 - a broken block is another check
                header = {}
            if "template_hash" not in header:
                dim = 0
            else:
                try:
                    raw = int(header.get("dim") or 0)
                except (TypeError, ValueError, OverflowError):
                    raw = 0
                dim = raw if raw in (2, 3) else 0
            with _DIMS_LOCK:
                cache[ckey] = dim
        if dim in (2, 3):
            pair = (int(block["n_atoms"]), int(dim))
            counts[pair] = counts.get(pair, 0) + 1
    return counts


def floor_n_at(element_dir, height: int, formula_size: int = 1) -> int:
    """Smallest allowed size for the block at `height`: v17 size or quota.

    The v17 schedule is the growth engine (block cadence); the quota frontier
    only lifts it when the scheduled size is already filled and never lets it
    fall back onto a closed size. Both are functions of the prefix, so a peer
    reaches the same floor from the same files.
    """
    step = max(1, int(formula_size or 1))
    base = expected_n_at(element_dir, height, step)
    return consensus.first_open_size(size_counts(element_dir, height),
                                     start=base, step=step)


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
