#!/usr/bin/env python3
"""
Find the BEST FOUND minimum for each cluster size.

Walks all structures in xyz_path, groups them by atom count, relaxes each with
BFGS and picks the structure with the lowest energy for every n_atoms.

Can be used as:
  - a standalone script: python find_minimum.py
  - a module: from find_minimum import run_find_minimum
"""

import os
import numpy as np
from ase.io import read, write

import selection
from ase.optimize import BFGS
from mace.calculators import MACECalculator


def run_find_minimum(
    calc: MACECalculator,
    xyz_path: str,
    output_xyz: str,
    logfile: str,
    fmax: float = 0.01,
    steps: int = 100,
):
    """
    Relax every structure in xyz_path, group by atom count, and pick the
    lowest-energy structure of each group. This is the best of the starts,
    not a proven global minimum: BFGS proves only local stationarity.

    Saves:
      - <output_xyz without .xyz>_n<N>.xyz for each group of N atoms
      - logfile (BFGS log of the best structure of each size)
      - <output_xyz without .xyz>_all_optimized.xyz (all optimized)

    Returns {n_atoms: {energy, distance, fmax, nsteps, best_index}}.
    """
    all_atoms = read(xyz_path, index=":")
    n_structs = len(all_atoms)
    print(f"Loaded {n_structs} structures from {xyz_path}")

    # Group indices by atom count
    groups = {}
    for i, atoms in enumerate(all_atoms):
        n = len(atoms)
        groups.setdefault(n, []).append(i)

    print(f"Groups by atom count: {sorted(groups.keys())}")

    base, ext = os.path.splitext(output_xyz)
    all_opt_path = f"{base}_all_optimized{ext}"

    results = {}

    for n_atoms, indices in sorted(groups.items()):
        print("\n" + "=" * 50)
        print(f"PROCESSING CLUSTERS WITH n_atoms = {n_atoms} "
              f"({len(indices)} structures)")
        print("=" * 50)

        best_energy = None
        best_atoms = None
        best_idx = None
        best_nsteps = None
        best_local_idx = None
        best_converged = False
        best_health = None
        # A sane minimum (one connected cluster, no unphysical short bonds)
        # beats a lower-energy fragmented/collapsed state: MACE extrapolation
        # otherwise reports separate atoms as the "best cluster".
        sane_energy = None
        finals = []          # (energy, positions) of every relaxed start
        sane_finals = []     # only the physically sane (connected) minima

        for local_i, global_i in enumerate(indices):
            atoms = all_atoms[global_i].copy()
            atoms.calc = calc

            initial_energy = atoms.get_potential_energy()

            log_i = f"{os.path.splitext(logfile)[0]}_n{n_atoms}_struct{local_i:03d}.log"
            opt = BFGS(atoms, logfile=log_i)
            opt.run(fmax=fmax, steps=steps)
            converged = bool(opt.converged())

            final_energy = atoms.get_potential_energy()
            forces = atoms.get_forces()
            final_fmax = np.linalg.norm(forces, axis=1).max()

            print(
                f"  [n={n_atoms}, {local_i+1}/{len(indices)}] "
                f"E_initial = {initial_energy:.6f} → E_final = {final_energy:.6f} eV, "
                f"fmax = {final_fmax:.4f} eV/Å, steps = {opt.nsteps}"
            )

            write(all_opt_path, atoms, append=True)
            finals.append((float(final_energy), atoms.get_positions()))

            species = atoms.get_chemical_symbols()
            health = selection.cluster_health(atoms.get_positions(), species)
            sane = bool(health["sane"])
            if sane:
                sane_finals.append((float(final_energy), atoms.get_positions()))
            # Pick the lowest-energy sane structure; if every start fell into
            # a broken geometry, keep the lowest overall (flagged in results).
            take = False
            if sane:
                if sane_energy is None or final_energy < sane_energy:
                    sane_energy = final_energy
                    take = True
            elif sane_energy is None and (best_energy is None
                                          or final_energy < best_energy):
                take = True
            if take:
                best_energy = final_energy
                best_atoms = atoms.copy()
                best_atoms.calc = calc
                best_idx = global_i
                best_local_idx = local_i
                best_nsteps = opt.nsteps
                best_converged = converged
                best_health = health

        # How many DIFFERENT minima were found: different starts often fall
        # into the same basin, so "10 structures" in the report can be one
        # minimum. Fragmented/collapsed starts are not cluster minima, so they
        # are counted only when no sane minimum was found at all.
        distinct = selection.distinct_minima(sane_finals or finals)
        second_gap = (distinct[1][0] - distinct[0][0]) if len(distinct) > 1 else None

        # Save the best structure for this n_atoms. Force the calculator to
        # evaluate THIS geometry before writing: ASE's extxyz writer copies
        # calc.results as they are, and the shared calculator still holds the
        # results of the last start - the stored energy/forces then belonged
        # to another structure.
        out_n = f"{base}_n{n_atoms}{ext}"
        best_atoms.calc = calc
        best_energy = float(best_atoms.get_potential_energy())
        best_forces = best_atoms.get_forces()
        write(out_n, best_atoms)

        # Rename the BFGS log of the best structure for this n_atoms
        best_log_src = f"{os.path.splitext(logfile)[0]}_n{n_atoms}_struct{best_local_idx:03d}.log"
        best_log_dst = f"{os.path.splitext(logfile)[0]}_n{n_atoms}.log"
        if os.path.exists(best_log_src):
            os.replace(best_log_src, best_log_dst)

        # Closest atom pair: the only distance for a dimer, the shortest bond
        # for a cluster (diagnoses whether the geometry collapsed).
        positions = np.asarray(best_atoms.get_positions(), dtype=float)
        if len(positions) > 1:
            delta = positions[:, None, :] - positions[None, :, :]
            dmat = np.linalg.norm(delta, axis=2)
            np.fill_diagonal(dmat, np.inf)
            d = float(dmat.min())
        else:
            d = float("nan")

        results[n_atoms] = {
            "energy": best_energy,
            "distance": d,
            "fmax": float(np.linalg.norm(best_forces, axis=1).max()),
            "nsteps": best_nsteps,
            "best_global_index": best_idx,
            "best_local_index": best_local_idx,
            "n_structures_in_group": len(indices),
            "output_file": out_n,
            "geometry": positions.tolist(),
            "species": list(best_atoms.get_chemical_symbols()),
            # how many DIFFERENT minima the starts reached, and the gap to the
            # next one (None - only one minimum was found at this size)
            "distinct": len(distinct),
            "second_gap_ev": second_gap,
            # False: BFGS hit the step limit - the "minimum" is not relaxed
            "converged": best_converged,
            # fragmentation / short-contact flags of the selected structure
            "geometry_issues": ([name for name, bad in
                                 (("fragmented", (best_health or {}).get("fragmented")),
                                  ("atoms too close", (best_health or {}).get("too_close")))
                                 if bad]),
            "sane": bool((best_health or {}).get("sane", True)),
        }

        print(f"\n  BEST OF THE STARTS for n={n_atoms}"
              + ("" if best_converged else " (BFGS not converged!)") + ":")
        print(f"    Best structure: {best_local_idx+1} of {len(indices)}")
        print(f"    Energy: {best_energy:.6f} eV")
        if n_atoms == 2:
            print(f"    Atom distance: {d:.4f} Å")
        print(f"    Max force: {results[n_atoms]['fmax']:.6f} eV/Å")
        print(f"    Distinct minima found: {len(distinct)} of {len(indices)} starts"
              + (f", gap to next {second_gap * 1000:.1f} meV"
                 if second_gap is not None else ""))
        print(f"    Saved to: {out_n}")

    print("\n" + "=" * 50)
    print("SUMMARY: BEST FOUND MINIMA BY SIZE")
    print("=" * 50)
    for n_atoms in sorted(results.keys()):
        r = results[n_atoms]
        print(f"  n={n_atoms}: E = {r['energy']:.6f} eV, "
              f"fmax = {r['fmax']:.4f} eV/Å, "
              f"minima {r.get('distinct', '?')} of {r['n_structures_in_group']} "
              f"starts → {r['output_file']}")

    print(f"\nAll optimized structures: {all_opt_path}")
    print(f"BFGS logs: {os.path.splitext(logfile)[0]}_n<N>.log")

    return results


# ---------- STANDALONE SCRIPT ENTRY POINT ----------
if __name__ == "__main__":
    model_path = os.environ.get("MACE_MODEL_PATH")
    xyz_path = os.environ.get("MACE_TRAIN_XYZ")
    output_xyz = os.environ.get("MACE_OUTPUT_XYZ")
    logfile = os.environ.get("MACE_OPT_LOG")

    if not all([model_path, xyz_path, output_xyz, logfile]):
        raise SystemExit(
            "For a manual run set the environment variables: "
            "MACE_MODEL_PATH, MACE_TRAIN_XYZ, MACE_OUTPUT_XYZ, MACE_OPT_LOG"
        )

    calc = MACECalculator(
        model_path=model_path,
        device="cpu",
        default_dtype="float32",
    )
    run_find_minimum(calc=calc, xyz_path=xyz_path, output_xyz=output_xyz, logfile=logfile)
