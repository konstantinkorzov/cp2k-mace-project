"""The MACE frame set: one frame per geometry, the aggregate file, chain export.

A frame is written only after a block exists (the block is the history that pays
for the work). One geometry keeps only its best energy, so the set never grows
with repeated recomputations. Everything here takes the config and the chain
handle explicitly: no module-level state.
"""

import hashlib
import json
import os
from typing import Any

import numpy as np

from ..core import durable, log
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
    durable.atomic_replace(tmp, aggregate)
    return len(files)


def export_from_chain(cfg: dict, chain: Any, seqs: list[int] | None = None) -> int:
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
        except Exception as e:  # noqa: BLE001
            # A block that cannot be read yields no frame; say so instead of a
            # dataset that silently misses it (audit 17, M-4).
            log.event(f"[Master] ! frame export: block {b.get('seq')} unreadable: {e}",
                      event="frames.block_unreadable", level="warn", seq=b.get("seq"))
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
        except Exception as e:  # noqa: BLE001
            log.event(f"[Master] ! frame export: geometry of block {b.get('seq')} "
                      f"is unusable: {e}",
                      event="frames.geometry_unusable", level="warn", seq=b.get("seq"))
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
        durable.atomic_replace(tmp, os.path.join(frames_dir, f"{key}.xyz"))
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
        log.event(f"[Master] MACE frames: added from the chain {exported}",
                  event="frames.exported", count=exported)
    return exported


def drop_orphan(removed: list, cfg: dict, chain: Any) -> int:
    """Remove the MACE frames of a discarded branch; returns how many went away.

    Otherwise the dataset keeps geometries absent from the chain, and keep-best
    may keep a "best" orphaned frame (audit 11, F-08). The verified-ids record is
    cleaned of the dropped struct_ids too.
    """
    frames_dir = cfg["frames_dir"]
    ids: set[str] = set()
    dropped = 0
    for b in removed:
        try:
            _h, dft, _t, _n = chain.read_block(b["orphan_path"])
            coords = np.asarray(dft.get("geometry") or [], dtype=np.float64)
            if coords.size == 0:
                continue
            key = geometry_key(coords, cfg)
        except Exception as e:  # noqa: BLE001
            log.event(f"[Master] ! orphan cleanup: block unreadable: {e}",
                      event="frames.orphan_unreadable", level="warn")
            continue
        meta_path = os.path.join(frames_dir, f"{key}.json")
        if os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    sid = (json.load(f) or {}).get("struct_id")
                if sid:
                    ids.add(str(sid))
            except Exception as e:  # noqa: BLE001
                log.event(f"[Master] ! orphan cleanup: unreadable frame meta: {e}",
                          event="frames.meta_unreadable", level="warn")
            try:
                os.remove(meta_path)
            except OSError:
                pass
        xyz = os.path.join(frames_dir, f"{key}.xyz")
        if os.path.exists(xyz):
            try:
                os.remove(xyz)
                dropped += 1
            except OSError:
                pass
    if ids:
        vfile = cfg["verified_ids_file"]
        try:
            with open(vfile, "r", encoding="utf-8") as f:
                lines = [ln for ln in f.read().splitlines() if ln not in ids]
            with open(vfile, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + ("\n" if lines else ""))
        except OSError:
            pass
    if dropped:
        rebuild_aggregate(cfg)
    return dropped

class FrameWriter:
    """Writes a verified frame into the MACE set, one geometry keeps its best energy.

    The block is written first: an accepted frame without a block is work nobody
    paid for and which is not in the history (audit 10, M2). The entry point
    supplies the block writer, the keep-best rule, the metadata builder, the xyz
    record builder and the accepted-work hook, so the same object runs in the
    master and in a test with stubs.
    """

    def __init__(self, *, cfg: dict, block_writer, keep_best, frame_meta,
                 build_xyz_record, note_accepted) -> None:
        self.cfg = cfg
        self.block_writer = block_writer
        self.keep_best = keep_best
        self.frame_meta = frame_meta
        self.build_xyz_record = build_xyz_record
        self.note_accepted = note_accepted

    def write_verified(self, task_data: dict, payload: dict, verdict: dict,
                       block_info: dict | None = None,
                       sync: dict | None = None) -> str:
        """Frame of a verified result: "accepted" | "kept_old" | "noblock"."""
        cfg = self.cfg
        struct_id = task_data["struct_id"]
        n_atoms = int(task_data["n_atoms"])
        dim = int(task_data["dim"])
        coords = np.asarray(payload["geometry"], dtype=np.float64)
        energy_ev = float(verdict["energy_ev"])
        forces = verdict.get("forces_ev_ang") or [[0.0, 0.0, 0.0]] * n_atoms
        gap = verdict.get("gap")
        mag = verdict.get("mag")
        e_iso = verdict.get("e_isolated_atom")
        e_bind = verdict.get("e_binding_per_atom")
        key = geometry_key(coords, cfg)

        frames_dir = cfg["frames_dir"]
        os.makedirs(frames_dir, exist_ok=True)
        meta_path = os.path.join(frames_dir, f"{key}.json")

        if self.keep_best(meta_path, energy_ev, struct_id, key):
            return "kept_old"

        self.block_writer.write(task_data, payload, verdict,
                                info=block_info, sync=sync)
        if block_info is not None and not block_info.get("block"):
            return "noblock"

        props = verdict.get("props") or {}
        extra_comment = ""
        for field, fmt in (("ip_koopmans_ev", "%.4f"),
                           ("ea_koopmans_ev", "%.4f"),
                           ("dipole_total_debye", "%.4f")):
            value = props.get(field)
            if value is not None:
                extra_comment += f"{field}={fmt % value} "

        record = self.build_xyz_record(
            coords, energy_ev, forces, n_atoms, dim, struct_id, cfg, gap, mag,
            e_binding_per_atom=e_bind, e_isolated_atom=e_iso,
            extra_comment=extra_comment,
        )
        tmp = os.path.join(frames_dir, f"{key}.xyz.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(record)
        durable.atomic_replace(tmp, os.path.join(frames_dir, f"{key}.xyz"))

        meta = self.frame_meta(cfg, task_data, payload, verdict, key, coords)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)

        n_frames = rebuild_aggregate(cfg)
        with open(cfg["verified_ids_file"], "a", encoding="utf-8") as f:
            f.write(f"{struct_id}\n")

        # The block is written - that is the key history: from now on the key
        # gets the full acceptance quota, not the Sybil pool of new keys
        # (audit 20, M-01).
        self.note_accepted(str(payload.get("worker_id") or ""))

        log.event(f"[Master] OK {struct_id}: frame accepted for MACE "
                  f"(E={energy_ev:.6f} eV, {n_frames} frames total)",
                  event="frame.accepted", level="info")
        return "accepted"


_APP_WRITER: "FrameWriter | None" = None


def app_writer(**wiring) -> "FrameWriter":
    """The single frame writer of this master (the entry point wires it once)."""
    global _APP_WRITER
    if _APP_WRITER is None:
        _APP_WRITER = FrameWriter(**wiring)
    return _APP_WRITER
