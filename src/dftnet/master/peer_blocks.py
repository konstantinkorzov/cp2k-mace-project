"""Accepting a block from a peer: gates, blob, CP2K recomputation, write.

The master never trusts a peer's numbers: a foreign block is checked
structurally, its state blob is fetched, CP2K recomputes it in the master's own
task, the observables are compared, and only then the block is written. This
module owns that procedure; the master supplies the wiring it needs (config, the
chain lock, the blob fetch, the shared verification slot, the bad-peer book).

A block rejected anywhere before the write is not left on disk; the blob is
scheduled for deletion, not removed at once, because a parallel sync may have
written a block that references it (audit 12, M-04; audit 15, H-01).
"""

import functools
import os
import re
import tempfile
import time
from dataclasses import dataclass
from typing import Any, Callable

from .. import chain as chain_mod
from ..chain import checkpoints as chain_checkpoints
from ..core import log, metrics
from ..core import reasons as rc
from ..protocol import consensus
from ..protocol.block import validate_header
from ..protocol.hashing import block_id_of, dft_sha256, tx_root_of, txid_of
from . import acceptance, frames
from . import blocks as block_assembly
from . import memory as memory_mod
from . import trusted_masters as trusted_mod
from . import verify_cancel


@dataclass(frozen=True)
class PeerBlockContext:
    """What accepting a peer block needs from the master, built at the call site.

    Attributes:
        cfg: the master config (chain directory, chemistry, tolerances).
        chain_lock: serialises the block write with own block assembly.
        bad_peer: `(peer, why)` - quarantine a peer for a proven lie.
        fetch_blob: `(peer, sha, n_atoms)` - download and store a state blob.
        peer_run: `(peer, seq, coords, wfn_path, run_cfg)` - one CP2K recompute
            inside the shared slot and the node-wide budget.
        blobs: the blob bookkeeping (`mark_used`, `schedule_delete`).
        verify_busy: the exception raised when no verification slot is free.
        tol_prop: tolerance for gap/magnetic moment.
        tol_force_ev_ang: tolerance for forces.
    """

    cfg: dict
    chain_lock: Any
    bad_peer: Callable[[str, str], None]
    fetch_blob: Callable[..., Any]
    peer_run: Callable[..., dict]
    blobs: Any
    verify_busy: type[BaseException]
    tol_prop: dict
    tol_force_ev_ang: float
    dft_status: Any = None
    verified_cache: Any = None


def accept_peer_block(peer: str, seq: int, head: str, block_bytes: bytes, *,
                      ctx: PeerBlockContext,
                      write: bool = True,
                      forkid: str | None = None,
                      structure_checked: bool = False,
                      verify_dft: bool = True,
                      mark_status: bool = True,
                      peer_verified: str = "") -> tuple[bool, list[str]]:
    """Check a foreign block locally: structure and signatures, then DFT.

    Returns (accepted, problems). Nothing is written on refusal.

    write=False is the BRANCH mode: the block is fully verified (the CP2K
    recomputation included) but not moved into the chain. A reorg verifies every
    block of the branch this way outside the chain lock, and only then applies
    the branch - so the lock is held for file moves, not for hours of CP2K. The
    blob of a verified-but-not-yet-written block is kept: applying the branch
    marks it used, abandoning the branch schedules it for deletion.

    mark_status=False keeps the local verification map out of it: a branch block
    that is not canonical yet must not claim its height, otherwise a failed or
    abandoned reorg leaves our own verified blocks looking unverified. The apply
    step marks them once they are really in the chain.
    """
    cfg = ctx.cfg
    element_dir = cfg["output_dir"]
    # v24: every block after the first carries the identity of ITS chain (the
    # block_id of block 1). A branch of another genesis passes it explicitly;
    # the append path takes the identity on disk. Block 1 carries zeros.
    expected_id = forkid
    if seq <= 1:
        # Block 1 carries zeros by definition (its own block_id is the
        # identity); validate_header enforces that.
        expected_id = None
    elif expected_id is None:
        expected_id = chain_mod.forkid(element_dir)
    blocks_dir = chain_mod.blocks_dir(element_dir)
    os.makedirs(blocks_dir, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="peer_block_", dir=element_dir) as td:
        path = os.path.join(td, f"peer_{seq}.zip")
        with open(path, "wb") as f:
            f.write(block_bytes)

        try:
            header, dft, _txs, _names = chain_mod.read_block(path)
        except Exception as e:  # noqa: BLE001
            return False, [f"block is unreadable: {e}"]

        cp_problem = chain_checkpoints.mismatch_problem(
            header, forkid=expected_id or chain_mod.forkid(element_dir))
        if cp_problem is not None:
            return False, [cp_problem]

        matched_id = str(header.get("block_id") or "").strip().lower()
        claim_id = str(peer_verified
                       or getattr(block_bytes, "cp2k_verified_id", "")
                       or "").strip().lower()
        trusted_host = trusted_mod.host_of(peer)
        trusted_claim = bool(
            claim_id and claim_id == matched_id
            and trusted_mod.is_trusted(cfg, peer))

        sha = header.get("state_sha256")
        if not sha or not re.fullmatch(r"[0-9a-f]{64}", str(sha)):
            return False, ["missing/invalid state_sha256"]

        n_atoms = int(header.get("n_atoms") or 0)
        if seq == 1:
            # Block 1 is the consensus genesis: a branch block 1 must be THIS
            # network's genesis even when its structure came from precheck
            # (audit 2026-12-20, A-3).
            gid = str(cfg.get("genesis_id") or "")
            if not gid:
                try:
                    gid = str(chain_mod.forkid(element_dir) or "")
                except Exception:  # noqa: BLE001 - stand-in chain in tests
                    gid = ""
            if gid and str(header.get("block_id") or "") != gid:
                return False, ["block 1 is not this network's genesis"]
        if structure_checked:
            # Even a branch block whose full structure was checked by
            # precheck_branch must carry a self-consistent header and the
            # hashes of its own transactions and dft.json: the branch deep
            # pass used to trust `structure_checked=True` blindly, and the
            # newborn/stale tail went through it without any precheck at all
            # (audit 2026-12-18, A-1).
            hp = validate_header(header, expected_seq=seq)
            if hp:
                return False, hp[:4]
            if str(header.get("prev_id") or "") != str(head):
                return False, ["prev_id does not match the previous block"]
            if not isinstance(_txs, list) or tx_root_of(_txs) != header.get(
                    "tx_root"):
                return False, ["tx_root does not match the block transactions"]
            try:
                dsha = dft_sha256(dft)
            except ValueError as e:
                return False, [f"dft.json cannot be hashed: {e}"]
            if dsha != header.get("dft_sha256"):
                return False, ["dft_sha256 does not match dft.json"]
            # Money rules do not become optional just because the block was
            # structurally prechecked: a forged coinbase (10^9 units) or a
            # wrong payout policy used to pass `check_branch_block` and the
            # reset tail gate (audit 2026-12-18 residual A-1).
            if not isinstance(_txs, list):
                return False, ["transactions are not a list"]
            money: list[str] = []
            seen_tids: set[str] = set()
            for tx in _txs:
                shape = chain_mod.tx_shape_problems(tx)
                money.extend(shape)
                if not isinstance(tx, dict) or shape:
                    continue
                claimed = tx.get("txid")
                actual = txid_of(tx)
                if claimed is not None and not isinstance(claimed, str):
                    money.append(rc.problem(
                        rc.TX_TXID, "branch tx: txid is not a string"))
                    tid = actual
                else:
                    tid = claimed or actual
                if tid != actual:
                    money.append(rc.problem(
                        rc.TX_TXID, "branch tx: txid does not match the content"))
                if tid in seen_tids:
                    money.append(rc.problem(
                        rc.BLOCK_DUP_TX,
                        "branch tx: the same txid repeats in the block"))
                seen_tids.add(tid)
                if expected_id and tx.get("forkid") != expected_id:
                    money.append(rc.problem(
                        rc.TX_FORKID,
                        "branch tx: transaction from another chain"))
            money.extend(chain_mod.template_coinbase_problems(header, _txs))
            if all(isinstance(t, dict) for t in _txs) and not any(
                    t.get("type") != "coinbase" for t in _txs):
                # No transfers: the fees are zero, so the exact coinbase cap
                # and coinbase shape/height are checked without a UTXO view.
                _, more = chain_mod._check_txs(
                    _txs, {}, "branch", add_outputs=True, height=seq,
                    n_atoms=n_atoms, forkid=expected_id)
                money.extend(more)
            if money:
                return False, money[:4]
        if not structure_checked:
            problems = block_assembly.peer_header_problems(
                element_dir, cfg, header, seq)
            if problems:
                return False, problems[:3]

        # Non-numeric/non-finite values - before blob download and DFT:
        # abs(nan - x) > tol is False, so NaN "matched" any recomputation.
        # No honest CP2K produces that -> quarantine.
        bad_numbers = chain_mod.dft_number_problems(dft)
        if bad_numbers:
            ctx.bad_peer(peer, bad_numbers[0])
            return False, bad_numbers[:3]
        # Only the WRITE path may not overwrite a block we have. Branch mode
        # (write=False) verifies exactly the block that will replace ours:
        # refusing it here made every reorg with an overlapping seq fail
        # (live probe 2026-12-03, L-01); the apply step below re-checks
        # under the chain lock, after the rollback.
        if write and any(b["seq"] == seq for b in chain_mod.list_blocks(element_dir)):
            return False, [f"a block with seq {seq} already exists"]

        if not verify_dft:
            # Structural sync: every cheap rule must still be checked here.
            # The comment above used to claim they were; they were not - this
            # early return wrote a block after `peer_header_problems` only, so
            # `block_id`, `tx_root`, `utxo_root`, `dft_sha256`, geometry and the
            # transactions were arbitrary (audit 2026-12-08, C-1: a forged
            # coinbase of 10^9 became the head). The one rule function is
            # `verify_block`; CP2K is what `verify_dft=False` defers.
            if not structure_checked:
                v = chain_mod.verify_block(
                    element_dir, path, expected_seq=seq, expected_prev=head,
                    parsed=(header, dft, _txs, _names),
                    forkid=expected_id if seq > 1 else None,
                    require_state=False,
                    genesis_id=cfg.get("genesis_id"))
                if not v["ok"]:
                    return False, v["problems"][:4]
            if not write:
                return True, []
            problems = block_assembly.write_peer_block(
                cfg, chain_mod, path, blocks_dir, seq, n_atoms, ctx.chain_lock)
            if problems:
                return False, problems
            trusted_now = bool(trusted_claim and int(seq) != 1)
            if trusted_now:
                # A claim for this exact block: stop any other running CP2K
                # verification of it (this thread may not be the only one).
                verify_cancel.cancel(matched_id)
            trusted_recorded = trusted_now
            if ctx.dft_status is not None and mark_status:
                # The genesis has no DFT result: it is verified by construction.
                if int(seq) == 1:
                    ctx.dft_status.mark(seq, header.get("block_id"), True,
                                        source=peer)
                elif trusted_now:
                    # Atomic: a local CP2K record of this exact block that
                    # finished first is kept, never replaced by the claim
                    # (audit 2026-12-29, A-1).
                    trusted_recorded = ctx.dft_status.mark_trusted(
                        seq, header.get("block_id"),
                        source=f"trusted:{trusted_host}",
                        reason="cp2k claim of a trusted master")
                else:
                    ctx.dft_status.mark(seq, header.get("block_id"), False,
                                        source=peer)
            if (ctx.dft_status is not None
                    and int(seq) >= chain_checkpoints.top_height()):
                chain_checkpoints.apply_status(element_dir, ctx.dft_status)
            # The path is referenced by the chain even when the state file is
            # not here yet: used is the set of paths the local chain points at
            # and missing_used()/the GC rely on it. The lazy verifier downloads
            # and verifies such blocks.
            ctx.blobs.mark_used(header.get("state_path"))
            try:
                frames.export_from_chain(cfg, chain_mod, [seq])
            except Exception as e:  # noqa: BLE001
                log.event(f"[Master] ! frame export of block {seq}: {e}",
                          event="frames.export_failed", level="warn", seq=seq)
            if trusted_now:
                if trusted_recorded:
                    log.event(f"[Peer] block {seq} from trusted master "
                              f"{trusted_host}: CP2K claim accepted, marked "
                              f"verified without local CP2K",
                              event="peer.block_trusted", level="info",
                              peer=peer, seq=seq, host=trusted_host)
                # else: the block was already verified locally (CP2K); the
                # claim neither replaces the record nor needs a log line.
            else:
                log.event(f"[Peer] block {seq} from {peer}: structural only, "
                          f"DFT pending", event="peer.block_structural",
                          peer=peer, seq=seq)
            return True, []

        blob_path = os.path.join(chain_mod.blobs_dir(element_dir), f"{sha}.wfn")
        created_blob = False
        accepted = False
        try:
            # The block itself first: block_id, tx_root, prev_id, dft_sha256 and
            # the transactions are cheap, while a state file is up to
            # max_state_bytes(n) of download and disk. A peer must not get a
            # blob written by sending a block that fails a hash check
            # (audit 2026-12-05, F-01).
            if not structure_checked:
                v = chain_mod.verify_block(element_dir, path,
                                           expected_seq=seq, expected_prev=head,
                                           parsed=(header, dft, _txs, _names),
                                           forkid=expected_id,
                                           require_state=False,
                                           genesis_id=cfg.get("genesis_id"))
                if not v["ok"]:
                    return False, v["problems"][:4]

            if trusted_claim and not write and int(seq) != 1:
                # Reorg deep pass with a trusted master: its CP2K claim for
                # THIS exact block stands for the result - the structural
                # rules above already ran. An 8 GB node cannot verify 23-atom
                # blocks at 600 Ry at all (live 2027-01-01: 94.249 kept
                # failing -9 / timeout 600 s and froze on an old fork), while
                # the trusted master has recomputed the block. Nothing is
                # written and no status record is touched here.
                try:
                    computed_id = str(block_id_of(header))
                except Exception as e:  # noqa: BLE001
                    return False, [f"block_id cannot be computed: {e}"]
                if computed_id.strip().lower() != matched_id:
                    return False, ["block_id does not match the header"]
                log.event(f"[Reorg] block {seq} from trusted master "
                          f"{trusted_host}: CP2K claim accepted for the branch "
                          f"deep check (no local CP2K)",
                          event="reorg.branch_claim", level="info",
                          peer=peer, seq=seq, host=trusted_host)
                return True, []

            if not os.path.exists(blob_path):
                if ctx.fetch_blob(peer, sha, n_atoms) is None:
                    return False, [f"peer did not give blob {sha[:12]}..."]
                created_blob = True
            state_problems = chain_mod.state_problems(element_dir, header)
            if state_problems:
                return False, state_problems[:4]

            # The blob on disk may be gzip (store_blob compresses if it saves >=5%).
            # CP2K cannot read gzip: without unpacking it gets garbage, the SCF does
            # not converge and ANY peer block is rejected - a two-master network
            # never syncs. materialize_blob returns the uncompressed path.
            cache = getattr(ctx, "verified_cache", None)
            block_id = str(header.get("block_id") or "")
            cached = False
            if cache is not None and block_id:
                try:
                    cached = bool(cache.hit(
                        element_dir, cfg, block_id,
                        tol_prop=ctx.tol_prop,
                        tol_force_ev_ang=ctx.tol_force_ev_ang))
                except Exception as e:  # noqa: BLE001 - a cache miss is safe
                    log.event(f"[Cache] ! verified cache read failed for "
                              f"block {seq}: {e}",
                              event="verified_cache.read_failed", level="warn",
                              seq=seq)
                    cached = False
            if cached:
                res = {"ok": True, "cached": True, "elapsed": 0.0}
                log.event(f"[Peer] block {seq} from {peer}: CP2K result "
                          f"reused from verified_cache ({block_id[:12]}...)",
                          event="verify.cache_hit", peer=peer, seq=seq,
                          block_id=block_id)
            else:
                if (not write and mark_status
                        and ctx.dft_status is not None and block_id
                        and getattr(ctx.dft_status, "exists", False)
                        and ctx.dft_status.is_trusted(seq, block_id)):
                    # A trusted master's claim (or a checkpoint) marked this
                    # exact block verified while the acceptance was preparing:
                    # no CP2K run is needed. A block verified by a LOCAL CP2K
                    # run is not skipped here (a changed build/fingerprint
                    # forces a new run - verified_cache tests rely on it).
                    log.event(f"[Verify] block {seq}: already verified, "
                              f"CP2K skipped",
                              event="verify.already_verified", level="info",
                              seq=seq)
                    return False, ["cancelled"]
                try:
                    t_run = time.perf_counter()
                    with verify_cancel.scope(block_id):
                        res = acceptance.peer_recompute(
                            cfg, chain_mod, dft, header,
                            element_dir=element_dir, expected_n=n_atoms,
                            verify=lambda coords, raw, run_cfg: ctx.peer_run(
                                peer, seq, coords, raw, run_cfg))
                except chain_mod.BlobTooBig as e:
                    ctx.bad_peer(peer, f"state blob: {e}")
                    return False, [f"state blob: {e}"]
                except ctx.verify_busy as busy:
                    return False, [f"busy: {busy}"]
                if res.get("cancelled"):
                    # The CP2K child was killed because a trusted master's
                    # claim verified this exact block while it ran: not a
                    # verdict on the block and not a reason to blame the peer.
                    log.event(f"[Verify] block {seq} from {peer}: local CP2K "
                              f"stopped - the block is verified by a trusted "
                              f"master", event="verify.cancelled", level="info",
                              peer=peer, seq=seq)
                    return False, ["cancelled"]
                # Paper metrics: one restart of CP2K from the block's own state.
                profile = header.get("cp2k_params")
                solver = "OT"
                if isinstance(profile, dict):
                    solver = str(profile.get("scf_solver") or "OT").upper()
                scf_run = (res.get("scf") if isinstance(res.get("scf"), dict)
                           else {})
                cp2k_sec = res.get("elapsed")
                if isinstance(cp2k_sec, (int, float)):
                    cp2k_sec = round(float(cp2k_sec), 3)
                metrics.record(element_dir, "verify.peer",
                               scope=("peer" if write else "branch"), seq=seq,
                               peer=str(peer), n_atoms=n_atoms,
                               solver=solver, ok=bool(res.get("ok")),
                               elapsed_sec=round(time.perf_counter() - t_run, 3),
                               cp2k_sec=cp2k_sec,
                               scf_steps=scf_run.get("steps", res.get("scf_steps")),
                               scf_converged=scf_run.get("converged"),
                               reason=(str(res.get("reason") or "")[:200] or None))
                if not res.get("ok"):
                    if res.get("system"):
                        # A killed CP2K (OOM/SIGKILL) or a timeout is the local
                        # machine's failure: the peer sent a valid block and the
                        # block is not judged yet. Do not quarantine; the caller
                        # retries with backoff.
                        return False, [f"system: {res.get('reason')}"]
                    ctx.bad_peer(peer, f"DFT check: {res.get('reason')}")
                    return False, [f"DFT check: {res.get('reason')}"]

                problems, bad = acceptance.recompute_mismatch(
                    dft, res,
                    e_iso=acceptance.e_iso_from_chain(chain_mod, cfg),
                    e_iso_by_element=cfg.get("e_isolated_atom_by_element"),
                    composition=(header.get("composition")
                                 or cfg.get("composition")),
                    expected_n=n_atoms,
                    tol_energy_ev=consensus.peer_tol_energy_ev(n_atoms),
                    tol_prop=ctx.tol_prop,
                    tol_force_ev_ang=ctx.tol_force_ev_ang)
                if problems:
                    if bad:
                        ctx.bad_peer(peer, bad)
                    return False, problems
                if cache is not None and block_id:
                    try:
                        cache.remember(
                            element_dir, cfg, block_id, source=str(peer),
                            tol_prop=ctx.tol_prop,
                            tol_force_ev_ang=ctx.tol_force_ev_ang)
                    except Exception as e:  # noqa: BLE001 - the block still stands
                        log.event(f"[Cache] ! cannot remember block "
                                  f"{block_id[:12]}...: {e}",
                                  event="verified_cache.remember_failed",
                                  level="warn", seq=seq)

            if not write:
                # Verified, not written: the caller owns the bytes and the blob.
                accepted = True
                ctx.blobs.mark_used(header.get("state_path"))
                if ctx.dft_status is not None and mark_status:
                    ctx.dft_status.mark(seq, header.get("block_id"), True,
                                        source=peer)
                return True, []

            problems = block_assembly.write_peer_block(
                cfg, chain_mod, path, blocks_dir, seq, n_atoms, ctx.chain_lock)
            if problems:
                return False, problems
            accepted = True
            ctx.blobs.mark_used(header.get("state_path"))
            if ctx.dft_status is not None:
                ctx.dft_status.mark(seq, header.get("block_id"), True,
                                    source=peer)
                if int(seq) >= chain_checkpoints.top_height():
                    chain_checkpoints.apply_status(element_dir, ctx.dft_status)
            try:
                frames.export_from_chain(cfg, chain_mod, [seq])
            except Exception as e:  # noqa: BLE001
                log.event(f"[Master] ! frame export of block {seq}: {e}",
                          event="frames.export_failed", level="warn", seq=seq)
            if res.get("cached"):
                log.event(f"[Peer] OK block {seq} from {peer}: verified_cache "
                          f"hit, block written",
                          event="peer.block_cached", peer=peer, seq=seq)
            else:
                log.event(f"[Peer] OK block {seq} from {peer}: DFT recomputation matched "
                          f"(E={res['energy_ev']:.6f} eV), block written",
                          event="peer.block_accepted", peer=peer, seq=seq,
                          energy_ev=round(float(res["energy_ev"]), 6))
            return True, []
        finally:
            if created_blob and not accepted:
                ctx.blobs.schedule_delete(header.get("state_path"))


def store_peer_block(peer: str, seq: int, block_bytes: bytes, *,
                     ctx: PeerBlockContext) -> list[str]:
    """Move an ALREADY VERIFIED branch block into the chain (apply step).

    The reorg deep pass called `accept_peer_block(..., write=False)` for the
    tail window of the branch: the numbers are recomputed and compared, the blob
    is on disk. Here nothing is verified again - only the file is moved under
    the chain lock and the bookkeeping is finished (blob used, frames exported).
    The caller (`reorg_locked`) records in dft_status which heights were really
    CP2K-verified: older branch blocks stay unverified for random lazy checks.
    Returns the list of problems, empty on success.

    The check "a block with this seq already exists" happens under the lock:
    the local chain may have grown while the branch was being verified.
    """
    cfg = ctx.cfg
    element_dir = cfg["output_dir"]
    try:
        header, _dft, _txs, _names = chain_mod.read_block_bytes(block_bytes)
    except Exception as e:  # noqa: BLE001
        return [f"block is unreadable: {e}"]
    n_atoms = int(header.get("n_atoms") or 0)
    blocks_dir = chain_mod.blocks_dir(element_dir)
    os.makedirs(blocks_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="branch_block_", dir=element_dir) as td:
        path = os.path.join(td, f"branch_{seq}.zip")
        with open(path, "wb") as f:
            f.write(block_bytes)
        problems = block_assembly.write_peer_block(
            cfg, chain_mod, path, blocks_dir, seq, n_atoms, ctx.chain_lock)
        if problems:
            return problems
    ctx.blobs.mark_used(header.get("state_path"))
    if (ctx.dft_status is not None
            and int(seq) >= chain_checkpoints.top_height()):
        chain_checkpoints.apply_status(element_dir, ctx.dft_status)
    try:
        frames.export_from_chain(cfg, chain_mod, [seq])
    except Exception as e:  # noqa: BLE001
        log.event(f"[Master] ! frame export of block {seq}: {e}",
                  event="frames.export_failed", level="warn", seq=seq)
    log.event(f"[Reorg] block {seq} of {peer} applied",
              event="reorg.block_applied", peer=peer, seq=seq)
    return []


@dataclass(frozen=True)
class PeerBlockWiring:
    """What a master hands to peer-block verification, looked up per call.

    The master builds this on every call (not once at import), so a test that
    replaces `_fetch_blob`, `_peer_run` or `_bad_peer` affects the next rejection
    without re-wiring. The procedure itself stays in this module: the entry point
    only names its callbacks.

    Attributes:
        slot: context manager holding one verification slot (one CP2K at a time).
        cp2k_run: the recomputation call itself (no slot, no budget).
        budget_ok: `(peer, blocks)` - may another recomputation be charged? None
            means "already paid": the reorg deep pass charges the whole branch
            once, so its blocks must not be charged again (`charge=False`).
        budget_error: `(seq, peer)` - the exception raised when the budget is out.
        timeout_sec: hard cap on one recomputation.
        memory_probe: zero-argument callable returning free RAM bytes (None -
            the system probe `memory.available_bytes`): a node without the
            headroom for the run raises `verify_busy` instead of starting a
            CP2K the kernel would kill.
    """

    cfg: dict
    chain_lock: Any
    bad_peer: Callable[[str, str], None]
    fetch_blob: Callable[..., Any]
    blobs: Any
    verify_busy: type[BaseException]
    tol_prop: dict
    tol_force_ev_ang: float
    slot: Callable[[], Any]
    cp2k_run: Callable[..., dict]
    budget_ok: Callable[[str], bool] | None
    budget_error: Callable[..., BaseException]
    timeout_sec: float
    dft_status: Any = None
    memory_probe: Callable[[], int | None] | None = None
    verified_cache: Any = None

    def peer_run(self, peer: str, seq: int, coords, raw_wfn: str,
                 run_cfg: dict, *, charge: bool = True) -> dict:
        """One CP2K recomputation of a peer block: slot, memory, budget, run.

        The same slot as worker acceptance: two multi-GB runs at once kill the
        node (audits 10/19). Inside the slot the free memory is checked before
        the budget is charged: the node's own worker CP2K shares the same RAM,
        and a run without headroom is answered busy (raise `verify_busy`) so
        the caller retries soon and the peer is not blamed (live 2026-12-21).
        `charge=False` is a block of a branch whose budget was already paid in
        one go.
        """
        with self.slot():
            n_atoms = len(coords) if coords is not None else 0
            mem_ok, mem_need, mem_free = memory_mod.fits(
                n_atoms, run_cfg.get("cutoff"), self.memory_probe)
            if not mem_ok:
                raise self.verify_busy(
                    f"not enough free memory to verify block {seq}: "
                    f"{max(0, int(mem_free or 0)) // (1024 * 1024)} MB free, "
                    f"{int(mem_need) // (1024 * 1024)} MB needed")
            if charge and self.budget_ok is not None and not self.budget_ok(peer):
                raise self.budget_error(seq, peer)
            return self.cp2k_run(
                coords, raw_wfn, run_cfg, project=f"peer_{seq}",
                timeout=min(int(run_cfg.get("cp2k_timeout_sec")
                                or self.timeout_sec), self.timeout_sec),
                compute_gap=True)

    def ctx(self, *, charge: bool = True) -> PeerBlockContext:
        """The context of one acceptance (charge=False - the branch deep pass)."""
        return PeerBlockContext(
            cfg=self.cfg, chain_lock=self.chain_lock, bad_peer=self.bad_peer,
            fetch_blob=self.fetch_blob,
            peer_run=functools.partial(self.peer_run, charge=charge),
            blobs=self.blobs, verify_busy=self.verify_busy,
            tol_prop=self.tol_prop, tol_force_ev_ang=self.tol_force_ev_ang,
            dft_status=self.dft_status, verified_cache=self.verified_cache)

    def accept(self, peer: str, seq: int, head: str,
               block_bytes: bytes, *, verify_dft: bool = True,
               charge: bool = True, write: bool = True,
               mark_status: bool = True,
               peer_verified: str = "") -> tuple[bool, list[str]]:
        """The single-block path: verify, then write.

        `write=False` verifies a block that is ALREADY on disk (the lazy
        verifier) without moving anything: the old `write` refusal never applied
        to it, and marking the status is exactly the point of that check.
        `peer_verified` carries the sender's CP2K claim block id when the block
        arrived through a message (push); a pulled block carries it as an
        attribute on its bytes.
        """
        return accept_peer_block(
            peer, seq, head, block_bytes,
            ctx=self.ctx(charge=charge), verify_dft=verify_dft,
            write=write, mark_status=mark_status,
            peer_verified=peer_verified)

    def check_branch_block(self, peer: str, seq: int, head: str,
                           block_bytes: bytes,
                           forkid: str | None = None,
                           peer_verified: str = "") -> tuple[bool, list[str]]:
        """The reorg deep pass: verify one branch block, write nothing.

        `peer_verified` is the CP2K claim read from a trusted master for this
        exact block (fetch_block_claim): accepted instead of a local CP2K run
        by `accept_peer_block` when the peer is in `trusted_masters`.
        """
        return accept_peer_block(peer, seq, head, block_bytes,
                                 ctx=self.ctx(charge=False), write=False,
                                 forkid=forkid,
                                 structure_checked=True,
                                 mark_status=False,
                                 peer_verified=peer_verified)

    def store_branch_block(self, peer: str, seq: int,
                           block_bytes: bytes) -> list[str]:
        """The reorg apply step: move an already verified block into the chain."""
        return store_peer_block(peer, seq, block_bytes,
                                ctx=self.ctx(charge=False))
