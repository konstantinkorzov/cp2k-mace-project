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
import os
import re
import tempfile
import time

from .. import chain
from ..protocol import consensus
from ..worker import cp2k
from . import states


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


def make_coinbase(seq: int, chain_name: str, outputs: list) -> dict:
    """The coinbase transaction with the given outputs."""
    return chain.make_coinbase_outputs(seq, outputs, chain_name)


def dft_payload(verdict: dict, payload: dict, cfg: dict,
                multiplicity: int) -> dict:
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
        "e_binding_per_atom_ev": verdict.get("e_binding_per_atom"),
        # whether the geometry was checked against the master issue (template mode only)
        "geometry_verified": bool(verdict.get("geometry_verified")),
        "geometry_policy": verdict.get("geometry_policy"),
        "geometry_seed": payload.get("seed"),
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
                  tr, log=print):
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
        wfn_bytes = states.decode_wfn_b64(payload, inline_max_bytes, log)
        if wfn_bytes is None:
            log("[Master] ! no verified state file - block not created")
            raise BlockBuildError(tr("no verified state file"))
        if checked_sha and hashlib.sha256(wfn_bytes).hexdigest() != checked_sha:
            log("[Master] ! the state in the block does not match the verified one")
            raise BlockBuildError(tr("the block state does not match the verified one"))

    with tempfile.TemporaryDirectory(prefix="chain_block_") as td:
        if wfn_bytes is not None:
            wfn_path = os.path.join(td, f"{task_data['struct_id']}.wfn")
            with open(wfn_path, "wb") as f:
                f.write(wfn_bytes)
        # store_blob compresses itself (if it saves space) and hashes UNCOMPRESSED bytes
        state_sha, state_rel = chain.store_blob(chain_dir, wfn_path)
    if checked_sha and state_sha != checked_sha:
        log(f"[Master] FAIL block state {state_sha[:12]}... != verified "
            f"{checked_sha[:12]}... - block not created")
        raise BlockBuildError(tr("the block state does not match the verified one"))
    return state_sha, state_rel


def check_chain(cfg, chain_mod, *, tr, log=print) -> int:
    """Refuse to build on a chain that peers would reject; returns the next seq."""
    chain_dir = cfg["output_dir"]
    # A broken block means a wrong UTXO view: our block would be built but
    # peers would reject it (or it would fail itself). Better not to write at all.
    broken = [p for p in chain_mod.BROKEN_BLOCKS
              if os.path.dirname(p) == chain_mod.blocks_dir(chain_dir)]
    if broken:
        log(f"[Master] FAIL unreadable blocks ({len(broken)}), not assembling a block: "
            f"{os.path.basename(broken[0])}; run verify_chain")
        raise BlockBuildError(tr("the chain has an unreadable block"))

    seq = chain_mod.next_seq(chain_dir)
    # Diameter is a chain property (it is in the header and defines the geometry):
    # changing it mid-chain means the block cannot be built, otherwise peers would
    # reject it for dataset inconsistency.
    pinned = chain_mod.chain_diameter(chain_dir)
    if pinned is not None and str(pinned) != consensus.canonical_diameter_text(
            cfg.get("atom_diameter") or 2.0):
        log(f"[Master] FAIL atom_diameter in config "
            f"{cfg.get('atom_diameter')} != {pinned} (as in the chain)")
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
        os.replace(path, dest)
        return dest
    except OSError:
        return None


def master_key(wallet, *, tr, log=print):
    """The master's latest key; raises when the wallet is locked or empty."""
    if wallet is None:
        log("[Master] ! master wallet is locked - block not created")
        raise BlockBuildError(tr("master wallet is not unlocked"))
    latest = wallet.latest_key()
    if latest is None:
        log("[Master] ! the master has no keys - block not created")
        raise BlockBuildError(tr("the master has no keys"))
    return latest


def reward_address(worker_address, *, log=print):
    """A worker is paid only to a valid bech32 address (a typo must be caught)."""
    if worker_address and not chain.is_address(str(worker_address)):
        log(f"[Master] ! worker address {worker_address!r} does not look like an address - "
            "the reward is not paid")
        return None
    return worker_address
