"""The verification strip of the panel: where the CP2K-checked blocks are.

A master can hold blocks whose result nobody recomputed on this node - a chain
synced structurally, or a tail accepted faster than CP2K keeps up. The panel
shows that as a torrent-like strip: the chain is cut into a fixed number of
cells IN CHAIN ORDER, and each cell is filled by the share of verified blocks
in its slice. So verifying the last block fills the last cell, verifying one in
the middle fills a middle cell, and an unchecked stretch stays an empty stretch
- no smoothing, no running average.

Pure functions: the caller passes the blocks (ascending seq) and one flag per
block. Nothing here reads the chain, the config or the environment.
"""

from typing import Any, Sequence

MAX_CELLS = 400                 # the strip is a picture, not a per-block list
DEFAULT_CELLS = 160


def bins(total: int, cells: int = DEFAULT_CELLS) -> list[tuple[int, int]]:
    """Split positions 1..total into at most `cells` contiguous ranges.

    Sizes differ by at most one, so the picture is proportional: with 106
    blocks and 160 cells every block gets its own cell; with 100k blocks 625
    blocks share one cell.
    """
    total = int(total)
    if total <= 0:
        return []
    cells = max(1, min(int(cells), total, MAX_CELLS))
    size, extra = divmod(total, cells)
    out: list[tuple[int, int]] = []
    start = 1
    for i in range(cells):
        width = size + (1 if i < extra else 0)
        out.append((start, start + width - 1))
        start += width
    return out


def bar(blocks: Sequence[dict], flags: Sequence[bool],
        cells: int = DEFAULT_CELLS) -> dict:
    """The strip: totals, the percentage and one cell per slice of the chain.

    `blocks` must be ascending by `seq`, `flags` aligned with it (True = this
    exact block_id was verified here). A block with no seq or no flag is not
    counted as verified: the strip may under-report, never over-report.
    """
    rows = [b for b in blocks if isinstance(b, dict)]
    done = sum(1 for i, b in enumerate(rows) if i < len(flags) and flags[i])
    total = len(rows)
    height = int(rows[-1].get("seq") or total) if rows else 0
    layout = bins(height, cells)
    per = [0] * len(layout)
    pos = 0
    for i, block in enumerate(rows):
        seq = block.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            # A block without an integer seq has no place on the strip; the
            # caller ships blocks of the chain, so this is a shape check.
            continue
        while pos + 1 < len(layout) and seq > layout[pos][1]:
            pos += 1
        if i < len(flags) and flags[i] and layout:
            per[min(pos, len(layout) - 1)] += 1
    out_cells: list[dict[str, Any]] = [
        {"from": a, "to": b, "done": per[i], "count": b - a + 1}
        for i, (a, b) in enumerate(layout)]
    return {
        "total": total,
        "height": height,
        "verified": done,
        "unverified": total - done,
        "percent": round(100.0 * done / total, 1) if total else 0.0,
        "cells": out_cells,
    }
