"""v30.1 chain-level rules a PEER repeats: the size quota and novelty.

The master refuses to build a duplicate block, but that is not consensus: a
malicious master can write one, and data-only peers used to accept it. This
module is the peer-side check. Both rules are functions of the prefix:

- quota: a template size `n` holds at most `size_slots(n, formula)` blocks;
- novelty: no two template blocks describe one structure (0.1 A, element-pair
  distances), the same fingerprint the master issues work against.

The prefix is kept in `novelty.json` beside the chain: counts and buckets up to
an indexed head id. A new block extends the index by reading THAT block only;
a head that left the index (a reorg) makes it rebuild once. That is what keeps
a 10k chain from being re-read on every append - the naive O(N) pass per head
was the reason to add the index now, not at 10k.
"""

import json
import os

from ..core import durable, log
from ..core import reasons as rc
from ..protocol import consensus, fingerprint
from .queries import list_blocks
from .store import read_block

INDEX_NAME = "novelty.json"
INDEX_SCHEMA = 1


def fingerprint_of_block(header: dict, dft: dict) -> dict | None:
    """The structure of one block's dft.json (None - no geometry/species)."""
    geometry = dft.get("geometry")
    species = dft.get("species")
    if not isinstance(geometry, list) or not isinstance(species, list):
        return None
    return fingerprint.fingerprint_of(
        geometry, species, header.get("charge", 0),
        header.get("multiplicity", 1))


def _n_atoms(header: dict) -> int:
    """Header n_atoms as an int; garbage counts as 0 (no exception)."""
    try:
        return int(header.get("n_atoms") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def block_problems(header: dict, dft: dict, *, counts: dict, buckets: dict,
                   formula_size: int = 1) -> tuple[list, dict | None]:
    """Quota and duplicate rules for one v30.1 block against its prefix.

    Returns (problems, fingerprint) so the caller adds the block to `buckets`
    only when it is a template block, and only after the checks.
    """
    problems: list = []
    n = _n_atoms(header)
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


def _index_path(element_dir: str) -> str:
    return os.path.join(element_dir, INDEX_NAME)


def _load_index(element_dir: str) -> dict | None:
    """The saved index, or None when it is absent/broken of another schema."""
    path = _index_path(element_dir)
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        log.event(f"[Novelty] index is unreadable, rebuilding: {e}",
                  event="novelty.index_broken", level="warn")
        return None
    if not isinstance(data, dict) or data.get("schema") != INDEX_SCHEMA:
        return None
    head = data.get("head_id")
    counts = data.get("counts")
    buckets = data.get("buckets")
    if not isinstance(head, str) or not isinstance(counts, dict):
        return None
    if not isinstance(buckets, dict):
        return None
    try:
        clean_counts = {int(k): int(v) for k, v in counts.items()}
        clean_buckets = {int(k): list(v) for k, v in buckets.items()}
    except (TypeError, ValueError):
        return None
    return {"head_id": head, "counts": clean_counts, "buckets": clean_buckets}


def _save_index(element_dir: str, head_id: str, counts: dict,
                buckets: dict) -> None:
    tmp = _index_path(element_dir) + ".tmp"
    payload = {"schema": INDEX_SCHEMA, "head_id": str(head_id),
               "counts": {str(k): int(v) for k, v in counts.items()},
               "buckets": {str(k): list(v) for k, v in buckets.items()}}
    try:
        os.makedirs(element_dir, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        durable.atomic_replace(tmp, _index_path(element_dir))
    except OSError as e:
        log.event(f"[Novelty] index is not saved: {e}",
                  event="novelty.index_save_failed", level="warn")


def _add_block(header: dict, dft: dict, counts: dict, buckets: dict) -> None:
    """Append one template block to the in-memory prefix."""
    n = _n_atoms(header)
    counts[n] = counts.get(n, 0) + 1
    mine = fingerprint_of_block(header, dft)
    if mine is not None:
        buckets.setdefault(n, []).append(mine)


def _subtract_block(header: dict, dft: dict, counts: dict,
                    buckets: dict) -> None:
    """Remove one block (the checker itself) from the in-memory prefix."""
    n = _n_atoms(header)
    if counts.get(n, 0) > 0:
        counts[n] -= 1
        if counts[n] <= 0:
            counts.pop(n, None)
    mine = fingerprint_of_block(header, dft)
    if mine is not None:
        mine_bucket = buckets.get(n) or []
        for i, other in enumerate(mine_bucket):
            if fingerprint.same_structure(other, mine):
                mine_bucket.pop(i)
                break
        if not mine_bucket:
            buckets.pop(n, None)


def prefix_state(element_dir: str, exclude_id: str | None = None) -> dict:
    """{n: count} and {n: [fingerprint]} of the chain, kept in an index.

    The index is extended by reading only the blocks after its head; a head
    that is no longer on chain (a reorg) rebuilds it once. `exclude_id` leaves
    one block out (a block being checked may already be on disk; it must not be
    a duplicate of itself).
    """
    blocks = list_blocks(element_dir)
    if not blocks:
        return {"counts": {}, "buckets": {}}
    by_id = {str(b.get("block_id")): i for i, b in enumerate(blocks)}
    indexed = _load_index(element_dir)
    counts: dict = {}
    buckets: dict = {}
    start = 0
    if indexed is not None and indexed["head_id"] in by_id:
        start = by_id[indexed["head_id"]] + 1
        counts = dict(indexed["counts"])
        buckets = {n: list(v) for n, v in indexed["buckets"].items()}
        if start >= len(blocks) and exclude_id is None:
            return {"counts": counts, "buckets": buckets}
    elif indexed is not None:
        log.event("[Novelty] the indexed head left the chain - rebuilding",
                  event="novelty.index_reorg", level="warn")
    appended = 0
    for b in blocks[start:]:
        try:
            header, dft, _txs, _names = read_block(b["path"])
        except Exception as e:  # noqa: BLE001 - another check reports it
            log.event(f"[Novelty] block {b.get('name')} is skipped: "
                      f"{type(e).__name__}: {e}",
                      event="novelty.prefix_skip", level="warn")
            continue
        if not _is_template(header):
            continue
        _add_block(header, dft, counts, buckets)
        appended += 1
    can_save = exclude_id is None or exclude_id not in by_id
    if exclude_id is not None and exclude_id in by_id:
        i = by_id[exclude_id]
        if i == len(blocks) - 1:
            try:
                header, dft, _txs, _names = read_block(blocks[i]["path"])
                if _is_template(header):
                    _subtract_block(header, dft, counts, buckets)
            except Exception as e:  # noqa: BLE001 - another check reports it
                log.event(f"[Novelty] cannot exclude {exclude_id[:12]}...: {e}",
                          event="novelty.exclude_failed", level="warn")
        else:
            # Middle of the chain: rare (a re-check of an old block). Rebuild.
            counts, buckets = {}, {}
            for b in blocks:
                if str(b.get("block_id")) == exclude_id:
                    continue
                try:
                    header, dft, _txs, _names = read_block(b["path"])
                except Exception as e:  # noqa: BLE001 - another check reports
                    log.event(f"[Novelty] block {b.get('name')} is skipped: "
                              f"{type(e).__name__}: {e}",
                              event="novelty.prefix_skip", level="warn")
                    continue
                if _is_template(header):
                    _add_block(header, dft, counts, buckets)
            return {"counts": counts, "buckets": buckets}
    elif can_save and (indexed is None or start < len(blocks)):
        _save_index(element_dir, str(blocks[-1].get("block_id") or ""),
                    counts, buckets)
    return {"counts": counts, "buckets": buckets}


def prefix_state_before(element_dir: str, before_seq: int) -> dict:
    """Counts and buckets of template blocks with seq < before_seq.

    A reorg branch starts above its common ancestor: its prefix is the local
    chain up to the ancestor, never the local tail the branch will replace.
    The tail may legitimately hold a structure that the branch's earlier block
    repeats (two forks drew similar clusters independently).
    """
    blocks = list_blocks(element_dir)
    counts: dict = {}
    buckets: dict = {}
    for b in blocks:
        try:
            seq = int(b.get("seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        if seq >= int(before_seq):
            break
        try:
            header, dft, _txs, _names = read_block(b["path"])
        except Exception as e:  # noqa: BLE001 - another check reports it
            log.event(f"[Novelty] block {b.get('name')} is skipped: "
                      f"{type(e).__name__}: {e}",
                      event="novelty.prefix_skip", level="warn")
            continue
        if _is_template(header):
            _add_block(header, dft, counts, buckets)
    return {"counts": counts, "buckets": buckets}


def prefix_add_block(prefix: dict, header: dict, dft: dict) -> None:
    """Extend an in-memory prefix view with one block (branch precheck)."""
    if _is_template(header):
        _add_block(header, dft, prefix["counts"], prefix["buckets"])


def note_block(element_dir: str, header: dict, dft: dict) -> None:
    """Extend the index after a block was written (O(1), no chain scan).

    The index is only touched when it ends exactly at this block's parent;
    otherwise it is dropped and the next query rebuilds it once.
    """
    indexed = _load_index(element_dir)
    parent = str(header.get("prev_id") or "")
    if indexed is None:
        return                        # no index yet: nothing to extend or drop
    if indexed["head_id"] != parent:
        path = _index_path(element_dir)
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError as e:
                log.event(f"[Novelty] stale index is not removed: {e}",
                          event="novelty.index_remove_failed", level="warn")
        return
    counts = dict(indexed["counts"])
    buckets = {n: list(v) for n, v in indexed["buckets"].items()}
    if _is_template(header):
        _add_block(header, dft, counts, buckets)
    _save_index(element_dir, str(header.get("block_id") or ""), counts, buckets)


def reset_cache() -> None:
    """Compatibility: the index made the in-memory cache unnecessary."""
    return None
