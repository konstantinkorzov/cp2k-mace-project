"""Block assembly: the coinbase split and the dft.json payload.

Pure parts of building a block: who gets what of THIS block's emission, and the
physical observables that go into dft.json. Writing the block (blob, locks,
verification, mempool commit) stays in the master for now.

Emission: the subsidy depends on the work (n atoms) and is split in the coinbase
between the master and the worker. The worker reward is a share of the emission,
not a transfer from the master coins - as n grows the subsidy grows with the
work, while the master balance does not.
"""

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from typing import Any

from .. import chain
from ..chain import checkpoints as chain_checkpoints
from ..core import durable, log, metrics
from ..core import reasons as rc
from ..protocol import consensus
from ..protocol import geometry as geometry_mod
from ..protocol import template as job_template
from ..protocol.block import parse_block_time
from ..worker import cp2k
from . import acceptance, states


def peer_header_problems(element_dir: str, cfg: dict, header: dict,
                         seq: int) -> list[str]:
    """Node-level gates for a foreign block header, before any blob or DFT.

    Chain identity must match what this node has pinned: composition, charge
    and chemistry are chain properties, and multiplicity follows from n. The
    size and the diameter of a template block come from its template; its own
    checks live in validate_header/_dft_problems.

    The CP2K build is NOT a gate: it is in block_id (byte reproducibility) but a
    block is verified by recomputation from its .wfn, so builds may differ if the
    numbers agree.
    """
    problems = []
    n_block = header.get("n_atoms")
    n_for_mult = n_block if type(n_block) is int else 0
    local_comp = cfg.get("composition") or {str(cfg.get("element")): 1}
    if header.get("composition") != local_comp:
        problems.append(rc.problem(
            rc.BLOCK_COMPOSITION,
            f"block composition {header.get('composition')} != {local_comp}"))
    pinned_charge = chain.chain_header(element_dir).get("charge")
    if pinned_charge is None:
        pinned_charge = int(cfg.get("charge") or 0)
    if int(header.get("charge", -999)) != int(pinned_charge):
        problems.append(rc.problem(
            rc.BLOCK_CHARGE,
            f"block charge {header.get('charge')} != "
            f"{pinned_charge} (chain/config)"))
    want_mult = acceptance.effective_multiplicity(n_for_mult, cfg)
    if int(header.get("multiplicity", -1)) != want_mult:
        problems.append(rc.problem(
            rc.BLOCK_MULTIPLICITY,
            f"multiplicity {header.get('multiplicity')} != "
            f"{want_mult} for n={n_for_mult} (calculation input, "
            f"not a node setting)"))
    pinned_chem = chain.chain_chemistry(element_dir) or cfg.get("chemistry")
    if pinned_chem and header.get("chemistry") != pinned_chem:
        problems.append(rc.problem(
            rc.BLOCK_CHEMISTRY,
            "block chemistry (basis/potential/valence) does not "
            "match the chain - this is another chain"))
    block_build = header.get("cp2k_build")
    if block_build != cfg.get("cp2k_build"):
        log.event(f"[Master] block {seq} was computed by build {block_build!r}; "
                  f"verifying with mine {cfg.get('cp2k_build')!r}",
                  event="block.foreign_build", seq=seq, build=block_build)
    return problems


def coinbase_outputs(n_atoms: int, worker_address: str | None,
                     master_address: str, mem_fee: int = 0):
    """(outputs, subsidy, worker_share, total) for one block.

    Mempool fees go to the master. A worker address that is not a valid
    bech32 address is handled by the caller (it is dropped before this call).
    """
    subsidy = int(chain.subsidy_for(n_atoms))
    _master_share, worker_share = chain.coinbase_split(n_atoms)
    worker_share = int(worker_share)
    total = subsidy + int(mem_fee or 0)
    outputs = []
    if worker_address:
        outputs.append({"value": worker_share, "address": worker_address})
    outputs.append({"value": total - (worker_share if worker_address else 0),
                    "address": master_address})
    return outputs, subsidy, worker_share, total


def make_coinbase(seq: int, forkid: str | None, outputs: list) -> dict:
    """The coinbase transaction with the given outputs.

    forkid - the identity of THIS chain (the block_id of its block 1), not the
    element name: a coinbase of another chain has another txid (audit 6e0b05f,
    M-01). None is allowed for block 1 of an empty chain.
    """
    return chain.make_coinbase_outputs(seq, outputs, forkid)


def dft_payload(verdict: dict, payload: dict, cfg: dict,
                multiplicity: int, seed: str | None = None) -> dict:
    """dft.json: E/F/geometry/species from the payload, observables from the run."""
    verdict = verdict or {}
    dft = {
        "energy_ev": verdict.get("energy_ev"),
        "energy_hartree": verdict.get("energy_hartree"),
        "forces_ev_ang": verdict.get("forces_ev_ang"),
        "geometry": payload.get("geometry"),
        # atom species: without them a multi-component block cannot be verified
        "species": payload.get("species"),
        "homo_lumo_gap_ev": verdict.get("gap"),
        "magnetic_moment": verdict.get("mag"),
        "e_isolated_atom_ev": verdict.get("e_isolated_atom"),
        # v17: block 1 carries the per-element map (later blocks leave it out)
        "e_isolated_atom": verdict.get("e_isolated_atom_map"),
        "e_binding_per_atom_ev": verdict.get("e_binding_per_atom"),
        # whether the geometry was checked against the master issue (template mode only)
        "geometry_verified": bool(verdict.get("geometry_verified")),
        "geometry_policy": verdict.get("geometry_policy"),
        # The master's seed, not the worker's payload: it decides the MACE
        # train/valid split, so a worker must not choose it (A-06). The name is
        # historical - the GEOMETRY seed is H(prev_id, nonce) in the block
        # header, not this value.
        "geometry_seed": seed,
        # generation parameter (not consensus): needed to reproduce the sample
        "atom_diameter": cfg.get("atom_diameter"),
        # actual electronic state: for one element the multiplicity depends on
        # n and geometry, so it must be in the dataset
        "charge": int(cfg.get("charge") or 0),
        "multiplicity": int(multiplicity),
        "scf": (verdict.get("state") or {}).get("scf"),
    }
    # Physical observables computed in the same run as E: dipole, per-atom
    # charges/spins, energy decomposition, occupied spectrum, Koopmans IP/EA,
    # <S^2>, max/RMS force. Hundreds of bytes per block.
    props = verdict.get("props") or (verdict.get("state") or {}).get("props") or {}
    dft.update(props)
    dft["props_version"] = cp2k.PROPS_VERSION
    return dft


class BlockBuildError(Exception):
    """A block cannot be built; `reason` is ready for the master's response."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def prepare_state(cfg, task_data, payload, verdict, *, inline_max_bytes: int,
                  tr):
    """Store the verified state as a blob; returns (sha, rel) or raises.

    The state source is ONLY what the acceptance check verified: a substituted
    inline body must not reach a published block (audit 12, H-01).
    """
    chain_dir = cfg["output_dir"]
    checked_sha = str((verdict or {}).get("state_sha256")
                      or payload.get("state_sha256") or "").lower()
    wfn_bytes = None
    wfn_path = None
    if re.fullmatch(r"[0-9a-f]{64}", checked_sha):
        wfn_path = states.incoming_path(chain_dir, checked_sha)
    if wfn_path is None:
        wfn_bytes = states.decode_wfn_b64(payload, inline_max_bytes)
        if wfn_bytes is None:
            log.event("[Master] ! no verified state file - block not created",
                      event="block.no_state_file", level="warn")
            raise BlockBuildError(tr("no verified state file"))
        if checked_sha and hashlib.sha256(wfn_bytes).hexdigest() != checked_sha:
            log.event("[Master] ! the state in the block does not match the verified one",
                      event="block.state_mismatch", level="warn")
            raise BlockBuildError(tr("the block state does not match the verified one"))

    with tempfile.TemporaryDirectory(prefix="chain_block_") as td:
        if wfn_bytes is not None:
            wfn_path = os.path.join(td, f"{task_data['struct_id']}.wfn")
            with open(wfn_path, "wb") as f:
                f.write(wfn_bytes)
        # store_blob compresses itself (if it saves space) and hashes UNCOMPRESSED bytes
        state_sha, state_rel = chain.store_blob(chain_dir, wfn_path)
    if checked_sha and state_sha != checked_sha:
        log.event(f"[Master] FAIL block state {state_sha[:12]}... != verified "
                  f"{checked_sha[:12]}... - block not created",
                  event="block.state_sha_mismatch", level="error")
        raise BlockBuildError(tr("the block state does not match the verified one"))
    return state_sha, state_rel


def check_chain(cfg, chain_mod, *, tr, check_diameter: bool = True) -> int:
    """Refuse to build on a chain that peers would reject; returns the next seq.

    check_diameter is False for a v30.1 template block: its diameter is derived
    from its own draw, so the first block's value is not a chain property there.
    """
    chain_dir = cfg["output_dir"]
    # A broken block means a wrong UTXO view: our block would be built but
    # peers would reject it (or it would fail itself). Better not to write at all.
    broken = [p for p in chain_mod.BROKEN_BLOCKS
              if os.path.dirname(p) == chain_mod.blocks_dir(chain_dir)]
    if broken:
        log.event(f"[Master] FAIL unreadable blocks ({len(broken)}), not assembling a block: "
                  f"{os.path.basename(broken[0])}; run verify_chain",
                  event="block.broken_chain", level="error", count=len(broken))
        raise BlockBuildError(tr("the chain has an unreadable block"))

    seq = chain_mod.next_seq(chain_dir)
    # Diameter is a chain property (it is in the header and defines the geometry):
    # changing it mid-chain means the block cannot be built, otherwise peers would
    # reject it for dataset inconsistency.
    pinned = chain_mod.chain_diameter(chain_dir) if check_diameter else None
    if pinned is not None and str(pinned) != consensus.canonical_diameter_text(
            cfg.get("atom_diameter") or 2.0):
        log.event(f"[Master] FAIL atom_diameter in config "
                  f"{cfg.get('atom_diameter')} != {pinned} (as in the chain)",
                  event="block.diameter_mismatch", level="error")
        raise BlockBuildError(f"atom_diameter {cfg.get('atom_diameter')} != {pinned}")
    return seq


def quarantine(chain_dir: str, path: str) -> str | None:
    """Move a block that failed its own check out of the chain (forensics).

    Do not leave .bad next to blocks (grows forever): the file goes to
    quarantine/<date>/ and the background sweep removes old days.
    """
    try:
        qdir = os.path.join(chain_dir, "quarantine",
                            time.strftime("%Y%m%d", time.gmtime()))
        os.makedirs(qdir, exist_ok=True)
        dest = os.path.join(qdir, os.path.basename(path) + ".bad")
        durable.atomic_replace(path, dest)
        return dest
    except OSError:
        return None


def master_key(wallet, master_reward=None, *, tr):
    """Where the master's share goes: the configured address, else a wallet key.

    Pool mode: the master knows only an address (no keys, no password). The
    legacy wallet path is kept for a node started with `--wallet`.
    """
    if master_reward:
        return {"address": str(master_reward)}
    if wallet is None:
        log.event("[Master] ! no reward address and no wallet - block not created",
                  event="block.no_reward_address", level="error")
        raise BlockBuildError(tr("master reward address is not configured"))
    latest = wallet.latest_key()
    if latest is None:
        log.event("[Master] ! the master has no keys - block not created",
                  event="block.no_keys", level="error")
        raise BlockBuildError(tr("the master has no keys"))
    return latest


def reward_address(worker_address):
    """A worker is paid only to a valid bech32 address (a typo must be caught)."""
    if worker_address and not chain.is_address(str(worker_address)):
        log.event(f"[Master] ! worker address {worker_address!r} does not look like an address - "
                  "the reward is not paid",
                  event="block.bad_address", level="warn")
        return None
    return worker_address


def _remember_verified(cfg: dict, head: dict) -> None:
    """Remember a block whose CP2K verdict this node accepted (verified cache).

    Called after a block is written with status verified; the cache survives
    later reorgs, so returning to the same branch does not need CP2K again.
    The verifier fingerprint inside the cache makes old entries unusable after
    a CP2K build/config/tolerance change.
    """
    block_id = str((head or {}).get("block_id") or "")
    element_dir = str(cfg.get("output_dir") or "")
    if not block_id or not element_dir or not cfg.get("cp2k_build"):
        return
    try:
        from . import verified_cache
        verified_cache.app_cache().remember(
            element_dir, cfg, block_id, source="local")
    except Exception as e:  # noqa: BLE001 - cache failure never fails the block
        log.event(f"[Cache] ! cannot remember verified block "
                  f"{block_id[:12]}...: {e}",
                  event="verified_cache.remember_failed", level="warn")


def _record_block(cfg: dict, chain_mod: Any, seq: int, n_atoms: int, *,
                  template_hash: str | None = None,
                  geom_version: int | None = None) -> None:
    """Append one block metric line: size, work and the interval from the previous block.

    The interval is what the timing schedule is judged by (target 600 s), so it
    is derived from the consensus `created_at` of the two neighbouring headers.
    A metrics failure must not fail the block that was already written.
    """
    interval_sec = None
    try:
        headers = chain_mod.list_blocks(cfg["output_dir"])
        current = next((b for b in headers
                        if int(b.get("seq") or 0) == int(seq)), None)
        previous = next((b for b in headers
                         if int(b.get("seq") or 0) == int(seq) - 1), None)
        cur_t = parse_block_time(current.get("created_at")) if current else None
        prev_t = parse_block_time(previous.get("created_at")) if previous else None
        if cur_t is not None and prev_t is not None:
            interval_sec = int(cur_t) - int(prev_t)
    except Exception as e:  # noqa: BLE001 - metrics are diagnostics, not consensus
        log.event(f"[Metrics] block interval unavailable for block {seq}: {e}",
                  event="metrics.block_failed", level="debug", seq=seq)
    metrics.record(cfg.get("output_dir") or "", "block", seq=int(seq),
                   n_atoms=int(n_atoms), work=int(n_atoms) ** 3,
                   interval_sec=interval_sec, geom_version=geom_version,
                   template_hash=(str(template_hash) if template_hash else None))


def write_verified_block(*, cfg, chain_mod, wallet, task_data, payload, verdict,
                         registered_workers, info, tr, inline_max_bytes,
                         multiplicity, drain_mempool, blob_mark_used,
                         mempool_commit, master_reward=None) -> str | None:
    """
    Puts the verified result into a blockchain block: blob + signed UTXO transactions.

    info (optional) is filled with the outcome: block - path to the block,
    reward_paid - whether the worker reward was paid, reason - why there is no block.
    The master passes its config, wallet, chain module and callbacks explicitly.
    """
    def fail(reason: str) -> None:
        """Refuse to build the block and drop the files it wrote."""
        if info is not None:
            info["reason"] = reason

    try:
        state_sha, state_rel = prepare_state(
            cfg, task_data, payload, verdict,
            inline_max_bytes=inline_max_bytes, tr=tr)
    except BlockBuildError as e:
        fail(e.reason)
        return None

    n_atoms = int(task_data["n_atoms"])
    w_id = payload.get("worker_id")

    try:
        latest = master_key(wallet, master_reward, tr=tr)
    except BlockBuildError as e:
        fail(e.reason)
        return None
    try:
        seq = check_chain(cfg, chain_mod, tr=tr)
    except BlockBuildError as e:
        fail(e.reason)
        return None
    worker_address = (registered_workers.get(w_id) or {}).get("pubkey_hash")

    # The worker reward is a share of THIS block emission (the second coinbase
    # output), not a transfer from the master coins. As n grows the subsidy grows
    # with the work, while the master balance does not: it could not pay, and a
    # ready block of 200 atoms would never be built. The network pays, from new coins.
    worker_address = reward_address(worker_address)

    # Lazy view: block assembly does not materialize the whole chain UTXO.
    # The mempool works on ITS OWN change layer - it never touches the index.
    utxo = chain_mod.utxo_view(cfg["output_dir"])
    # Consensus only: a coinbase output matures by COINBASE_MATURITY (30 blocks),
    # ordinary outputs need no extra confirmations. How long a WALLET waits
    # before spending received coins is its own policy (src/wallet.json)
    # and must not block a transaction that is valid for the network.
    mem_txs, mem_fee = drain_mempool(
        utxo.child() if hasattr(utxo, "child") else utxo, seq, 0)

    outputs, _subsidy, worker_share, total = coinbase_outputs(
        n_atoms, worker_address, latest["address"], mem_fee)
    # The chain is the truth: the identity is the `block_id` of block 1, so it
    # exists only once block 1 is on disk. Nothing is generated or configured.
    forkid_now = chain_mod.forkid(cfg["output_dir"])
    coinbase = make_coinbase(seq, forkid_now if seq > 1 else None, outputs)
    txs = [coinbase] + mem_txs

    dft = dft_payload(verdict, payload, cfg, multiplicity,
                      task_data.get("seed"))

    utxo_before = utxo            # state BEFORE the block (the view was not mutated)
    path = chain_mod.write_block(
        cfg["output_dir"], cfg["element"], n_atoms, state_sha, state_rel, txs,
        cp2k_version=cfg.get("cp2k_version", "unknown"),
        cp2k_build=cfg.get("cp2k_build", ""),
        # Only the profile (physics) goes into the header. mpi_ranks/omp_threads/
        # print_level are node execution and never enter a block (protocol v8).
        cp2k_params=dict(consensus.CP2K_PROFILE),
        dft=dft,
        nonce=int(task_data.get("_nonce", 0)),
        dim=int(task_data.get("dim", 3)),
        atom_diameter=float(cfg.get("atom_diameter") or 2.0),
        composition=cfg.get("composition"),
        chemistry=cfg.get("chemistry"),
        charge=int(cfg.get("charge") or 0),
        multiplicity=int(multiplicity),
        forkid=forkid_now if seq > 1 else None,
        utxo_before=utxo_before,
    )

    v = chain_mod.verify_block(cfg["output_dir"], path, expected_seq=seq,
                               utxo=utxo_before,
                               forkid=forkid_now if seq > 1 else None)
    if not v["ok"]:
        # Not left next to blocks: quarantine/<date>/, the sweep removes old days.
        quarantine(cfg["output_dir"], path)
        log.event("[Master] FAIL assembled block failed verification and is not published: "
                  + "; ".join(v["problems"][:3]),
                  event="block.verify_failed", level="error")
        fail(tr("block failed verification: ") + "; ".join(v["problems"][:2]))
        return None

    # A blob counts as used only after a successful block check and write:
    # on a later refusal (quarantine) it must go to the GC (audit 16, L-03).
    blob_mark_used(state_rel)
    log.event(f"[Master] block {os.path.basename(path)}: blob {state_sha[:12]}..., "
              f"emission {total:d} (master "
              f"{total - (worker_share if worker_address else 0):d}"
              + (f", worker {worker_share:d} -> {str(worker_address)[:12]}..."
                 if worker_address else "")
              + ")",
              event="block.written", block=os.path.basename(path), emission=int(total),
              worker_share=int(worker_share) if worker_address else 0)
    _record_block(cfg, chain_mod, int(seq), n_atoms)
    if mem_txs:
        # Mempool commit - only here: the block is already verified and on disk.
        mempool_commit(mem_txs)
        log.event(f"[Master] mempool transactions included into the block: {len(mem_txs)} "
                  f"(fee {mem_fee:g})",
                  event="block.mempool_included", count=len(mem_txs))
    if not worker_address:
        log.event("[Master] WARN worker address is unknown - the whole emission went to the master",
                  event="block.emission_to_master", level="warn")
    if info is not None:
        info["block"] = path
        info["seq"] = int(seq)
        info["reward_paid"] = bool(worker_address)
        info["emission"] = int(total)
        info["worker_share"] = int(worker_share) if worker_address else 0
        info["coinbase_txid"] = (chain_mod.txid_of(txs[0]) if txs else None)
    return path


def write_template_block(*, cfg, chain_mod, wallet, template, payload, verdict,
                         info: dict | None = None, tr, inline_max_bytes,
                         drain_mempool, blob_mark_used, mempool_commit,
                         master_reward=None, multiplicity: int | None = None):
    """Puts one verified template result into the next block (v30.1).

    The block carries `template_hash`, `base` and the payout address; its
    geometry is the draw of the template, checked again by `write_block` and by
    the full block check below. The coinbase pays the template address the fixed
    worker reward and the rest to the assembler - the payout is bound by the
    template hash, so no local worker registry decides it.
    """
    def fail(reason: str) -> None:
        """Refuse to build the block and report why."""
        if info is not None:
            info["reason"] = reason

    n_atoms = int(template["n_atoms"])
    if multiplicity is None:
        multiplicity = acceptance.effective_multiplicity(n_atoms, cfg)
    profile = (template.get("cp2k_params")
               if isinstance(template.get("cp2k_params"), dict)
               else consensus.CP2K_PROFILE)
    chain_composition = cfg.get("composition") or {}
    if dict(template.get("composition") or {}) != dict(chain_composition):
        fail(tr("the template composition is not the system of this chain"))
        return None
    worker_address = reward_address(str(template.get("worker_address") or ""))
    if worker_address != template.get("worker_address"):
        fail(tr("the template payout address is not payable"))
        return None

    try:
        state_sha, state_rel = prepare_state(
            cfg, {"struct_id": f"t{str(template.get('template_hash'))[:12]}"},
            payload, verdict, inline_max_bytes=inline_max_bytes, tr=tr)
    except BlockBuildError as e:
        fail(e.reason)
        return None
    try:
        latest = master_key(wallet, master_reward, tr=tr)
    except BlockBuildError as e:
        fail(e.reason)
        return None
    try:
        seq = check_chain(cfg, chain_mod, tr=tr, check_diameter=False)
    except BlockBuildError as e:
        fail(e.reason)
        return None

    utxo = chain_mod.utxo_view(cfg["output_dir"])
    mem_txs, mem_fee = drain_mempool(
        utxo.child() if hasattr(utxo, "child") else utxo, seq, 0)
    outputs, _subsidy, worker_share, total = coinbase_outputs(
        n_atoms, worker_address, latest["address"], mem_fee)
    forkid_now = chain_mod.forkid(cfg["output_dir"])
    coinbase = make_coinbase(seq, forkid_now if seq > 1 else None, outputs)
    txs = [coinbase] + mem_txs

    dft = dft_payload(verdict, payload, cfg, int(multiplicity), None)
    # The header diameter of a v30.1 block is DERIVED from the draw; dft.json
    # repeats it and must not carry the node's config value instead.
    geometry = payload.get("geometry")
    if not isinstance(geometry, list) or not geometry:
        fail(tr("no geometry in the result"))
        return None
    dft["atom_diameter"] = consensus.canonical_diameter(
        geometry_mod.draw_diameter(geometry))

    try:
        path = chain_mod.write_block(
            cfg["output_dir"], cfg["element"], n_atoms, state_sha, state_rel, txs,
            cp2k_version=cfg.get("cp2k_version", "unknown"),
            cp2k_build=cfg.get("cp2k_build", ""),
            cp2k_params=dict(profile),
            dft=dft,
            nonce=int(template["nonce"]),
            dim=int(template["dim"]),
            composition=dict(template["composition"]),
            chemistry=cfg.get("chemistry"),
            charge=int(cfg.get("charge") or 0),
            multiplicity=int(multiplicity),
            forkid=forkid_now if seq > 1 else None,
            utxo_before=utxo,
            template_hash=str(template["template_hash"]),
            base=str(template["base_id"]),
            worker_address=worker_address,
            geom_version=job_template.template_geometry_version(template))
    except (ValueError, KeyError) as e:
        log.event(f"[Master] FAIL template block not built: {e}",
                  event="template.block_refused", level="warn")
        fail(str(e))
        return None

    v = chain_mod.verify_block(cfg["output_dir"], path, expected_seq=seq,
                               utxo=utxo,
                               forkid=forkid_now if seq > 1 else None)
    if not v["ok"]:
        quarantine(cfg["output_dir"], path)
        log.event("[Master] FAIL template block failed verification and is not "
                  "published: " + "; ".join(v["problems"][:3]),
                  event="block.verify_failed", level="error")
        fail(tr("block failed verification: ") + "; ".join(v["problems"][:2]))
        return None

    blob_mark_used(state_rel)
    log.event(f"[Master] block {os.path.basename(path)}: template "
              f"{str(template.get('template_hash'))[:12]}..., emission {total:d} "
              f"(worker {worker_share:d} -> {str(worker_address)[:12]}...)",
              event="block.written", block=os.path.basename(path),
              emission=int(total), worker_share=int(worker_share))
    _record_block(cfg, chain_mod, int(seq), n_atoms,
                  template_hash=str(template.get("template_hash") or ""),
                  geom_version=job_template.template_geometry_version(template))
    if mem_txs:
        mempool_commit(mem_txs)
        log.event(f"[Master] mempool transactions included into the block: "
                  f"{len(mem_txs)} (fee {mem_fee:g})",
                  event="block.mempool_included", count=len(mem_txs))
    status = cfg.get("dft_status")
    if path and status is not None:
        head = chain_mod.list_blocks(cfg["output_dir"])[-1]
        status.mark(head["seq"], head.get("block_id"), True, source="local")
        _remember_verified(cfg, head)
    if info is not None:
        info["block"] = path
        info["seq"] = int(seq)
        info["reward_paid"] = True
        info["emission"] = int(total)
        info["worker_share"] = int(worker_share)
        info["coinbase_txid"] = chain_mod.txid_of(txs[0]) if txs else None
    return path


def check_chain_integrity(cfg: dict, chain_mod, *, tr) -> dict:
    """Deep or marker-based chain check.

    A full check that regenerates the geometry of every block takes hours at
    100k blocks; if the marker says the chain was already verified and the files
    did not change, the expensive parts are skipped (audit-19, M-08).
    MASTER_VERIFY_FULL=1 forces the full check.
    """
    force_full = os.environ.get("MASTER_VERIFY_FULL", "").strip().lower() in (
        "1", "true", "yes", "on")
    deep = force_full or not chain_mod.marker_matches(cfg["output_dir"],
                                                      cfg["element"])
    status = cfg.get("dft_status")
    missing_ok = None
    demoted: list[tuple[int, str, bool, str]] = []
    if status is not None:
        def missing_ok(seq: int, header: dict) -> bool:
            """A missing .wfn is re-queued, not "the chain is damaged".

            A structurally synced chain has blocks without state files, and
            `dft_status` may still claim them verified: `migrate()` marks the
            prefix verified when the status file is missing (an old chain or a
            copy without it), and a blob can be deleted by the GC after a
            rollback while the record survives. Refusing to start over a state
            that can be fetched again is wrong: drop the claim here and let the
            lazy verifier download and re-run CP2K. Everything that IS damage
            (hash mismatch, forged transactions, broken geometry) is still
            reported by the other checks.
            """
            if not status.is_verified(seq, header.get("block_id")):
                return True
            if status.is_trusted(seq, header.get("block_id")):
                # A checkpoint-trusted prefix does not need the .wfn files of
                # its blocks: their results are trusted by the hash chain.
                return True
            demoted.append((int(seq), str(header.get("block_id") or ""), False,
                            "state file is missing - verification re-queued"))
            return True
    result = chain_mod.verify_chain(
        cfg["output_dir"], cfg["element"],
        multiplicity_check=lambda n: acceptance.effective_multiplicity(n, cfg),
        deep=deep, genesis_id=cfg.get("genesis_id"),
        state_missing_ok=missing_ok)
    if status is not None and demoted:
        status.mark_many(demoted)
        log.event(f"[Master] {len(demoted)} block(s) claim a state file that is "
                  f"not on disk; their verification is re-queued",
                  event="chain.state_missing", level="warn", count=len(demoted))
    if status is not None and result.get("ok"):
        try:
            chain_checkpoints.apply_status(cfg["output_dir"], status)
        except Exception as e:  # noqa: BLE001 - trust is an accelerator, not a gate
            log.event(f"[Checkpoint] ! could not apply the checkpoint: {e}",
                      event="chain.checkpoint_error", level="warn")
    return result


def isolated_atom_energy(cfg: dict) -> float | None:
    """Mean isolated-atom energy per atom, or None when CP2K cannot give it.

    Computed once at startup: frames carry E_binding, and a missing E_iso must be
    visible in the log instead of silently writing zero.
    """
    log.event("\n" + "=" * 60, event="iso.banner")
    log.event("ISOLATED ATOM ENERGY (for the binding energy)", event="iso.banner")
    log.event("=" * 60, event="iso.banner")
    per_element = {}
    for sym, cnt in cfg["composition"].items():
        piece = cp2k.isolated_atom_config(cfg, sym)
        piece["isolated_atom_energy_file"] = cfg["isolated_atom_energy_files"][sym]
        per_element[sym] = cp2k.calculate_isolated_atom_energy(piece)
    if not all(v is not None for v in per_element.values()):
        log.event("[Master] E_iso not computed - E_binding will be missing in the frames",
                  event="iso.energy_missing", level="warn")
        return None
    cfg["e_isolated_atom_by_element"] = dict(per_element)
    total = sum(per_element[s] * c for s, c in cfg["composition"].items())
    mean = total / cfg["formula_size"]
    log.event(f"[Master] E_iso per element: {per_element}",
              event="iso.energy_per_element")
    log.event(f"[Master] Mean E_iso per atom: {mean:.6f} eV",
              event="iso.energy_mean", energy_ev=round(float(mean), 6))
    return mean


def keep_best(meta_path: str, energy_ev: float, struct_id: str, key: str) -> bool:
    """True when the frame on disk is at least as good as the new one.

    One geometry keeps only the frame with the lowest energy: a cheaper
    recomputation of the same structure must not add a second row to the set.
    A frame we cannot read is not a reason to keep it - it is overwritten.
    """
    if not os.path.exists(meta_path):
        return False
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            old = json.load(f)
        if old.get("energy_ev") is not None \
                and energy_ev >= float(old["energy_ev"]) - 1e-6:
            log.event(f"[Master] = {struct_id}: geometry {key} already exists with "
                      f"E={old['energy_ev']:.6f} eV, the new one is not better - "
                      f"keeping the old frame",
                      event="frame.keep_old", struct_id=struct_id,
                      energy_ev=round(float(old["energy_ev"]), 6))
            return True
    except Exception:  # noqa: BLE001
        return False
    return False


def frame_meta(cfg: dict, task_data: dict, payload: dict, verdict: dict,
               key: str, coords) -> dict:
    """Metadata of one frame: what was computed, by whom, and from which state.

    The set is read by the training pipeline and by the panel, so the shape lives
    in one place; the caller only handles the files.
    """
    struct_id = task_data["struct_id"]
    n_atoms = int(task_data["n_atoms"])
    state = verdict.get("state") or {}
    props = verdict.get("props") or {}
    return {
        "geometry_key": key,
        "struct_id": struct_id,
        "n_atoms": n_atoms,
        "dim": int(task_data["dim"]),
        "element": cfg["element"],
        "potential": cfg["potential"],
        "cell_size": cp2k.resolve_cell_size(coords, cfg),
        "geometry": coords.tolist(),
        "energy_ev": float(verdict["energy_ev"]),
        "energy_hartree": verdict.get("energy_hartree"),
        "homo_lumo_gap_ev": verdict.get("gap"),
        "magnetic_moment": verdict.get("mag"),
        "e_isolated_atom_ev": verdict.get("e_isolated_atom"),
        "e_binding_per_atom_ev": verdict.get("e_binding_per_atom"),
        "charge": int(cfg.get("charge") or 0),
        "multiplicity": acceptance.effective_multiplicity(n_atoms, cfg),
        "physical": props,
        "checks": {
            "verified_by": "master_ot_and_gap_diag",
            "nao": (state.get("submitted") or {}).get("nao"),
            "nspin": (state.get("submitted") or {}).get("nspin"),
            "columns": (state.get("submitted") or {}).get("columns"),
            "sysinfo": state.get("sysinfo"),
            "scf": state.get("scf"),
            "restart_read_confirmed": (state.get("restart") or {}).get(
                "read_ok", (state.get("restart") or {}).get("mentioned")),
            "first_step_grad": (state.get("first_step") or {}).get("grad"),
            "restart_verify_scf_limit": cp2k.restart_verify_steps(cfg),
            "energy_verified": True,
        },
        "provenance": {
            "worker_id": payload.get("worker_id"),
            "attempts": task_data.get("attempts", 0),
            "worker_elapsed_sec": payload.get("elapsed"),
            "worker_energy_claim_ev": payload.get("energy_ev"),
            "worker_wfn_size": payload.get("wfn_size"),
            # geometry seed: same seed + same generator version = same frame;
            # it comes from the master's task, never from the worker payload.
            "seed": task_data.get("seed"),
            "atom_diameter": cfg.get("atom_diameter"),
            # true - submitted geometry matched the issued one (template mode)
            "geometry_verified": bool(verdict.get("geometry_verified")),
            "geometry_policy": verdict.get("geometry_policy"),
            "verified_at": time.time(),
        },
    }


def write_peer_block(cfg: dict, chain_mod: Any, path: str, blocks_dir: str,
                     seq: int, n_atoms: int, lock: Any) -> list[str]:
    """Move a verified peer block into the chain; an empty list means written.

    The check and the move happen under the caller's chain lock: otherwise a
    block assembled in parallel gets the same seq and is overwritten.
    """
    element_dir = cfg["output_dir"]
    with lock:
        if any(b["seq"] == seq for b in chain_mod.list_blocks(element_dir)):
            return [f"a block with seq {seq} already exists"]
        dst = os.path.join(blocks_dir,
                           chain_mod.block_name(seq, cfg["element"], n_atoms))
        shutil.move(path, dst)
        from ..chain import index as chain_index
        chain_index.invalidate(element_dir)
    return []

class BlockWriter:
    """Catch-up outside the chain lock, assembly inside, announce after.

    The entry point wires one object: the config, the state (the chain lock and
    the worker registry), the chain module, the blob book, the mempool callbacks
    and the post-write hook (announce + stage rebuild). Peer catch-up runs BEFORE
    the lock (or arrives as a ready `sync`), so a hung peer with a 120 s timeout
    cannot hold the queue and stop the master from issuing tasks.
    """

    def __init__(self, *, cfg: dict, state: Any, chain_mod: Any, blobs: Any,
                 drain_mempool, mempool_commit, catch_up, after_write, tr,
                 inline_max_bytes: int) -> None:
        self.cfg = cfg
        self.state = state
        self.chain_mod = chain_mod
        self.blobs = blobs
        self.drain_mempool = drain_mempool
        self.mempool_commit = mempool_commit
        self.catch_up = catch_up
        self.after_write = after_write
        self.tr = tr
        self.inline_max_bytes = int(inline_max_bytes)

    def write(self, task_data: dict, payload: dict, verdict: dict, *,
              info: dict | None = None, sync: dict | None = None) -> str | None:
        """Write the block of a verified result; None when it cannot be built.

        `info` is filled with the outcome (block path, reward, reason). `sync`
        is a ready catch-up result: the caller may already have one.
        """
        cu = sync if sync is not None else self.catch_up()
        if not cu.get("ok", True):
            log.event("[Master] FAIL could not catch up with the longest chain - "
                      "not creating my block",
                      event="sync.catchup_failed", level="warn")
            if info is not None:
                info["reason"] = self.tr("could not catch up with the chain")
            return None
        if cu.get("accepted"):
            log.event(f"[Master] caught up with the network: height {cu.get('height')} "
                      f"(accepted {cu['accepted']} blocks)",
                      event="sync.catchup_done", level="info")
        with self.state.chain_lock:
            path = self._assemble(task_data, payload, verdict, info=info)
        if path:
            self.after_write()
        return path

    def _assemble(self, task_data: dict, payload: dict, verdict: dict, *,
                  info: dict | None = None) -> str | None:
        n_atoms = int(task_data["n_atoms"])
        path = write_verified_block(
            cfg=self.cfg, chain_mod=self.chain_mod, wallet=self.cfg.get("wallet"),
            master_reward=self.cfg.get("reward_address"),
            task_data=task_data, payload=payload, verdict=verdict,
            registered_workers=self.state.registered_workers, info=info,
            tr=self.tr, inline_max_bytes=self.inline_max_bytes,
            multiplicity=acceptance.effective_multiplicity(n_atoms, self.cfg),
            drain_mempool=self.drain_mempool,
            blob_mark_used=self.blobs.mark_used,
            mempool_commit=self.mempool_commit)
        status = self.cfg.get("dft_status")
        if path and status is not None:
            head = self.chain_mod.list_blocks(self.cfg["output_dir"])[-1]
            status.mark(head["seq"], head.get("block_id"), True,
                        source="local")
            _remember_verified(self.cfg, head)
        return path


_APP_WRITER: "BlockWriter | None" = None


def app_writer(**wiring) -> "BlockWriter":
    """The single block writer of this master (the entry point wires it once)."""
    global _APP_WRITER
    if _APP_WRITER is None:
        _APP_WRITER = BlockWriter(**wiring)
    return _APP_WRITER


def quarantine_sweep(cfg: dict, ttl_days: float) -> int:
    """Delete quarantine/<date>/ older than ttl_days.

    Broken blocks are only needed to understand what went wrong; keeping them
    on disk forever is pointless (audit 8, L2).
    """
    root = os.path.join(cfg.get("output_dir") or "", "quarantine")
    if not root or not os.path.isdir(root):
        return 0
    cutoff = time.time() - float(ttl_days) * 86400
    removed = 0
    for name in os.listdir(root):
        path = os.path.join(root, name)
        try:
            if os.path.isdir(path) and os.path.getmtime(path) < cutoff:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
        except OSError:
            pass
    return removed
