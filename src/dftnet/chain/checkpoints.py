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

# Checkpoints are bound to a chain identity (the forkid = block_id of block
# 1). A row is either (forkid, height, block_id) - scoped to that chain - or
# the legacy (height, block_id) form, which applies to any chain (tests and
# manual tooling). The built-in rows belong to the v32 Cu chain; block 416 was
# agreed by every master when it was written and block 780 was written and
# CP2K-verified on both masters (5.175, 94.249) with the same block_id; a
# block_id commits to prev_id and every header field, so matching it commits
# to the whole prefix 1..height. Add a new row when the network agrees on a
# later prefix; remove nothing (a checkpoint is final).
V32_CU_FORKID = "13c66b5891d0ff8aaa4a8f319bd9aeb6233267fdfa53ab3590b6f228673940e7"
CHECKPOINTS: tuple[tuple[Any, ...], ...] = (
    (V32_CU_FORKID, 780,
     "209ec67d323ea18acc6f2d79e63a9bfb1588a0db9feeeef11985b6537665bc4f"),
    (V32_CU_FORKID, 416,
     "1123c53f5e4354827a0eb0b3a090d9473ee492adf403431138c1b5b3d50a65a9"),
)


def _entries(checkpoints: Any = None) -> tuple[tuple[str | None, int, str], ...]:
    """Normalised rows as (forkid or None, height, block_id), highest first."""
    raw = CHECKPOINTS if checkpoints is None else checkpoints
    if isinstance(raw, dict):
        items = list(raw.items())
    else:
        items = list(raw or [])
    out: set[tuple[str | None, int, str]] = set()
    for item in items:
        try:
            if len(item) == 3:
                forkid, height, block_id = item
                forkid = str(forkid or "").strip().lower() or None
            else:
                height, block_id = item
                forkid = None
            height = int(height)
        except (TypeError, ValueError):
            log.event(f"[Checkpoint] ignoring a malformed row: {item!r}",
                      event="chain.checkpoint_bad_row", level="debug")
            continue
        bid = str(block_id or "").strip().lower()
        if height >= 1 and len(bid) == 64:
            out.add((forkid, height, bid))
    return tuple(sorted(out, key=lambda row: row[1], reverse=True))


def _for_chain(checkpoints: Any, forkid: str | None
               ) -> tuple[tuple[str | None, int, str], ...]:
    """Rows that apply to `forkid`: unscoped rows and rows of this chain.

    A scoped row never applies when the chain identity is unknown or differs:
    a checkpoint of the Cu chain must not reject the legitimate block 416 of
    another element/network.
    """
    rows = _entries(checkpoints)
    if forkid is None:
        return tuple(r for r in rows if r[0] is None)
    fid = str(forkid).strip().lower()
    return tuple(r for r in rows if r[0] is None or r[0] == fid)


def forkid_of(element_dir: str | None = None,
              blocks: list[dict] | None = None) -> str | None:
    """The chain identity: the block_id of block 1 (None if not found)."""
    try:
        rows = blocks if blocks is not None else queries.list_blocks(element_dir)
    except Exception as e:  # noqa: BLE001
        log.event(f"[Checkpoint] forkid probe failed: {e}",
                  event="chain.checkpoint_forkid_failed", level="debug")
        return None
    for b in rows or []:
        try:
            if int(b.get("seq")) != 1:
                continue
            header = store.read_header(str(b.get("path") or ""))
        except Exception as e:  # noqa: BLE001
            log.event(f"[Checkpoint] forkid header is unreadable: {e}",
                      event="chain.checkpoint_forkid_failed", level="debug")
            return None
        bid = str(header.get("block_id") or "").strip().lower()
        return bid if len(bid) == 64 else None
    return None


def table(checkpoints: Any = None) -> tuple[tuple[int, str], ...]:
    """Normalised (height, block_id) pairs, highest height first (any fork)."""
    seen: set[tuple[int, str]] = set()
    for _fork, height, bid in _entries(checkpoints):
        seen.add((height, bid))
    return tuple(sorted(seen, key=lambda pair: pair[0], reverse=True))


def top_height(checkpoints: Any = None) -> int:
    """Highest pinned checkpoint height (0 when there is no table)."""
    entries = _entries(checkpoints)
    return entries[0][1] if entries else 0


def pinned(seq: int, checkpoints: Any = None,
           forkid: str | None = None) -> str | None:
    """The pinned block_id at exact height `seq` (None if not a checkpoint)."""
    try:
        seq = int(seq)
    except (TypeError, ValueError):
        return None
    for _f, height, block_id in _for_chain(checkpoints, forkid):
        if height == seq:
            return block_id
    return None


def mismatch_problem(header: dict, checkpoints: Any = None,
                     forkid: str | None = None) -> str | None:
    """A coded problem when a header contradicts a pinned height, else None.

    `forkid` scopes the check to this chain; callers that know the chain pass
    it (block 1 id / chain.forkid). A scoped checkpoint does not apply when
    forkid is None.
    """
    if not isinstance(header, dict):
        return None
    seq = header.get("seq")
    if type(seq) is not int:
        return None
    want = pinned(seq, checkpoints, forkid=forkid)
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
    if blocks is None:
        blocks = queries.list_blocks(element_dir)
    forkid = forkid_of(blocks=blocks)
    entries = _for_chain(checkpoints, forkid)
    if not entries:
        total = _entries(checkpoints)
        return {"matched": False, "height": 0, "block_id": "", "checked": 0,
                "reason": ("no checkpoints configured" if not total
                           else "no checkpoint for this chain")}
    by_seq: dict[int, dict] = {}
    for b in blocks:
        try:
            by_seq[int(b.get("seq"))] = b
        except (TypeError, ValueError):
            log.event(f"[Checkpoint] ignoring a block without seq: {b!r}",
                      event="chain.checkpoint_bad_block", level="debug")
            continue
    head = max(by_seq) if by_seq else 0
    for _fork, height, want in entries:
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


def _already_verified(status: Any, by_seq: dict[int, str], top_h: int,
                      top_id: str) -> bool:
    """Does this node already hold the pinned prefix verified 1..top_h?

    The active chain carries the pinned block at `top_h`: its block_id
    commits to prev_id and every header back to block 1. When every height
    1..top_h is already verified here (a local CP2K run, a trusted master
    claim or an earlier checkpoint), there is nothing to mark and no reason
    to re-read `top_h` headers on every lazy-verifier round and every new
    block (live 2026-12-31: 70+ identical `0 block(s) marked` lines per node
    right after the block 780 checkpoint was shipped).
    """
    if by_seq.get(top_h) != top_id:
        return False
    for seq in range(1, top_h + 1):
        bid = by_seq.get(seq)
        if not bid:
            return False
        try:
            rec = status.get(seq)
        except Exception:  # noqa: BLE001 - a broken status is not trusted
            return False
        if not (isinstance(rec, dict) and rec.get("verified")
                and str(rec.get("block_id") or "").strip().lower() == bid):
            return False
    return True


def apply_status(element_dir: str, status: Any, blocks: list[dict] | None = None,
                 checkpoints: Any = None) -> dict:
    """Mark a checkpoint-matching prefix verified=True in `dft_status`.

    The hashes are checked by `verify_prefix`; when all match, every block
    1..H gets verified=True with source "checkpoint". CP2K is not run and the
    `.wfn` files of the prefix are not needed. Existing verified records (a
    local CP2K run, a peer verification) are kept as they are.
    Safe to call repeatedly: once the top checkpoint is recorded trusted with
    the pinned id, or the whole prefix is already verified here, it returns
    without reading blocks and without logging.
    """
    if status is None:
        return {"matched": False, "height": 0, "marked": 0,
                "reason": "no status or checkpoints"}
    if blocks is None:
        blocks = queries.list_blocks(element_dir)
    forkid = forkid_of(blocks=blocks)
    entries = _for_chain(checkpoints, forkid)
    if not entries:
        return {"matched": False, "height": 0, "marked": 0,
                "reason": "no status or checkpoints"}
    top_h, top_id = entries[0][1], entries[0][2]
    try:
        rec = status.get(top_h)
    except Exception:  # noqa: BLE001 - a broken status is simply not trusted
        rec = None
    if (isinstance(rec, dict) and rec.get("verified")
            and str(rec.get("block_id") or "").strip().lower() == top_id
            and str(rec.get("source") or "") == "checkpoint"):
        return {"matched": True, "height": top_h, "block_id": top_id,
                "marked": 0, "reason": "already trusted"}
    by_seq = {int(b["seq"]): str(b.get("block_id") or "").strip().lower()
              for b in blocks}
    if _already_verified(status, by_seq, top_h, top_id):
        # The prefix is already verified here with its own sources (local
        # CP2K / trusted masters): nothing to mark, keep the provenance.
        return {"matched": True, "height": top_h, "block_id": top_id,
                "marked": 0, "reason": "already trusted"}
    match = verify_prefix(element_dir, blocks=blocks, checkpoints=checkpoints)
    if not match.get("matched"):
        return {"matched": False, "height": 0, "block_id": "", "marked": 0,
                "reason": match.get("reason")}
    height = int(match["height"])
    updates: list[tuple[int, str, bool, str]] = []
    for seq in range(1, height + 1):
        bid = by_seq.get(seq) or ""
        if not bid:
            continue
        try:
            cur = status.get(seq) or {}
        except Exception:  # noqa: BLE001
            cur = {}
        # Any already verified record of THIS exact block is kept as is: a
        # local CP2K run or a peer verification must not lose its source and
        # `cp2k_verified()` claim just because the prefix matches a checkpoint
        # (audit 2026-12-28, A-1). The same rule is enforced atomically inside
        # mark_many (a local record that appears right after this check is
        # kept too; audit 2026-12-29, A-1).
        if (cur.get("verified")
                and str(cur.get("block_id") or "").strip().lower() == bid):
            continue
        updates.append((seq, bid, True, "checkpoint trusted prefix"))
    written = status.mark_many(updates, source="checkpoint") if updates else 0
    if written:
        log.event(f"[Checkpoint] trusted prefix 1..{height} "
                  f"({match['block_id'][:16]}...); {written} block(s) marked - "
                  f"CP2K re-verification skipped",
                  event="chain.checkpoint_trusted", level="info",
                  height=height, block_id=match["block_id"], marked=written)
    return {"matched": True, "height": height, "block_id": match["block_id"],
            "marked": written, "reason": ""}
