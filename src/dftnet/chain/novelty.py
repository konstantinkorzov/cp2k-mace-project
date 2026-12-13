"""v30.1 chain-level rules a PEER repeats: the size quota and novelty.

The master refuses to build a duplicate block, but that is not consensus: a
malicious master can write one, and data-only peers used to accept it. This
module is the peer-side check. Both rules are functions of the prefix:

- quota: a template size `n` holds at most `size_slots(n, formula)` blocks;
- novelty: no two template blocks describe one structure (0.1 A, element-pair
  distances), the same fingerprint the master issues work against.

Cost is bounded, not O(N^2): fingerprints are grouped by `n`, and the quota
bound (<= 80) keeps a bucket small for a valid chain. A chain that already
broke the quota is rejected, so an oversized bucket only costs memory while
the verdict is already "invalid".
"""

import os

from ..core import log
from ..core import reasons as rc
from ..protocol import consensus, fingerprint
from .queries import list_blocks
from .store import read_block

_CACHE: dict[tuple, dict] = {}


def fingerprint_of_block(header: dict, dft: dict) -> dict | None:
    """The structure of one block's dft.json (None - no geometry/species)."""
    geometry = dft.get("geometry")
    species = dft.get("species")
    if not isinstance(geometry, list) or not isinstance(species, list):
        return None
    return fingerprint.fingerprint_of(
        geometry, species, header.get("charge", 0),
        header.get("multiplicity", 1))


def block_problems(header: dict, dft: dict, *, counts: dict, buckets: dict,
                   formula_size: int = 1) -> tuple[list, dict | None]:
    """Quota and duplicate rules for one v30.1 block against its prefix.

    Returns (problems, fingerprint) so the caller adds the block to `buckets`
    only when it is a template block, and only after the checks.
    """
    problems: list = []
    n = int(header.get("n_atoms") or 0)
    quota = consensus.size_slots(n, max(1, int(formula_size)))
    if int(counts.get(n, 0)) + 1 > quota:
        problems.append(rc.problem(
            rc.QUOTA, f"size {n} is over its quota {quota}"))
    mine = fingerprint_of_block(header, dft)
    if mine is not None:
        hit = fingerprint.duplicate_of(mine, buckets.get(n) or [])
        if hit is not None:
            problems.append(rc.problem(
                rc.TEMPLATE_DUPLICATE,
                f"n={n}: the structure repeats an earlier block"))
    return problems, mine


def formula_size(header: dict) -> int:
    """Atoms in one formula unit of the header (1 when unknown)."""
    comp = header.get("composition")
    if not isinstance(comp, dict):
        return 1
    total = 0
    for value in comp.values():
        if type(value) is int and value > 0:
            total += int(value)
    return total or 1


def _is_template(header: dict) -> bool:
    return isinstance(header, dict) and "template_hash" in header


def prefix_state(element_dir: str, exclude_id: str | None = None) -> dict:
    """{n: count} and {n: [fingerprint]} of the chain, cached by the head.

    exclude_id leaves one block out (a block being checked may already be on
    disk; it must not be a duplicate of itself).
    """
    blocks = list_blocks(element_dir)
    if not blocks:
        return {"counts": {}, "buckets": {}}
    last = blocks[-1]
    key = None
    try:
        st = os.stat(last["path"])
        key = (str(element_dir), str(last["block_id"]), st.st_mtime_ns,
               len(blocks), str(exclude_id or ""))
    except OSError:
        key = None
    cached = _CACHE.get(key) if key else None
    if cached is not None:
        return cached
    counts: dict = {}
    buckets: dict = {}
    for b in blocks:
        try:
            header, dft, _txs, _names = read_block(b["path"])
        except Exception as e:  # noqa: BLE001 - another check reports it
            log.event(f"[Novelty] block {b.get('name')} is skipped: "
                      f"{type(e).__name__}: {e}",
                      event="novelty.prefix_skip", level="warn")
            continue
        if not _is_template(header) or str(header.get("block_id")) == exclude_id:
            continue
        n = int(header.get("n_atoms") or 0)
        counts[n] = counts.get(n, 0) + 1
        mine = fingerprint_of_block(header, dft)
        if mine is not None:
            buckets.setdefault(n, []).append(mine)
    state = {"counts": counts, "buckets": buckets}
    if key:
        _CACHE[key] = state
    return state


def reset_cache() -> None:
    """Forget the cached prefix (tests and a repair tool)."""
    _CACHE.clear()

