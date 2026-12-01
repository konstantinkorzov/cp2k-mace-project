"""Reorg: switching the local chain to a longer branch of a peer.

The sequence is fixed: rollback to the common ancestor, return the transfer
transactions of the short branch to the mempool, catch up block by block, and on
any failure roll the branch back. Everything comes in as arguments - the chain
handle, the blob bookkeeping, the acceptance callback, the frame cleanup - so the
module owns the procedure and the master keeps the policy (deadlines, budgets).
"""

import os
import time

from . import frames
from . import peer_budget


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
        print(f"[Reorg] rolled back {len(removed)} block(s) of the short branch")
        for b in removed:
            try:
                h, _d, _t, _n = chain.read_block(b["orphan_path"])
                blobs.mark_unused(h.get("state_path"))
            except Exception:  # noqa: BLE001
                pass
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
        dropped = frames.drop_orphan(removed, CONFIG, chain_mod)
        if dropped:
            print(f"[Reorg] removed frames of the discarded branch: {dropped}")
        print(f"[Reorg] OK switched to branch {peer} (height {remote})")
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
                except Exception:  # noqa: BLE001
                    pass
                try:
                    os.remove(b["path"])
                except OSError:
                    pass
        chain.restore_blocks(removed)
        for b in removed:
            try:
                h, _d, _t, _n = chain.read_block(b["path"])
                blobs.mark_used(h.get("state_path"))
            except Exception:  # noqa: BLE001
                pass
        print(f"[Reorg] FAIL error ({e}); restored the previous branch")
        return {"accepted": 0, "errors": [str(e)]}


def catch_up_chain(*, busy, local_head, peer_heights, sync_from_peer,
                   bad_cooldown: float, max_rounds: int, bad_peers=None,
                   log=print) -> dict:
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

        log(f"[CatchUp] {peer} height {remote} > local {local} - catching up")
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
            log(f"[CatchUp] {peer}: recompute budget exhausted - "
                  f"catch-up postponed, peer not quarantined")
            break
        if not res.get("ok") or res.get("accepted", 0) == 0:
            bad_peers.mark(peer, bad_cooldown)
            log(f"[CatchUp] {peer} not caught up ({res.get('errors')}), "
                  f"excluding for {bad_cooldown} s")

    local, _ = local_head()
    return {"ok": False, "height": local, "rounds": rounds,
            "accepted": accepted}
