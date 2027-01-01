"""Saved verified branch: keep the old chain until the new one earns trust.

A long reorg switches the active chain after the last 30 blocks of the longer
branch passed CP2K, while its older heights are still structural claims. If a
lazy check later proves one of those claims false, the new branch is a fake:
discard it and restore the old branch that was already fully verified here,
without running CP2K again.

The old blocks are copied to `rollback/<id>/` and their DFT records are
snapshot in `rollback.json`. The copy is deliberately separate from `orphan/`:
the old branch must not depend on the garbage-collection lifecycle of a
discarded branch.

State files (`.wfn`) of the saved branch are pinned in `blobs.used` while the
manifest exists, and pinned again from the manifest at startup: otherwise the
GC deletes them after the switch and a later restore puts old blocks back
without their states, so the next restart demotes the restored verified chain.
"""

import json
import os
import shutil
import time
from typing import Any

from ..core import durable, log

BACKUP_FILE = "rollback.json"
BACKUP_DIR = "rollback"


def _path(element_dir: str) -> str:
    """Path of the rollback manifest of one element chain."""
    return os.path.join(str(element_dir), BACKUP_FILE)


def _root(element_dir: str) -> str:
    """Directory holding the copied blocks of the saved branch."""
    return os.path.join(str(element_dir), BACKUP_DIR)


def _state_path_of(block: dict, element_dir: str) -> str:
    """State file of one removed/saved block: from the entry or its zip."""
    rel = block.get("state_path")
    if isinstance(rel, str) and rel:
        return rel
    path = block.get("orphan_path") or block.get("path")
    if not path:
        return ""
    path = str(path)
    if not os.path.isabs(path):
        path = os.path.join(str(element_dir), path)
    try:
        from .. import chain as chain_mod
        header, _dft, _txs, _names = chain_mod.read_block(path)
    except Exception:  # noqa: BLE001 - an unreadable/fake block has no state
        return ""
    rel = header.get("state_path") if isinstance(header, dict) else None
    return str(rel) if isinstance(rel, str) and rel else ""


def load(element_dir: str) -> dict | None:
    """The saved verified branch, or None when there is none / it is broken."""
    path = _path(element_dir)
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as e:
        log.event(f"[Backup] unreadable rollback manifest: {e}",
                  event="backup.unreadable", level="warn")
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("blocks"), list):
        return None
    return raw


def save(element_dir: str, *, ancestor: int, old_height: int, peer: str,
         removed: list[dict], status=None, reason: str = "reorg") -> dict:
    """Keep the old branch blocks and verified status before a switch.

    `removed` is what `truncate_chain` moved to orphan/: each entry has
    `orphan_path`. Blocks are copied (not moved) so the orphan copy remains a
    normal garbage candidate while this snapshot stays intact. The status
    records above the ancestor are captured before the new branch overwrites
    them, so a restore needs no CP2K re-verification of the old branch.
    """
    if not removed:
        return {}
    if load(element_dir) is not None:
        clear(element_dir)
    bid = (time.strftime("%Y%m%dT%H%M%S", time.gmtime())
           + f"_{os.getpid()}_{time.time_ns()}")
    dest = os.path.join(_root(element_dir), bid)
    os.makedirs(dest, exist_ok=True)
    blocks: list[dict] = []
    records: dict[str, dict] = {}
    for b in removed:
        seq = int(b["seq"])
        src = str(b.get("orphan_path") or "")
        name = str(b.get("name") or os.path.basename(src))
        rel = os.path.join(BACKUP_DIR, bid, name)
        dst = os.path.join(str(element_dir), rel)
        path = src
        if src and os.path.exists(src):
            try:
                shutil.copy2(src, dst)
                path = rel
            except OSError:
                path = src
        blocks.append({"seq": seq, "name": name,
                       "block_id": str(b.get("block_id") or ""),
                       "path": path,
                       "state_path": _state_path_of(b, element_dir)})
        if status is not None:
            rec = status.get(seq)
            if rec:
                records[str(seq)] = rec
    blocks.sort(key=lambda item: item["seq"])
    # Pin the states of the saved branch BEFORE the manifest exists: the sync
    # layer has already unmarked the rolled-back blocks, so the GC would delete
    # their .wfn on its next pass (audit 2026-12-18).
    try:
        from . import blobs as blobs_mod
        book = blobs_mod.app_blobs()
        for b in blocks:
            rel = str(b.get("state_path") or "")
            if rel:
                book.mark_used(rel, owner="backup")
    except Exception as e:  # noqa: BLE001 - no pins means the switch must not proceed
        log.event(f"[Backup] could not pin the saved states: {e}",
                  event="backup.pin_failed", level="error")
        raise
    head = blocks[-1] if blocks else {}
    manifest = {
        "version": 1,
        "ancestor": int(ancestor),
        "old_height": int(old_height),
        "head_block_id": str(head.get("block_id") or ""),
        "peer": str(peer),
        "created_at": time.time(),
        "reason": str(reason),
        "blocks": blocks,
        "status": records,
    }
    os.makedirs(os.path.dirname(_path(element_dir)), exist_ok=True)
    tmp = _path(element_dir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, sort_keys=True)
    durable.atomic_replace(tmp, _path(element_dir))
    return manifest


def state_paths(element_dir: str) -> list[str]:
    """State files referenced by the saved branch (no duplicates)."""
    backup = load(element_dir)
    if backup is None:
        return []
    out: list[str] = []
    for b in backup.get("blocks") or []:
        if not isinstance(b, dict):
            continue
        rel = _state_path_of(b, element_dir)
        if rel and rel not in out:
            out.append(rel)
    return out


def pin_saved(element_dir: str, blobs_book: Any = None) -> list[str]:
    """Mark the saved branch's state files used, so the GC keeps them.

    A restart rebuilds `blobs.used` from the active chain only. While a
    rollback copy exists its states must stay pinned, otherwise the GC
    deletes them and a restore puts old blocks back without their .wfn.
    """
    paths = state_paths(element_dir)
    if not paths:
        return []
    try:
        if blobs_book is None:
            from . import blobs as blobs_mod
            blobs_book = blobs_mod.app_blobs()
        for rel in paths:
            blobs_book.mark_used(rel, owner="backup")
    except Exception as e:  # noqa: BLE001 - a missing pin is loud, not fatal
        log.event(f"[Backup] could not pin the saved states: {e}",
                  event="backup.pin_failed", level="warn")
        return []
    return paths


def _unverified_above(status: Any, blocks: list[dict],
                      ancestor: int) -> list[int]:
    """Heights ABOVE the common ancestor whose current block is unverified."""
    out: list[int] = []
    for b in blocks:
        seq = int(b["seq"])
        if seq <= int(ancestor):
            continue
        if not status.is_verified(seq, b.get("block_id")):
            out.append(seq)
    return out


def pending(cfg: dict, chain) -> bool:
    """Is there a saved branch while the active chain still has unverified blocks?

    At most one unverified long branch is allowed: while this is true another
    long reorg would keep a second unverified history in memory and spend the
    node's CP2K budget twice.

    Only heights ABOVE the common ancestor count: the saved branch replaces
    the tail above the fork, and an unverified block below it never belongs
    to that tail (live 2027-01-01: block 864 below ancestor 873 kept 94.249's
    saved branch pending for ever).
    """
    element_dir = cfg.get("output_dir")
    if not element_dir:
        return False
    backup = load(str(element_dir))
    if backup is None:
        return False
    status = cfg.get("dft_status")
    if status is None:
        return False
    try:
        blocks = chain.list_blocks(str(element_dir))
    except Exception:  # noqa: BLE001 - an unreadable chain stays pending
        return True
    ancestor = int(backup.get("ancestor") or 0)
    return bool(_unverified_above(status, blocks, ancestor))


def pending_hopeless(cfg: dict, chain) -> bool:
    """Does `pending` wait only on blocks this node keeps failing to verify?

    Every unverified block above the ancestor must already carry a local
    SYSTEM failure record (OOM/SIGKILL, timeout, CP2K missing) or the
    wait-for-trusted-claim mark. Such blocks are not verdicts: the lazy
    verifier would retry them for ever, so waiting for them freezes the node
    on a fork it cannot check (live 2027-01-01: 94.249, 8 GB, 23-atom Cu
    blocks: -9 / timeout 600 s and every reorg of the heavier 5.175 branch
    was refused as "still being verified"). A heavier branch may replace it
    anyway: `_reorg_from_peer_impl` re-checks the work and refuses a lighter
    branch there. A block never tried yet, or failed with a real verdict,
    keeps the wait.
    """
    element_dir = cfg.get("output_dir")
    if not element_dir:
        return False
    backup = load(str(element_dir))
    if backup is None:
        return False
    status = cfg.get("dft_status")
    if status is None:
        return False
    try:
        blocks = chain.list_blocks(str(element_dir))
    except Exception:  # noqa: BLE001 - an unreadable chain stays pending
        return False
    ancestor = int(backup.get("ancestor") or 0)
    waiting = _unverified_above(status, blocks, ancestor)
    if not waiting:
        return False
    by_seq = {int(b["seq"]): b for b in blocks}
    for seq in waiting:
        bid = (by_seq.get(seq) or {}).get("block_id")
        if not status.is_system_failed(seq, bid):
            return False
    return True


def metadata(element_dir: str) -> dict | None:
    """Panel view of the saved branch (no full block list or statuses)."""
    backup = load(element_dir)
    if backup is None:
        return None
    records = backup.get("status") or {}
    blocks = backup.get("blocks") or []
    return {
        "ancestor": int(backup.get("ancestor") or 0),
        "old_height": int(backup.get("old_height") or 0),
        "head_block_id": str(backup.get("head_block_id") or ""),
        "peer": str(backup.get("peer") or ""),
        "created_at": float(backup.get("created_at") or 0.0),
        "reason": str(backup.get("reason") or ""),
        "blocks": len(blocks),
        "verified": sum(1 for rec in records.values()
                        if isinstance(rec, dict) and rec.get("verified")),
    }


def clear(element_dir: str, *, keep: set[str] | None = None) -> None:
    """Forget the saved branch, delete its blocks and release its states.

    The saved states were pinned by `save`/`pin_saved`; they are released
    here unless listed in `keep` (a restore puts the old blocks back into the
    active chain and must keep their states used).
    """
    paths = state_paths(element_dir)
    try:
        os.remove(_path(element_dir))
    except OSError as e:
        log.event(f"[Backup] could not remove the manifest: {e}",
                  event="backup.clear_failed", level="debug")
    shutil.rmtree(_root(element_dir), ignore_errors=True)
    keep_set = {str(p) for p in (keep or ())}
    if paths:
        try:
            from . import blobs as blobs_mod
            book = blobs_mod.app_blobs()
            # Release ONLY the backup owner: a state still referenced by the
            # active chain keeps its chain owner, so the GC cannot delete it.
            for rel in paths:
                book.mark_unused(rel, owner="backup")
            for rel in paths:
                if rel in keep_set:
                    book.mark_used(rel, owner="chain")
        except Exception as e:  # noqa: BLE001 - a stale mark only leaks disk
            log.event(f"[Backup] could not release the saved states: {e}",
                      event="backup.unpin_failed", level="debug")


def restore(cfg: dict, chain, *, status=None) -> dict:
    """Discard the current branch above the ancestor and restore the old one.

    Caller must hold the chain lock. The current blocks are moved to orphan/
    (discard, not delete-on-the-spot), the copied old blocks are put back, and
    their saved DFT records replace the new records above the ancestor.
    """
    element_dir = str(cfg.get("output_dir") or "")
    backup = load(element_dir)
    if backup is None:
        return {"ok": False, "reason": "no saved verified branch"}
    ancestor = int(backup.get("ancestor") or 0)
    saved = sorted(backup.get("blocks") or [],
                   key=lambda b: int(b.get("seq") or 0))
    if not saved:
        return {"ok": False, "reason": "the saved branch has no blocks"}
    restored_paths: set[str] = set()
    for b in saved:
        rel = _state_path_of(b, element_dir)
        if rel:
            restored_paths.add(rel)
    restore_list = []
    for b in saved:
        src = str(b.get("path") or "")
        if not os.path.isabs(src):
            src = os.path.join(element_dir, src)
        if not os.path.exists(src):
            return {"ok": False,
                    "reason": f"saved block {b.get('seq')} is missing"}
        restore_list.append({"seq": int(b["seq"]),
                             "name": str(b.get("name") or ""),
                             "orphan_path": src})
    try:
        removed_now, _txs = chain.truncate_chain(element_dir, ancestor)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reason": f"cannot discard the new branch: {e}"}
    try:
        chain.restore_blocks(restore_list)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reason": f"cannot restore blocks: {e}"}
    status_obj = status if status is not None else cfg.get("dft_status")
    if status_obj is not None:
        status_obj.restore_above(ancestor, backup.get("status") or {})
    # The discarded new branch held its state files as "used"; release them
    # so the GC can free the disk (audit 2026-12-18, A-7). A failure to read a
    # discarded block or mark it must not prevent the restore.
    try:
        from . import blobs as blobs_mod
        blob_book = blobs_mod.app_blobs()
        for b in removed_now:
            try:
                header, _d, _t, _n = chain.read_block(
                    b.get("orphan_path") or b.get("path") or "")
                blob_book.mark_unused(header.get("state_path"))
            except Exception as e:  # noqa: BLE001
                log.event(f"[Backup] discarded block {b.get('seq')} blob "
                          f"unmark failed: {e}", event="backup.blob_unmark",
                          level="warn")
    except Exception as e:  # noqa: BLE001
        log.event(f"[Backup] discarded-branch blob cleanup failed: {e}",
                  event="backup.blob_unmark", level="warn")
    try:
        from . import frames
        frames.drop_orphan(removed_now, cfg, chain)
    except Exception as e:  # noqa: BLE001 - frames are derived, never block the restore
        log.event(f"[Backup] failed-branch frames cleanup: {e}",
                  event="backup.frames_failed", level="warn")
    clear(element_dir, keep=restored_paths)
    # The restored blocks are the active chain now: their states must stay
    # pinned even if the manifest had no state_path (an old rollout backup).
    if restored_paths:
        try:
            from . import blobs as blobs_mod
            book = blobs_mod.app_blobs()
            for rel in sorted(restored_paths):
                book.mark_used(rel)
        except Exception as e:  # noqa: BLE001 - a stale mark is better than GC
            log.event(f"[Backup] could not re-pin the restored states: {e}",
                      event="backup.pin_failed", level="warn")
    return {"ok": True, "ancestor": ancestor,
            "height": int(backup.get("old_height") or 0),
            "restored": len(restore_list),
            "discarded": len(removed_now),
            "head_block_id": str(backup.get("head_block_id") or "")}
