"""The MACE frame set: one frame per geometry, the aggregate file, chain export.

A frame is written only after a block exists (the block is the history that pays
for the work). One geometry keeps only its best energy, so the set never grows
with repeated recomputations. Everything here takes the config and the chain
handle explicitly: no module-level state.
"""

import hashlib
import json
import os
from typing import Any, Callable

import numpy as np

from ..worker import cp2k


def geometry_key(coords: Any, cfg: dict) -> str:
    """Geometry key for deduplication/keep-best (coordinates to 1e-3 Å)."""
    payload = {
        "coords": [[round(float(x), 3) for x in atom] for atom in coords],
        "element": cfg["element"],
        "n_atoms": len(coords),
    }
    return hashlib.sha1(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def rebuild_aggregate(cfg: dict) -> int:
    """Rebuild the single <element>_all_data.xyz from frames/*.xyz.

    Needed because the best frame for a geometry may be REWRITTEN: the aggregate
    cannot be appended to, it is always rebuilt from the frame files.
    """
    frames_dir = cfg["frames_dir"]
    aggregate = os.path.join(cfg["output_dir"], cfg["output_all_xyz_name"])
    if not os.path.isdir(frames_dir):
        return 0
    files = sorted(f for f in os.listdir(frames_dir) if f.endswith(".xyz"))
    tmp = aggregate + ".tmp"
    with open(tmp, "w", encoding="utf-8") as out:
        for f in files:
            with open(os.path.join(frames_dir, f), "r", encoding="utf-8") as src:
                out.write(src.read())
    os.replace(tmp, aggregate)
    return len(files)


def export_from_chain(cfg: dict, chain: Any, seqs: list[int] | None = None,
                      log: Callable = print) -> int:
    """Create MACE frames from block dft.json files; returns how many were added.

    Frames used to be written only by the master that accepted the work: a node
    that caught up with the network, and a new branch after a reorg, stayed
    without a dataset (audit 17, M-4). The export is idempotent: an existing
    frame is not rewritten.
    """
    frames_dir = cfg["frames_dir"]
    os.makedirs(frames_dir, exist_ok=True)
    exported = 0
    wanted = {int(x) for x in seqs} if seqs is not None else None
    for b in chain.list_blocks(cfg["output_dir"]):
        if wanted is not None and int(b["seq"]) not in wanted:
            continue
        try:
            header, dft, _txs, _names = chain.read_block(b["path"])
        except Exception:  # noqa: BLE001
            continue
        geom = dft.get("geometry")
        energy = dft.get("energy_ev")
        if not isinstance(geom, list) or not geom or energy is None:
            continue
        try:
            coords = np.asarray(geom, dtype=np.float64)
            n_atoms = int(header.get("n_atoms") or len(coords))
            if coords.shape[0] != n_atoms:
                continue
            key = geometry_key(coords, cfg)
        except Exception:  # noqa: BLE001
            continue
        meta_path = os.path.join(frames_dir, f"{key}.json")
        if os.path.exists(meta_path):
            continue
        forces = dft.get("forces_ev_ang") or [[0.0] * 3] * n_atoms
        record = cp2k.build_xyz_record(
            coords, float(energy), forces, n_atoms,
            int(header.get("dim") or 3), f"block_{b['seq']}", cfg,
            dft.get("homo_lumo_gap_ev"), dft.get("magnetic_moment"),
            e_binding_per_atom=dft.get("e_binding_per_atom_ev"),
            e_isolated_atom=dft.get("e_isolated_atom_ev"))
        tmp = os.path.join(frames_dir, f"{key}.xyz.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(record)
        os.replace(tmp, os.path.join(frames_dir, f"{key}.xyz"))
        meta = {
            "geometry_key": key,
            "struct_id": f"block_{b['seq']}",
            "n_atoms": n_atoms,
            "dim": int(header.get("dim") or 3),
            "element": cfg["element"],
            "potential": cfg.get("potential"),
            "geometry": coords.tolist(),
            "energy_ev": float(energy),
            "energy_hartree": dft.get("energy_hartree"),
            "homo_lumo_gap_ev": dft.get("homo_lumo_gap_ev"),
            "magnetic_moment": dft.get("magnetic_moment"),
            "charge": int(header.get("charge") or 0),
            "multiplicity": int(header.get("multiplicity") or 0),
            "source": "exported_from_block",
        }
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
        exported += 1
    if exported:
        rebuild_aggregate(cfg)
        log(f"[Master] MACE frames: added from the chain {exported}")
    return exported
