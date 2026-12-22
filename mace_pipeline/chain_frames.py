#!/usr/bin/env python3
"""Chain blocks -> the frame dicts shared by the MACE pipeline and validate.

No MACE/torch import here: reading the chain works on any machine that can
open the distributed project (dftnet.chain is pure Python). Every frame keeps
the block header's composition/charge/dim and the dft.json observables so both
training (run_mace) and validation (validate) see the same data.
"""

import os


def read_blocks(element: str, results_dir: str) -> list[dict]:
    """Read every block of `results/<element>` into frame dicts."""
    from dftnet import chain as chain_mod
    element_dir = os.path.join(results_dir, element)
    frames = []
    for b in chain_mod.list_blocks(element_dir):
        try:
            header, dft, _txs, _names = chain_mod.read_block(b["path"])
        except Exception as e:  # noqa: BLE001
            print(f"  ! block {b['name']}: {e}")
            continue
        geom = dft.get("geometry")
        energy = dft.get("energy_ev")
        if not geom or energy is None:
            continue
        frames.append({
            "geometry": geom,
            "energy": float(energy),
            "forces": dft.get("forces_ev_ang"),
            # composition matters: a mono-element fallback silently turns a
            # compound block into the wrong structure
            "species": dft.get("species"),
            "composition": header.get("composition"),
            "charge": header.get("charge", dft.get("charge")),
            "dim": header.get("dim"),
            "system": header.get("system"),
            "multiplicity": dft.get("multiplicity"),
            "seed": dft.get("geometry_seed"),
            # binding per atom is peer-verified; the E_iso map lives in block 1
            "binding_per_atom": dft.get("e_binding_per_atom_ev"),
            "e_iso_map": dft.get("e_isolated_atom"),
            # electronic structure of the DFT frame: MACE itself predicts only
            # energy/forces, so the report shows these chain values by size
            "gap": dft.get("homo_lumo_gap_ev"),
            "gap_alpha_ev": dft.get("gap_alpha_ev"),
            "gap_beta_ev": dft.get("gap_beta_ev"),
            "mag": dft.get("magnetic_moment"),
            # the chain's own bond scale: random starts for sizes the chain does
            # not have must grow with the same diameter, not with a guess
            "diameter": header.get("atom_diameter"),
            "seq": b["seq"],
        })
    return frames
