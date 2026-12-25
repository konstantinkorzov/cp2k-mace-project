#!/usr/bin/env python3
"""CP2K single point on a MACE minimum: the final electronic structure.

MACE predicts energy and forces only. A HOMO-LUMO gap and a magnetic moment
need a DFT calculation, and the honest geometry for that calculation is the
RELAXED cluster MACE produced (not a random chain frame of the same size).
This module runs the network's consensus CP2K profile (same basis, potential,
cutoff, D3(BJ), OT, deterministic gap diagonalization pass) on the final
geometry, caches the result by geometry hash and returns the electronic
properties. Sizes above max_atoms are skipped: a 600 Ry Quickstep run plus the
diagonalization pass is not affordable for large nanoparticles.
"""

import hashlib
import json
import os
import shutil
import time
from collections import Counter

import numpy as np

DEFAULT_MAX_ATOMS = 12
DEFAULT_TIMEOUT_SEC = 7200


def geometry_hash(coords) -> str:
    """Hash of the geometry (1e-4 A) - the cache key of one final DFT run."""
    payload = [[round(float(x), 4) for x in row] for row in coords]
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def size_multiplicity(species, frames=None, charge: int = 0) -> int:
    """Spin multiplicity of one size: the chain's majority, else the consensus rule.

    `frames` are the chain frames (with 'multiplicity'); when the size has DFT
    data, use the most common value (the same choice training made). For an
    extrapolated size without frames fall back to the consensus electron-count
    rule of protocol/spin.py (with the system charge, any composition).
    """
    counts = Counter()
    for fr in (frames or []):
        geom = fr.get("geometry") or []
        mult = fr.get("multiplicity")
        if len(geom) == len(species) and mult is not None:
            counts[int(mult)] += 1
    if counts:
        return max(counts, key=lambda k: (counts[k], -k))
    try:
        from dftnet.core.elements import chemistry_for, get_potential
        from dftnet.protocol import consensus
        from dftnet.worker.cp2k_input import valence_electrons
        comp = dict(Counter(str(s) for s in species))
        chemistry = chemistry_for(comp)
        n_val = sum(valence_electrons(get_potential(s)) * c
                    for s, c in comp.items())
        return int(consensus.multiplicity_for(
            len(species), n_valence=n_val,
            formula_size=sum(comp.values()), charge=int(charge), multiplicity=0,
            composition=comp, chemistry=chemistry))
    except Exception:  # noqa: BLE001 - parity is better than no spin state
        return 2 if len(species) % 2 else 1


def worker_cfg(element: str, species, multiplicity: int, out_dir: str,
               timeout_sec: int = DEFAULT_TIMEOUT_SEC,
               charge: int = 0) -> dict:
    """CP2K configuration of the consensus profile for a standalone run."""
    from dftnet.core.elements import get_potential
    from dftnet.protocol import consensus
    from dftnet.worker import cp2k_input
    cfg = dict(consensus.CP2K_PROFILE)
    cfg.update(cp2k_input.CP2K_PARAMS)
    cfg.update({
        "element": str(element),
        "potential": get_potential(str(element)),
        "species": [str(s) for s in species],
        "charge": int(charge),
        "multiplicity": int(multiplicity),
        "output_dir": out_dir,
        "cp2k_cmd": os.environ.get("CP2K_CMD") or "cp2k",
        "mpi_ranks": 1,
        "omp_threads": 0,
        "print_level": "LOW",
        "cp2k_timeout_sec": int(timeout_sec),
        "verbose_cp2k": False,
        "progress": lambda _text: None,
        "cleanup_cubes": True,
        "save_wfn": True,
        "hartree_to_ev": consensus.HARTREE_TO_EV,
        "hartree_bohr_to_ev_ang": consensus.HARTREE_BOHR_TO_EV_ANG,
    })
    return cfg


def _atomic_json(path: str, data: dict) -> None:
    """Atomic cache write: a killed run leaves either the old or the new JSON."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    os.replace(tmp, path)


def _gap_pass(coords, worker_cfg_: dict, wfn_path: str, out_dir: str,
              n: int, timeout_sec: int, log) -> dict:
    """Deterministic diagonalization from the converged state: gap and spectrum."""
    from dftnet.protocol import consensus
    from dftnet.worker import cp2k_input
    from dftnet.worker.cp2k_run import run_cp2k_with_live_log
    from dftnet.worker.observables import parse_eigenvalues

    project = f"mace_n{n}_gap"
    gap_wfn = os.path.join(out_dir, f"{project}-RESTART.wfn")
    shutil.copyfile(wfn_path, gap_wfn)
    inp = os.path.join(out_dir, f"{project}.inp")
    out = os.path.join(out_dir, f"{project}.out")
    text = cp2k_input.render_cp2k_input(
        project, coords, worker_cfg_,
        run_type="ENERGY", scf_guess="RESTART",
        wfn_restart_file=os.path.basename(gap_wfn),
        gap_diagonalization=True)
    with open(inp, "w", encoding="utf-8") as f:
        f.write(text)
    cfg = dict(worker_cfg_)
    cfg["progress"] = lambda _text: None
    kill: dict = {}
    _is_error, rc = run_cp2k_with_live_log(
        inp, out, int(timeout_sec), out_dir, cfg, kill_info=kill)
    if rc != 0:
        why = f"gap pass failed (rc={rc}" + (
            ", timeout" if kill.get("timeout") else "") + ")"
        log(f"  ! final {why}")
        return {"_error": why}
    spec = parse_eigenvalues(out, consensus.HARTREE_TO_EV) or {}
    if not spec:
        return {"_error": "gap pass produced no eigenvalues"}
    return spec


def compute_final_dft(coords, species, multiplicity: int, element: str,
                      out_dir: str, *, max_atoms: int = DEFAULT_MAX_ATOMS,
                      timeout_sec: int = DEFAULT_TIMEOUT_SEC,
                      iso_map: dict | None = None, charge: int = 0,
                      log=print, force_recompute: bool = False,
                      overrides: dict | None = None,
                      restart_wfn: str | None = None) -> dict | None:
    """CP2K single point + gap pass on one relaxed geometry (cached).

    Returns None when n > max_atoms. Otherwise a dict with ok, energy_ev,
    formation_per_atom_ev (when iso_map has every species), gap, gap_alpha_ev,
    gap_beta_ev, mag, mulliken_total_spin, s2 and the run metadata. Works for
    any composition/charge (species list from the system, not a Cu-only path).

    force_recompute / overrides / restart_wfn are the retry path of a failed
    SCF (a different OT minimizer or preconditioner, continuation from the
    produced .wfn); the normal pipeline call leaves them at their defaults.
    """
    n = len(coords)
    if n > int(max_atoms):
        return None
    os.makedirs(out_dir, exist_ok=True)
    ghash = geometry_hash(coords)
    cache_path = os.path.join(out_dir, f"final_n{n}.json")
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            cached = json.load(f)
        if (not force_recompute and not restart_wfn
                and cached.get("hash") == ghash and cached.get("ok")
                and cached.get("species") == [str(s) for s in species]
                and int(cached.get("multiplicity") or 0) == int(multiplicity)
                and int(cached.get("charge") or 0) == int(charge)):
            log(f"  final CP2K n={n}: taken from cache ({ghash})")
            return cached
    except (OSError, ValueError):
        pass

    from dftnet.worker import cp2k as cp2k_worker

    element = str(species[0]) if species else str(element)
    cfg = worker_cfg(element, species, multiplicity, out_dir, timeout_sec,
                     charge=charge)
    if overrides:
        cfg.update(overrides)
    log(f"  final CP2K n={n}: single point on the MACE minimum "
        f"(mult={multiplicity}, charge={int(charge)}, "
        f"profile {cfg['cutoff']} Ry)...")
    t0 = time.time()
    res = cp2k_worker.run_dft_for_single_structure(
        coords, n, 3, f"mace_n{n}", cfg,
        force_recompute=bool(force_recompute or restart_wfn),
        save_wfn=True, restart_wfn=restart_wfn)
    if res.get("error"):
        rc = res.get("rc")
        why = [f"rc={rc}"] if rc is not None else []
        if res.get("timeout"):
            why.append("timeout")
        if res.get("diverged"):
            why.append("SCF diverged")
        if res.get("cancelled"):
            why.append("cancelled")
        if not why:
            why.append("CP2K did not converge")
        data = {"ok": False, "n": n, "hash": ghash,
                "geometry": [[float(x) for x in row] for row in coords],
                "species": [str(s) for s in species],
                "error": "final CP2K failed (" + ", ".join(why) + ")"}
        _atomic_json(cache_path, data)
        log(f"  ! final CP2K n={n} failed: {data['error']}")
        return data

    energy = float(res["energy_ev"])
    forces = res.get("forces_ev_ang") or []
    fmax = (max((fx * fx + fy * fy + fz * fz) ** 0.5
                for fx, fy, fz in forces) if forces else None)
    props = {}
    gap = res.get("gap")
    gap_error = None
    wfn = res.get("wfn_path")
    if wfn and os.path.exists(wfn):
        props = _gap_pass(coords, cfg, wfn, out_dir, n, timeout_sec, log)
        if props.get("_error"):
            gap_error = str(props["_error"])
            props = {}
        elif props.get("homo_lumo_gap_ev") is not None:
            gap = float(props["homo_lumo_gap_ev"])
    elif gap is None:
        gap_error = "no converged wavefunction for the gap pass"
    mag = res.get("mag")
    formation_per_atom = None
    if iso_map:
        comp = Counter(str(s) for s in species)
        if all(s in iso_map for s in comp):
            e_form = energy - sum(float(iso_map[s]) * c
                                  for s, c in comp.items())
            formation_per_atom = e_form / n
    data = {
        "ok": True,
        "n": n,
        "hash": ghash,
        "geometry": [[float(x) for x in row] for row in coords],
        "species": [str(s) for s in species],
        "multiplicity": int(multiplicity),
        "charge": int(charge),
        "energy_ev": energy,
        "formation_per_atom_ev": formation_per_atom,
        "fmax": fmax,
        "gap": gap,
        "gap_error": gap_error,
        "gap_alpha_ev": props.get("gap_alpha_ev"),
        "gap_beta_ev": props.get("gap_beta_ev"),
        "homo_ev": props.get("homo_ev"),
        "lumo_ev": props.get("lumo_ev"),
        "mag": mag,
        "mulliken_total_spin": res.get("mulliken_total_spin"),
        "s2": res.get("s2"),
        "s2_ideal": res.get("s2_ideal"),
        "scf_steps": res.get("scf_steps"),
        "elapsed_sec": round(time.time() - t0, 1),
    }
    _atomic_json(cache_path, data)
    log(f"  final CP2K n={n}: E={energy:.4f} eV, gap={gap}, mag={mag}, "
        f"dt={data['elapsed_sec']} s")
    return data
