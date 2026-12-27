"""Checkpoints: a fixed chain prefix that a new master may trust.

A checkpoint is a `(height, block_id)` pair shipped with the software. It is
LOCAL POLICY, not consensus data: it never enters a block header, a block_id, a
transaction or a hash, and nodes with different tables still accept the same
blocks. A new master that downloads the chain recomputes every block hash and
checks the prev_id links from block 1 up to the checkpoint height; when the
block at that height has exactly the pinned id (all block hashes match), the
prefix is trusted without CP2K re-verification and without the `.wfn` files of
those blocks. A block at a pinned height with another id is refused - that
chain contradicts the checkpoint; a prefix that does not match falls back to
normal verification.
"""

from typing import Any

from ..core import log
from ..core import reasons as rc
from ..protocol.hashing import ZERO_HASH, block_id_of
from . import queries, store

# (height, block_id) pairs of the v32 Cu chain. Block 416 was agreed by every
# master when it was written; block_id commits to prev_id and every header
# field, so matching it commits to the whole prefix 1..416. Add a new pair when
# the network agrees on a later prefix; remove nothing (a checkpoint is final).
CHECKPOINTS: tuple[tuple[int, str], ...] = (
    (416, "1123c53f5e4354827a0eb0b3a090d9473ee492adf403431138c1b5b3d50a65a9"),
)


def table(checkpoints: Any = None) -> tuple[tuple[int, str], ...]:
    """Normalised (height, block_id) pairs, highest height first."""
    raw = CHECKPOINTS if checkpoints is None else checkpoints
    if isinstance(raw, dict):
        items = list(raw.items())
    else:
        items = list(raw or [])
    out: set[tuple[int, str]] = set()
    for item in items:
        try:
            height, block_id = item
            height = int(height)
        except (TypeError, ValueError):
            log.event(f"[Checkpoint] ignoring a malformed row: {item!r}",
                      event="chain.checkpoint_bad_row", level="debug")
            continue
        bid = str(block_id or "").strip().lower()
        if height >= 1 and len(bid) == 64:
            out.add((height, bid))
    return tuple(sorted(out, key=lambda pair: pair[0], reverse=True))


def top_height(checkpoints: Any = None) -> int:
    """Highest pinned checkpoint height (0 when there is no table)."""
    entries = table(checkpoints)
    return entries[0][0] if entries else 0


def pinned(seq: int, checkpoints: Any = None) -> str | None:
    """The pinned block_id at exact height `seq` (None if not a checkpoint)."""
    try:
        seq = int(seq)
    except (TypeError, ValueError):
        return None
    for height, block_id in table(checkpoints):
        if height == seq:
            return block_id
    return None


def mismatch_problem(header: dict, checkpoints: Any = None) -> str | None:
    """A coded problem when a header contradicts a pinned height, else None."""
    if not isinstance(header, dict):
        return None
    seq = header.get("seq")
    if type(seq) is not int:
        return None
    want = pinned(seq, checkpoints)
    if want is None:
        return None
    got = str(header.get("block_id") or "").strip().lower()
    if got == want:
        return None
    return rc.problem(
        rc.BLOCK_CHECKPOINT,
        f"block {seq}: block_id {got[:16] or '?'}... != checkpoint "
        f"{want[:16]}...")


def verify_prefix(element_dir: str, blocks: list[dict] | None = None,
                  checkpoints: Any = None) -> dict:
    """Check the block-hash chain 1..H for the highest matching checkpoint.

    Every block from 1 to the checkpoint height is read from its file; its
    block_id is recomputed from the header and must match the stored id, and
    every prev_id must link to the previous block. Only when ALL hashes match
    is the prefix accepted. The pinned block is checked first so a chain of
    another branch fails after one header read.
    Returns {"matched", "height", "block_id", "checked", "reason"}.
    """
    entries = table(checkpoints)
    if not entries:
        return {"matched": False, "height": 0, "block_id": "", "checked": 0,
                "reason": "no checkpoints configured"}
    if blocks is None:
        blocks = queries.list_blocks(element_dir)
    by_seq: dict[int, dict] = {}
    for b in blocks:
        try:
            by_seq[int(b.get("seq"))] = b
        except (TypeError, ValueError):
            log.event(f"[Checkpoint] ignoring a block without seq: {b!r}",
                      event="chain.checkpoint_bad_block", level="debug")
            continue
    head = max(by_seq) if by_seq else 0
    for height, want in entries:
        if height > head:
            continue
        top_b = by_seq.get(height) or {}
        try:
            top_hdr = store.read_header(str(top_b.get("path") or ""))
        except Exception as e:  # noqa: BLE001 - unreadable is a failed match
            log.event(f"[Checkpoint] pinned block {height} is unreadable: {e}",
                      event="chain.checkpoint_unreadable", level="debug")
            continue
        if str(top_hdr.get("block_id") or "").strip().lower() != want:
            continue
        expected_prev = ZERO_HASH
        checked = 0
        ok = True
        reason = ""
        for seq in range(1, height + 1):
            b = by_seq.get(seq)
            if b is None:
                ok, reason = False, f"block {seq} is missing"
                break
            try:
                header = store.read_header(str(b.get("path") or ""))
            except Exception as e:  # noqa: BLE001
                ok, reason = False, f"block {seq} is unreadable: {e}"
                break
            if header.get("seq") != seq:
                ok, reason = False, f"block {seq}: header seq is {header.get('seq')!r}"
                break
            bid = str(header.get("block_id") or "").strip().lower()
            try:
                computed = block_id_of(header)
            except Exception as e:  # noqa: BLE001
                ok, reason = False, f"block {seq}: block_id cannot be computed: {e}"
                break
            if computed != bid:
                ok, reason = False, f"block {seq}: block_id does not match the header"
                break
            known = str(b.get("block_id") or "").strip().lower()
            if known and known != bid:
                ok, reason = False, f"block {seq}: index block_id differs from the file"
                break
            if str(header.get("prev_id") or "").strip().lower() != expected_prev:
                ok, reason = (False, f"block {seq}: prev_id does not link to the "
                                     f"previous block")
                break
            expected_prev = bid
            checked += 1
        if ok and expected_prev == want:
            return {"matched": True, "height": height, "block_id": want,
                    "checked": checked, "reason": ""}
        if not reason:
            reason = f"block {height} does not match checkpoint {want[:16]}..."
        return {"matched": False, "height": 0, "block_id": "",
                "checked": checked, "reason": reason}
    return {"matched": False, "height": 0, "block_id": "", "checked": 0,
            "reason": f"no checkpoint is below the chain height {head}"}


def apply_status(element_dir: str, status: Any, blocks: list[dict] | None = None,
                 checkpoints: Any = None) -> dict:
    """Mark a checkpoint-matching prefix verified=True in `dft_status`.

    The hashes are checked by `verify_prefix`; when all match, every block
    1..H gets verified=True with source "checkpoint". CP2K is not run and the
    `.wfn` files of the prefix are not needed. Existing verified records (a
    local CP2K run, a peer verification) are kept as they are.
    Safe to call repeatedly: once the top checkpoint is recorded trusted with
    the pinned id, it returns without reading blocks.
    """
    entries = table(checkpoints)
    if status is None or not entries:
        return {"matched": False, "height": 0, "marked": 0,
                "reason": "no status or checkpoints"}
    top_h, top_id = entries[0]
    try:
        rec = status.get(top_h)
    except Exception:  # noqa: BLE001 - a broken status is simply not trusted
        rec = None
    if (isinstance(rec, dict) and rec.get("verified")
            and str(rec.get("block_id") or "").strip().lower() == top_id
            and str(rec.get("source") or "") == "checkpoint"):
        return {"matched": True, "height": top_h, "block_id": top_id,
                "marked": 0, "reason": "already trusted"}
    if blocks is None:
        blocks = queries.list_blocks(element_dir)
    match = verify_prefix(element_dir, blocks=blocks, checkpoints=entries)
    if not match.get("matched"):
        return {"matched": False, "height": 0, "block_id": "", "marked": 0,
                "reason": match.get("reason")}
    height = int(match["height"])
    by_seq = {int(b["seq"]): str(b.get("block_id") or "").strip().lower()
              for b in blocks}
    updates: list[tuple[int, str, bool, str]] = []
    for seq in range(1, height + 1):
        bid = by_seq.get(seq) or ""
        if not bid:
            continue
        try:
            cur = status.get(seq) or {}
        except Exception:  # noqa: BLE001
            cur = {}
        if (cur.get("verified")
                and str(cur.get("block_id") or "").strip().lower() == bid
                and str(cur.get("source") or "") == "checkpoint"):
            continue
        updates.append((seq, bid, True, "checkpoint trusted prefix"))
    if updates:
        status.mark_many(updates, source="checkpoint")
    log.event(f"[Checkpoint] trusted prefix 1..{height} "
              f"({match['block_id'][:16]}...); {len(updates)} block(s) marked - "
              f"CP2K re-verification skipped",
              event="chain.checkpoint_trusted", level="info",
              height=height, block_id=match["block_id"], marked=len(updates))
    return {"matched": True, "height": height, "block_id": match["block_id"],
            "marked": len(updates), "reason": ""}
