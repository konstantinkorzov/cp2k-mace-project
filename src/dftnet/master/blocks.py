"""Block assembly: the coinbase split and the dft.json payload.

Pure parts of building a block: who gets what of THIS block's emission, and the
physical observables that go into dft.json. Writing the block (blob, locks,
verification, mempool commit) stays in the master for now.

Emission: the subsidy depends on the work (n atoms) and is split in the coinbase
between the master and the worker. The worker reward is a share of the emission,
not a transfer from the master coins - as n grows the subsidy grows with the
work, while the master balance does not.
"""

from .. import chain
from ..worker import cp2k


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
