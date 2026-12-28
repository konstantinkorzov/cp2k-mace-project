#!/usr/bin/env python3
"""
MACE pipeline, separate from the master.

1. Reads the system's blockchain: results/<system>/blocks/*.zip (dft.json);
   the system may be any element or compound (composition from the blocks).
2. Builds train.xyz (extxyz: energy eV, forces eV/Å).
3. Fine-tunes MACE (mace_run_train, foundation_model from the config).
4. Searches BFGS minima from random starting clusters (find_minimum.py).
5. Builds HTML with the structures (xyz_to_html.py).

Run (from any directory):

    python3 mace_pipeline/run_mace.py
    python3 mace_pipeline/run_mace.py --config mace_pipeline/config.json
    python3 mace_pipeline/run_mace.py --element Fe --skip-train --model path/to.model

The master neither imports nor runs this: MACE lives only here.
"""

import argparse
import glob
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from collections import Counter

import numpy as np

from ase.calculators.calculator import Calculator, all_changes

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)
SRC = os.path.join(PROJECT_ROOT, "src")
sys.path.insert(0, SRC)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "light"))

from dftnet.protocol import geometry_v301 as chain_geometry  # noqa: E402
from dftnet.protocol import geometry_v8 as compact_geometry  # noqa: E402
import cache_frames                 # noqa: E402
from chain_frames import read_blocks  # noqa: E402
import analysis as analysis_mod     # noqa: E402
import search as minima_search      # noqa: E402
import selection                    # noqa: E402
import xyz_to_html                  # noqa: E402
import checkpoint as mace_checkpoint  # noqa: E402
import mace_control                  # noqa: E402


class ShiftedEnergyCalculator(Calculator):
    """Formation-energy scale for a foundation model (its own isolated atom).

    MACE-MP-0 predicts absolute energies (its own E0s per element), while the
    dataset and the report use the formation energy E - sum(n_i E_i). The
    wrapper subtracts the isolated-atom references of the SAME model from the
    energy (energy, free_energy) and the per-atom energies; forces, stress and
    every geometric prediction are untouched.
    """

    implemented_properties = ["energy", "free_energy", "forces",
                              "energies", "stress"]

    def __init__(self, base, e_iso_by_symbol: dict):
        super().__init__()
        self._base = base
        self._e_iso = {str(k): float(v) for k, v in e_iso_by_symbol.items()}
        self.results = {}

    def calculate(self, atoms=None, properties=("energy",),
                  system_changes=all_changes):
        self._base.calculate(atoms, properties, system_changes)
        res = dict(self._base.results)
        syms = atoms.get_chemical_symbols()
        per_atom = np.array([self._e_iso.get(s, 0.0) for s in syms],
                            dtype=float)
        shift = float(per_atom.sum())
        if "energy" in res:
            res["energy"] = float(res["energy"]) - shift
        if "free_energy" in res:
            res["free_energy"] = float(res["free_energy"]) - shift
        if "energies" in res:
            res["energies"] = np.asarray(res["energies"], dtype=float) - per_atom
        self.results = res


def foundation_isolated_energies(base_calc, species) -> dict:
    """Isolated-atom energy of every species with the same foundation model."""
    from ase import Atoms
    out = {}
    for sym in sorted(set(str(s) for s in species)):
        atom = Atoms(sym, positions=[[0.0, 0.0, 0.0]])
        atom.calc = base_calc
        out[sym] = float(atom.get_potential_energy())
    return out


def _set_mace_threads() -> None:
    """Keep torch from oversubscribing the CPU on small clusters.

    MACE on a 2-10 atom cluster is faster with 2 threads than with 6 (measured
    on the 6-core container: 0.05 s vs 0.14 s per evaluation; the thread
    overhead dominates the tiny graph). MACE_THREADS overrides the default.
    """
    try:
        import torch
        want = int(os.environ.get("MACE_THREADS") or 2)
        if want > 0:
            torch.set_num_threads(min(want, os.cpu_count() or want))
    except Exception:  # noqa: BLE001 - torch is optional outside the pipeline
        pass


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    base = os.path.dirname(os.path.abspath(path))
    for key in ("results_dir", "output_dir"):
        if cfg.get(key) and not os.path.isabs(cfg[key]):
            cfg[key] = os.path.normpath(os.path.join(base, cfg[key]))
    return cfg


def formation_energies(frames: list[dict], element: str, log=print,
                       system: dict | None = None):
    """Per-frame formation energy (total, eV) and the chain's E_iso map.

    E_form = E - sum(n_i * E_i^atom). The binding energy per atom is already in
    every block and is checked by peers ((iso*n - E)/n), so it is the primary
    source; the block-1 map covers blocks that predate it.
    """
    iso_map = {}
    for fr in frames:
        for sym, value in (fr.get("e_iso_map") or {}).items():
            try:
                iso_map.setdefault(str(sym), float(value))
            except (TypeError, ValueError):
                continue
    missing = 0
    for fr in frames:
        n = len(fr["geometry"])
        species = selection.species_for_frame(fr, element, n, system)
        comp = Counter(str(x) for x in species)
        e_form = None
        bind = fr.get("binding_per_atom")
        if isinstance(bind, (int, float)) and not isinstance(bind, bool):
            e_form = -float(bind) * n
        elif iso_map and comp and all(s in iso_map for s in comp):
            e_form = float(fr["energy"]) - sum(
                iso_map[s] * c for s, c in comp.items())
        if e_form is None:
            missing += 1
        fr["e_form_total_ev"] = e_form
        fr["e_form_per_atom_ev"] = (e_form / n) if e_form is not None and n else None
    if missing:
        log(f"  ! formation energy unavailable for {missing}/{len(frames)} frames")
    log(f"  E_iso map: {sorted(iso_map) if iso_map else 'none'}")
    return iso_map


def resolve_target(frames: list[dict], mode: str, log=print):
    """MACE target: absolute total energy or formation energy (total, eV)."""
    have = sum(1 for fr in frames if fr.get("e_form_total_ev") is not None)
    if mode in (None, "auto"):
        mode = "formation" if have == len(frames) and frames else "absolute"
        if mode == "absolute" and have:
            log(f"  ! formation energy is incomplete ({have}/{len(frames)}), "
                f"training on absolute energy")
    if mode == "formation":
        keep = [fr for fr in frames if fr.get("e_form_total_ev") is not None]
        if len(keep) != len(frames):
            log(f"  ! target=formation: {len(frames) - len(keep)} frames without "
                f"E_form excluded")
        frames = keep
    if not frames:
        raise SystemExit("no frames left for the selected target energy")
    for fr in frames:
        fr["ref_energy"] = (fr["e_form_total_ev"] if mode == "formation"
                            else float(fr["energy"]))
    log(f"  target: {mode} (REF_energy in eV, total)")
    return mode, frames


def split_by_group(frames: list[dict], fraction: float, log=print):
    """(train, valid) split that never breaks a structure group.

    A group is one geometry: the same seed (or seq for old frames). Rattled and
    MD frames of one minimum will share a parent seed later, so near-duplicates
    do not leak into validation and inflate the metrics.
    """
    fraction = max(0.0, min(0.9, float(fraction)))
    groups = {}
    for fr in frames:
        key = fr.get("seed")
        if key is None:
            key = fr.get("seq")
        if key is None:
            key = hash(tuple(map(tuple, fr["geometry"])))
        groups.setdefault(str(key), []).append(fr)
    train, valid = [], []
    for key, items in groups.items():
        bucket = int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:8], 16) % 10000
        (valid if bucket < fraction * 10000 else train).extend(items)
    if not valid and len(train) > 1 and fraction > 0:
        key = next(iter(groups))
        valid = groups[key]
        train = [fr for fr in train if fr.get("seq") not in
                 {x.get("seq") for x in valid}]
    log(f"  split: {len(train)} train / {len(valid)} valid, grouped by seed")
    return train, valid


def write_dataset(frames: list[dict], element: str, path: str,
                  system: dict | None = None):
    """
    extxyz in MACE format: energy and forces under REF_energy/REF_forces.

    MACE looks for exactly these keys by default; with bare energy/forces
    `mace_run_train` fails with "None of REF_energy, REF_forces found".
    Energy is in eV, forces in eV/Å (as in dft.json), so no conversion is needed.
    """
    from ase import Atoms
    from ase.io import write
    atoms_list = []
    for fr in frames:
        n = len(fr["geometry"])
        species = selection.species_for_frame(fr, element, n, system)
        symbols = species
        atoms = Atoms(symbols=symbols,
                      positions=np.asarray(fr["geometry"], dtype=float))
        ref = float(fr.get("ref_energy", fr["energy"]))
        atoms.info["REF_energy"] = ref
        atoms.info["energy"] = ref                      # for human reading
        atoms.info["energy_absolute_ev"] = float(fr["energy"])
        if fr.get("e_form_per_atom_ev") is not None:
            atoms.info["e_form_per_atom_ev"] = float(fr["e_form_per_atom_ev"])
        if fr.get("multiplicity") is not None:
            atoms.info["multiplicity"] = int(fr["multiplicity"])
        if fr.get("forces") and len(fr["forces"]) == len(fr["geometry"]):
            f = np.asarray(fr["forces"], dtype=float)
            atoms.arrays["REF_forces"] = f
            atoms.arrays["forces"] = f
        atoms_list.append(atoms)
    write(path, atoms_list, format="extxyz")


def train_model(cfg: dict, dataset: str, output_dir: str,
                valid_dataset: str | None = None) -> str | None:
    os.makedirs(output_dir, exist_ok=True)
    name = f"mace_{re.sub(r'[^A-Za-z0-9_]', '_', str(cfg['element']))}"
    cmd = [
        "mace_run_train",
        "--name", name,
        "--train_file", dataset,
        "--energy_key", "energy",
        "--forces_key", "forces",
        "--model", "MACE",
        "--device", str(cfg["device"]),
        "--seed", str(cfg["seed"]),
        "--max_num_epochs", str(cfg["max_num_epochs"]),
        "--lr", str(cfg["lr"]),
        "--batch_size", str(cfg["batch_size"]),
        "--eval_interval", str(cfg["eval_interval"]),
        "--energy_weight", str(cfg["energy_weight"]),
        "--forces_weight", str(cfg["forces_weight"]),
        "--work_dir", output_dir,
        "--log_dir", os.path.join(output_dir, "logs"),
    ]
    if valid_dataset:
        # our own grouped split: mace_run_train must not re-shuffle frames of one
        # structure into both sides
        cmd += ["--valid_file", valid_dataset]
    else:
        cmd += ["--valid_fraction", str(cfg["valid_fraction"])]
    foundation = str(cfg.get("foundation_model") or "").strip()
    if foundation:
        cmd += ["--foundation_model", foundation]
        # A path to a .model (not a name like "small") is treated by MACE as
        # multihead finetuning and requires atomic energies. "average" fits them
        # by least squares over our dataset - that is enough.
        # A name string ("small") downloads the model AND 10k MP structures for
        # replay, so it does not work offline - hence the path by default.
        e0s = str(cfg.get("E0s") or "").strip()
        if e0s:
            cmd += ["--E0s", e0s]
    else:
        cmd += ["--E0s", str(cfg.get("E0s", "average"))]
        print("  (foundation_model is empty - training from scratch, E0s=average)")
    print("  $ " + " ".join(cmd))
    try:
        subprocess.run(cmd, check=True)
    except FileNotFoundError:
        print("[x] mace_run_train not found (mace-torch is required)")
        return None
    except subprocess.CalledProcessError as e:
        print(f"[x] mace_run_train exited with code {e.returncode}")
        return None

    models = sorted(glob.glob(os.path.join(output_dir, "**", "*.model"), recursive=True),
                    key=os.path.getmtime)
    return models[-1] if models else None


def generate_cluster(species, n_atoms: int, dim: int, count: int,
                     min_d: float, max_d: float, seed: int) -> list:
    """Last-resort random scatter for any species list (no chemistry)."""
    from ase import Atoms
    if isinstance(species, str):
        species = [species] * n_atoms
    species = [str(s) for s in species]
    if len(species) != n_atoms:
        raise ValueError(f"species list has {len(species)} symbols, "
                         f"expected {n_atoms}")
    rnd = random.Random(seed)
    box = max_d * (n_atoms ** 0.5) * 2.0
    out = []
    for _ in range(count):
        for _attempt in range(200):
            pts = []
            for _i in range(n_atoms):
                pts.append([rnd.uniform(0, box) if dim >= 1 else 0.0,
                            rnd.uniform(0, box) if dim >= 2 else 0.0,
                            rnd.uniform(0, box) if dim == 3 else 0.0])
            ok = True
            for i in range(n_atoms):
                for j in range(i + 1, n_atoms):
                    d = sum((pts[i][k] - pts[j][k]) ** 2
                            for k in range(3)) ** 0.5
                    if d < min_d:
                        ok = False
                        break
                if not ok:
                    break
            if ok:
                out.append(Atoms(symbols=list(species), positions=pts))
                break
    return out


def build_starts(element: str, sizes: list[int], frames: list[dict],
                 search: dict, log=print, system: dict | None = None) -> list:
    """Initial geometries for BFGS: the chain's clusters first, then random.

    Training uses DFT frames only; a START is not training data - it is just
    the geometry BFGS begins from, and the model is asked to relax it. The
    chain already holds physical clusters of every size (the very structures
    the model was trained on), so they are the cheapest good starts. Random
    starts use the network's own unbiased sampler (`protocol/geometry_v8`,
    v301 grown/scatter fallbacks) with the REAL composition of the system:
    an element, an oxide, a salt - no Cu-specific or metal-only generator.
    A start needs only species and coordinates; no DFT energy is used here.
    """
    from ase import Atoms
    if system is None:
        system = selection.system_metadata(frames, element, log=log)
    count = max(1, int(search.get("count", 20)))
    dim = int(search.get("dim", 3))
    min_d = float(search.get("min_dist", 2.0))
    max_d = float(search.get("max_dist", 4.0))
    seed = int(search.get("seed", 42))
    diameter = float(system.get("diameter") or 2.5)
    by_n: dict[int, list[dict]] = {}
    if search.get("chain_starts", True):
        for fr in frames:
            by_n.setdefault(len(fr["geometry"]), []).append(fr)
    out = []
    for n in sizes:
        species_n = selection.species_for_size(system, int(n))
        starts = []
        seen = set()
        for fr in by_n.get(n, []):
            key = selection.geometry_fingerprint(fr["geometry"])
            if key in seen:
                continue
            seen.add(key)
            species = selection.species_for_frame(fr, element, n, system)
            starts.append(Atoms(symbols=[str(x) for x in species],
                                positions=fr["geometry"]))
            if len(starts) >= count:
                break
        from_chain = len(starts)
        need = count - from_chain
        if need > 0:
            starts += _random_starts(species_n, n, dim, need, seed, diameter,
                                     min_d, max_d,
                                     composition=system["composition"])
        log(f"  n={n} ({''.join(sorted(set(species_n)))}): {len(starts)} starts "
            f"({from_chain} from the chain, {max(0, need)} random)")
        out.extend(starts)
    return out


def _random_starts(species, n: int, dim: int, need: int, seed: int,
                   diameter: float, min_d: float, max_d: float,
                   composition: dict | None = None) -> list:
    """Compact bonded clusters of the system composition (v8 sampler first).

    Uniform points in a box fall apart: atoms further apart than the MACE
    cutoff (~6 A) feel no force, BFGS stops at step 0 and the report gets a
    "minimum" of separated atoms. The v301 scatter sampler did the same for
    large n; it is kept only as a last fallback. The v8 compact bounded
    sampler is chemistry-aware (metals, oxides, salts; any composition) and
    places every atom in a real cluster; the grown generator is the second
    choice. `species` is the per-atom symbol list of this size. If a flat
    draw is impossible for the composition, 3D is tried next.
    """
    from ase import Atoms
    if isinstance(species, str):
        species = [species] * n
    species = [str(s) for s in species]
    if len(species) != n:
        raise ValueError(f"species list has {len(species)} symbols, "
                         f"expected {n}")
    comp = dict(composition or Counter(species))
    cfg = {"composition": comp, "atom_diameter": diameter}
    dims = [int(dim)] + ([3] if int(dim) != 3 else [])

    def _draw(s: int, d: int, sp_s: list[str]):
        try:
            return compact_geometry.generate_for_seed(s, n, d, cfg)
        except Exception:  # noqa: BLE001 - next generator
            pass
        try:
            return chain_geometry.generate_grown_cluster(n, d, cfg, s, sp_s)
        except Exception:  # noqa: BLE001 - next generator
            pass
        try:
            return chain_geometry.generate_for_seed(s, n, d, cfg)
        except Exception:  # noqa: BLE001 - no draw for this size/dim
            return None

    coords_list = []
    symbols_list = []
    for i in range(need):
        s = seed + 17 * n + i
        # The sampler assigns species in its own shuffled order for this seed;
        # the coordinate order and the symbol order must match, otherwise a
        # compound start silently gets the wrong element on every site.
        try:
            sp_s = chain_geometry.assign_species(n, cfg, seed=s)
        except Exception:  # noqa: BLE001 - fall back to the requested list
            sp_s = list(species)
        if sorted(sp_s) != sorted(species):
            sp_s = list(species)
        coords = None
        for d in dims:
            coords = _draw(s, d, sp_s)
            if coords is not None:
                break
        if coords is None:
            return generate_cluster(species, n, dim, need, min_d, max_d,
                                    seed + 17 * n)
        coords_list.append(coords)
        symbols_list.append(sp_s)
    return [Atoms(symbols=list(sp), positions=c)
            for sp, c in zip(symbols_list, coords_list)]


def merge_minima(best_xyz: str, sizes: list[int]) -> str | None:
    """One best structure per size in one file (what the report page shows)."""
    base, ext = os.path.splitext(best_xyz)
    out = f"{base}_minima{ext}"
    chunks = []
    for n in sizes:
        src = f"{base}_n{n}{ext}"
        if not os.path.exists(src):
            continue
        with open(src, encoding="utf-8") as f:
            chunks.append(f.read())
    if not chunks:
        return None
    mace_checkpoint.atomic_write_text(out, "".join(chunks))
    return out


def frames_digest(frames: list[dict]) -> str:
    """A deterministic digest of the training/validation frames."""
    h = hashlib.sha256()
    for fr in frames:
        payload = [fr.get("seq"), fr.get("seed"), fr.get("energy"),
                   fr.get("ref_energy"), fr.get("e_form_total_ev"),
                   fr.get("multiplicity"), fr.get("geometry"),
                   fr.get("forces")]
        h.update(json.dumps(payload, sort_keys=True, default=str).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def run_signature(cfg: dict, element: str, train_frames: list[dict],
                  valid_frames: list[dict], target_mode: str,
                  multiplicity: str, split: str,
                  model_arg: str | None) -> str:
    """What a checkpoint belongs to: data, model and search settings."""
    payload = {
        "element": element,
        "dataset": frames_digest(train_frames),
        "valid": frames_digest(valid_frames),
        "target": target_mode,
        "multiplicity": multiplicity,
        "split": split,
        "search": cfg.get("search"),
        "extrapolation_model": cfg.get("extrapolation_model"),
        "foundation_model": cfg.get("foundation_model"),
        "E0s": cfg.get("E0s"),
        "train": {k: cfg.get(k) for k in (
            "device", "seed", "max_num_epochs", "lr", "batch_size",
            "eval_interval", "energy_weight", "forces_weight")},
        "model_arg": (os.path.abspath(model_arg) if model_arg else None),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def clear_previous(output_dir: str, element: str,
                   html_name: str = "structures.html",
                   keep_model: str | None = None) -> int:
    """Erase the previous MACE results of this system (fresh start)."""
    out = str(output_dir)
    safe = re.sub(r"[^A-Za-z0-9_]", "_", str(element))
    targets: list[str] = []
    for pat in (f"{element}_start*.xyz", f"{element}_best*",
                f"{element}_train.xyz", f"{element}_valid.xyz",
                f"{element}_bfgs.log"):
        targets.extend(glob.glob(os.path.join(out, pat)))
    targets.extend(glob.glob(os.path.join(out, "**", f"mace_{safe}*"),
                             recursive=True))
    if html_name:
        targets.append(os.path.join(out, html_name))
    keep = os.path.abspath(keep_model) if keep_model else None
    removed = 0
    for path in sorted(set(targets)):
        try:
            if not os.path.exists(path) or os.path.isdir(path):
                continue
            if keep and os.path.abspath(path) == keep:
                continue
            os.remove(path)
            removed += 1
        except OSError:
            pass
    fd_dir = os.path.join(out, "dft_final", str(element).replace(os.sep, "_"))
    if os.path.isdir(fd_dir):
        try:
            shutil.rmtree(fd_dir)
            removed += 1
        except OSError:
            pass
    return removed


def ensure_result_files(results: dict, best_xyz: str,
                        size_multiplicity) -> list[str]:
    """Rebuild missing per-size best xyz files from checkpointed results."""
    from ase import Atoms
    from ase.io import write
    base = os.path.splitext(best_xyz)[0]
    written = []
    for n, row in sorted(results.items()):
        path = f"{base}_n{int(n)}.xyz"
        if os.path.isfile(path):
            continue
        geom = row.get("geometry") or []
        species = row.get("species") or []
        if not geom or len(species) != len(geom):
            continue
        try:
            atoms = Atoms(symbols=[str(s) for s in species],
                          positions=np.asarray(geom, dtype=float))
            atoms.info["energy"] = float(row["energy"])
            atoms.info["free_energy"] = float(row["energy"])
            mult = int(size_multiplicity(int(n)) or 0)
            if mult:
                atoms.info["multiplicity"] = mult
            tmp = f"{path}.tmp-{os.getpid()}"
            write(tmp, atoms, format="extxyz")
            os.replace(tmp, path)
            written.append(path)
        except Exception as e:  # noqa: BLE001 - the report still has the data
            print(f"  ! could not rebuild {path}: {e}")
    return written


def build_summary(results: dict, chain_frames: list[dict],
                  data_max: int, target_mode: str = "formation",
                  step: int = 1) -> list[dict]:
    """Per-size rows for the page: MACE minimum, DFT best, stability.

    E/n is the size-normalised energy (its limit is the cohesive energy) and
    d2E = E(n+step) - 2E(n) + E(n-step) is the standard second difference:
    its peaks are the "magic numbers" - sizes that are extra stable relative
    to their neighbours. `step` is the formula size of the system (1 for an
    element, 5 for Al2O3), so only valid sizes are compared. Both are
    computed from the MACE minima; the DFT column is the best frame of that
    size in this chain, so the model's error is visible.

    The DFT column must be on the SAME energy scale as the MACE minimum: for
    the formation target it is the formation energy (E - sum n_i E_i), not
    the absolute CP2K total energy (-1300 eV/atom), otherwise MACE-DFT is a
    meaningless million meV. The same best frame supplies the electronic
    structure (HOMO-LUMO gap, magnetic moment), which MACE does not predict.
    """
    step = max(1, int(step))
    def frame_metric(fr: dict) -> float | None:
        if target_mode == "formation":
            if fr.get("e_form_total_ev") is None:
                return None
            return float(fr["e_form_total_ev"])
        if fr.get("energy") is None:
            return None
        return float(fr["energy"])

    dft_best: dict[int, dict] = {}
    for fr in chain_frames:
        n = len(fr["geometry"])
        energy = frame_metric(fr)
        if energy is None:
            continue
        if n not in dft_best or energy < dft_best[n]["energy"]:
            dft_best[n] = {"energy": energy, "frame": fr}
    rows = []
    for n in sorted(results):
        r = results[n]
        energy = float(r["energy"])
        ref = dft_best.get(int(n)) or {}
        fr = ref.get("frame") or {}
        dft_e = ref.get("energy")
        final_present = isinstance(r.get("final"), dict)
        final = r.get("final") if final_present else {}
        final_ok = bool(final.get("ok")) and final.get("energy_ev") is not None
        final_e = (r.get("final_e_per_atom")
                   if final_ok and r.get("final_e_per_atom") is not None
                   else (final.get("formation_per_atom_ev") if final_ok else None))
        rows.append({
            "n": int(n),
            "energy": energy,
            "energy_per_atom": energy / n,
            "fmax": float(r["fmax"]),
            "min_dist": float(r.get("distance") or float("nan")),
            "starts": int(r.get("n_structures_in_group") or 0),
            "distinct": int(r.get("distinct") or 0),
            "second_gap_ev": r.get("second_gap_ev"),
            "converged": bool(r.get("converged", True)),
            "geometry_issues": list(r.get("geometry_issues") or []),
            "sane": bool(r.get("sane", True)),
            "analysis": dict(r.get("analysis") or {}),
            "extrapolated": int(n) > data_max,
            "model": r.get("model") or "trained",
            "dft_best": dft_e,
            "dft_best_per_atom": (dft_e / n) if dft_e is not None else None,
            "dft_best_seq": fr.get("seq"),
            "dft_best_gap": fr.get("gap"),
            "dft_best_gap_alpha": fr.get("gap_alpha_ev"),
            "dft_best_gap_beta": fr.get("gap_beta_ev"),
            "dft_best_mag": fr.get("mag"),
            # CP2K single point on the final geometry (non-extrapolated sizes)
            "final_attempted": final_present,
            "final_dft": final_ok,
            "final_e_per_atom": final_e,
            "final_gap": final.get("gap") if final_ok else None,
            "final_gap_error": (final.get("gap_error")
                                if final_ok and final.get("gap") is None
                                else None),
            "final_gap_alpha": final.get("gap_alpha_ev") if final_ok else None,
            "final_gap_beta": final.get("gap_beta_ev") if final_ok else None,
            "final_mag": final.get("mag") if final_ok else None,
            "final_spin": final.get("mulliken_total_spin") if final_ok else None,
            "final_s2": final.get("s2") if final_ok else None,
            "final_error": (final.get("error") or "final CP2K did not converge"
                            if final_present and not final_ok else None),
        })
    by_n = {row["n"]: row for row in rows}
    for row in rows:
        n = row["n"]
        # A second difference across a MODEL switch (dataset model -> foundation
        # model) would compare two different energy scales: leave it empty.
        lo_n, hi_n = n - step, n + step
        same_model = (lo_n in by_n and hi_n in by_n
                      and by_n[lo_n].get("model") == row.get("model")
                      and by_n[hi_n].get("model") == row.get("model")
                      and all(by_n[k].get("sane", True)
                              for k in (lo_n, n, hi_n)))
        if same_model:
            row["delta2_ev"] = (by_n[hi_n]["energy"] - 2 * row["energy"]
                                + by_n[lo_n]["energy"])
        else:
            row["delta2_ev"] = None
    return rows


def parse_retry_sizes(text) -> list:
    """'9' / '9,13' / '9-11' -> sorted unique positive sizes."""
    out = set()
    for part in str(text or "").replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            try:
                out.update(range(int(a), int(b) + 1))
            except ValueError:
                continue
        else:
            try:
                out.add(int(part))
            except ValueError:
                continue
    return sorted(n for n in out if n > 0)


def final_progress_entry(state, n, **fields):
    """Update state["final_progress"][n] and return it (for the panel table)."""
    table = state.setdefault("final_progress", {})
    key = str(int(n))
    entry = dict(table.get(key) or {})
    entry.update(fields)
    table[key] = entry
    return entry


def _final_timeout(cfg) -> int:
    fd_cfg = cfg.get("final_dft") if isinstance(cfg.get("final_dft"), dict) else {}
    return int(fd_cfg.get("timeout_sec", 7200))


def retry_one_final(n, results, chain_frames, element, fd_dir, cfg,
                    system_info, iso_map, fd_max, state, persist, log=print):
    """Retry one size through the final CP2K solver ladder and save it."""
    import final_dft as final_dft_mod
    r = results.get(int(n))
    if not isinstance(r, dict):
        log(f"  ! retry final n={n}: no such size in the checkpoint")
        return None
    geom = r.get("geometry")
    if not geom:
        log(f"  ! retry final n={n}: the checkpoint has no geometry")
        return None
    species = r.get("species") or selection.species_for_size(system_info,
                                                             len(geom))
    frames_n = [fr for fr in chain_frames if len(fr["geometry"]) == len(geom)]
    mult = final_dft_mod.size_multiplicity(species, frames_n,
                                           charge=int(system_info["charge"]))
    pause_file = mace_control.pause_path(cfg["output_dir"], element)
    prev = dict((state.get("final_progress") or {}).get(str(int(n))) or {})
    attempts = int(prev.get("attempts") or 0) + 1
    started = time.time()
    rung_name = {"name": "consensus"}

    def on_event(kind, info):
        rung_name["name"] = str(info.get("rung") or "?")
        if kind == "rung_start":
            state["current"] = {"stage": "final_dft", "n": int(n),
                                "rung": rung_name["name"], "retry": True,
                                "started_at": time.time()}
            final_progress_entry(state, n, status="retrying",
                                 rung=rung_name["name"], attempts=attempts,
                                 started_at=started, error=None)
            persist("final_dft")

    data = final_dft_mod.retry_final_dft(
        geom, species, mult, element, fd_dir, max_atoms=fd_max,
        timeout_sec=_final_timeout(cfg), iso_map=iso_map,
        charge=int(system_info["charge"]), log=log,
        pause_file=pause_file, on_event=on_event)
    ok = bool(isinstance(data, dict) and data.get("ok"))
    if isinstance(data, dict):
        r["final"] = data
    if ok and data.get("formation_per_atom_ev") is not None:
        r["final_e_per_atom"] = data["formation_per_atom_ev"]
    else:
        r.pop("final_e_per_atom", None)
    state["current"] = None
    final_progress_entry(
        state, n, status="done" if ok else "failed",
        rung=(data or {}).get("rung") or rung_name["name"],
        started_at=started, finished_at=time.time(),
        elapsed_sec=(data or {}).get("elapsed_sec"),
        error=None if ok else (data or {}).get("error"),
        attempts=attempts,
        attempts_log=(data or {}).get("retry_history") or [])
    persist("final_dft")
    return data


def write_final_report(cfg, element, results, chain_frames, data_max,
                       target_mode, system_info, frames, model, log=print):
    """Rebuild structures.html from the checkpoint (after a retry-only run)."""
    sizes = sorted({len(fr["geometry"]) for fr in chain_frames})
    best_xyz = os.path.join(cfg["output_dir"], f"{element}_best.xyz")
    summary = build_summary(results, chain_frames, data_max, target_mode,
                            step=system_info["formula_size"])
    minima_xyz = merge_minima(best_xyz, sorted(results))
    if not minima_xyz or not sizes:
        return None
    html = os.path.join(cfg["output_dir"], cfg.get("html_name", "structures.html"))
    note = (f"model: {os.path.basename(str(model))} | dataset "
            f"{len(frames)} frames | sizes {sizes[0]}..{sizes[-1]} | "
            f"{int(cfg['search'].get('count', 20))} starts per size | "
            f"'minimum' = best of the starts, not a proven global one")
    xyz_to_html.structure_to_html(minima_xyz, html, summary=summary, note=note)
    log(f"HTML: {html}")
    return html


def main():
    ap = argparse.ArgumentParser(description="MACE pipeline over the blockchain (separate from the master)")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--element", default=None,
                    help="override the system name (results/<system>) from the config")
    ap.add_argument("--results-dir", default=None)
    ap.add_argument("--cache", default=None,
                    help="cache of the light client (mace_pipeline/light/cache): "
                         "frames are taken from it, not from local blocks")
    ap.add_argument("--require-verified", action="store_true",
                    help="take only frames with recomputed E/F "
                         "(the hash mode does not recompute them)")
    ap.add_argument("--output-dir", default=None)
    ap.add_argument("--model", default=None, help="a ready .model (skip training)")
    ap.add_argument("--skip-train", action="store_true")
    ap.add_argument("--skip-search", action="store_true")
    ap.add_argument("--multiplicity", default=None,
                    help="1|2|... or auto: by default the most frequent "
                         "value is used; a mix of spin states is not trained")
    ap.add_argument("--target", default=None,
                    choices=["auto", "formation", "absolute"],
                    help="MACE target: formation energy (E - sum n_i E_i) or the "
                         "absolute total energy; auto = formation when complete")
    ap.add_argument("--split", default=None, choices=["group", "random"],
                    help="group: split by seed so duplicates do not leak into valid")
    ap.add_argument("--final-dft", dest="final_dft", action="store_true",
                    default=None,
                    help="force the CP2K single point on each MACE minimum "
                         "(electronic structure of the final geometry)")
    ap.add_argument("--no-final-dft", dest="final_dft", action="store_false",
                    help="skip the final CP2K single point")
    ap.add_argument("--final-dft-max", type=int, default=None,
                    help="override final_dft.max_atoms (sizes above it are skipped)")
    ap.add_argument("--retry-final", default=None,
                    help="comma-separated sizes (9 or 9,13 or 9-11): retry only "
                         "these final CP2K calculations through the solver "
                         "method ladder and exit; the checkpoint is kept and "
                         "nothing is erased")
    args = ap.parse_args()
    _set_mace_threads()

    cfg = load_config(args.config)
    if args.element:
        cfg["element"] = args.element
    # element is the system slug and part of paths (results/<element>): without
    # validation "../../.." reads and writes outside the project directory
    import re as _re
    if not _re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]{0,63}", str(cfg.get("element") or "")):
        raise SystemExit("element/system: letters, digits, . _ - (for example cu3, al2o3)")
    if args.results_dir:
        cfg["results_dir"] = os.path.abspath(args.results_dir)
    if args.output_dir:
        cfg["output_dir"] = os.path.abspath(args.output_dir)

    element = cfg["element"]
    print("=" * 70)
    print(f"MACE pipeline: system {element}")
    print(f"  blockchain: {os.path.join(cfg['results_dir'], element, 'blocks')}")
    print(f"  output   : {cfg['output_dir']}")
    print("=" * 70)

    if args.cache:
        frames = cache_frames.load_cache_frames(
            args.cache, element, require_verified=args.require_verified)
    else:
        frames = read_blocks(element, cfg["results_dir"])
    if not frames:
        print("[x] No frames with geometry/energy - nothing to train on")
        return 1
    system_info = selection.system_metadata(frames, element)
    print(f"  system: {element} composition={system_info['composition']} "
          f"formula_size={system_info['formula_size']} charge={system_info['charge']}")
    iso_map = formation_energies(frames, element, system=system_info)
    print(f"Frames from the blockchain: {len(frames)} (blocks {frames[0]['seq']}..{frames[-1]['seq']})")

    os.makedirs(cfg["output_dir"], exist_ok=True)
    multiplicity = args.multiplicity if args.multiplicity is not None \
        else cfg.get("multiplicity", "auto")
    frames = selection.select_frames(frames, multiplicity=multiplicity)
    if not frames:
        print("[x] no frames left after the filter (multiplicity)")
        return 1
    # The chain's own frames drive three things below: the search sizes (and
    # the extrapolation band above them), the BFGS starts, and the DFT
    # comparison in the report. resolve_target may drop frames afterwards (no
    # formation energy), so keep the full filtered list here.
    chain_frames = list(frames)
    target_mode, frames = resolve_target(
        frames, args.target or cfg.get("target", "auto"))

    split = args.split or cfg.get("split", "group")
    if split == "group":
        train_frames, valid_frames = split_by_group(
            frames, float(cfg.get("valid_fraction", 0.1)))
    else:
        train_frames, valid_frames = frames, []

    signature = run_signature(cfg, element, train_frames, valid_frames,
                              target_mode, multiplicity, split, args.model)
    state_file = mace_checkpoint.state_path(cfg["output_dir"], element)
    loaded, loaded_from = mace_checkpoint.load_state(state_file)
    if args.retry_final:
        wanted = parse_retry_sizes(args.retry_final)
        if not wanted:
            print("[x] --retry-final: no sizes given")
            return 1
        if (not isinstance(loaded, dict)
                or loaded.get("search_signature") != signature):
            print(f"[x] --retry-final: no matching MACE checkpoint "
                  f"({state_file})")
            return 1
        results = {int(k): v for k, v in (loaded.get("results") or {}).items()}
        state = dict(loaded)
        state["results"] = results
        data_max_r = max((len(fr["geometry"]) for fr in chain_frames),
                         default=0)
        fd_max_r = selection.final_dft_max_for(results, data_max_r,
                                               args.final_dft_max)
        fd_dir_r = os.path.join(cfg["output_dir"], "dft_final",
                                str(element).replace(os.sep, "_"))
        os.makedirs(fd_dir_r, exist_ok=True)

        def persist_r(stage=None, **extra):
            if stage:
                state["stage"] = stage
            state["results"] = results
            state.update(extra)
            mace_checkpoint.save_state(state_file, state)

        try:
            import final_dft as final_dft_mod_r
            if final_dft_mod_r.reconcile_final_convergence(results, fd_dir_r):
                persist_r("final_dft")
        except Exception as e:  # noqa: BLE001 - the retry still runs
            print(f"  ! final convergence check skipped: {e}")
        for n_want in wanted:
            retry_one_final(n_want, results, chain_frames, element, fd_dir_r,
                            cfg, system_info, iso_map, fd_max_r, state,
                            persist_r)
        try:
            write_final_report(cfg, element, results, chain_frames, data_max_r,
                               target_mode, system_info, frames,
                               state.get("model"))
        except Exception as e:  # noqa: BLE001 - the result is already saved
            print(f"  ! report rebuild skipped: {e}")
        persist_r()
        print("Done (retry)")
        return 0
    resume = (isinstance(loaded, dict)
              and loaded.get("search_signature") == signature
              and not loaded.get("complete"))
    if loaded is not None and not resume:
        reason = "completed" if loaded.get("complete") else "settings changed"
        print(f"  checkpoint ignored ({reason}); starting from scratch")
    if resume:
        print(f"  resuming from checkpoint {loaded_from} "
              f"(stage {loaded.get('stage') or '?'})")
        results = {int(k): v for k, v in (loaded.get("results") or {}).items()}
        state = dict(loaded)
        state["results"] = results
        state["complete"] = False
    else:
        removed = clear_previous(
            cfg["output_dir"], element,
            html_name=cfg.get("html_name", "structures.html"),
            keep_model=args.model)
        if removed:
            print(f"  previous MACE results erased ({removed} files)")
        mace_checkpoint.remove_state(state_file)
        results = {}
        state = {"version": mace_checkpoint.STATE_VERSION,
                 "element": element, "search_signature": signature,
                 "stage": "new", "results": {}, "complete": False,
                 "sizes": [], "data_max": 0}

    dataset = os.path.join(cfg["output_dir"], f"{element}_train.xyz")
    write_dataset(train_frames, element, dataset, system=system_info)
    valid_dataset = None
    if valid_frames:
        valid_dataset = os.path.join(cfg["output_dir"], f"{element}_valid.xyz")
        write_dataset(valid_frames, element, valid_dataset, system=system_info)
    print(f"Dataset: {dataset}" +
          (f" (+ {valid_dataset})" if valid_dataset else ""))

    def persist(stage=None, **extra):
        if stage:
            state["stage"] = stage
        state["results"] = results
        state.update(extra)
        mace_checkpoint.save_state(state_file, state)

    model = None
    if resume:
        saved = state.get("model")
        if saved and os.path.exists(str(saved)):
            model = str(saved)
            print(f"Model from checkpoint: {model}")
        elif args.model:
            model = args.model
    else:
        model = args.model
    mace_control.wait_if_paused(
        mace_control.pause_path(cfg["output_dir"], element))
    if not model and not args.skip_train:
        model = train_model(cfg, dataset, cfg["output_dir"],
                            valid_dataset=valid_dataset)
        if not model:
            return 1
        print(f"Model: {model}")
    elif not model and args.skip_train:
        print("[x] --skip-train without --model")
        return 1
    if model:
        state["model"] = model
        if not results:
            state["stage"] = "trained"
        persist()

    if args.skip_search:
        print("Search skipped (--skip-search)")
        return 0

    from mace.calculators import MACECalculator
    from ase.io import write

    search = cfg["search"]
    sizes = selection.search_sizes(chain_frames, search,
                                   step=system_info["formula_size"])
    if not sizes:
        print("[x] Could not determine sizes for the search")
        return 1
    data_max = max((len(fr["geometry"]) for fr in chain_frames), default=0)
    trained_sizes = [n for n in sizes if n <= data_max]
    extra_sizes = [n for n in sizes if n > data_max]
    best_xyz = os.path.join(cfg["output_dir"], f"{element}_best.xyz")
    logfile = os.path.join(cfg["output_dir"], f"{element}_bfgs.log")
    # all-optimized/isomers accumulate across groups; start them clean only
    # when no size has been recovered from the checkpoint
    if not results:
        for suffix in ("_all_optimized.xyz", "_isomers.xyz"):
            p = f"{os.path.splitext(best_xyz)[0]}{suffix}"
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def size_multiplicity(n: int) -> int:
        counts = Counter(int(fr["multiplicity"]) for fr in chain_frames
                         if len(fr["geometry"]) == n
                         and fr.get("multiplicity") is not None)
        return max(counts, key=lambda k: (counts[k], -k)) if counts else 0

    def run_group(group_sizes, calc_obj, label, start_name, model_label,
                  calc_spec=None):
        pending = [int(n) for n in group_sizes if int(n) not in results]
        if not pending:
            print(f"  {label}: sizes {group_sizes} already in checkpoint")
            return {}
        starts = build_starts(element, pending, chain_frames, search,
                              system=system_info)
        if not starts:
            print(f"  ! no starting structures for {group_sizes} ({label})")
            return {}
        start_xyz = os.path.join(cfg["output_dir"], start_name)
        write(start_xyz, starts, format="extxyz")
        print(f"Starting structures: {len(starts)} → {start_xyz} ({label})")

        def on_size(n, row):
            row["model"] = model_label
            results[int(n)] = row
            persist("search",
                    sizes=sorted({int(x) for x in sizes}),
                    data_max=int(data_max))
            print(f"  checkpoint: n={int(n)} saved")

        pause_file = mace_control.pause_path(cfg["output_dir"], element)
        res = minima_search.run_search(
            calc=calc_obj, xyz_path=start_xyz, output_xyz=best_xyz,
            logfile=logfile, settings=search,
            charge=int(system_info["charge"]),
            multiplicity_by_size={int(n): size_multiplicity(int(n))
                                  for n in pending},
            calc_spec=calc_spec, log=print, on_size=on_size,
            pause=lambda: mace_control.wait_if_paused(pause_file),
        )
        for n in res:
            res[n].setdefault("model", model_label)
        return res

    calc_trained = None
    spec_trained = None
    if trained_sizes:
        calc_trained = MACECalculator(model_paths=model, device=cfg["device"])
        spec_trained = {"kind": "mace", "model_paths": model,
                        "device": cfg["device"], "default_dtype": "float64"}
        results.update(run_group(trained_sizes, calc_trained,
                                 "dataset model", f"{element}_start.xyz",
                                 "trained", calc_spec=spec_trained))

    if extra_sizes:
        # Extrapolation is the point of the potential, but the dataset model
        # is only valid inside the trained sizes (Cu n=8 collapsed to 1.49 A,
        # n=9-10 to 0.01-0.65 A). The extrapolation band uses the pretrained
        # MACE-MP-0 foundation model, shifted to the same formation-energy
        # scale (its own isolated atom), unless the operator asks otherwise.
        ext_mode = str(cfg.get("extrapolation_model") or "foundation").lower()
        ext_path = str(cfg.get("foundation_model") or "").strip()
        ext_calc = None
        ext_spec = None
        ext_label = "trained"
        if ext_mode == "foundation" and ext_path:
            try:
                base_calc = MACECalculator(model_paths=ext_path,
                                           device=cfg["device"],
                                           default_dtype="float32")
                species = sorted(set(system_info["species"]) | {
                    str(s) for fr in chain_frames
                    for s in selection.species_for_frame(fr, element,
                                               len(fr["geometry"]), system_info)})
                e_iso = foundation_isolated_energies(
                    base_calc, species or system_info["species"])
                ext_calc = ShiftedEnergyCalculator(base_calc, e_iso)
                ext_spec = {"kind": "mace", "model_paths": ext_path,
                            "device": cfg["device"],
                            "default_dtype": "float32",
                            "shift_e_iso": e_iso}
                ext_label = "foundation"
                print(f"  extrapolation sizes {extra_sizes}: foundation model "
                      f"{os.path.basename(ext_path)} (E_iso {e_iso})")
            except Exception as e:  # noqa: BLE001 - fall back to the dataset model
                print(f"  ! foundation extrapolation model unavailable: {e}")
        if ext_calc is None:
            if calc_trained is None:
                calc_trained = MACECalculator(model_paths=model,
                                              device=cfg["device"])
                spec_trained = {"kind": "mace", "model_paths": model,
                                "device": cfg["device"],
                                "default_dtype": "float64"}
            ext_calc = calc_trained
            ext_spec = spec_trained
        results.update(run_group(extra_sizes, ext_calc, "extrapolation",
                                 f"{element}_start_extrap.xyz", ext_label,
                                 calc_spec=ext_spec))

    for n, r in sorted(results.items()):
        print(f"  n={n}: E={r['energy']:.6f} eV, fmax={r['fmax']:.4f}, "
              f"minima {r.get('distinct', '?')}")
    rebuilt = ensure_result_files(results, best_xyz, size_multiplicity)
    if rebuilt:
        print(f"  rebuilt {len(rebuilt)} per-size xyz file(s) from checkpoint")

    # Structure and diversity analysis for every found minimum (diagnostic
    # only: coordination, surface, CNA local labels, centrosymmetry, nearest
    # chain/reference fingerprint; no search constraint is applied here).
    try:
        comp = system_info["composition"]
        ref_fps: dict[int, list] = {}
        if len(comp) == 1 and sum(comp.values()) == 1:
            symbol = next(iter(comp))
            ref_path = os.path.join(cfg["output_dir"], "reference",
                                    f"reference_{symbol}.json")
            if os.path.exists(ref_path):
                try:
                    with open(ref_path, "r", encoding="utf-8") as f:
                        ref_doc = json.load(f)
                    for nstr, entries in ref_doc.items():
                        n_ref = int(nstr)
                        fps = []
                        for v in entries:
                            coords = v.get("coords") or []
                            if len(coords) == n_ref:
                                fps.append(analysis_mod.fingerprint_of(
                                    coords, [symbol] * n_ref, 0, 0))
                        if fps:
                            ref_fps[n_ref] = fps
                except Exception as e:  # noqa: BLE001
                    print(f"  ! reference fingerprints unavailable: {e}")
        chain_fps: dict[int, list] = {}
        for fr in chain_frames:
            n_fr = len(fr["geometry"])
            sp = selection.species_for_frame(fr, element, n_fr, system_info)
            try:
                ch_fr = int(fr.get("charge")
                            if fr.get("charge") is not None
                            else system_info["charge"])
            except (TypeError, ValueError):
                ch_fr = int(system_info["charge"])
            try:
                mult_fr = (int(fr["multiplicity"])
                           if fr.get("multiplicity") is not None else 0)
            except (TypeError, ValueError):
                mult_fr = 0
            chain_fps.setdefault(n_fr, []).append(
                analysis_mod.fingerprint_of(fr["geometry"], sp, ch_fr, mult_fr))
        for n, r in sorted(results.items()):
            geom = r.get("geometry") or []
            if not geom:
                continue
            sp = r.get("species") or selection.species_for_size(system_info,
                                                                 len(geom))
            mult = size_multiplicity(int(n))
            a = analysis_mod.analyze_structure(geom, sp)
            fp = analysis_mod.fingerprint_of(geom, sp,
                                             system_info["charge"], mult)
            a["diversity"] = analysis_mod.novelty_metrics(
                fp, chain_fps.get(int(n), []), ref_fps.get(int(n), []))
            a["isomer_energy"] = analysis_mod.isomer_summary(
                [x.get("energy") for x in (r.get("isomers") or [])])
            r["analysis"] = a
            print(f"  analysis n={n}: CN {a['coordination_mean']:.2f}, "
                  f"surface {a['surface_fraction'] * 100:.0f}%, "
                  f"env {a['environments']}, "
                  f"CNA {a['cna_by_class']}")
    except Exception as e:  # noqa: BLE001 - the report is still useful
        print(f"  ! structure analysis skipped: {e}")
    persist("analysis")

    # Final electronic structure: MACE has no gap/spin head; one CP2K single
    # point (consensus profile) on the relaxed geometry gives the correct
    # HOMO-LUMO gap, magnetic moment and energy for the FINAL cluster. The size
    # limit is automatic: only non-extrapolated sizes (n <= data_max) are run,
    # so no extra sizes without training data are attempted.
    fd_cfg = cfg.get("final_dft") if isinstance(cfg.get("final_dft"), dict) else {}
    fd_enabled = bool(fd_cfg.get("enabled", False))
    if args.final_dft is True:
        fd_enabled = True
    if args.final_dft is False:
        fd_enabled = False
    fd_max = selection.final_dft_max_for(results, data_max,
                                        args.final_dft_max)
    fd_timeout = int(fd_cfg.get("timeout_sec", 7200))
    if fd_enabled and results and fd_max > 0:
        print(f"  final CP2K: single point + gap pass on non-extrapolated "
              f"sizes n <= {fd_max}")
        for n, r in results.items():
            if int(n) > int(fd_max):
                r.pop("final", None)
                r.pop("final_e_per_atom", None)
        try:
            import final_dft as final_dft_mod
            fd_dir = os.path.join(cfg["output_dir"], "dft_final",
                                  str(element).replace(os.sep, "_"))
            # A final record written before `scf_converged` existed may say
            # ok=True after MAX_SCF without convergence: repair it to failed
            # so the report and the panel offer Retry.
            if final_dft_mod.reconcile_final_convergence(results, fd_dir):
                persist("final_dft")
            pause_file = mace_control.pause_path(cfg["output_dir"], element)
            retry_file = mace_control.retry_path(cfg["output_dir"], element)

            def drain_retry_requests():
                for n_req in mace_control.take_retry_requests(retry_file):
                    if int(n_req) > int(fd_max) or int(n_req) not in results:
                        print(f"  ! retry request ignored: n={n_req} is not "
                              f"in the final CP2K range n <= {fd_max}")
                        continue
                    print(f"  retry request: final CP2K n={n_req} "
                          "(solver ladder)")
                    retry_one_final(n_req, results, chain_frames, element,
                                    fd_dir, cfg, system_info, iso_map, fd_max,
                                    state, persist)

            drain_retry_requests()
            for n in sorted(results):
                r = results[n]
                if int(n) > int(fd_max):
                    continue
                existing = r.get("final")
                if isinstance(existing, dict) and existing.get("n") == int(n):
                    if existing.get("ok"):
                        print(f"  final CP2K n={n}: from checkpoint")
                    else:
                        print(f"  final CP2K n={n}: failed before "
                              f"({existing.get('error')}); Retry in the panel "
                              "runs the solver ladder")
                    continue
                geom = r.get("geometry")
                if not geom:
                    continue
                mace_control.wait_if_paused(pause_file)
                drain_retry_requests()
                species = r.get("species") or selection.species_for_size(system_info,
                                                                 len(geom))
                frames_n = [fr for fr in chain_frames
                            if len(fr["geometry"]) == len(geom)]
                mult = final_dft_mod.size_multiplicity(
                    species, frames_n, charge=system_info["charge"])
                # Crash resume: a killed CP2K leaves -RESTART.wfn; continue the
                # interrupted calculation from it instead of starting from atoms.
                resume_wfn = final_dft_mod.existing_wfn(
                    geom, species, mult, element, fd_dir, int(n),
                    charge=int(system_info["charge"]))
                started = time.time()
                state["current"] = {"stage": "final_dft", "n": int(n),
                                    "rung": "consensus",
                                    "resume_wfn": bool(resume_wfn),
                                    "started_at": started}
                final_progress_entry(state, int(n), status="running",
                                     rung="consensus", started_at=started,
                                     finished_at=None, error=None,
                                     elapsed_sec=None)
                persist("final_dft")
                data = final_dft_mod.compute_final_dft(
                    geom, species, mult, element, fd_dir,
                    max_atoms=fd_max, timeout_sec=fd_timeout,
                    iso_map=iso_map, charge=system_info["charge"],
                    pause_file=pause_file, restart_wfn=resume_wfn)
                state["current"] = None
                if data is not None:
                    r["final"] = data
                    if data.get("ok") and data.get("formation_per_atom_ev") is not None:
                        r["final_e_per_atom"] = data["formation_per_atom_ev"]
                    else:
                        r.pop("final_e_per_atom", None)
                    ok = bool(data.get("ok"))
                    final_progress_entry(
                        state, int(n), status="done" if ok else "failed",
                        rung=data.get("rung") or "consensus",
                        started_at=started, finished_at=time.time(),
                        elapsed_sec=data.get("elapsed_sec"),
                        error=None if ok else data.get("error"))
                    persist("final_dft")
            drain_retry_requests()
        except Exception as e:  # noqa: BLE001 - the report is still useful
            print(f"  ! final CP2K step skipped: {e}")
            state["current"] = None
    elif not fd_enabled:
        print("  final CP2K on the relaxed structures: disabled")
        for r in results.values():
            r.pop("final", None)
            r.pop("final_e_per_atom", None)

    # The page shows ONE best structure per size (the per-size minima), not
    # every relaxed start: ten dimers with slightly different energies were the
    # old output and said nothing. The summary table adds E/n, the gap to the
    # next isomer and the comparison with the chain's own DFT frames.
    summary = build_summary(results, chain_frames, data_max, target_mode,
                            step=system_info["formula_size"])
    minima_xyz = merge_minima(best_xyz, sorted(results))
    html = os.path.join(cfg["output_dir"], cfg.get("html_name", "structures.html"))
    if minima_xyz:
        note = (f"model: {os.path.basename(str(model))} | dataset "
                f"{len(frames)} frames | sizes {sizes[0]}..{sizes[-1]} | "
                f"{int(search.get('count', 20))} starts per size | "
                f"'minimum' = best of the starts, not a proven global one")
        xyz_to_html.structure_to_html(minima_xyz, html, summary=summary, note=note)
        print(f"HTML: {html}")
        persist("done", complete=True)
    else:
        persist("done", complete=True)

    print("Done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
