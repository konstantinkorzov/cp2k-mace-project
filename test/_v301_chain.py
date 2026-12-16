"""v30.1-only chain fixtures for tests: the consensus genesis + template blocks.

The protocol has exactly one chain shape: block 1 is the consensus genesis
(no dft, no transactions) and every block after it is a template block. Tests
that only need a valid chain use these helpers instead of hand-built headers.
"""

import os

from dftnet import chain
from dftnet.chain import genesis as chain_genesis
from dftnet.protocol import consensus
from dftnet.protocol import geometry as draw
from dftnet.protocol import template as tpl
from dftnet.worker import cp2k as cp2k_runner


def genesis_cfg(name="Cu", composition=None, atom_diameter=2.56,
                charge=0):
    """The config subset the genesis rule needs for one system."""
    comp = {str(k): int(v) for k, v in (composition or {name: 1}).items()}
    return {
        "element": name,
        "composition": comp,
        "chemistry": cp2k_runner.chemistry_for(comp),
        "charge": int(charge),
        "multiplicity": 0,
        "n_valence": sum(
            cp2k_runner.valence_electrons(cp2k_runner.get_potential(sym))
            * cnt for sym, cnt in comp.items()),
        "atom_diameter": float(atom_diameter),
        "formula_size": sum(comp.values()),
    }


def write_genesis(element_dir, name="Cu", composition=None,
                  atom_diameter=2.56, charge=0):
    """Write block 1 for one system; returns (header, cfg)."""
    os.makedirs(element_dir, exist_ok=True)
    cfg = genesis_cfg(name, composition, atom_diameter, charge)
    return chain_genesis.write(element_dir, cfg), cfg


def dummy_blob(element_dir, tag="one", size=1200):
    """Store a small state file in the chain's blob store."""
    path = os.path.join(os.path.dirname(element_dir), f"state-{tag}.wfn")
    payload = (tag.encode() * (size // max(1, len(tag)) + 1))[:size]
    with open(path, "wb") as f:
        f.write(payload)
    return chain.store_blob(element_dir, path)


def append_block(element_dir, *, worker, assembler, base_id=None,
                 name="Cu", composition=None, n=3, dim=3, nonce=7,
                 sha=None, rel=None, coinbase_outputs=None, txs=None,
                 energy=-2.0, template=None, atom_diameter=2.56):
    """Append one template block; returns its header."""
    comp = composition or {name: 1}
    if base_id is None:
        base_id = str(chain.list_blocks(element_dir)[-1]["block_id"])
    if template is None:
        template = tpl.make_template(
            system=name, composition=comp, dim=dim, n_atoms=n,
            nonce=nonce, base_id=base_id, worker_address=worker)
    species, points = draw.expected_template_geometry(template)
    seq = chain.next_seq(element_dir)
    if sha is None or rel is None:
        sha, rel = dummy_blob(element_dir, f"b{seq}-{nonce}")
    if coinbase_outputs is None:
        coinbase_outputs = [
            {"value": consensus.REWARD_VALUE, "address": worker},
            {"value": consensus.COINBASE_VALUE - consensus.REWARD_VALUE,
             "address": assembler},
        ]
    coinbase = chain.make_coinbase_outputs(seq, coinbase_outputs)
    path = chain.write_block(
        element_dir, name, int(template["n_atoms"]), sha, rel,
        [coinbase] + list(txs or []),
        cp2k_version="test", cp2k_build="",
        cp2k_params=tpl.template_profile(template),
        dft={"energy_ev": energy,
             "forces_ev_ang": [[0.0, 0.0, 0.0]] * int(template["n_atoms"]),
             "geometry": points.tolist() if hasattr(points, "tolist")
             else points,
             "species": species},
        nonce=int(template["nonce"]), dim=int(template["dim"]),
        atom_diameter=atom_diameter, composition=comp,
        template_hash=template["template_hash"], base=str(base_id),
        worker_address=worker,
        geom_version=tpl.template_geometry_version(template))
    return chain.read_block(path)[0]
