#!/usr/bin/env python3
"""Unbiased, diversity-driven cluster search (no symmetry/template starts).

Every start is relaxed with BFGS to a tight fmax (default 0.015 eV/A). Then
optional global moves explore around it without changing the composition:
  * basin hopping: random rattle and/or isotropic scale, then BFGS;
  * minima hopping / MD annealing: Langevin NVT at 500-1500 K for 100-200
    steps, then BFGS quench;
  * exchange: continue from another already found isomer of the same size
    (combined with a rattle);
  * species swap (compounds only): exchange two atoms of different species,
    preserving composition/charge, then rattle and BFGS.
All distinct relaxed isomers are kept (consensus fingerprint, per element-pair
distances, NOVELTY_DELTA_ANG); the report still gets the lowest-energy sane
one. Parallelism: `workers > 1` with a picklable `calc_spec` (see
`make_calculator`), otherwise the passed ASE calculator is used serially.

No MACE/torch/ASE import at module import time (pure helpers are testable).
"""

import math
import os

import numpy as np

import selection

DEFAULTS = {
    "fmax": 0.015,
    "steps": 200,
    "global_moves": 1,
    "md_steps": 100,
    "md_temperature_min": 500.0,
    "md_temperature_max": 1500.0,
    "md_friction": 0.01,
    "rattle_sigma": 0.15,
    "scale_min": 0.94,
    "scale_max": 1.06,
    "species_swap_prob": 0.25,
    "exchange_prob": 0.25,
    "workers": 1,
    "seed": 42,
}

K_B_EV = 8.617333262e-5


def settings_with_defaults(settings: dict | None) -> dict:
    """Merge user settings over DEFAULTS."""
    out = dict(DEFAULTS)
    out.update(settings or {})
    return out


# ============================================================
# Calculators (for serial use / picklable parallel spec)
# ============================================================

def _make_shifted(base, e_iso_by_symbol: dict):
    """Formation-energy shift wrapper (same idea as run_mace)."""
    from ase.calculators.calculator import Calculator, all_changes

    class ShiftedEnergyCalculator(Calculator):
        implemented_properties = ["energy", "free_energy", "forces",
                                  "energies", "stress"]

        def __init__(self, inner, e_iso):
            super().__init__()
            self._base = inner
            self._e_iso = {str(k): float(v) for k, v in e_iso.items()}
            self.results = {}

        def calculate(self, atoms=None, properties=("energy",),
                      system_changes=all_changes):
            self._base.calculate(atoms, properties, system_changes)
            res = dict(self._base.results)
            syms = atoms.get_chemical_symbols()
            per = np.array([self._e_iso.get(s, 0.0) for s in syms],
                           dtype=float)
            shift = float(per.sum())
            if "energy" in res:
                res["energy"] = float(res["energy"]) - shift
            if "free_energy" in res:
                res["free_energy"] = float(res["free_energy"]) - shift
            if "energies" in res:
                res["energies"] = np.asarray(res["energies"], dtype=float) - per
            self.results = res

    return ShiftedEnergyCalculator(base, e_iso_by_symbol)


def make_calculator(spec: dict | None):
    """Build a fresh calculator from a picklable spec (for parallel workers).

    Supported specs:
      {"kind": "emt"}
      {"kind": "mace", "model_paths": path, "device": "cpu",
       "default_dtype": "float64", "shift_e_iso": {symbol: eV} (optional)}
    """
    spec = spec or {}
    kind = str(spec.get("kind") or "").lower()
    if kind == "emt":
        from ase.calculators.emt import EMT
        return EMT()
    if kind == "lj":
        from ase.calculators.lj import LennardJones
        return LennardJones(rmin=spec.get("rmin", 2.5),
                           epsilon=spec.get("epsilon", 0.1),
                           sigma=spec.get("sigma", 2.5))
    if kind == "mace":
        try:
            import torch
            want = int(os.environ.get("MACE_THREADS") or 2)
            if want > 0:
                torch.set_num_threads(min(want, os.cpu_count() or want))
        except Exception:  # noqa: BLE001
            pass
        from mace.calculators import MACECalculator
        base = MACECalculator(
            model_paths=spec["model_paths"],
            device=str(spec.get("device") or "cpu"),
            default_dtype=str(spec.get("default_dtype") or "float64"))
        shift = spec.get("shift_e_iso")
        if shift:
            return _make_shifted(base, shift)
        return base
    raise ValueError(f"unknown calculator spec kind {kind!r}")


# ============================================================
# Fingerprints and diversity
# ============================================================

def _fingerprint(positions, species, charge: int, multiplicity: int) -> dict:
    from dftnet.protocol import fingerprint
    return fingerprint.fingerprint_of(positions, species,
                                      int(charge), int(multiplicity))


def _same_fp(a: dict | None, b: dict | None, delta: float | None = None) -> bool:
    from dftnet.protocol import fingerprint
    return fingerprint.same_structure(a or {}, b or {}, delta)


def distinct_isomers(records: list[dict], delta: float | None = None) -> list[dict]:
    """Unique relaxed structures in ascending energy (consensus fingerprint)."""
    ordered = sorted((r for r in records
                      if r.get("ok") and r.get("energy") is not None
                      and math.isfinite(float(r["energy"]))),
                     key=lambda r: float(r["energy"]))
    out: list[dict] = []
    for rec in ordered:
        if any(_same_fp(rec.get("fingerprint"), other.get("fingerprint"),
                        delta) for other in out):
            continue
        out.append(rec)
    return out


# ============================================================
# One start's trajectory
# ============================================================

def _health(positions, species) -> dict:
    return selection.cluster_health(positions, species)


def _record(atoms, source: str, energy=None, fmax=None, nsteps=0,
            converged=True, error=None) -> dict:
    positions = [[float(x) for x in row] for row in atoms.get_positions()]
    species = [str(s) for s in atoms.get_chemical_symbols()]
    health = _health(positions, species)
    forces = None
    if energy is not None:
        try:
            forces = [[float(x) for x in row] for row in atoms.get_forces()]
        except Exception:  # noqa: BLE001
            forces = None
    return {
        "ok": error is None and energy is not None
              and math.isfinite(float(energy)),
        "error": str(error) if error else None,
        "source": source,
        "energy": (float(energy) if energy is not None
                   and math.isfinite(float(energy)) else None),
        "fmax": (float(fmax) if fmax is not None else None),
        "nsteps": int(nsteps),
        "converged": bool(converged),
        "positions": positions,
        "species": species,
        "forces": forces,
        "health": health,
        "sane": bool(health["sane"]),
        "geometry_issues": ([name for name, bad in
                             (("fragmented", health["fragmented"]),
                              ("atoms too close", health["too_close"]))
                             if bad]),
    }


def _bfgs_relax(atoms, calc, fmax: float, steps: int, source: str) -> dict:
    """BFGS relaxation with tight fmax; returns a record."""
    from ase.optimize import BFGS
    atoms = atoms.copy()
    atoms.calc = calc
    try:
        opt = BFGS(atoms, logfile=None)
        opt.run(fmax=float(fmax), steps=int(steps))
        energy = float(atoms.get_potential_energy())
        forces = np.asarray(atoms.get_forces(), dtype=float)
        fm = float(np.linalg.norm(forces, axis=1).max()) if len(forces) else 0.0
        return _record(atoms, source, energy=energy, fmax=fm,
                       nsteps=int(opt.nsteps), converged=bool(opt.converged()))
    except Exception as e:  # noqa: BLE001 - a bad rattle must not stop the search
        return _record(atoms, source, error=f"{type(e).__name__}: {e}")


def _rattle_and_scale(atoms, rng: np.random.Generator, cfg: dict):
    """Unbiased perturbation: Gaussian rattle and/or isotropic scale."""
    pos = np.asarray(atoms.get_positions(), dtype=float).copy()
    if cfg["rattle_sigma"] > 0 and rng.random() < 0.8:
        pos += rng.normal(0.0, float(cfg["rattle_sigma"]), size=pos.shape)
    if cfg["scale_min"] != 1.0 or cfg["scale_max"] != 1.0:
        if rng.random() < 0.5:
            center = pos.mean(axis=0)
            s = float(rng.uniform(float(cfg["scale_min"]),
                                  float(cfg["scale_max"])))
            pos = center + (pos - center) * s
    out = atoms.copy()
    out.set_positions(pos)
    return out


def _species_swap(atoms, rng: np.random.Generator):
    """Swap two atoms of different species: composition is preserved."""
    syms = atoms.get_chemical_symbols()
    diff = [(i, j) for i in range(len(syms)) for j in range(i + 1, len(syms))
            if syms[i] != syms[j]]
    if not diff:
        return None
    i, j = diff[int(rng.integers(0, len(diff)))]
    out = atoms.copy()
    syms = out.get_chemical_symbols()
    syms[i], syms[j] = syms[j], syms[i]
    out.set_chemical_symbols(syms)
    return out


def _md_anneal(atoms, calc, cfg: dict, rng: np.random.Generator) -> bool:
    """Langevin NVT at 500-1500 K for md_steps, then return (BFGS next)."""
    from ase import units
    from ase.md.langevin import Langevin
    from ase.md.velocitydistribution import MaxwellBoltzmannDistribution
    steps = int(cfg["md_steps"])
    if steps <= 0:
        return False
    t_lo = float(cfg["md_temperature_min"])
    t_hi = max(t_lo, float(cfg["md_temperature_max"]))
    temp = float(rng.uniform(t_lo, t_hi))
    try:
        atoms = atoms.copy()
        atoms.calc = calc
        MaxwellBoltzmannDistribution(atoms, temperature_K=temp, rng=rng)
        dyn = Langevin(atoms, timestep=0.5 * units.fs,
                       temperature_K=temp,
                       friction=float(cfg["md_friction"]), rng=rng,
                       fixcm=False)
        dyn.run(steps)
        final = atoms.get_positions()
        atoms0 = atoms.copy()
        # remove velocities so BFGS starts from static coordinates
        if "momenta" in atoms0.arrays:
            del atoms0.arrays["momenta"]
        atoms0.set_positions(final)
        return atoms0
    except Exception:  # noqa: BLE001 - MD is a move, fall back to rattle
        return False


def _search_one(symbols, positions, calc, cfg: dict, seed: int,
                charge: int, multiplicity: int) -> list[dict]:
    """Relax one start and apply `global_moves` diverse moves."""
    from ase import Atoms

    rng = np.random.default_rng(int(seed) & 0xFFFFFFFF)
    base = Atoms(symbols=list(symbols), positions=np.asarray(positions,
                                                              dtype=float))
    records: list[dict] = []
    cur = _bfgs_relax(base, calc, cfg["fmax"], cfg["steps"], "start")
    records.append(cur)
    moves = max(0, int(cfg.get("global_moves", 0)))
    for move_i in range(moves):
        # Exchange: sometimes continue from another already found isomer.
        start_from = cur
        if len(records) > 1 and rng.random() < float(cfg["exchange_prob"]):
            ok_recs = [r for r in records if r.get("ok")]
            if ok_recs:
                start_from = ok_recs[int(rng.integers(0, len(ok_recs)))]
        if not start_from.get("ok"):
            start_from = cur if cur.get("ok") else records[0]
        if not start_from.get("ok"):
            break
        # A fresh Atoms copy of the chosen state.
        state = base.copy()
        state.set_positions(np.asarray(start_from["positions"], dtype=float))
        positions0 = np.asarray(start_from["positions"], dtype=float)
        species_now = list(start_from["species"])
        state.set_chemical_symbols(species_now)
        source = "move"
        # Compound move: exchange two species labels (composition preserved).
        if (len(set(species_now)) > 1
                and rng.random() < float(cfg["species_swap_prob"])):
            swapped = _species_swap(state, rng)
            if swapped is not None:
                state = swapped
                source = "species_swap"
                state = _rattle_and_scale(state, rng, cfg)
                rec = _bfgs_relax(state, calc, cfg["fmax"], cfg["steps"],
                                  source)
                records.append(rec)
                if rec.get("ok"):
                    cur = _accept_move(cur, rec, rng, cfg)
                continue
        # Decide MD annealing vs basin-hopping rattle/scale.
        proposed = None
        if int(cfg["md_steps"]) > 0 and rng.random() < 0.5:
            md_atoms = _md_anneal(state, calc, cfg, rng)
            if md_atoms is not False:
                proposed = md_atoms
                source = "md_anneal"
        if proposed is None:
            proposed = _rattle_and_scale(state, rng, cfg)
            source = "rattle" if source == "move" else source
        rec = _bfgs_relax(proposed, calc, cfg["fmax"], cfg["steps"], source)
        records.append(rec)
        if rec.get("ok"):
            cur = _accept_move(cur, rec, rng, cfg)
    return records


def _accept_move(cur: dict, rec: dict, rng: np.random.Generator,
                 cfg: dict) -> dict:
    """Metropolis-like walk between the two relaxed minima (same size)."""
    if not cur.get("ok") or not rec.get("ok"):
        return cur
    de = float(rec["energy"]) - float(cur["energy"])
    if de <= 0.0:
        return rec
    temp = float(rng.uniform(float(cfg["md_temperature_min"]),
                             float(cfg["md_temperature_max"])))
    try:
        p = math.exp(-min(50.0, de / (K_B_EV * max(1.0, temp))))
    except OverflowError:
        p = 0.0
    return rec if rng.random() < p else cur


# ============================================================
# DataFrame-style output and grouping
# ============================================================

def _write_records(path: str, records: list[dict], append: bool,
                   multiplicity: int | None = None) -> None:
    from ase import Atoms
    from ase.io import write
    for rec in records:
        at = Atoms(symbols=list(rec["species"]),
                   positions=np.asarray(rec["positions"], dtype=float))
        at.info["energy"] = float(rec["energy"])
        at.info["free_energy"] = float(rec["energy"])
        if multiplicity:
            at.info["multiplicity"] = int(multiplicity)
        if rec.get("forces"):
            at.arrays["forces"] = np.asarray(rec["forces"], dtype=float)
        write(path, at, append=append, format="extxyz")


def _finalize_size(n: int, records: list[dict], out_base: str,
                   logfile_base: str | None, charge: int,
                   multiplicity: int, log, n_starts: int | None = None) -> dict:
    """Pick best sane minimum, write outputs, build the summary result row."""
    ok = [r for r in records if r.get("ok")]
    for r in ok:
        r["fingerprint"] = _fingerprint(r["positions"], r["species"],
                                        charge, multiplicity)
    isomers = distinct_isomers(ok)
    sane = [r for r in ok if r.get("sane")]
    pool = sane if sane else ok
    if not pool:
        raise RuntimeError(f"no converged structure for n={n}")
    best = min(pool, key=lambda r: float(r["energy"]))
    positions = np.asarray(best["positions"], dtype=float)
    d = float("nan")
    if len(positions) > 1:
        delta = positions[:, None, :] - positions[None, :, :]
        dmat = np.linalg.norm(delta, axis=2)
        np.fill_diagonal(dmat, np.inf)
        d = float(dmat.min())
    out_n = f"{os.path.splitext(out_base)[0]}_n{n}.xyz"
    _write_records(out_n, [best], append=False, multiplicity=multiplicity)
    # all optimized candidates and all distinct isomers
    all_opt = f"{os.path.splitext(out_base)[0]}_all_optimized.xyz"
    _write_records(all_opt, ok, append=True, multiplicity=multiplicity)
    iso_path = f"{os.path.splitext(out_base)[0]}_isomers.xyz"
    _write_records(iso_path, isomers, append=True, multiplicity=multiplicity)
    n_iso = f"{os.path.splitext(out_base)[0]}_n{n}_isomers.xyz"
    _write_records(n_iso, isomers, append=False, multiplicity=multiplicity)
    # second gap among distinct sane (or all) isomers
    iso_sane = [r for r in isomers if r.get("sane")]
    iso_pool = iso_sane if iso_sane else isomers
    second_gap = (float(iso_pool[1]["energy"]) - float(iso_pool[0]["energy"])
                  if len(iso_pool) > 1 else None)
    log(f"  n={n}: best E={best['energy']:.6f} eV, "
        f"distinct isomers={len(isomers)}, "
        f"sane={len(sane)}/{len(ok)}")
    return {
        "energy": float(best["energy"]),
        "distance": d,
        "fmax": float(best.get("fmax") or 0.0),
        "nsteps": int(best.get("nsteps") or 0),
        "best_global_index": 0,
        "best_local_index": 0,
        "n_structures_in_group": int(n_starts if n_starts is not None
                                    else len(ok)),
        "output_file": out_n,
        "geometry": best["positions"],
        "species": best["species"],
        "distinct": len(isomers),
        "second_gap_ev": second_gap,
        "converged": bool(best.get("converged", True)),
        "geometry_issues": list(best.get("geometry_issues") or []),
        "sane": bool(best.get("sane", True)),
        "isomers_file": n_iso,
        "isomers_file_all": iso_path,
        "all_optimized_file": all_opt,
        "n_relaxed": len(ok),
        "isomers": [{"energy": float(r["energy"]),
                     "sane": bool(r.get("sane", True)),
                     "geometry_issues": list(r.get("geometry_issues") or []),
                     "source": r.get("source")}
                    for r in isomers],
    }


# ============================================================
# Public search entry point
# ============================================================

def run_search(calc, xyz_path: str, output_xyz: str,
               logfile: str | None = None, *, settings: dict | None = None,
               charge: int = 0,
               multiplicity_by_size: dict | None = None,
               calc_spec: dict | None = None,
               log=print, on_size=None, pause=None) -> dict:
    """Relax all starts in xyz_path and return results by atom count.

    Starts are relaxed to a tight fmax; global moves (rattle/scale, MO/MD
    annealing, exchange, species swap) explore around each start and keep all
    distinct isomers. output_xyz is the base of the per-size `_n<N>.xyz` files.
    `on_size(n, row)` is called after each finished size so the pipeline can
    checkpoint its result before starting the next size. `pause()` (if given)
    is called before each size and may block while the operator paused the
    pipeline from the panel.
    """
    from ase.io import read
    starts = read(xyz_path, index=":")
    if not starts:
        return {}
    cfg = settings_with_defaults(settings)
    multi = {int(k): int(v) for k, v in (multiplicity_by_size or {}).items()}
    by_n: dict[int, list] = {}
    for i, at in enumerate(starts):
        by_n.setdefault(len(at), []).append((i, at))
    workers = max(1, int(cfg.get("workers", 1) or 1))
    use_pool = workers > 1 and calc_spec is not None
    if calc is None and calc_spec is not None:
        calc = make_calculator(calc_spec)
    results: dict[int, dict] = {}
    if use_pool:
        import multiprocessing as mp
        try:
            ctx = mp.get_context("fork")
        except ValueError:  # non-POSIX
            ctx = mp.get_context("spawn")
        with ctx.Pool(processes=workers, initializer=_init_worker,
                      initargs=(calc_spec,)) as pool:
            for n in sorted(by_n):
                if pause is not None:
                    pause()
                tasks = []
                for local_i, (_, at) in enumerate(by_n[n]):
                    seed = int(cfg["seed"]) + 17 * n + local_i
                    tasks.append({
                        "symbols": at.get_chemical_symbols(),
                        "positions": at.get_positions().tolist(),
                        "settings": cfg, "seed": seed, "charge": int(charge),
                        "multiplicity": int(multi.get(n, 0) or 0),
                    })
                records = []
                for part in pool.map(_worker_search, tasks):
                    records.extend(part)
                results[n] = _finalize_size(n, records, output_xyz, logfile,
                                            int(charge),
                                            int(multi.get(n, 0) or 0), log,
                                            n_starts=len(by_n[n]))
                if on_size is not None:
                    on_size(int(n), results[n])
    else:
        for n in sorted(by_n):
            if pause is not None:
                pause()
            records = []
            for local_i, (_, at) in enumerate(by_n[n]):
                seed = int(cfg["seed"]) + 17 * n + local_i
                recs = _search_one(at.get_chemical_symbols(),
                                   at.get_positions(),
                                   calc, cfg, seed, int(charge),
                                   int(multi.get(n, 0) or 0))
                records.extend(recs)
            results[n] = _finalize_size(n, records, output_xyz, logfile,
                                        int(charge),
                                        int(multi.get(n, 0) or 0), log,
                                        n_starts=len(by_n[n]))
            if on_size is not None:
                on_size(int(n), results[n])
    return results


_WORKER_CALC = None


def _init_worker(calc_spec: dict) -> None:
    global _WORKER_CALC
    _WORKER_CALC = make_calculator(calc_spec)


def _worker_search(task: dict) -> list[dict]:
    """Top-level task for the multiprocessing pool."""
    cfg = settings_with_defaults(task.get("settings"))
    return _search_one(task["symbols"], task["positions"], _WORKER_CALC, cfg,
                       int(task["seed"]), int(task.get("charge", 0)),
                       int(task.get("multiplicity", 0)))


# Backwards-compatible simple entry point for callers that just want BFGS
# (tests and old scripts): settings with global_moves=0 is exactly BFGS.
def run_bfgs_only(calc, xyz_path: str, output_xyz: str,
                  *, fmax: float = 0.015, steps: int = 200,
                  charge: int = 0,
                  multiplicity_by_size: dict | None = None,
                  log=print) -> dict:
    """Relax starts with BFGS only (no global moves)."""
    return run_search(calc, xyz_path, output_xyz,
                      settings={"global_moves": 0, "fmax": fmax,
                                "steps": steps},
                      charge=charge, multiplicity_by_size=multiplicity_by_size,
                      log=log)
