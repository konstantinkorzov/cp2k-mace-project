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

import os
import re
import tempfile
from dataclasses import dataclass
from typing import Any, Callable

from .. import chain as chain_mod
from ..core import log
from ..protocol import consensus
from . import acceptance, frames, taskqueue
from . import blocks as block_assembly


def expected_n_atoms(cfg: dict, seq: int) -> int:
    """Cluster size for height `seq` by the v17 schedule of this chain."""
    return int(taskqueue.stage_at_height(max(0, seq - 1), cfg)["n_atoms"])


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


def accept_peer_block(peer: str, seq: int, head: str, block_bytes: bytes, *,
                      ctx: PeerBlockContext) -> tuple[bool, list[str]]:
    """Check a foreign block locally: structure and signatures, then DFT.

    Returns (accepted, problems). Nothing is written on refusal.
    """
    cfg = ctx.cfg
    element_dir = cfg["output_dir"]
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

        sha = header.get("state_sha256")
        if not sha or not re.fullmatch(r"[0-9a-f]{64}", str(sha)):
            return False, ["missing/invalid state_sha256"]

        # The block name is built only from the CONSENSUS n_atoms for this height:
        # a foreign n_atoms gave a second name with the same seq and broke the chain.
        expected_n = expected_n_atoms(cfg, seq)
        problems = block_assembly.peer_header_problems(element_dir, cfg,
                                                       header, seq, expected_n)
        if problems:
            return False, problems[:3]
        # A harder block (expected + 1) is legal but its size is the ACTUAL
        # one: blob limits, species list and binding energy use n, not the
        # schedule value.
        n_atoms = int(header.get("n_atoms") or expected_n)

        # Non-numeric/non-finite values - before blob download and DFT:
        # abs(nan - x) > tol is False, so NaN "matched" any recomputation.
        # No honest CP2K produces that -> quarantine.
        bad_numbers = chain_mod.dft_number_problems(dft)
        if bad_numbers:
            ctx.bad_peer(peer, bad_numbers[0])
            return False, bad_numbers[:3]
        if any(b["seq"] == seq for b in chain_mod.list_blocks(element_dir)):
            return False, [f"a block with seq {seq} already exists"]

        blob_path = os.path.join(chain_mod.blobs_dir(element_dir), f"{sha}.wfn")
        created_blob = False
        accepted = False
        try:
            if not os.path.exists(blob_path):
                if ctx.fetch_blob(peer, sha, n_atoms) is None:
                    return False, [f"peer did not give blob {sha[:12]}..."]
                created_blob = True

            v = chain_mod.verify_block(element_dir, path,
                                       expected_seq=seq, expected_prev=head,
                                       parsed=(header, dft, _txs, _names))
            if not v["ok"]:
                return False, v["problems"][:4]

            # The blob on disk may be gzip (store_blob compresses if it saves >=5%).
            # CP2K cannot read gzip: without unpacking it gets garbage, the SCF does
            # not converge and ANY peer block is rejected - a two-master network
            # never syncs. materialize_blob returns the uncompressed path.
            try:
                res = acceptance.peer_recompute(
                    cfg, chain_mod, dft, header, element_dir=element_dir,
                    expected_n=n_atoms,
                    verify=lambda coords, raw, run_cfg: ctx.peer_run(
                        peer, seq, coords, raw, run_cfg))
            except chain_mod.BlobTooBig as e:
                ctx.bad_peer(peer, f"state blob: {e}")
                return False, [f"state blob: {e}"]
            except ctx.verify_busy as busy:
                return False, [f"busy: {busy}"]
            if not res.get("ok"):
                ctx.bad_peer(peer, f"DFT check: {res.get('reason')}")
                return False, [f"DFT check: {res.get('reason')}"]

            problems, bad = acceptance.recompute_mismatch(
                dft, res,
                e_iso=acceptance.e_iso_from_chain(chain_mod, cfg),
                e_iso_by_element=cfg.get("e_isolated_atom_by_element"),
                composition=cfg.get("composition"),
                expected_n=n_atoms,
                tol_energy_ev=consensus.peer_tol_energy_ev(n_atoms),
                tol_prop=ctx.tol_prop,
                tol_force_ev_ang=ctx.tol_force_ev_ang)
            if problems:
                if bad:
                    ctx.bad_peer(peer, bad)
                return False, problems

            problems = block_assembly.write_peer_block(
                cfg, chain_mod, path, blocks_dir, seq, n_atoms, ctx.chain_lock)
            if problems:
                return False, problems
            accepted = True
            ctx.blobs.mark_used(header.get("state_path"))
            try:
                frames.export_from_chain(cfg, chain_mod, [seq])
            except Exception as e:  # noqa: BLE001
                log.event(f"[Master] ! frame export of block {seq}: {e}",
                          event="frames.export_failed", level="warn", seq=seq)
            if n_atoms > expected_n:
                # v17: a peer that did one atom more than the schedule is not
                # rejected, but its block is NOT part of the epoch measurement
                # (consensus.Schedule skips a size other than the expected one).
                log.event(f"[Peer] block {seq} from {peer} is harder than the "
                          f"schedule: n={n_atoms} > {expected_n} (accepted, not "
                          f"measured)", event="block.harder_accepted", peer=peer,
                          seq=seq, n_atoms=n_atoms, expected_n=expected_n)
            log.event(f"[Peer] OK block {seq} from {peer}: DFT recomputation matched "
                      f"(E={res['energy_ev']:.6f} eV), block written",
                      event="peer.block_accepted", peer=peer, seq=seq,
                      energy_ev=round(float(res["energy_ev"]), 6))
            return True, []
        finally:
            if created_blob and not accepted:
                ctx.blobs.schedule_delete(header.get("state_path"))
