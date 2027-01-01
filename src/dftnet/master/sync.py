"""Reorg: switching the local chain to a longer branch of a peer.

The sequence is fixed: rollback to the common ancestor, return the transfer
transactions of the short branch to the mempool, catch up block by block, and on
any failure roll the branch back. Everything comes in as arguments - the chain
handle, the blob bookkeeping, the acceptance callback, the frame cleanup - so the
module owns the procedure and the master keeps the policy (deadlines, budgets).
"""

import functools
import hashlib
import os
import threading
import time
from typing import Any, Callable

from .. import chain as chain_handle
from ..core import log
from ..core import reasons as rc
from ..protocol.block import parse_block_time, validate_header
from ..protocol.hashing import dft_sha256, tx_root_of
from . import blobs as blobs_mod
from . import branch_backup, forks, frames, peer_budget, peer_http, reorg
from . import trusted_masters as trusted_mod
from . import verify_cancel
from .dft_status import RECENT_WINDOW

# How many unverified blocks one trusted master is asked about per refresh.
# A ping cycle runs every minute; 30 covers the whole task window at once and
# stays well below the peer's per-minute read budget (120).
TRUSTED_CLAIM_BATCH = 30

# One unverified long branch at a time: a second branch kept in memory while
# the first is being checked would spend the node's CP2K budget twice.
_LONG_SLOT = threading.Lock()


def _progress(cfg: dict, *, peer: str, ancestor: int, remote: int,
              tip_block_id: str | None = None, **fields) -> dict | None:
    """Best-effort candidate progress for the panel (never breaks a reorg)."""
    element_dir = cfg.get("output_dir")
    if not element_dir:
        return None
    try:
        return forks.app_forks().progress(
            str(element_dir), peer=peer, ancestor=int(ancestor),
            tip_seq=int(remote), tip_block_id=tip_block_id, **fields)
    except Exception as e:  # noqa: BLE001
        log.event(f"[Fork] candidate progress: {e}",
                  event="sync.progress_failed", level="debug")
        return None


def _candidate_done(cfg: dict, *, peer: str, ancestor: int, remote: int,
                    tip_block_id: str | None = None) -> int:
    """Forget a finished or failed candidate branch (best-effort)."""
    element_dir = cfg.get("output_dir")
    if not element_dir:
        return 0
    try:
        return forks.app_forks().forget(
            str(element_dir), tip_block_id=tip_block_id or None,
            peer=peer, ancestor=int(ancestor), tip_seq=int(remote))
    except Exception as e:  # noqa: BLE001
        log.event(f"[Fork] candidate cleanup: {e}",
                  event="sync.progress_failed", level="debug")
        return 0


def is_fork_conflict(text: str) -> bool:
    """An error means diverged branches (v5: prev_id; old: prev_sha256)."""
    return ("prev_id does not match" in text or "prev_sha256" in text)


def _is_missing_blob(why) -> bool:
    """Did the peer refuse to serve a state blob (a peer fault, not a lie)?"""
    return any(str(w).startswith("peer did not give blob")
               for w in (why or []))


def _is_system_failure(why) -> bool:
    """Was the local verification stopped (OOM/timeout/cancel)?

    Such a failure says nothing about the branch: the peer is not blamed
    and the candidate stays as a retry, not as a proven lie.
    """
    return any(str(w).startswith(("system:", "cancelled"))
               for w in (why or []))


def branch_identity(chain, element_dir: str, branch: list,
                    ancestor: int) -> str | None:
    """The forkid a branch must carry: its own for a genesis fork, OURS otherwise.

    v24: the identity of a chain is the `block_id` of its block 1. A branch from
    height 0 is another chain, so its own block 1 defines the id; a branch above
    a shared ancestor must continue OUR chain, so the expected id is ours. Pass 1
    used to run with `None` for the second case and checked the branch
    transactions against nothing (audit 2026-12-05, F-02).

    Returns None only when nothing can be derived (a broken branch): the
    precheck reports that as a problem of the block.
    """
    if not branch:
        return None
    try:
        header = chain.read_block_bytes(branch[0][1])[0]
    except Exception:  # noqa: BLE001 - the precheck reports the broken block
        header = {}
    if int(ancestor) == 0:
        return header.get("block_id")
    try:
        own = chain.forkid(element_dir)
    except Exception:  # noqa: BLE001 - a stand-in chain without identity
        own = None
    return own


def reorg_locked(peer: str, ancestor: int, remote: int, element_dir: str,
                 branch: list | None, *, cfg: dict, chain, blobs,
                 store_block, local_head, requeue_orphan_txs,
                 deadline_sec: float, trf, branch_work: int | None = None,
                 ancestor_block_id: str | None = None,
                 branch_verified: bool = True,
                 verified_from: int | None = None,
                 verified_seqs: set[int] | None = None,
                 trusted_seqs: set[int] | None = None) -> dict:
    """Apply an already verified branch under the chain lock (caller holds it).

    Pass 3 of the reorg: the hashes were checked by `reorg.precheck_branch` and
    the physics by the deep pass (CP2K, outside the lock), so here the blocks are
    only moved in. The lock is held for file moves, not for hours of DFT - the
    window in which our chain is inconsistent stays as short as the branch.

    `verified_from` is the first sequence that passed the CP2K window check; the
    older branch blocks are applied structurally and marked unverified, so the
    lazy verifier checks them at random afterwards. `verified_seqs`, when given,
    is the exact set of heights that passed CP2K (the early-switch rule: the
    branch is applied as soon as its verified work beats ours, while the rest
    of the tail window and the older blocks keep being checked by the lazy
    verifier). `None` keeps the old meaning (every applied block was verified).

    Work is compared verified against verified: `branch_work` passed by the
    caller is the work of the CP2K-checked blocks only, and `branch_verified`
    says that it is verified work (not a header claim). Our side counts only
    blocks whose exact `block_id` passed CP2K here; a structural tail we never
    checked cannot defend the chain.

    A failure restores the previous branch from orphan and marks the blobs of the
    discarded blocks unused, otherwise the GC never frees them (audit 17, M-3).
    """
    # Our chain kept growing while the branch was verified (that is the point of
    # the two passes). With the work metric the branch may still be heavier, so a
    # higher local height alone is not a reason to abort: compare the work of the
    # two segments above the same ancestor again, under the lock.
    local, _head = local_head()
    if branch_work is None:
        if int(local) >= int(remote):
            log.event(f"[Reorg] {peer}: branch to {remote} is not needed any more "
                      f"(own height {local})",
                      event="reorg.stale", peer=peer, height=remote, local=local)
            return {"accepted": 0, "errors": [], "stale": True}
    else:
        if int(local) < int(ancestor):
            return {"accepted": 0, "errors": [], "stale": True}
        if int(ancestor) > 0:
            found = forks.local_block(chain, element_dir, int(ancestor))
            if found is None or str(found["block_id"]) != str(ancestor_block_id or ""):
                log.event(f"[Reorg] {peer}: ancestor {ancestor} is not ours any more",
                          event="reorg.stale", peer=peer, ancestor=ancestor)
                return {"accepted": 0, "errors": [], "stale": True}
        if branch_verified:
            floor = forks.local_verified_work(chain, element_dir,
                                              int(ancestor),
                                              cfg.get("dft_status"))
        else:
            floor = forks.local_segment_work(chain, element_dir, int(ancestor))
        if int(branch_work) <= int(floor):
            log.event(f"[Reorg] {peer}: branch is not better any more "
                      f"({branch_work} <= {floor} verified work)",
                      event="reorg.stale", peer=peer, height=remote, local=local,
                      branch_work=branch_work, local_verified=floor)
            return {"accepted": 0, "errors": [], "stale": True}

    removed, txs = chain.truncate_chain(element_dir, ancestor)
    status = cfg.get("dft_status")
    backup: dict = {}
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
        if status is not None:
            try:
                backup = branch_backup.save(
                    element_dir, ancestor=int(ancestor),
                    old_height=int(local), peer=peer, removed=removed,
                    status=status, reason="reorg")
                log.event(f"[Reorg] old verified branch saved for rollback "
                          f"(height {local}, {len(removed)} block(s))",
                          event="reorg.backup_saved", peer=peer,
                          old_height=int(local), blocks=len(removed))
            except Exception as e:  # noqa: BLE001 - a backup failure is loud
                log.event(f"[Reorg] ! could not save the old branch: {e}; "
                          f"the switch is refused",
                          event="reorg.backup_failed", level="error")
                try:
                    chain.restore_blocks(removed)
                    for b in removed:
                        h, _d, _t, _n = chain.read_block(b["path"])
                        blobs.mark_used(h.get("state_path"))
                except Exception as exc:  # noqa: BLE001
                    log.event(f"[Reorg] ! cannot put the old branch back: {exc}",
                              event="reorg.restore_failed", level="error")
                return {"accepted": 0,
                        "errors": [f"could not save the old branch: {e}"]}
    elif branch_backup.load(element_dir) is not None:
        branch_backup.clear(element_dir)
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
            problems = store_block(peer, seq, data)
            if problems:
                raise RuntimeError(f"block {seq}: {'; '.join(problems)}")
            if status is not None:
                if verified_seqs is not None:
                    verified_here = (bool(branch_verified)
                                     and int(seq) in verified_seqs)
                else:
                    verified_here = bool(branch_verified) and (
                        verified_from is None or int(seq) >= int(verified_from))
                try:
                    header, _dft, _txs, _names = chain.read_block_bytes(data)
                    bid = str(header.get("block_id") or "")
                except Exception:  # noqa: BLE001 - no status claim without a header
                    bid = ""
                if bid:
                    if (verified_here and trusted_seqs is not None
                            and int(seq) in trusted_seqs):
                        # Verified by a TRUSTED master's CP2K claim during the
                        # deep pass, not by this node's own CP2K: record the
                        # trusted source so cp2k_verified stays false and we
                        # never re-advertise it as our own CP2K claim.
                        status.mark_trusted(
                            int(seq), bid,
                            source=f"trusted:{trusted_mod.host_of(peer)}",
                            reason="cp2k claim of a trusted master")
                    else:
                        status.mark(int(seq), bid, verified_here, source=peer)
            accepted += 1
        # Frames of the discarded branch - only after a successful switch:
        # on rollback blocks are restored from orphan, and the frames would already be
        # lost. With a rollback copy the old frames stay intact too.
        dropped = 0
        if not backup:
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
        restored_paths: set[str] = set()
        for b in removed:
            try:
                h, _d, _t, _n = chain.read_block(b["path"])
                rel = h.get("state_path")
                blobs.mark_used(rel)
                if rel:
                    restored_paths.add(str(rel))
            except Exception as exc:  # noqa: BLE001
                log.event(f"[Reorg] ! blob mark after restore: {exc}",
                          event="reorg.blob_restore_failed", level="warn",
                          seq=b.get("seq"))
        if backup and status is not None:
            status.restore_above(int(ancestor), backup.get("status") or {})
        if backup:
            branch_backup.clear(element_dir, keep=restored_paths)
        log.event(f"[Reorg] FAIL error ({e}); restored the previous branch",
                  event="reorg.failed", level="error", peer=peer)
        return {"accepted": 0, "errors": [str(e)]}


def refresh_trusted_claims(peer: str, *, cfg: dict, blocks: list[dict],
                           status: Any, fetch_claim: Callable[[str, int], str],
                           limit: int = TRUSTED_CLAIM_BATCH) -> dict:
    """Re-read the CP2K claims of a trusted master for blocks we already hold.

    X-CP2K-Verified travels with the block bytes, so it was seen only when the
    block was downloaded from that peer. Catch-up picks ONE peer of the top
    height and never runs again once the heights match: a block taken from a
    peer that does not stamp the header stayed "structural only" even after a
    trusted master verified the same block. Ask the trusted peer for the header
    of the newest unverified blocks and accept the claim only for the exact
    block_id we hold (a branch block gives another id and never matches).
    """
    out: dict = {"checked": 0, "marked": 0, "errors": []}
    if status is None or not trusted_mod.is_trusted(cfg, peer):
        return out
    todo: list[tuple[int, str]] = []
    for b in reversed(list(blocks or [])):
        seq = int(b.get("seq") or 0)
        bid = str(b.get("block_id") or "").strip().lower()
        if seq <= 1 or len(bid) != 64:
            continue
        if status.is_verified(seq, bid):
            continue
        todo.append((seq, bid))
        if len(todo) >= max(1, int(limit)):
            break
    source = f"trusted:{trusted_mod.host_of(peer)}"
    for seq, bid in todo:
        try:
            claim = str(fetch_claim(peer, seq) or "").strip().lower()
        except peer_http.PeerRateLimited as e:
            out["errors"].append(f"block {seq}: {e}")
            break
        except Exception as e:  # noqa: BLE001 - one peer must not stop the node
            out["errors"].append(f"block {seq}: {peer_http.short_error(e)}")
            break
        out["checked"] += 1
        if claim == bid:
            # The local CP2K of this block may finish while the claim request
            # is in flight: mark_trusted refuses, under the status lock, to
            # replace a verified local record of the same block with a trusted
            # claim (audit 2026-12-29, A-1). `marked` counts only records
            # actually written.
            wrote = status.mark_trusted(
                seq, bid, source=source,
                reason="cp2k claim of a trusted master")
            # Stop a local CP2K run on this exact block if one is in flight:
            # its result is no longer needed.
            stopped = verify_cancel.cancel(bid)
            if stopped:
                log.event(f"[Peer] {peer}: block {seq} verified by a trusted "
                          f"master - stopped {stopped} local CP2K run(s)",
                          event="trusted.claim_cancelled", level="info",
                          peer=peer, seq=seq, stopped=stopped)
            if wrote:
                out["marked"] += 1
    if out["marked"]:
        log.event(f"[Peer] {peer}: {out['marked']} block(s) marked verified "
                  f"by a trusted master's CP2K claim",
                  event="trusted.claims", level="info", peer=peer,
                  marked=out["marked"])
    return out


def catch_up_chain(*, busy, local_head, peer_heights, sync_from_peer,
                   bad_cooldown: float, max_rounds: int, bad_peers=None,
                   is_trusted: Callable[[str], bool] | None = None) -> dict:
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
        # Among peers at the same top height prefer a trusted master: its block
        # answer carries the CP2K claim, so the synced blocks are verified
        # without running CP2K here. The first peer in the list was chosen
        # before and a peer that does not stamp the header (often first) hid
        # the trusted master's verification.
        remote = max(h for _p, h in heights)
        at_top = [p for p, h in heights if h == remote]
        peer = next((p for p in at_top
                     if is_trusted is not None and is_trusted(p)), at_top[0])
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
        if res.get("blob_missing"):
            # The peer has the block but did not serve its state (temporary 404,
            # GC or quota). Not a faulty peer: retry later; push may deliver it.
            log.event(f"[CatchUp] {peer}: state blob not served - "
                      f"peer not quarantined, retry later",
                      event="sync.blob_missing", level="warn", peer=peer)
            break
        if res.get("rate_limited"):
            # The peer's per-IP read budget, not a lie: quarantining an honest
            # peer here left a fresh node with nobody to catch up from while a
            # stale branch could be pushed in.
            log.event(f"[CatchUp] {peer}: rate limited by the peer - "
                      f"not quarantined, retry later",
                      event="sync.rate_limited", level="info", peer=peer)
            break
        if not res.get("ok") or (res.get("accepted", 0) == 0
                                  and not res.get("stale")):
            if res.get("ignored") or res.get("not_heavier"):
                # Another chain or a lighter branch: not a faulty peer.
                break
            bad_peers.mark(peer, bad_cooldown)
            log.event(f"[CatchUp] {peer} not caught up ({res.get('errors')}), "
                      f"excluding for {bad_cooldown} s",
                      event="sync.peer_excluded", level="warn", peer=peer)

    local, _ = local_head()
    return {"ok": False, "height": local, "rounds": rounds,
            "accepted": accepted}


def sync_from_peer(peer: str, *, cfg, client, fetch_block, accept_block,
                   verify_budget_error, local_head, bad_peer, prune_mempool,
                   sync_stage=None, reorg_from_peer, fork_limits, tr,
                   bad_cooldown: float, bad_peers=None,
                   observe_fork: Callable | None = None) -> dict:
    """One catch-up pass with an already normalised peer.

    A block that fails acceptance means either another branch (search the common
    ancestor and apply it) or a peer feeding incompatible blocks (quarantine it).
    Our own node-wide recompute budget is not the peer's fault: it never
    quarantines a peer.
    """
    bad_peers = bad_peers if bad_peers is not None else peer_budget.app_bad_peers()
    try:
        r = peer_http.get(f"{peer}/chain/height", client=client(),
                          element=str(cfg.get("element") or ""))
        if getattr(r, "status_code", None) == 404:
            # The peer has no chain for our element on disk (it is configured
            # for another one). Not a fault: just not a peer of this chain.
            return {"ok": True, "accepted": 0, "ignored": True,
                    "errors": [f"{peer}: no chain for element "
                               f"{cfg.get('element')}"]}
        if getattr(r, "status_code", None) == 429:
            return {"ok": False, "accepted": 0, "rate_limited": True,
                    "retry_after": peer_http.retry_after_seconds(r),
                    "errors": [f"{peer}: HTTP 429 (rate limited)"]}
        r.raise_for_status()
        info = r.json()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "accepted": 0,
                "errors": [f"{peer}: {peer_http.short_error(e)}"]}
    if not isinstance(info, dict):
        return {"ok": False, "accepted": 0,
                "errors": [f"{peer}: /chain/height answer is not an object"]}

    if info.get("element") != cfg["element"]:
        return {"ok": False, "accepted": 0,
                "errors": [f"{peer}: element {info.get('element')} != "
                           f"{cfg['element']}"]}

    height = info.get("height", 0)
    if type(height) is not int or height < 0:
        return {"ok": False, "accepted": 0,
                "errors": [f"{peer}: height {height!r} is not an integer >= 0"]}
    remote = height
    local, head = local_head()
    peer_head = str(info.get("head_sha256") or "")
    local_id = chain_handle.forkid(cfg["output_dir"])
    peer_id = str(info.get("forkid") or "")
    # The genesis is consensus, not a choice: block 1 is built from the one
    # rule and this node's id is in `cfg["genesis_id"]`. A peer advertising
    # another id is
    # another network - ignore it, however heavy it claims to be. Never adopt a
    # foreign genesis, not even on an (impossible after startup seeding) empty
    # chain: that is exactly the trust anchor this rule removes.
    expected = local_id or str(cfg.get("genesis_id") or "")
    if peer_id and expected and peer_id != expected:
        log.event(f"[Sync] {peer}: another genesis ({peer_id[:16]}...) - "
                  f"ignored; this node is {expected[:16]}...",
                  event="sync.foreign_genesis", level="info", peer=peer)
        return {"ok": True, "accepted": 0, "ignored": True,
                "errors": [f"{peer}: another genesis - ignored"]}
    # Equal height with another head is a fork too. Headers are cheap: rank the
    # branch and touch it only if it is HEAVIER than our segment (n^3 * time),
    # not merely longer. A tie keeps the incumbent (first-seen).
    if remote <= local:
        if observe_fork is not None and peer_head and peer_head != head:
            observed = observe_fork(peer, remote, peer_head)
            if observed.get("ok") and observed.get("better") \
                    and observed.get("ancestor") is not None:
                try:
                    res = reorg_from_peer(peer, observed["ancestor"], remote)
                except peer_http.PeerRateLimited as e:
                    return {"ok": False, "accepted": 0, "rate_limited": True,
                            "retry_after": e.retry_after,
                            "errors": [str(e)]}
                return {"ok": not res.get("errors"),
                        "accepted": res.get("accepted", 0),
                        "errors": res.get("errors", []),
                        "stale": bool(res.get("stale")),
                        "budget_exceeded": bool(res.get("budget_exceeded")),
                        "not_heavier": bool(res.get("not_heavier"))}
            if observed.get("ok") and not observed.get("better"):
                return {"ok": True, "accepted": 0, "not_heavier": True,
                        "errors": []}
        return {"ok": True, "accepted": 0, "errors": []}
    accepted, errors = 0, []
    budget_exceeded = False
    stale = False
    blob_missing = False
    rate_limited = False
    retry_after = 0.0
    verified_tail: list[tuple[int, str]] = []
    while True:
        local, head = local_head()
        if local >= remote:
            break
        seq = local + 1
        try:
            data = fetch_block(peer, seq)
        except peer_http.PeerRateLimited as e:
            # The peer's temporary read limit: keep the accepted prefix, do not
            # mark the block missing and do not quarantine the peer.
            rate_limited = True
            retry_after = max(retry_after, e.retry_after)
            errors.append(f"block {seq}: {e}")
            break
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
            if "already exists" in text:
                # Two catch-up passes ran at once (the start-up thread and the
                # ping loop) and the other one wrote this height first. The block
                # is in OUR chain and was accepted there - the peer told the
                # truth, and quarantining it for our own race would cost a
                # joining node its only peer.
                accepted += 1
                continue
            # A state blob that the peer does not serve is not a lie: the block
            # may be fine and a push may still bring it. Retry later instead of
            # excluding the peer for minutes.
            if any(str(w).startswith("peer did not give blob") for w in why):
                blob_missing = True
                errors.append(f"block {seq}: {text}")
                break
            if is_fork_conflict(text) and remote > local:
                ancestor = None
                observed = (observe_fork(peer, remote, peer_head)
                            if observe_fork is not None else None)
                if observed is not None and observed.get("long_branch") \
                        and observed.get("ancestor") is not None:
                    # Long branch (> the header window): the ancestor is proven
                    # by the header walk; reorg_from_peer verifies the branch
                    # from its tip downward under the work rule.
                    ancestor = observed.get("ancestor")
                if observed is not None and observed.get("ok"):
                    if not observed.get("better"):
                        log.event(f"[Fork] {peer}: branch is not heavier "
                                  f"({observed.get('work')} <= "
                                  f"{observed.get('local_work')}) - kept ours",
                                  event="sync.branch_lighter", peer=peer)
                        errors.append("branch is not heavier")
                        break
                    ancestor = observed.get("ancestor")
                if ancestor is None:
                    try:
                        ancestor = reorg.find_fork_ancestor(
                            cfg, chain_handle, peer, local,
                            fetch_block=fetch_block,
                            depth=fork_limits[0],
                            max_bytes=fork_limits[1],
                            max_sec=fork_limits[2])
                    except peer_http.PeerRateLimited as e:
                        rate_limited = True
                        retry_after = max(retry_after, e.retry_after)
                        errors.append(str(e))
                        break
                if ancestor is not None:
                    log.event(f"[Fork] {peer} offers another branch, "
                              f"common ancestor {ancestor}",
                              event="sync.fork_found", peer=peer, ancestor=ancestor)
                    try:
                        res = reorg_from_peer(peer, ancestor, remote)
                    except peer_http.PeerRateLimited as e:
                        rate_limited = True
                        retry_after = max(retry_after, e.retry_after)
                        errors.append(str(e))
                        break
                    if res.get("reset"):
                        # Our newborn chain is gone and the tip is the common
                        # ancestor: the loop below fetches forward normally.
                        verified_tail = list(res.get("verified_tail") or [])
                        continue
                    accepted += res.get("accepted", 0)
                    if res.get("stale"):
                        # Our own chain grew past the branch while it was being
                        # verified (the deep pass runs unlocked on purpose). No
                        # reorg is needed and the peer did nothing wrong.
                        stale = True
                        break
                    if res.get("budget_exceeded"):
                        budget_exceeded = True
                        break
                    if res.get("busy"):
                        # A taken verify slot: soft stop, no error, no quarantine.
                        break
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

    if verified_tail:
        status = cfg.get("dft_status")
        if status is not None:
            try:
                have = {int(b["seq"]): str(b.get("block_id") or "")
                        for b in chain_handle.list_blocks(cfg["output_dir"])}
            except Exception:  # noqa: BLE001
                have = {}
            for seq, bid in verified_tail:
                if have.get(int(seq)) == str(bid):
                    status.mark(int(seq), bid, True, source=peer)

    if accepted:
        prune_mempool("block from the network")
        if sync_stage is not None:
            sync_stage("block from the network")
    return {"ok": not errors, "accepted": accepted, "errors": errors,
            "budget_exceeded": budget_exceeded, "stale": stale,
            "blob_missing": blob_missing, "rate_limited": rate_limited,
            "retry_after": retry_after}


# Owner decision 2026-12-19 (local master policy, no consensus change):
# there is NO newborn/stale special case and no absolute reorg window. A long
# branch (span > max_blocks) goes through the same work rule as a short one:
# CP2K-verify from the tip downward until the verified work `n_atoms^3` above
# the common ancestor beats our verified work, then switch and catch up
# structurally (lazy verification continues to the end). A newborn chain with
# one own block is replaceable by that rule alone; a longer but lighter branch
# never wins. The old chain is saved by `_reset_to_ancestor` for rollback.


def _reset_to_ancestor(peer: str, ancestor: int, remote: int, *, cfg: dict,
                      local: int, block_max_bytes: int, fetch_blob: Callable,
                      bad_peer: Callable, requeue_orphan_txs: Callable | None,
                      tr: Callable, trf: Callable, proof_blocks: int = 1,
                      why: str = "branch",
                      fetch_block: Callable | None = None) -> dict:
    """Apply a long branch that already won by verified work (the join path).

    Called after `_verify_tail_before_reset` verified the peer branch from its
    tip downward until its CP2K work beat our verified work above the common
    ancestor. The chain is rolled back to the ancestor (the old branch is saved
    for rollback and its transactions go back to the mempool), the caller
    catches up structurally, and the verified tail is marked verified there.
    `proof_blocks` of the branch above the ancestor are structurally prechecked
    again as a cheap sanity gate; a peer that only claims a height cannot wipe
    a chain.
    """
    if int(local) <= int(ancestor):
        # Another catch-up pass (startup vs the ping loop) already rolled the
        # stub back: the tip IS the common ancestor, nothing to abandon.
        return {"accepted": 0, "errors": [], "reset": True,
                "ancestor": int(ancestor)}
    element_dir = cfg["output_dir"]
    fetch = fetch_block or functools.partial(
        peer_http.fetch_block, element=str(cfg.get("element") or ""))
    prefix: list[tuple[int, bytes]] = []
    for seq in range(int(ancestor) + 1,
                     int(ancestor) + 1 + max(1, int(proof_blocks))):
        if seq > int(remote):
            break
        data = fetch(peer, seq, limit_bytes=block_max_bytes)
        if data is None:
            log.event(f"[Sync] {peer}: {why} chain kept - block {seq} was not "
                      f"downloaded", event=f"sync.{why}_kept", level="warn",
                      peer=peer, block=seq)
            return {"accepted": 0,
                    "errors": [trf("block {seq} was not downloaded", seq=seq)]}
        prefix.append((seq, data))
    try:
        reorg.precheck_branch(cfg, chain_handle, peer, int(ancestor), prefix,
                              fetch_blob=fetch_blob,
                              blobs=blobs_mod.app_blobs(),
                              forkid=chain_handle.forkid(element_dir))
    except Exception as e:  # noqa: BLE001 - a broken block is the peer's fault
        bad_peer(peer, trf("the {kind} branch failed precheck: {err}",
                           kind=why, err=e))
        log.event(f"[Sync] {peer}: {why} chain kept - its first blocks failed "
                  f"the precheck ({e})", event=f"sync.{why}_kept",
                  level="warn", peer=peer, code=rc.BRANCH_PRECHECK)
        return {"accepted": 0,
                "errors": [trf("the branch failed precheck: {err}", err=e)],
                "reason_code": rc.BRANCH_PRECHECK}
    removed, txs = chain_handle.truncate_chain(element_dir, int(ancestor))
    status = cfg.get("dft_status")
    backup: dict = {}
    if removed:
        for b in removed:
            try:
                h, _d, _t, _n = chain_handle.read_block(b["orphan_path"])
                blobs_mod.app_blobs().mark_unused(h.get("state_path"))
            except Exception as e:  # noqa: BLE001 - a stale mark only leaks disk
                log.event(f"[Sync] ! blob mark of the abandoned block: {e}",
                          event="sync.newborn_blob_unmark_failed", level="warn")
        if status is not None:
            try:
                backup = branch_backup.save(
                    element_dir, ancestor=int(ancestor), old_height=int(local),
                    peer=peer, removed=removed, status=status,
                    reason=f"reset-{why}")
                log.event(f"[Sync] old {why} chain saved for rollback "
                          f"(height {local}, {len(removed)} block(s))",
                          event="reorg.backup_saved", peer=peer,
                          old_height=int(local), blocks=len(removed))
            except Exception as e:  # noqa: BLE001
                log.event(f"[Sync] ! could not save the old {why} chain: {e}; "
                          f"the reset is refused",
                          event="reorg.backup_failed", level="error")
                try:
                    chain_handle.restore_blocks(removed)
                    for b in removed:
                        h, _d, _t, _n = chain_handle.read_block(b["path"])
                        blobs_mod.app_blobs().mark_used(h.get("state_path"))
                except Exception as exc:  # noqa: BLE001
                    log.event(f"[Sync] ! cannot put the old {why} chain back: "
                              f"{exc}", event="reorg.restore_failed",
                              level="error")
                return {"accepted": 0,
                        "errors": [f"could not save the old branch: {e}"]}
    if status is not None:
        status.drop_above(int(ancestor))
    if txs and requeue_orphan_txs is not None:
        requeue_orphan_txs(txs)
    if not backup:
        frames.drop_orphan(removed, cfg, chain_handle)
    log.event(f"[Sync] {peer}: {why} chain ({local} blocks) abandoned for its "
              f"chain (height {remote}) - catching up from {ancestor}",
              event=f"sync.{why}_reset", level="info", peer=peer,
              blocks=len(removed), ancestor=int(ancestor), height=int(remote))
    return {"accepted": 0, "errors": [], "reset": True,
            "ancestor": int(ancestor)}


def head_is_stale(cfg: dict, chain: Any, stale_sec: float,
                  now: float | None = None) -> bool:
    """Has this node produced no block for `stale_sec`? (0 - never stale)"""
    if stale_sec is None or float(stale_sec) <= 0:
        return False
    try:
        blocks = chain.list_blocks(cfg["output_dir"])
        if not blocks:
            return False
        stamp = parse_block_time(blocks[-1].get("created_at"))
    except Exception as e:  # noqa: BLE001 - an unreadable head is not "stale"
        log.event(f"[Sync] stale-head check failed: {e}",
                  event="sync.stale_check", level="debug")
        return False
    return stamp is not None and (time.time() if now is None else now) - stamp \
        > float(stale_sec)




def _tail_structure_problems(cfg: dict, seq: int, prev: str,
                             data: bytes) -> list[str]:
    """Structure of one reset-tail block, checked BEFORE its CP2K run.

    The tail window of a long rejoin is fetched and recomputed (from the tip
    downward) before any rollback; precheck_branch only sees the short proof
    prefix afterwards.
    Passing such blocks to the branch deep pass with `structure_checked=True`
    used to skip every hash and link check, so a peer could force a reset of an
    honest chain with 30 CP2K-compatible garbage blocks (audit 2026-12-18,
    A-1). The tail is therefore checked here: header schema, block_id, template
    hash/profile, seq, prev_id linkage, tx_root and dft.json consistency.
    Chain-level rules that need the whole branch prefix (UTXO values of
    transfers, the base window) stay with the catch-up pass after the reset.
    """
    try:
        header, dft, txs, _names = chain_handle.read_block_bytes(data)
    except Exception as e:  # noqa: BLE001
        return [f"block {seq}: unreadable ({e})"]
    if not isinstance(header, dict):
        return [f"block {seq}: header is not an object"]
    problems: list[str] = []
    if str(header.get("prev_id") or "") != str(prev):
        problems.append(rc.problem(
            rc.BLOCK_ID,
            f"block {seq}: prev_id does not match the previous block"))
    element = str(cfg.get("element") or "").strip()
    if not element:
        out_dir = str(cfg.get("output_dir") or "")
        element = os.path.basename(os.path.normpath(out_dir)) if out_dir else ""
    try:
        problems.extend(validate_header(
            header, expected_seq=int(seq),
            expected_system=element or None,
            prev_time=None, time_window=None, now_sec=None,
            allowed_bases=None))
    except Exception as e:  # noqa: BLE001
        problems.append(rc.problem(
            rc.BLOCK_HEADER_FIELDS, f"block {seq}: header is not valid: {e}"))
    if not isinstance(txs, list) or tx_root_of(txs) != header.get("tx_root"):
        problems.append(rc.problem(
            rc.BLOCK_TX_ROOT,
            f"block {seq}: tx_root does not match the block transactions"))
    dft_check = getattr(chain_handle, "_dft_problems", None)
    try:
        if callable(dft_check):
            problems.extend(dft_check(header, dft))
        elif dft_sha256(dft) != header.get("dft_sha256"):
            problems.append(rc.problem(
                rc.DFT_NUMBER,
                f"block {seq}: dft_sha256 does not match dft.json"))
    except Exception as e:  # noqa: BLE001
        problems.append(rc.problem(
            rc.DFT_NUMBER, f"block {seq}: dft.json is not valid: {e}"))
    return [str(problem) for problem in problems]


def _verify_tail_before_reset(peer: str, ancestor: int, remote: int, *,
                              cfg: dict, busy, block_max_bytes: int,
                              branch_check=None, charge_branch=None,
                              deep_deadline_sec: float | None = None,
                              fetch_blob=None, max_bytes: int | None = None,
                              bad_peer=None, tr, trf,
                              local_verified: int | None = None,
                              fetch_block: Callable | None = None) -> dict:
    """Verify a long branch from its tip downward until its work beats ours.

    The WHOLE branch is structurally prechecked first (headers, transactions,
    coinbase rules, UTXO, utxo_root, novelty/base window) WITHOUT CP2K,
    streaming block by block under one deadline; no state blobs are fetched
    here. Then the blocks are fetched again in DESCENDING order (remote,
    remote-1, ...) and recomputed with CP2K: the exact bytes of the precheck
    are required (a peer must not swap the branch between the two passes).
    The accumulator is the CP2K-verified work `n_atoms^3` of the blocks above
    the common ancestor; as soon as it strictly exceeds `local_verified` (our
    verified work above the same ancestor) the caller may switch. The rest of
    the branch stays unverified for the lazy verifier. If every block is
    verified and the work still does not beat ours, the caller keeps its chain.

    The same rule applies to a newborn chain, a stale chain and an adult chain:
    there is no absolute reorg window and no unconditional reset. A failed
    block, a missing state blob (a peer fault: quarantine) or an exhausted
    deadline keeps our chain untouched.
    """
    element_dir = cfg["output_dir"]
    fetch = fetch_block or functools.partial(
        peer_http.fetch_block, element=str(cfg.get("element") or ""))
    first = max(int(ancestor) + 1, int(remote) - RECENT_WINDOW + 1)
    deep_deadline = (float(deep_deadline_sec)
                     if deep_deadline_sec is not None else None)
    started = time.time()
    block_hashes: dict[int, bytes] = {}
    block_ids: dict[int, str] = {}
    block_works: dict[int, int] = {}
    total = 0

    def _stream():
        nonlocal total
        for seq in range(int(ancestor) + 1, int(remote) + 1):
            if deep_deadline is not None and time.time() - started > deep_deadline:
                raise RuntimeError(trf("branch deep check {sec} s exceeded",
                                       sec=deep_deadline))
            data = fetch(peer, seq, limit_bytes=block_max_bytes)
            if data is None:
                raise RuntimeError(trf("block {seq} was not downloaded",
                                       seq=seq))
            total += len(data)
            if max_bytes is not None and total > int(max_bytes):
                raise RuntimeError(tr("the branch exceeds the reorg budget"))
            block_hashes[int(seq)] = hashlib.sha256(data).digest()
            try:
                header = chain_handle.read_block_bytes(data)[0]
                block_ids[int(seq)] = str(header.get("block_id") or "")
                block_works[int(seq)] = forks.block_work(header)
            except Exception:  # noqa: BLE001 - precheck reports unreadable
                block_ids[int(seq)] = ""
                block_works[int(seq)] = 0
            yield int(seq), data

    try:
        forkid = chain_handle.forkid(element_dir)
    except Exception:  # noqa: BLE001 - a chain without identity uses config
        forkid = cfg.get("genesis_id")
    try:
        reorg.precheck_branch(
            cfg, chain_handle, peer, int(ancestor), _stream(),
            fetch_blob=fetch_blob or (lambda *a, **k: None),
            blobs=blobs_mod.app_blobs(), forkid=forkid, check_states=False,
            deadline_sec=deep_deadline)
    except peer_http.PeerRateLimited:
        # The peer's read limit is not a broken branch: let the caller retry.
        raise
    except Exception as e:  # noqa: BLE001 - a broken branch is the peer's fault
        if bad_peer is not None:
            bad_peer(peer, trf("the branch failed precheck: {err}", err=e))
        log.event(f"[Reorg] {peer}: branch failed the full structural "
                  f"precheck ({e}) - own chain untouched",
                  event="sync.precheck_failed", level="error", peer=peer,
                  code=rc.BRANCH_PRECHECK)
        return {"accepted": 0,
                "errors": [trf("the branch failed precheck: {err}", err=e)],
                "reason_code": rc.BRANCH_PRECHECK}
    if local_verified is None:
        try:
            local_verified = forks.segment_work(
                chain_handle, element_dir, int(ancestor),
                cfg.get("dft_status"))[0]
        except Exception:  # noqa: BLE001 - an unreadable local chain is 0
            local_verified = 0
    if branch_check is None:
        return {"ok": True, "verified_tail": [], "better": False,
                "verified_work": 0, "local_verified": int(local_verified)}
    # Cheap work gate: even if EVERY block of the branch passed CP2K, could
    # it beat our verified work? A longer but lighter branch is refused here
    # without a single CP2K run.
    claimed_total = sum(int(v) for v in block_works.values())
    if not forks.branch_is_better(claimed_total, local_verified):
        log.event(f"[Reorg] {peer}: branch claimed work {claimed_total} <= "
                  f"our verified {local_verified} - kept our chain",
                  event="sync.branch_lighter", peer=peer,
                  branch_work=claimed_total, local_verified=local_verified)
        return {"ok": True, "verified_tail": [], "better": False,
                "verified_work": 0, "claimed_work": claimed_total,
                "local_verified": int(local_verified)}
    for seq in range(int(ancestor) + 1, int(remote) + 1):
        if not block_ids.get(seq):
            return {"accepted": 0,
                    "errors": [trf("block {seq} is unreadable ({err})",
                                   seq=seq, err="block id is missing")],
                    "reason_code": rc.BRANCH_PRECHECK}
    count = int(remote) - int(ancestor)
    if charge_branch is not None and not charge_branch(
            peer, min(count, RECENT_WINDOW), peer_units=0):
        log.event(f"[Reorg] {peer}: branch tail budget exhausted "
                  f"({count} blocks) - rejoin postponed, peer not quarantined",
                  event="reorg.budget_exhausted", level="warn", peer=peer,
                  blocks=count)
        return {"accepted": 0, "budget_exceeded": True,
                "errors": [tr("peer block recompute budget exhausted")]}
    tip_id = block_ids.get(int(remote), "")
    _progress(cfg, peer=peer, ancestor=int(ancestor), remote=int(remote),
              tip_block_id=tip_id or None, status="verifying",
              verify_done=0, verify_total=count, local_verified=local_verified)
    verified: list[tuple[int, str]] = []
    verified_work = 0
    done = 0
    busy.clear()
    try:
        for seq in range(int(remote), int(ancestor), -1):
            if deep_deadline is not None and time.time() - started > deep_deadline:
                return {"accepted": 0,
                        "errors": [trf("branch deep check {sec} s exceeded",
                                       sec=deep_deadline)],
                        "reason_code": rc.BRANCH_PRECHECK}
            if seq < first and charge_branch is not None:
                if not charge_branch(peer, 1, peer_units=0):
                    log.event(f"[Reorg] {peer}: branch budget exhausted "
                              f"after {done} verified block(s) - rejoin "
                              f"postponed, peer not quarantined",
                              event="reorg.budget_exhausted", level="warn",
                              peer=peer, blocks=done)
                    return {"accepted": 0, "budget_exceeded": True,
                            "errors": [tr("peer block recompute budget "
                                          "exhausted")]}
            data = fetch(peer, seq, limit_bytes=block_max_bytes)
            if data is None:
                return {"accepted": 0,
                        "errors": [trf("block {seq} was not downloaded",
                                       seq=seq)],
                        "reason_code": rc.BRANCH_PRECHECK}
            if hashlib.sha256(data).digest() != block_hashes.get(int(seq)):
                reason = (f"block {seq}: served differently after the full "
                          f"precheck")
                _progress(cfg, peer=peer, ancestor=int(ancestor),
                          remote=int(remote), tip_block_id=tip_id or None,
                          status="failed", reason=reason)
                _candidate_done(cfg, peer=peer, ancestor=int(ancestor),
                                remote=int(remote), tip_block_id=tip_id or None)
                log.event(f"[Reorg] FAIL {peer}: {reason} - own chain "
                          f"untouched", event="sync.branch_deep_failed",
                          level="error", peer=peer, seq=seq,
                          code=rc.BRANCH_PRECHECK)
                return {"accepted": 0, "errors": [reason],
                        "reason_code": rc.BRANCH_PRECHECK}
            try:
                header = chain_handle.read_block_bytes(data)[0]
            except Exception as e:  # noqa: BLE001
                return {"accepted": 0,
                        "errors": [f"block {seq}: unreadable ({e})"],
                        "reason_code": rc.BRANCH_PRECHECK}
            if seq <= int(ancestor) + 1:
                try:
                    prev = chain_handle.previous_hash(element_dir,
                                                      int(ancestor) + 1)
                except Exception as e:  # noqa: BLE001
                    return {"accepted": 0,
                            "errors": [trf("block {seq} is unreadable ({err})",
                                           seq=seq, err=e)]}
            else:
                prev = block_ids.get(int(seq) - 1) or ""
                if not prev:
                    return {"accepted": 0,
                            "errors": [trf("block {seq} is unreadable ({err})",
                                           seq=seq - 1,
                                           err="block id is missing")],
                            "reason_code": rc.BRANCH_PRECHECK}
            # Defence in depth on the same prechecked bytes (tail window).
            if seq >= first:
                structural = _tail_structure_problems(cfg, seq, prev, data)
                if structural:
                    reason = f"block {seq}: {'; '.join(structural[:2])}"
                    _progress(cfg, peer=peer, ancestor=int(ancestor),
                              remote=int(remote), tip_block_id=tip_id or None,
                              status="failed", reason=reason)
                    _candidate_done(cfg, peer=peer, ancestor=int(ancestor),
                                    remote=int(remote),
                                    tip_block_id=tip_id or None)
                    log.event(f"[Reorg] FAIL {peer}: tail block {seq} failed "
                              f"the structural check "
                              f"({'; '.join(structural[:2])}) - own chain "
                              f"untouched", event="sync.branch_deep_failed",
                              level="error", peer=peer, seq=seq,
                              code=rc.BRANCH_PRECHECK)
                    return {"accepted": 0, "errors": [reason],
                            "reason_code": rc.BRANCH_PRECHECK}
            ok, why = branch_check(peer, seq, prev, data,
                                   forkid=forkid if seq > 1 else None)
            if not ok:
                if any(str(w).startswith("busy") for w in why):
                    _progress(cfg, peer=peer, ancestor=int(ancestor),
                              remote=int(remote), tip_block_id=tip_id or None,
                              status="seen", reason="verifier is busy")
                    log.event(f"[Reorg] {peer}: the verifier is busy - "
                              f"the rejoin waits", event="sync.branch_busy",
                              peer=peer, seq=seq)
                    return {"accepted": 0, "errors": [], "busy": True}
                if _is_missing_blob(why) and bad_peer is not None:
                    bad_peer(peer, trf("state blob not served for block {seq}",
                                       seq=seq))
                reason = f"block {seq}: {'; '.join(why[:2])}"
                if _is_system_failure(why):
                    # Local CP2K/OOM/timeout/cancellation is not a verdict on
                    # the branch: keep the candidate as a retry, do not blame
                    # the peer and do not forget it as a proven lie.
                    _progress(cfg, peer=peer, ancestor=int(ancestor),
                              remote=int(remote), tip_block_id=tip_id or None,
                              status="seen", reason=reason)
                    log.event(f"[Reorg] {peer}: block {seq} hit a local "
                              f"system failure ({'; '.join(why[:2])}) - "
                              f"not a verdict, retry",
                              event="sync.branch_deep_retry", level="warn",
                              peer=peer, seq=seq)
                    return {"accepted": 0, "errors": [reason],
                            "reason_code": rc.BRANCH_PRECHECK}
                _progress(cfg, peer=peer, ancestor=int(ancestor),
                          remote=int(remote), tip_block_id=tip_id or None,
                          status="failed", reason=reason)
                _candidate_done(cfg, peer=peer, ancestor=int(ancestor),
                                remote=int(remote), tip_block_id=tip_id or None)
                log.event(f"[Reorg] FAIL {peer}: block {seq} failed the "
                          f"deep check ({'; '.join(why[:2])}) - own chain "
                          f"untouched", event="sync.branch_deep_failed",
                          level="error", peer=peer, seq=seq,
                          code=rc.BRANCH_PRECHECK)
                return {"accepted": 0,
                        "errors": [f"block {seq}: {'; '.join(why[:2])}"],
                        "reason_code": rc.BRANCH_PRECHECK}
            bid = str(header.get("block_id") or prev)
            verified.append((int(seq), bid))
            verified_work += int(block_works.get(int(seq))
                                 or forks.block_work(header))
            done += 1
            _progress(cfg, peer=peer, ancestor=int(ancestor),
                      remote=int(remote), tip_block_id=tip_id or None,
                      status="verifying", verify_done=done,
                      verify_total=count, verified_work=verified_work,
                      local_verified=local_verified)
            if forks.branch_is_better(verified_work, local_verified):
                break
        better = forks.branch_is_better(verified_work, local_verified)
        if better:
            log.event(f"[Reorg] {peer}: verified {done} block(s) "
                      f"({time.time() - started:.0f} s), work "
                      f"{verified_work} > our verified {local_verified} - "
                      f"branch wins", event="reorg.tail_verified", peer=peer,
                      blocks=len(verified), verified_work=verified_work,
                      local_verified=local_verified)
        else:
            log.event(f"[Reorg] {peer}: verified work {verified_work} <= "
                      f"our verified {local_verified} over {done} block(s) - "
                      f"kept our chain", event="sync.branch_lighter",
                      peer=peer, blocks=done, verified_work=verified_work,
                      local_verified=local_verified)
    finally:
        busy.set()
    return {"ok": True, "verified_tail": verified,
            "verified_work": verified_work, "better": better,
            "local_verified": int(local_verified)}


def reorg_from_peer(peer: str, ancestor: int, remote: int, **kwargs) -> dict:
    """One reorg attempt; only ONE unverified long branch at a time.

    A branch longer than RECENT_WINDOW keeps the active chain unchanged while
    its last 30 blocks are verified. While that branch or the previously
    switched long branch still has unverified blocks, a second long branch is
    refused as busy instead of spending CP2K on two candidates at once.
    """
    cfg = kwargs.get("cfg") or {}
    long_reorg = (int(remote) - int(ancestor)) > RECENT_WINDOW
    acquired = False
    if long_reorg:
        acquired = _LONG_SLOT.acquire(blocking=False)
        if not acquired:
            log.event(f"[Reorg] {peer}: another unverified long branch is "
                      f"already being verified - waited",
                      event="reorg.long_busy", level="info", peer=peer)
            return {"accepted": 0, "errors": [], "busy": True,
                    "reason": "another unverified long branch is being verified"}
    try:
        if branch_backup.pending(cfg, chain_handle):
            if not branch_backup.pending_hopeless(cfg, chain_handle):
                log.event(f"[Reorg] {peer}: the previous long branch is still "
                          f"being verified - waited",
                          event="reorg.backup_pending", level="info", peer=peer)
                return {"accepted": 0, "errors": [], "busy": True,
                        "reason": "the previous long branch is still being verified"}
            # The previous long branch waits only on blocks that fail local
            # CP2K with system errors (OOM/timeout) and will never be verified
            # here: waiting for them froze the node on a fork it cannot check
            # (live 2027-01-01: 94.249 on an 8 GB box). Let a heavy branch
            # through; _reorg_from_peer_impl still refuses a lighter one.
            log.event(f"[Reorg] {peer}: the previous long branch waits only "
                      f"on blocks that fail with a local system error - not "
                      f"waiting for them", event="reorg.backup_hopeless",
                      level="info", peer=peer)
        return _reorg_from_peer_impl(peer, ancestor, remote, **kwargs)
    finally:
        if acquired:
            _LONG_SLOT.release()


def _reorg_from_peer_impl(peer: str, ancestor: int, remote: int, *, cfg, busy,
                          chain_lock, bad_peer, local_head,
                          requeue_orphan_txs, prune_mempool, sync_stage=None,
                          block_max_bytes: int, max_blocks: int, max_bytes: int,
                          deadline_sec: float, tr, trf, fetch_blob,
                          branch_check=None, store_block=None,
                          charge_branch=None,
                          deep_deadline_sec: float | None = None,
                          fetch_block: Callable | None = None,
                          fetch_claim: Callable | None = None) -> dict:
    """Switch to a peer branch in THREE passes: hashes, physics, apply.

    Pass 1 (fast): download the branch and check everything that is a hash or a
    rule - block_id, the prev_id chain, tx_root, dft_sha256, the schedule size and
    time, the UTXO and the signatures (`reorg.precheck_branch`). Seconds, no CP2K.

    Pass 2 (deep, `branch_check`): recompute the last RECENT_WINDOW blocks of
    the branch with CP2K (ascending), then the older blocks in random order.
    As soon as the verified work of the branch exceeds our verified work above
    the common ancestor, the branch is applied early; verification continues
    after the switch (rest of the tail, then random older blocks via the lazy
    verifier) until every block is checked. This is the long part - minutes per
    block - and it runs WITHOUT the chain lock and WITHOUT busy, so the node
    keeps accepting blocks and issuing tasks on its current chain while the
    branch is being verified. The tail window is charged first; extra blocks
    checked before the early switch are charged one by one.

    Pass 3 (apply, `store_block`): take the chain lock, roll back to the common
    ancestor and move the verified blocks in. No CP2K inside the lock: the window
    in which the chain is inconsistent is as short as the number of blocks.

    Nothing is written before its numbers were recomputed: the trust rule did not
    move, only the lock window did.
    """
    element_dir = cfg["output_dir"]
    fetch = fetch_block or functools.partial(
        peer_http.fetch_block, element=str(cfg.get("element") or ""))
    log.event(f"[Reorg] branch of {peer} is heavier: common ancestor {ancestor}, "
              f"catching up to {remote}",
              event="sync.branch_heavier", peer=peer, ancestor=ancestor, height=remote)

    span = int(remote) - int(ancestor)
    if span <= 0:
        return {"accepted": 0,
                "errors": [tr("the branch is not longer than the local one")]}
    local_now, _ = local_head()
    if int(local_now) <= int(ancestor):
        # Another pass already rolled the stub back: nothing to abandon and
        # no branch has to be fetched or verified.
        return {"accepted": 0, "errors": [], "reset": True,
                "ancestor": int(ancestor)}
    if span > int(max_blocks):
        # Long branch: ONE rule for a newborn, a stale and an adult chain.
        # There is no absolute reorg window and no unconditional reset: the
        # branch's blocks are verified from the tip downward until its CP2K
        # verified work beats our verified work above the common ancestor.
        local_verified, provisional = forks.segment_work(
            chain_handle, element_dir, int(ancestor), cfg.get("dft_status"))
        tail = _verify_tail_before_reset(
            peer, int(ancestor), int(remote), cfg=cfg, busy=busy,
            block_max_bytes=block_max_bytes, branch_check=branch_check,
            charge_branch=charge_branch, deep_deadline_sec=deep_deadline_sec,
            fetch_blob=fetch_blob, max_bytes=max_bytes, bad_peer=bad_peer,
            tr=tr, trf=trf, local_verified=local_verified,
            fetch_block=fetch)
        if not tail.get("ok"):
            return tail
        if not tail.get("better"):
            log.event(f"[Reorg] {peer}: branch {ancestor + 1}..{remote} did "
                      f"not beat our verified {local_verified} "
                      f"(+{provisional} provisional) - kept our chain",
                      event="sync.branch_lighter", peer=peer,
                      verified_work=tail.get("verified_work", 0),
                      local_verified=local_verified, provisional=provisional)
            return {"accepted": 0, "errors": [], "not_heavier": True}
        res = _reset_to_ancestor(
            peer, int(ancestor), int(remote), cfg=cfg,
            local=int(local_now), block_max_bytes=block_max_bytes,
            fetch_blob=fetch_blob, bad_peer=bad_peer,
            requeue_orphan_txs=requeue_orphan_txs, tr=tr, trf=trf,
            proof_blocks=1, fetch_block=fetch)
        _candidate_done(cfg, peer=peer, ancestor=int(ancestor),
                        remote=int(remote))
        res["verified_tail"] = tail.get("verified_tail") or []
        res["verified_work"] = tail.get("verified_work", 0)
        return res
    branch = []
    total_bytes = 0
    for seq in range(ancestor + 1, remote + 1):
        data = fetch(peer, seq, limit_bytes=block_max_bytes)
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

    # v24: the forkid of the branch is the block_id of ITS block 1 (ours when
    # the branch grows from a shared ancestor); see `branch_identity`.
    branch_id = branch_identity(chain_handle, element_dir, branch, int(ancestor))
    try:
        tip_id = str(chain_handle.read_block_bytes(branch[-1][1])[0]
                     .get("block_id") or "")
    except Exception:  # noqa: BLE001 - the panel is best-effort
        tip_id = ""

    # Work gate: only VERIFIED work may defend our chain. A structural tail we
    # never recomputed is provisional - it cannot keep us on a chain we cannot
    # vouch for. The branch's own n^3 becomes evidence in pass 2, so the final
    # gate under the lock applies the same rule with verified numbers.
    ancestor_block_id = chain_handle.previous_hash(element_dir, int(ancestor) + 1)
    branch_work = forks.branch_work_from_blocks(
        chain_handle, element_dir, branch, int(ancestor))
    local_verified, provisional = forks.segment_work(
        chain_handle, element_dir, int(ancestor), cfg.get("dft_status"))
    if int(branch_work) > 0 and not forks.branch_is_better(branch_work,
                                                           local_verified):
        log.event(f"[Reorg] {peer}: branch work {branch_work} <= our verified "
                  f"{local_verified} (+{provisional} provisional) - kept our "
                  f"chain",
                  event="sync.branch_lighter", peer=peer,
                  branch_work=branch_work, local_verified=local_verified,
                  provisional=provisional)
        return {"accepted": 0, "errors": [], "not_heavier": True}
    # A branch whose headers cannot be read has no work value (0): keep the old
    # height rule in reorg_locked instead of rejecting it here. `branch_verified`
    # says whether pass 2 produced CP2K-verified work for the final gate; the
    # work passed to it is always the verified subset, never header claims.
    applied_work = int(branch_work) if int(branch_work) > 0 else None
    branch_verified = applied_work is not None and branch_check is not None
    verify_from = max(int(ancestor) + 1, int(remote) - RECENT_WINDOW + 1)
    checked_count = int(remote) - verify_from + 1
    _progress(cfg, peer=peer, ancestor=int(ancestor), remote=int(remote),
              tip_block_id=tip_id or None, status="verifying",
              verify_done=0, verify_total=checked_count,
              work=branch_work, local_verified=local_verified)

    # Pass 1: hashes, links, rules. If it fails, our chain is untouched.
    # The structural pass is CPU too (geometry is O(n^2) per block), so it pays
    # one node unit and one peer unit before it runs: a peer must not trigger
    # full prechecks for free, repeatedly (audit 2026-12-20_85a8a11, A-2).
    if charge_branch is not None and not charge_branch(peer, 1, peer_units=1):
        log.event(f"[Reorg] {peer}: branch attempt budget exhausted - "
                  f"not even looked at, peer not quarantined",
                  event="reorg.budget_exhausted", level="warn", peer=peer)
        return {"accepted": 0, "budget_exceeded": True,
                "errors": [tr("peer block recompute budget exhausted")]}
    try:
        reorg.precheck_branch(cfg, chain_handle, peer, ancestor, branch,
                                  fetch_blob=fetch_blob,
                                  blobs=blobs_mod.app_blobs(),
                                  forkid=branch_id,
                                  deadline_sec=deep_deadline_sec)
    except Exception as e:  # noqa: BLE001
        bad_peer(peer, trf("the branch failed precheck: {err}", err=e))
        _progress(cfg, peer=peer, ancestor=int(ancestor), remote=int(remote),
                  tip_block_id=tip_id or None, status="failed",
                  reason=f"precheck: {e}")
        _candidate_done(cfg, peer=peer, ancestor=int(ancestor),
                        remote=int(remote), tip_block_id=tip_id or None)
        log.event(f"[Reorg] FAIL {peer}: branch failed precheck ({e}) - "
                  f"own chain untouched",
                  event="sync.precheck_failed", level="error", peer=peer,
                  code=rc.BRANCH_PRECHECK)
        return {"accepted": 0,
                "errors": [trf("the branch failed precheck: {err}", err=e)],
                "reason_code": rc.BRANCH_PRECHECK}

    # Pass 2: the physics of the last RECENT_WINDOW blocks first (ascending),
    # then the older blocks at random, unlocked and not busy. Verification does
    # not stop at the switch: as soon as the VERIFIED work of the branch
    # (n_atoms^3 of the blocks that passed CP2K here) exceeds our verified work
    # above the common ancestor, the branch is applied with only those blocks
    # marked verified. The lazy verifier continues with the rest of the tail
    # window and then the older blocks at random until every block is checked
    # (a proven lie restores the saved old branch). The tail window is charged
    # before the first run, so a refusal costs the same as a success.
    done = 0
    verified_seqs: set[int] | None = None
    verified_work = 0
    if branch_check is not None:
        if charge_branch is not None and not charge_branch(peer, checked_count,
                                                          peer_units=0):
            log.event(f"[Reorg] {peer}: branch budget exhausted "
                      f"({checked_count} blocks) - reorg postponed, "
                      f"peer not quarantined",
                      event="reorg.budget_exhausted", level="warn", peer=peer,
                      blocks=checked_count)
            return {"accepted": 0, "budget_exceeded": True,
                    "errors": [tr("peer block recompute budget exhausted")]}
        deep_deadline = (float(deep_deadline_sec)
                         if deep_deadline_sec is not None else None)
        busy.clear()
        try:
            by_seq = {int(seq): data for seq, data in branch}
            headers: dict[int, dict] = {}

            def header_at(seq: int) -> dict:
                """Read one branch header; chaining needs branch block ids."""
                if seq not in headers:
                    data = by_seq.get(seq)
                    if data is None:
                        raise KeyError(f"block {seq} is missing")
                    headers[seq] = chain_handle.read_block_bytes(data)[0]
                return headers[seq]

            def prev_of(seq: int) -> str:
                """Previous block id for a branch block (branch, not local)."""
                if seq <= int(ancestor) + 1:
                    return chain_handle.previous_hash(element_dir,
                                                      ancestor + 1)
                return str(header_at(seq - 1).get("block_id") or "")

            # Order: from the TIP DOWNWARD (remote, remote-1, ...), so the
            # accumulator is the work of the newest blocks first; the tail
            # window is charged before the run, older blocks one by one.
            plan = sorted(((int(seq), data) for seq, data in branch),
                          key=lambda item: item[0], reverse=True)
            verified_seqs = set()
            # Heights verified by a TRUSTED master's CP2K claim instead of a
            # local CP2K run: the apply step records them as trusted:* (they
            # are not this node's own CP2K result and must not be re-advertised
            # as one).
            claim_seqs: set[int] = set()
            trusted_peer = trusted_mod.is_trusted(cfg, peer)
            started = time.time()
            for seq, data in plan:
                if seq < verify_from and charge_branch is not None:
                    if not charge_branch(peer, 1, peer_units=0):
                        log.event(f"[Reorg] {peer}: branch budget exhausted "
                                  f"after {done} verified block(s) - reorg "
                                  f"postponed, peer not quarantined",
                                  event="reorg.budget_exhausted", level="warn",
                                  peer=peer, blocks=done)
                        return {"accepted": 0, "budget_exceeded": True,
                                "errors": [tr("peer block recompute budget "
                                              "exhausted")]}
                try:
                    header = header_at(seq)
                except Exception as e:  # noqa: BLE001
                    bad_peer(peer, f"block {seq}: unreadable ({e})")
                    return {"accepted": 0,
                            "errors": [f"block {seq}: unreadable ({e})"],
                            "reason_code": rc.BRANCH_PRECHECK}
                if deep_deadline is not None and time.time() - started > deep_deadline:
                    return {"accepted": 0,
                            "errors": [trf("branch deep check {sec} s exceeded",
                                           sec=deep_deadline)],
                            "reason_code": rc.BRANCH_PRECHECK}
                claim = ""
                if fetch_claim is not None and trusted_peer:
                    try:
                        claim = str(fetch_claim(peer, seq) or "").strip().lower()
                    except Exception as e:  # noqa: BLE001 - no claim is normal
                        claim = ""
                        log.event(f"[Reorg] {peer}: claim of block {seq} was "
                                  f"not read: {e}",
                                  event="reorg.claim_failed", level="debug",
                                  peer=peer, seq=seq)
                if fetch_claim is not None:
                    ok, why = branch_check(
                        peer, seq, prev_of(seq), data,
                        forkid=branch_id if seq > 1 else None,
                        peer_verified=claim)
                else:
                    ok, why = branch_check(
                        peer, seq, prev_of(seq), data,
                        forkid=branch_id if seq > 1 else None)
                if not ok:
                    # accept_peer_block already quarantines a proven lie; a busy
                    # slot or a budget miss must not blame the peer. A state
                    # blob the peer refuses to serve IS a peer fault.
                    if _is_missing_blob(why):
                        bad_peer(peer, trf("state blob not served for block "
                                           "{seq}", seq=seq))
                    if any(str(w).startswith("busy") for w in why):
                        # Our own verify slot is taken (the lazy verifier, an
                        # acceptance run): not the peer's fault and not a final
                        # verdict - the next cycle retries, nobody is blamed.
                        _progress(cfg, peer=peer, ancestor=int(ancestor),
                                  remote=int(remote), tip_block_id=tip_id or None,
                                  status="seen", reason="verifier is busy")
                        log.event(f"[Reorg] {peer}: the verifier is busy - "
                                  f"the branch waits", event="sync.branch_busy",
                                  peer=peer, seq=seq)
                        return {"accepted": 0, "errors": [], "busy": True}
                    reason = f"block {seq}: {'; '.join(why[:2])}"
                    if _is_system_failure(why):
                        # Local CP2K/OOM/timeout/cancellation is not a
                        # verdict on the branch: keep it for a retry.
                        _progress(cfg, peer=peer, ancestor=int(ancestor),
                                  remote=int(remote), tip_block_id=tip_id or None,
                                  status="seen", reason=reason)
                        log.event(f"[Reorg] {peer}: block {seq} hit a local "
                                  f"system failure ({'; '.join(why[:2])}) - "
                                  f"not a verdict, retry",
                                  event="sync.branch_deep_retry", level="warn",
                                  peer=peer, seq=seq)
                        return {"accepted": 0, "errors": [reason],
                                "reason_code": rc.BRANCH_PRECHECK}
                    _progress(cfg, peer=peer, ancestor=int(ancestor),
                              remote=int(remote), tip_block_id=tip_id or None,
                              status="failed", reason=reason)
                    _candidate_done(cfg, peer=peer, ancestor=int(ancestor),
                                    remote=int(remote),
                                    tip_block_id=tip_id or None)
                    log.event(f"[Reorg] FAIL {peer}: block {seq} failed the deep "
                              f"check ({'; '.join(why[:2])}) - own chain untouched",
                              event="sync.branch_deep_failed", level="error",
                              peer=peer, seq=seq, code=rc.BRANCH_PRECHECK)
                    return {"accepted": 0,
                            "errors": [f"block {seq}: {'; '.join(why[:2])}"],
                            "reason_code": rc.BRANCH_PRECHECK}
                done += 1
                verified_seqs.add(seq)
                if (claim and trusted_peer
                        and claim == str(header.get("block_id") or "").strip().lower()):
                    claim_seqs.add(int(seq))
                verified_work += forks.block_work(header)
                _progress(cfg, peer=peer, ancestor=int(ancestor),
                          remote=int(remote), tip_block_id=tip_id or None,
                          status="verifying", verify_done=done,
                          verify_total=span, verified_work=verified_work,
                          local_verified=local_verified)
                if forks.branch_is_better(verified_work, local_verified):
                    break
            pending = span - done
            if forks.branch_is_better(verified_work, local_verified):
                log.event(f"[Reorg] {peer}: verified {done} block(s) "
                          f"({time.time() - started:.0f} s), work "
                          f"{verified_work} > our verified {local_verified} - "
                          f"applying early; {pending} block(s) continue in the "
                          f"lazy verifier (rest of the tail, then random)",
                          event="reorg.branch_verified", peer=peer,
                          blocks=done, pending=pending,
                          verified_work=verified_work,
                          local_verified=local_verified)
            else:
                log.event(f"[Reorg] {peer}: verified work {verified_work} <= "
                          f"our verified {local_verified} after {done} "
                          f"block(s) - kept our chain",
                          event="sync.branch_lighter", peer=peer,
                          blocks=done, verified_work=verified_work,
                          local_verified=local_verified)
                return {"accepted": 0, "errors": [], "not_heavier": True}
        finally:
            busy.set()

    try:
        with chain_lock:
            result = reorg_locked(
                peer, ancestor, remote, element_dir, branch,
                cfg=cfg, chain=chain_handle, blobs=blobs_mod.app_blobs(),
                store_block=store_block, local_head=local_head,
                requeue_orphan_txs=requeue_orphan_txs,
                deadline_sec=deadline_sec, trf=trf,
                branch_work=(verified_work if branch_check is not None
                             else applied_work),
                ancestor_block_id=ancestor_block_id,
                branch_verified=branch_verified,
                verified_from=(verify_from if branch_check is not None else None),
                verified_seqs=verified_seqs,
                trusted_seqs=claim_seqs)
        if result.get("accepted"):
            _progress(cfg, peer=peer, ancestor=int(ancestor),
                      remote=int(remote), tip_block_id=tip_id or None,
                      status="switched", verify_done=done,
                      verify_total=span)
            _candidate_done(cfg, peer=peer, ancestor=int(ancestor),
                            remote=int(remote), tip_block_id=tip_id or None)
        elif result.get("errors"):
            _progress(cfg, peer=peer, ancestor=int(ancestor),
                      remote=int(remote), tip_block_id=tip_id or None,
                      status="failed", reason="; ".join(result["errors"])[:160])
            _candidate_done(cfg, peer=peer, ancestor=int(ancestor),
                            remote=int(remote), tip_block_id=tip_id or None)
        return result
    finally:
        busy.clear()
        # The mempool came back with the branch - clean already included tx, even
        # if the reorg failed (otherwise stale tx keep hanging).
        try:
            prune_mempool("reorg")
        except Exception as e:  # noqa: BLE001
            log.event(f"[Reorg] ! prune: {e}", event="sync.prune_failed",
                      level="warn")
        # v30.1 has no task stage to rebuild; the callback is optional.
        if sync_stage is not None:
            try:
                sync_stage("reorg")
            except Exception as e:  # noqa: BLE001
                log.event(f"[Reorg] ! stage: {e}", event="sync.stage_failed",
                          level="warn")
