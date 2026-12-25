#!/usr/bin/env python3
"""Final CP2K single point on already relaxed MACE minima (best per size).

Why this exists: `run_mace.py` runs the final CP2K step only inside a live
pipeline checkpoint. When the relaxed minima already exist (`<element>_best_n*.xyz`)
and the checkpoint is gone, this helper recomputes the same final electronic
structure from those files: the consensus CP2K profile (PBE-D3(BJ), the chain
basis/potential, OT, deterministic gap pass) on each minimum, cached as
`<output_dir>/dft_final/<element>/final_n<n>.json`.

Usage (inside the container):

    python3 mace_pipeline/final_dft_minima.py --element Cu --sizes 2-7
    python3 mace_pipeline/final_dft_minima.py --element Cu --sizes 3,4,5 --timeout 7200

The result keeps the QCD-compatible sign: `formation_per_atom_ev` is
(E_cluster - sum E_atoms)/n (negative for a bound cluster); a positive binding
energy per atom is its negation.
"""

import argparse
import glob
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)
SRC = os.path.join(PROJECT_ROOT, "src")
sys.path.insert(0, SRC)
sys.path.insert(0, HERE)

import final_dft as final_dft_mod  # noqa: E402


def parse_sizes(text: str) -> list[int]:
    """'2-7' or '2,3,4' -> sorted unique positive integers."""
    out: list[int] = []
    for part in str(text or "").replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return sorted({n for n in out if n > 0})


def read_minimum(path: str):
    """Coordinates and species of the first frame of an extxyz file."""
    from ase.io import read
    atoms = read(path, index=0)
    return atoms.get_positions().tolist(), [str(s) for s in atoms.get_chemical_symbols()]


def chain_frames(results_dir: str, element: str) -> list[dict]:
    """Chain frames (geometry + multiplicity) for the per-size spin state."""
    rows = []
    for path in glob.glob(os.path.join(results_dir, element, "frames", "*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            rows.append(d)
        except (OSError, ValueError):
            continue
    return rows


def iso_map_from_chain(results_dir: str, element: str) -> dict:
    """Isolated-atom reference energies recorded by the chain DFT blocks."""
    out: dict = {}
    blocks = sorted(glob.glob(os.path.join(results_dir, element, "blocks", "*.zip")))
    import zipfile
    for path in blocks:
        try:
            with zipfile.ZipFile(path) as z:
                dft = json.loads(z.read("dft.json"))
        except (OSError, KeyError, ValueError, zipfile.BadZipFile):
            continue
        per = dft.get("e_isolated_atom_map")
        if isinstance(per, dict) and per:
            for k, v in per.items():
                out.setdefault(str(k), float(v))
        elif dft.get("e_isolated_atom_ev") is not None:
            out.setdefault(str(element), float(dft["e_isolated_atom_ev"]))
        if out:
            break
    return out


def main(argv=None) -> int:
    """Run the final CP2K step on the MACE minima of the requested sizes."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--element", default="Cu")
    ap.add_argument("--output-dir", default=os.path.join(PROJECT_ROOT, "mace_output"))
    ap.add_argument("--results-dir", default=os.path.join(PROJECT_ROOT, "results"))
    ap.add_argument("--sizes", default="2-7")
    ap.add_argument("--timeout", type=int, default=7200)
    ap.add_argument("--force", action="store_true",
                    help="recompute even when a cached result exists")
    ap.add_argument("--ot-minimizer", default=None,
                    help="retry override: e.g. CG, DIIS")
    ap.add_argument("--ot-preconditioner", default=None,
                    help="retry override: e.g. FULL_ALL, FULL_SINGLE_INVERSE")
    ap.add_argument("--max-scf", type=int, default=None,
                    help="retry override: numeric MAX_SCF")
    ap.add_argument("--restart-wfn", default=None,
                    help="retry: continue from this CP2K restart wavefunction")
    args = ap.parse_args(argv)
    overrides = {}
    if args.ot_minimizer:
        overrides["ot_minimizer"] = str(args.ot_minimizer)
    if args.ot_preconditioner:
        overrides["ot_preconditioner"] = str(args.ot_preconditioner)
    if args.max_scf:
        overrides["max_scf"] = int(args.max_scf)

    element = str(args.element)
    sizes = parse_sizes(args.sizes)
    out_dir = os.path.join(args.output_dir, "dft_final", element.replace(os.sep, "_"))
    os.makedirs(out_dir, exist_ok=True)
    frames = chain_frames(args.results_dir, element)
    iso_map = iso_map_from_chain(args.results_dir, element)
    print(f"element={element} sizes={sizes} out={out_dir} iso_map={iso_map}")

    summary = {}
    summary_path = os.path.join(out_dir, "final_summary.json")
    if os.path.exists(summary_path):
        try:
            with open(summary_path, encoding="utf-8") as f:
                summary = json.load(f)
        except (OSError, ValueError):
            summary = {}

    for n in sizes:
        xyz = os.path.join(args.output_dir, f"{element}_best_n{n}.xyz")
        if not os.path.exists(xyz):
            print(f"n={n}: missing {xyz}, skip")
            continue
        try:
            coords, species = read_minimum(xyz)
        except Exception as e:  # noqa: BLE001 - one bad file must not stop the batch
            print(f"n={n}: cannot read {xyz}: {e}")
            continue
        if len(species) != int(n):
            print(f"n={n}: {xyz} has {len(species)} atoms, skip")
            continue
        frames_n = [fr for fr in frames
                    if len(fr.get("geometry") or []) == len(species)]
        mult = final_dft_mod.size_multiplicity(
            species, frames_n, charge=0)
        print(f"\n=== n={n} mult={mult} species={set(species)} ===", flush=True)
        t0 = time.time()
        data = final_dft_mod.compute_final_dft(
            coords, species, mult, element, out_dir,
            max_atoms=max(1, int(n)), timeout_sec=int(args.timeout),
            iso_map=iso_map, charge=0,
            force_recompute=bool(args.force or args.restart_wfn),
            overrides=(overrides or None), restart_wfn=args.restart_wfn)
        if data is None:
            print(f"n={n}: skipped (above max_atoms)")
            continue
        data = dict(data)
        data["source_xyz"] = os.path.abspath(xyz)
        summary[str(n)] = data
        with open(summary_path, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=1, sort_keys=True)
        dt = time.time() - t0
        print(f"n={n}: ok={data.get('ok')} E={data.get('energy_ev')} "
              f"Eform/atom={data.get('formation_per_atom_ev')} "
              f"gap={data.get('gap')} mag={data.get('mag')} dt={dt:.1f}s",
              flush=True)

    print("\nSummary:")
    for n, d in sorted(summary.items(), key=lambda kv: int(kv[0])):
        print(f"  n={n}: ok={d.get('ok')} Eform/atom={d.get('formation_per_atom_ev')} "
              f"gap={d.get('gap')} mag={d.get('mag')} mult={d.get('multiplicity')}")
    print(f"written {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
