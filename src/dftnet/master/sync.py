"""Reorg: switching the local chain to a longer branch of a peer.

The sequence is fixed: rollback to the common ancestor, return the transfer
transactions of the short branch to the mempool, catch up block by block, and on
any failure roll the branch back. Everything comes in as arguments - the chain
handle, the blob bookkeeping, the acceptance callback, the frame cleanup - so the
module owns the procedure and the master keeps the policy (deadlines, budgets).
"""

import os
import time

from .. import chain as chain_handle
from ..core import log
from ..core import reasons as rc
from . import blobs as blobs_mod
from . import frames, peer_budget, peer_http, reorg, taskqueue


def is_fork_conflict(text: str) -> bool:
    """An error means diverged branches (v5: prev_id; old: prev_sha256)."""
    return ("prev_id does not match" in text or "prev_sha256" in text)


def reorg_locked(peer: str, ancestor: int, remote: int, element_dir: str,
                 branch: list | None, *, cfg: dict, chain, blobs,
                 accept_block, local_head, requeue_orphan_txs,
                 deadline_sec: float, trf) -> dict:
    """Apply a checked branch under the chain lock (the caller holds it).

    A failure restores the previous branch from orphan and marks the blobs of the
    discarded blocks unused, otherwise the GC never frees them (audit 17, M-3).
    """
    removed, txs = chain.truncate_chain(element_dir, ancestor)
    if removed:
        log.event(f"[Reorg] rolled back {len(removed)} block(s) of the short branch",
                  event="reorg.rollback", blocks=len(removed), ancestor=ancestor)
        for b in removed:
            try:
                h, _d, _t, _n = chain.read_block(b["orphan_path"])
                blobs.mark_unused(h.get("state_path"))
            except Exception as e:  # noqa: BLE001
                # A stale "used" mark only leaks disk; dropping it would let the GC
                # delete a state that the restored block still references.
                log.event(f"[Reorg] ! blob mark of the rolled back block: {e}",
                          event="reorg.blob_unmark_failed", level="warn")
    if txs:
        requeue_orphan_txs(txs)

    accepted = 0
    deadline = time.time() + deadline_sec
    try:
        for seq, data in (branch or []):
            if time.time() > deadline:
                raise RuntimeError(
                    trf("reorg deadline {sec} s exceeded",
                        sec=deadline_sec))
            local, head = local_head()
            if local >= seq:
                continue
            ok, why = accept_block(peer, seq, head, data)
            if not ok:
                raise RuntimeError(f"block {seq}: {'; '.join(why)}")
            accepted += 1
        # Frames of the discarded branch - only after a successful switch:
        # on rollback blocks are restored from orphan, and the frames would already be
        # lost.
        dropped = frames.drop_orphan(removed, cfg, chain)
        if dropped:
            log.event(f"[Reorg] removed frames of the discarded branch: {dropped}",
                      event="reorg.frames_dropped", frames=dropped)
        log.event(f"[Reorg] OK switched to branch {peer} (height {remote})",
                  event="reorg.switched", peer=peer, height=remote,
                  blocks=accepted)
        return {"accepted": accepted, "errors": []}
    except Exception as e:  # noqa: BLE001
        # Rollback: delete new blocks and restore old ones from orphan.
        # Blobs of discarded blocks - mark unused, otherwise the GC
        # will not touch them (audit 17, M-3).
        for b in chain.list_blocks(element_dir):
            if b["seq"] > ancestor:
                try:
                    h, _d, _t, _n = chain.read_block(b["path"])
                    blobs.mark_unused(h.get("state_path"))
                except Exception as exc:  # noqa: BLE001
                    log.event(f"[Reorg] ! blob mark of the discarded block: {exc}",
                              event="reorg.blob_unmark_failed", level="warn",
                              seq=b.get("seq"))
                try:
                    os.remove(b["path"])
                except OSError:
                    pass
        chain.restore_blocks(removed)
        for b in removed:
            try:
                h, _d, _t, _n = chain.read_block(b["path"])
                blobs.mark_used(h.get("state_path"))
            except Exception as exc:  # noqa: BLE001
                log.event(f"[Reorg] ! blob mark after restore: {exc}",
                          event="reorg.blob_restore_failed", level="warn",
                          seq=b.get("seq"))
        log.event(f"[Reorg] FAIL error ({e}); restored the previous branch",
                  event="reorg.failed", level="error", peer=peer)
        return {"accepted": 0, "errors": [str(e)]}


def catch_up_chain(*, busy, local_head, peer_heights, sync_from_peer,
                   bad_cooldown: float, max_rounds: int, bad_peers=None) -> dict:
    """Catch up with the longest chain among peers, repeating while one is ahead.

    While catching up the master is busy: no new work is issued, so workers carry
    results to other masters. The height poll runs BEFORE busy on purpose -
    unreachable peers must not stop task issuance (audit-11, F-04).
    """
    bad_peers = bad_peers if bad_peers is not None else peer_budget.app_bad_peers()
    accepted = 0
    rounds = 0
    while rounds < max_rounds:
        # Height poll - BEFORE BUSY: unreachable peers must not stop task
        # issuance (audit-11, F-04).
        local, _ = local_head()
        heights = peer_heights()
        if not heights:
            return {"ok": True, "height": local, "rounds": rounds,
                    "accepted": accepted}
        peer, remote = max(heights, key=lambda x: x[1])
        if remote <= local:
            return {"ok": True, "height": local, "rounds": rounds,
                    "accepted": accepted}

        log.event(f"[CatchUp] {peer} height {remote} > local {local} - catching up",
                  event="sync.catching_up", peer=peer, height=remote, local=local)
        busy.set()
        try:
            res = sync_from_peer(peer)
        finally:
            busy.clear()
        rounds += 1
        accepted += res.get("accepted", 0)
        budget_hit = bool(res.get("budget_exceeded"))
        if budget_hit:
            # This is our own limit, not the peer's fault: do not quarantine it.
            log.event(f"[CatchUp] {peer}: recompute budget exhausted - "
                      f"catch-up postponed, peer not quarantined",
                      event="sync.budget_exhausted", level="warn", peer=peer)
            break
        if not res.get("ok") or res.get("accepted", 0) == 0:
            bad_peers.mark(peer, bad_cooldown)
            log.event(f"[CatchUp] {peer} not caught up ({res.get('errors')}), "
                      f"excluding for {bad_cooldown} s",
                      event="sync.peer_excluded", level="warn", peer=peer)

    local, _ = local_head()
    return {"ok": False, "height": local, "rounds": rounds,
            "accepted": accepted}


def sync_from_peer(peer: str, *, cfg, client, fetch_block, accept_block,
                   verify_budget_error, local_head, bad_peer, prune_mempool,
                   sync_stage, reorg_from_peer, fork_limits, tr,
                   bad_cooldown: float, bad_peers=None) -> dict:
    """One catch-up pass with an already normalised peer.

    A block that fails acceptance means either another branch (search the common
    ancestor and apply it) or a peer feeding incompatible blocks (quarantine it).
    Our own node-wide recompute budget is not the peer's fault: it never
    quarantines a peer.
    """
    bad_peers = bad_peers if bad_peers is not None else peer_budget.app_bad_peers()
    try:
        r = peer_http.get(f"{peer}/chain/height", client=client())
        r.raise_for_status()
        info = r.json()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "accepted": 0, "errors": [f"{peer}: {e}"]}

    if info.get("element") != cfg["element"]:
        return {"ok": False, "accepted": 0,
                "errors": [f"{peer}: element {info.get('element')} != "
                           f"{cfg['element']}"]}

    remote = int(info.get("height", 0))
    accepted, errors = 0, []
    budget_exceeded = False
    while True:
        local, head = local_head()
        if local >= remote:
            break
        seq = local + 1
        data = fetch_block(peer, seq)
        if data is None:
            errors.append(f"block {seq}: not downloaded (HTTP or size)")
            break
        try:
            ok, why = accept_block(peer, seq, head, data)
        except verify_budget_error as e:
            # Our own node-wide limit, not the peer's fault: no quarantine.
            errors.append(str(e))
            budget_exceeded = True
            break
        except Exception as e:  # noqa: BLE001
            # A broken block must not stop acceptance: an exception is the peer's fault
            errors.append(f"block {seq}: {type(e).__name__}: {e}")
            bad_peers.mark(peer, bad_cooldown)
            break
        if not ok:
            text = "; ".join(why)
            if is_fork_conflict(text) and remote > local:
                ancestor = reorg.find_fork_ancestor(
                    cfg, chain_handle, peer, local,
                    fetch_block=fetch_block,
                    depth=fork_limits[0],
                    max_bytes=fork_limits[1],
                    max_sec=fork_limits[2])
                if ancestor is not None:
                    log.event(f"[Fork] {peer} offers another branch, "
                              f"common ancestor {ancestor}",
                              event="sync.fork_found", peer=peer, ancestor=ancestor)
                    res = reorg_from_peer(peer, ancestor, remote)
                    accepted += res.get("accepted", 0)
                    errors.extend(res.get("errors", []))
                    break
                # No common ancestor found within the budget: this is not another
                # branch but a peer feeding incompatible blocks.
                bad_peer(peer, tr("no common ancestor found within the "
                                   "search budget"))
                log.event(f"[Fork] {peer}: no common ancestor within "
                          f"{fork_limits[0]} blocks - peer quarantined",
                          event="sync.no_ancestor", level="warn", peer=peer,
                          depth=fork_limits[0])
            errors.append(f"block {seq}: {text}")
            break
        accepted += 1

    if accepted:
        prune_mempool("block from the network")
        sync_stage("block from the network")
    return {"ok": not errors, "accepted": accepted, "errors": errors,
            "budget_exceeded": budget_exceeded}


def reorg_from_peer(peer: str, ancestor: int, remote: int, *, cfg, busy,
                    chain_lock, bad_peer, accept_block, local_head,
                    requeue_orphan_txs, prune_mempool, sync_stage,
                    block_max_bytes: int, max_blocks: int, max_bytes: int,
                    deadline_sec: float, tr, trf, fetch_blob) -> dict:
    """Switch to a peer branch: download, precheck, then apply under the lock.

    While switching no work is issued (busy) and no own block is written: the
    chain lock serialises reorg with block writing in submit-result. The branch
    is downloaded BEFORE the lock - the network under the lock freezes both.
    """
    def expected_n(seq: int) -> int:
        """Cluster size for a height by the schedule (same as task issuance)."""
        return int(taskqueue.stage_for_height(max(0, int(seq) - 1), cfg)["n_atoms"])
    element_dir = cfg["output_dir"]
    log.event(f"[Reorg] branch of {peer} is longer: common ancestor {ancestor}, "
              f"catching up to {remote}",
              event="sync.branch_longer", peer=peer, ancestor=ancestor, height=remote)

    # While switching the branch no new work is issued (BUSY) and no own block
    # is written: CHAIN_LOCK serialises reorg with block writing in submit-result.
    # The branch is downloaded BEFORE the lock: the network under CHAIN_LOCK freezes
    # both own block writing and submit-result.
    span = int(remote) - int(ancestor)
    if span <= 0:
        return {"accepted": 0,
                "errors": [tr("the branch is not longer than the local one")]}
    if span > max_blocks:
        bad_peer(peer, trf("branch {span} blocks > {max}",
                            span=span, max=max_blocks))
        return {"accepted": 0,
                "errors": [trf("branch {span} blocks > {max}",
                               span=span, max=max_blocks)],
                "reason_code": rc.BRANCH_TOO_LONG}
    branch = []
    total_bytes = 0
    for seq in range(ancestor + 1, remote + 1):
        data = peer_http.fetch_block(peer, seq, limit_bytes=block_max_bytes)
        if data is None:
            bad_peer(peer, trf("block {seq} was not downloaded", seq=seq))
            return {"accepted": 0,
                    "errors": [trf("block {seq} was not downloaded", seq=seq)]}
        total_bytes += len(data)
        if total_bytes > max_bytes:
            bad_peer(peer, tr("the branch exceeds the reorg budget"))
            return {"accepted": 0,
                    "errors": [tr("the branch exceeds the reorg budget")]}
        branch.append((seq, data))

    # Phase 1: branch check before rollback. If it fails, our chain is untouched.
    try:
        reorg.precheck_branch(cfg, chain_handle, peer, ancestor, branch,
                                  fetch_blob=fetch_blob,
                                  expected_n=expected_n,
                                  blobs=blobs_mod.app_blobs())
    except Exception as e:  # noqa: BLE001
        bad_peer(peer, trf("the branch failed precheck: {err}", err=e))
        log.event(f"[Reorg] FAIL {peer}: branch failed precheck ({e}) - "
                  f"own chain untouched",
                  event="sync.precheck_failed", level="error", peer=peer,
                  code=rc.BRANCH_PRECHECK)
        return {"accepted": 0,
                "errors": [trf("the branch failed precheck: {err}", err=e)],
                "reason_code": rc.BRANCH_PRECHECK}

    busy.set()
    try:
        with chain_lock:
            return reorg_locked(
                peer, ancestor, remote, element_dir, branch,
                cfg=cfg, chain=chain_handle, blobs=blobs_mod.app_blobs(),
                accept_block=accept_block, local_head=local_head,
                requeue_orphan_txs=requeue_orphan_txs,
                deadline_sec=deadline_sec, trf=trf)
    finally:
        busy.clear()
        # The mempool came back with the branch - clean already included tx, even
        # if the reorg failed (otherwise stale tx keep hanging).
        try:
            prune_mempool("reorg")
        except Exception as e:  # noqa: BLE001
            log.event(f"[Reorg] ! prune: {e}", event="sync.prune_failed",
                      level="warn")
        # The stage may have changed with the height; calling _sync_stage under
        # CHAIN_LOCK is forbidden - it takes task_queue_lock (reverse order).
        try:
            sync_stage("reorg")
        except Exception as e:  # noqa: BLE001
            log.event(f"[Reorg] ! stage: {e}", event="sync.stage_failed",
                      level="warn")
