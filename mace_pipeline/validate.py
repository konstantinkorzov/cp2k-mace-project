#!/usr/bin/env python3
"""Validation of the MACE pipeline for any system (element or compound).

Sections (all optional except the chain when it exists):
  * chain dataset: shape, composition consistency, geometry sanity, diversity
    (distinct fingerprints), energy/force presence;
  * model RMSE on train/valid extxyz by size and config type (needs torch/mace;
    skipped cleanly when they are not importable);
  * optional bulk lattice/cohesive check for a pure element (FCC cell);
  * comparison with the 2017 reference archive (elemental clusters only:
    energies after binding convention, gap, magnetic moment, geometry).

No MACE/torch import at module import time; pure functions are testable with
synthetic data. Run:
  python3 mace_pipeline/validate.py --element Cu
  python3 mace_pipeline/validate.py --element Cu --reference results/data_json(1).tar.gz
"""

import argparse
import io
import json
import math
import os
import sys
import tarfile
from collections import Counter

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)
sys.path[:0] = [HERE, os.path.join(PROJECT_ROOT, "src"),
                os.path.join(HERE, "light")]

import selection  # noqa: E402
from chain_frames import read_blocks  # noqa: E402


# ============================================================
# Pure metrics
# ============================================================

def _rmse(values) -> float | None:
    vals = np.asarray(list(values), dtype=float)
    if vals.size == 0:
        return None
    return float(np.sqrt(np.mean(vals * vals)))


def energy_force_stats(energy_errors_per_atom, force_errors) -> dict:
    """RMSE/MAE/max of energy per atom (eV) and force components (eV/A)."""
    out = {"n_energy": int(len(energy_errors_per_atom)),
           "n_force_components": int(len(force_errors))}
    if out["n_energy"]:
        e = np.asarray(energy_errors_per_atom, dtype=float) * 1000.0
        out.update({
            "rmse_e_mev_atom": float(np.sqrt(np.mean(e * e))),
            "mae_e_mev_atom": float(np.mean(np.abs(e))),
            "max_e_mev_atom": float(np.max(np.abs(e))),
        })
    if out["n_force_components"]:
        f = np.asarray(force_errors, dtype=float).ravel() * 1000.0
        out.update({
            "rmse_f_mev_ang": float(np.sqrt(np.mean(f * f))),
            "mae_f_mev_ang": float(np.mean(np.abs(f))),
            "max_f_mev_ang": float(np.max(np.abs(f))),
        })
    return out


def pair_distances(coords) -> list[float]:
    """Sorted pairwise distances (the geometry fingerprint input)."""
    pts = np.asarray(coords, dtype=float)
    n = len(pts)
    out = []
    for i in range(n):
        for j in range(i + 1, n):
            out.append(float(np.linalg.norm(pts[i] - pts[j])))
    return sorted(out)


def distance_rmsd(coords_a, coords_b) -> float | None:
    """RMSD of sorted pairwise distances (shape comparison, same n)."""
    da = pair_distances(coords_a)
    db = pair_distances(coords_b)
    if len(da) != len(db) or not da:
        return None
    return float(np.sqrt(np.mean((np.asarray(da) - np.asarray(db)) ** 2)))


# ============================================================
# Chain dataset
# ============================================================

def dataset_stats(frames: list[dict], system_info: dict) -> dict:
    """Composition, geometry health and diversity of the chain frames."""
    unit = int(system_info["formula_size"])
    species_all = list(system_info["species"])
    by_n: dict[int, dict] = {}
    issues = {"missing_forces": 0, "missing_energy": 0,
              "composition_mismatch": 0, "non_formula_size": 0,
              "no_species": 0, "bad_geometry": 0}
    total_fp = set()
    for fr in frames:
        geom = fr.get("geometry") or []
        n = len(geom)
        if n == 0:
            continue
        if fr.get("energy") is None:
            issues["missing_energy"] += 1
        if fr.get("forces") is None:
            issues["missing_forces"] += 1
        try:
            species = selection.species_for_frame(
                fr, species_all[0] if len(species_all) == 1 else "",
                n, system_info)
        except Exception:  # noqa: BLE001
            issues["no_species"] += 1
            continue
        expected = None
        if n % unit == 0:
            expected = selection.species_for_size(system_info, n)
        else:
            issues["non_formula_size"] += 1
        comp_ok = expected is not None and (Counter(species) == Counter(expected))
        if not comp_ok:
            issues["composition_mismatch"] += 1
        health = selection.cluster_health(geom, species)
        if not health["sane"]:
            issues["bad_geometry"] += 1
        fp = selection.geometry_fingerprint(geom)
        total_fp.add(fp)
        d = by_n.setdefault(n, {
            "n": n, "count": 0, "distinct_fingerprints": set(),
            "multiplicity": Counter(), "dims": Counter(),
            "sane": 0, "fragmented": 0, "too_close": 0,
            "composition_ok": 0, "energy_min": None, "energy_max": None,
            "binding_min": None, "binding_max": None,
            "gap_min": None, "gap_max": None,
        })
        d["count"] += 1
        d["distinct_fingerprints"].add(fp)
        if fr.get("multiplicity") is not None:
            d["multiplicity"][int(fr["multiplicity"])] += 1
        if fr.get("dim") is not None:
            d["dims"][int(fr["dim"])] += 1
        if health["sane"]:
            d["sane"] += 1
        if health["fragmented"]:
            d["fragmented"] += 1
        if health["too_close"]:
            d["too_close"] += 1
        if comp_ok:
            d["composition_ok"] += 1
        if fr.get("energy") is not None:
            e = float(fr["energy"])
            d["energy_min"] = e if d["energy_min"] is None else min(d["energy_min"], e)
            d["energy_max"] = e if d["energy_max"] is None else max(d["energy_max"], e)
        if fr.get("binding_per_atom") is not None:
            b = float(fr["binding_per_atom"])
            d["binding_min"] = b if d["binding_min"] is None else min(d["binding_min"], b)
            d["binding_max"] = b if d["binding_max"] is None else max(d["binding_max"], b)
        if fr.get("gap") is not None:
            g = float(fr["gap"])
            d["gap_min"] = g if d["gap_min"] is None else min(d["gap_min"], g)
            d["gap_max"] = g if d["gap_max"] is None else max(d["gap_max"], g)
    out_by_n = {}
    for n, d in sorted(by_n.items()):
        d = dict(d)
        d["distinct_fingerprints"] = len(d["distinct_fingerprints"])
        d["multiplicity"] = dict(sorted(d["multiplicity"].items()))
        d["dims"] = dict(sorted(d["dims"].items()))
        out_by_n[str(n)] = d
    return {
        "n_frames": len(frames),
        "system": system_info,
        "sizes": sorted(by_n),
        "distinct_fingerprints": len(total_fp),
        "issues": issues,
        "by_size": out_by_n,
    }


# ============================================================
# Reference archive (2017 dataset)
# ============================================================

def _parse_ref_coords(text: str) -> list[list[float]]:
    lines = (text or "").split(";")
    coords = []
    for line in lines[2:]:
        parts = line.split()
        if len(parts) == 4:
            try:
                coords.append([float(parts[1]), float(parts[2]),
                               float(parts[3])])
            except ValueError:
                continue
    return coords


def reference_from_archive(path: str, symbol: str,
                           cache_dir: str | None = None) -> dict:
    """Load elemental clusters of `symbol` from the 2017 data.json archive.

    Returns {str(n): [{id, energy_dft, energy_relative, gap, mag, coords}]}.
    The archive is 330 MB JSON inside a tar.gz, so the compact per-element
    extract is cached in `cache_dir/reference_<symbol>.json`.
    """
    if cache_dir:
        cache = os.path.join(cache_dir, f"reference_{symbol}.json")
        if os.path.exists(cache):
            try:
                with open(cache, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, ValueError):
                pass
    else:
        cache = None
    if path.endswith((".tar.gz", ".tgz")):
        with tarfile.open(path, "r:gz") as tar:
            member = None
            for m in tar.getmembers():
                if m.name.endswith("data.json"):
                    member = m
                    break
            if member is None:
                return {}
            stream = tar.extractfile(member)
            if stream is None:
                return {}
            with io.TextIOWrapper(stream, encoding="utf-8") as f:
                data = json.load(f)
    else:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    out: dict[str, list[dict]] = {}
    for value in (data.values() if isinstance(data, dict) else data):
        if not isinstance(value, dict):
            continue
        if str(value.get("element_symbol")) != str(symbol):
            continue
        try:
            n = int(value.get("n_atoms"))
            e = float(value.get("energy_dft"))
        except (TypeError, ValueError):
            continue
        out.setdefault(str(n), []).append({
            "id": value.get("cluster_id"),
            "energy_dft": e,
            "energy_relative": value.get("energy_relative"),
            "gap": (float(value["homo_lumo_gap"])
                    if value.get("homo_lumo_gap") is not None else None),
            "mag": (float(value["magnetic_moment"])
                    if value.get("magnetic_moment") is not None else None),
            "coords": _parse_ref_coords(value.get("structure_xyz") or ""),
        })
    if cache:
        try:
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            with open(cache, "w", encoding="utf-8") as f:
                json.dump(out, f)
        except OSError:
            pass
    return out


def _frame_binding(fr: dict, n: int, system_info: dict) -> float | None:
    """Binding energy per atom (positive) of a chain frame."""
    if fr.get("binding_per_atom") is not None:
        try:
            return float(fr["binding_per_atom"])
        except (TypeError, ValueError):
            pass
    iso = fr.get("e_iso_map") or {}
    if fr.get("energy") is None or not iso:
        return None
    try:
        species = selection.species_for_frame(
            fr, system_info["species"][0] if len(system_info["species"]) == 1
            else "", n, system_info)
    except Exception:  # noqa: BLE001
        return None
    comp = Counter(species)
    if not all(s in iso for s in comp):
        return None
    return (sum(float(iso[s]) * c for s, c in comp.items())
            - float(fr["energy"])) / n


def compare_reference(frames: list[dict], reference: dict,
                      system_info: dict) -> dict:
    """Compare our best chain frame per size with the archive's best isomer.

    The archive stores binding energy (atomization) as negative energy_dft.
    Our chain stores positive binding_per_atom. Gap and magnetic moment are
    compared only as auxiliary observables; the method (VASP PBE/PAW vs CP2K
    PBE-D3(BJ)/DZVP-MOLOPT-SR-GTH) differs, so absolute energy offsets are
    reported, not hidden.
    """
    by_n: dict[int, list[dict]] = {}
    for fr in frames:
        geom = fr.get("geometry") or []
        if geom:
            by_n.setdefault(len(geom), []).append(fr)
    rows = []
    for n in sorted(by_n):
        if str(n) not in reference:
            continue
        ours = []
        for fr in by_n[n]:
            b = _frame_binding(fr, n, system_info)
            if b is not None:
                ours.append((b, fr))
        if not ours:
            continue
        our_b, fr = max(ours, key=lambda x: x[0])
        refs = reference[str(n)]
        ref_best = min(refs, key=lambda v: v["energy_dft"])
        ref_worst = max(refs, key=lambda v: v["energy_dft"])
        our_coords = fr.get("geometry") or []
        ref_coords = ref_best.get("coords") or []
        row = {
            "n": n,
            "our_seq": fr.get("seq"),
            "our_binding_per_atom": our_b,
            "ref_binding_per_atom_best": -ref_best["energy_dft"] / n,
            "ref_binding_per_atom_worst": -ref_worst["energy_dft"] / n,
            "diff_binding_per_atom_vs_best":
                our_b + ref_best["energy_dft"] / n,
            "ref_isomers": len(refs),
            "our_gap": fr.get("gap"),
            "ref_gap_best": ref_best.get("gap"),
            "our_mag": fr.get("mag"),
            "ref_mag_best": ref_best.get("mag"),
            "geom_rmsd_vs_ref_best": distance_rmsd(our_coords, ref_coords),
            "our_dmin": (min(pair_distances(our_coords))
                         if len(our_coords) > 1 else None),
            "ref_dmin": (min(pair_distances(ref_coords))
                         if len(ref_coords) > 1 else None),
        }
        rows.append(row)
    diffs = [r["diff_binding_per_atom_vs_best"] for r in rows]
    gap_diffs = [r["our_gap"] - r["ref_gap_best"] for r in rows
                 if r["our_gap"] is not None
                 and r["ref_gap_best"] is not None]
    mag_ok = sum(1 for r in rows
                 if r["our_mag"] is not None and r["ref_mag_best"] is not None
                 and abs(r["our_mag"] - r["ref_mag_best"]) <= 0.1)
    mag_compared = sum(1 for r in rows
                       if r["our_mag"] is not None
                       and r["ref_mag_best"] is not None)
    return {
        "sizes_compared": [r["n"] for r in rows],
        "rows": rows,
        "summary": {
            "binding_diff_min": min(diffs) if diffs else None,
            "binding_diff_max": max(diffs) if diffs else None,
            "binding_diff_mean": (float(np.mean(diffs)) if diffs else None),
            "gap_diff_min": min(gap_diffs) if gap_diffs else None,
            "gap_diff_max": max(gap_diffs) if gap_diffs else None,
            "mag_match": mag_ok,
            "mag_compared": mag_compared,
        },
        "note": ("reference: elemental clusters from the 2017 archive "
                 "(VASP/PAW PBE, relaxed; no forces); our frames are single "
                 "points of the chain, not relaxed minima"),
    }


# ============================================================
# Model metrics on extxyz (optional, lazy torch/mace)
# ============================================================

def evaluate_model(model_path: str, xyz_path: str, device: str = "cpu",
                   default_dtype: str = "float64") -> dict:
    """Predict an extxyz with MACE and report E/F RMSE by size and type."""
    from ase.io import read
    from mace.calculators import MACECalculator
    try:
        import torch
        want = int(os.environ.get("MACE_THREADS") or 2)
        if want > 0:
            torch.set_num_threads(min(want, os.cpu_count() or want))
    except Exception:  # noqa: BLE001
        pass
    atoms_list = read(xyz_path, index=":")
    calc = MACECalculator(model_paths=model_path, device=device,
                          default_dtype=default_dtype)
    by_size: dict[str, list] = {}
    by_type: dict[str, list] = {}
    all_e, all_f = [], []
    skipped = 0
    for atoms in atoms_list:
        ref_e = atoms.info.get("REF_energy", atoms.info.get("energy"))
        if ref_e is None:
            skipped += 1
            continue
        ref_f = None
        if "REF_forces" in atoms.arrays:
            ref_f = np.asarray(atoms.arrays["REF_forces"], dtype=float)
        elif "forces" in atoms.arrays:
            ref_f = np.asarray(atoms.arrays["forces"], dtype=float)
        n = len(atoms)
        atoms.calc = calc
        pred_e = float(atoms.get_potential_energy())
        err_e = (pred_e - float(ref_e)) / max(1, n)
        errs_f = []
        if ref_f is not None:
            pred_f = np.asarray(atoms.get_forces(), dtype=float)
            if pred_f.shape == ref_f.shape:
                errs_f = (pred_f - ref_f).ravel().tolist()
        cfg_type = str(atoms.info.get("config_type", "all"))
        for bucket, key in ((by_size, str(n)), (by_type, cfg_type)):
            entry = bucket.setdefault(key, {"e": [], "f": []})
            entry["e"].append(err_e)
            entry["f"].extend(errs_f)
        all_e.append(err_e)
        all_f.extend(errs_f)

    def pack(entry):
        out = energy_force_stats(entry["e"], entry["f"])
        out["n_frames"] = len(entry["e"])
        return out

    return {
        "model": os.path.basename(model_path),
        "xyz": os.path.basename(xyz_path),
        "frames": len(atoms_list),
        "skipped": skipped,
        "overall": energy_force_stats(all_e, all_f),
        "by_size": {k: pack(v) for k, v in sorted(
            by_size.items(), key=lambda kv: int(kv[0]))},
        "by_type": {k: pack(v) for k, v in sorted(by_type.items())},
    }


def _bulk_guess(symbol: str) -> float | None:
    try:
        from ase.data import atomic_numbers, reference_states
        z = atomic_numbers.get(symbol)
        if z is None:
            return None
        state = reference_states[z]
        if isinstance(state, dict):
            return float(state.get("a")) if state.get("a") else None
    except Exception:  # noqa: BLE001
        return None
    return None


def bulk_check(model_path: str, symbol: str, device: str = "cpu",
               default_dtype: str = "float64",
               a_guess: float | None = None) -> dict:
    """FCC lattice constant and cohesive energy predicted by the model."""
    from ase import Atoms
    from ase.build import bulk
    from mace.calculators import MACECalculator
    try:
        import torch
        want = int(os.environ.get("MACE_THREADS") or 2)
        if want > 0:
            torch.set_num_threads(min(want, os.cpu_count() or want))
    except Exception:  # noqa: BLE001
        pass
    calc = MACECalculator(model_paths=model_path, device=device,
                          default_dtype=default_dtype)
    atom = Atoms(symbol, positions=[[0.0, 0.0, 0.0]])
    atom.calc = calc
    e_iso = float(atom.get_potential_energy())
    guess = float(a_guess or _bulk_guess(symbol) or 3.6)
    grid = [guess * (0.90 + 0.025 * i) for i in range(9)]
    points = []
    for a in grid:
        cell = bulk(symbol, "fcc", a=a, cubic=True)
        cell.calc = calc
        e = float(cell.get_potential_energy())
        points.append({"a": a, "energy": e,
                       "per_atom": e / len(cell)})
    best_i = min(range(len(points)), key=lambda i: points[i]["energy"])
    a0 = points[best_i]["a"]
    e_min = points[best_i]["energy"]
    n_cell = 4
    if 0 < best_i < len(points) - 1:
        xs = [points[i]["a"] for i in (best_i - 1, best_i, best_i + 1)]
        ys = [points[i]["energy"] for i in (best_i - 1, best_i, best_i + 1)]
        coeff = np.polyfit(xs, ys, 2)
        if abs(coeff[0]) > 1e-12:
            a_fit = float(-coeff[1] / (2 * coeff[0]))
            if xs[0] <= a_fit <= xs[2]:
                a0 = a_fit
                e_min = float(np.polyval(coeff, a_fit))
    coh = (e_min - n_cell * e_iso) / n_cell
    return {
        "symbol": symbol,
        "e_isolated_atom_ev": e_iso,
        "lattice_a": a0,
        "cohesive_ev_per_atom": coh,
        "fcc_atoms": n_cell,
        "points": points,
    }


# ============================================================
# CLI report
# ============================================================

def _load_cfg(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    base = os.path.dirname(os.path.abspath(path))
    for key in ("results_dir", "output_dir"):
        if cfg.get(key) and not os.path.isabs(cfg[key]):
            cfg[key] = os.path.normpath(os.path.join(base, cfg[key]))
    return cfg


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Validate the MACE pipeline")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--element", default=None, help="system name (results/<system>)")
    ap.add_argument("--results-dir", default=None)
    ap.add_argument("--output-dir", default=None)
    ap.add_argument("--model", default=None, help="model .model to evaluate")
    ap.add_argument("--xyz", default=None,
                    help="extxyz to evaluate (default: <system>_valid.xyz, else _train.xyz)")
    ap.add_argument("--reference", default=None,
                    help="2017 data_json archive (default: results/data_json(1).tar.gz)")
    ap.add_argument("--no-reference", action="store_true")
    ap.add_argument("--bulk", action="store_true",
                    help="FCC bulk lattice/cohesive check (pure element, needs model)")
    ap.add_argument("--bulk-a0", type=float, default=None)
    ap.add_argument("--json-out", default=None)
    args = ap.parse_args(argv)

    cfg = _load_cfg(args.config)
    system = args.element or cfg.get("element") or "Cu"
    results_dir = os.path.abspath(args.results_dir or cfg.get("results_dir")
                                  or os.path.join(PROJECT_ROOT, "results"))
    output_dir = os.path.abspath(args.output_dir or cfg.get("output_dir")
                                 or os.path.join(PROJECT_ROOT, "mace_output"))
    frames = read_blocks(system, results_dir)
    report: dict = {"system": system}
    if not frames:
        print(f"[x] no frames with geometry/energy for {system} in {results_dir}")
        return 1
    system_info = selection.system_metadata(frames, system)
    report["composition"] = system_info["composition"]
    report["charge"] = system_info["charge"]
    report["formula_size"] = system_info["formula_size"]
    report["chain"] = dataset_stats(frames, system_info)

    print(f"=== {system}  composition={system_info['composition']} "
          f"formula_size={system_info['formula_size']} charge={system_info['charge']} ===")
    print(f"chain: {report['chain']['n_frames']} frames, sizes {report['chain']['sizes']}, "
          f"distinct fingerprints {report['chain']['distinct_fingerprints']}, "
          f"issues {report['chain']['issues']}")
    for n, d in report["chain"]["by_size"].items():
        print(f"  n={n}: {d['count']} frames, fingerprints {d['distinct_fingerprints']}, "
              f"sane {d['sane']}/{d['count']}, frag {d['fragmented']}, "
              f"close {d['too_close']}, comp_ok {d['composition_ok']}, "
              f"mult {d['multiplicity']}, dims {d['dims']}")

    # Model evaluation
    model_path = args.model
    if not model_path:
        candidate = os.path.join(output_dir, f"mace_{system}.model")
        if os.path.exists(candidate):
            model_path = candidate
    xyz_path = args.xyz
    if not xyz_path:
        for cand in (f"{system}_valid.xyz", f"{system}_train.xyz"):
            p = os.path.join(output_dir, cand)
            if os.path.exists(p):
                xyz_path = p
                break
    if model_path and xyz_path and os.path.exists(xyz_path):
        try:
            report["model"] = evaluate_model(model_path, xyz_path,
                                             device=cfg.get("device", "cpu"))
            o = report["model"]["overall"]
            print(f"model {os.path.basename(model_path)} on {os.path.basename(xyz_path)}: "
                  f"{report['model']['frames']} frames, "
                  f"RMSE E {o.get('rmse_e_mev_atom', float('nan')):.1f} meV/atom, "
                  f"RMSE F {o.get('rmse_f_mev_ang', float('nan')):.1f} meV/A")
            for n, s in report["model"]["by_size"].items():
                print(f"  n={n}: E {s.get('rmse_e_mev_atom', float('nan')):.1f} meV/atom, "
                      f"F {s.get('rmse_f_mev_ang', float('nan')):.1f} meV/A")
        except Exception as e:  # noqa: BLE001 - optional torch/mace section
            report["model"] = {"skipped": f"{type(e).__name__}: {e}"}
            print(f"  model evaluation skipped: {e}")
    else:
        report["model"] = {"skipped": "no model or extxyz"}
        print("  model evaluation skipped: no model or extxyz")

    # Reference archive comparison (elemental clusters only)
    if not args.no_reference:
        ref_path = args.reference or os.path.join(results_dir, "data_json(1).tar.gz")
        comp = system_info["composition"]
        if len(comp) == 1 and sum(comp.values()) == 1 and os.path.exists(ref_path):
            symbol = next(iter(comp))
            try:
                reference = reference_from_archive(
                    ref_path, symbol, cache_dir=os.path.join(output_dir, "reference"))
                cmp = compare_reference(frames, reference, system_info)
                report["reference"] = cmp
                print(f"reference {symbol}: sizes {cmp['sizes_compared']}; "
                      f"binding diff (our - ref best) "
                      f"{cmp['summary']['binding_diff_min']} .. "
                      f"{cmp['summary']['binding_diff_max']} eV/atom; "
                      f"mag match {cmp['summary']['mag_match']}/"
                      f"{cmp['summary']['mag_compared']}")
            except Exception as e:  # noqa: BLE001
                report["reference"] = {"skipped": f"{type(e).__name__}: {e}"}
                print(f"  reference comparison skipped: {e}")
        else:
            reason = ("compound system - archive holds elemental clusters only"
                      if len(comp) != 1 or sum(comp.values()) != 1
                      else "reference archive not found")
            report["reference"] = {"skipped": reason}
            print(f"  reference comparison skipped: {reason}")

    # Bulk comparison (optional)
    if args.bulk:
        comp = system_info["composition"]
        if (len(comp) == 1 and sum(comp.values()) == 1 and model_path
                and os.path.exists(model_path)):
            symbol = next(iter(comp))
            try:
                bulk_res = bulk_check(model_path, symbol,
                                      device=cfg.get("device", "cpu"),
                                      a_guess=args.bulk_a0)
                if symbol == "Cu":
                    bulk_res["benchmark"] = {
                        "PBE-D3BJ": {"a": 3.597, "cohesive_ev": -3.962},
                        "PBE": {"a": 3.651, "cohesive_ev": -3.44},
                        "source": "Yang et al., JCTC 2025, Table 1",
                    }
                report["bulk"] = bulk_res
                print(f"bulk {symbol}: a={bulk_res['lattice_a']:.3f} A, "
                      f"Ecoh={bulk_res['cohesive_ev_per_atom']:.3f} eV/atom")
            except Exception as e:  # noqa: BLE001
                report["bulk"] = {"skipped": f"{type(e).__name__}: {e}"}
                print(f"  bulk check skipped: {e}")
        else:
            report["bulk"] = {"skipped": "bulk needs a pure element and a model"}
            print("  bulk check skipped: needs a pure element and a model")

    if args.json_out:
        parent = os.path.dirname(os.path.abspath(args.json_out))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=1, default=str)
        print(f"JSON: {args.json_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
