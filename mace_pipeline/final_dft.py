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

A failed final run (SCF divergence or no convergence in MAX_SCF) is kept as
ok=False with the error. `retry_final_dft` repeats it through RETRY_LADDER:
different OT minimizers/preconditioners and a smearing preparation, each rung
bounded in steps and time, the first rung continuing from the wavefunction the
failed attempt left. Only the path to a stationary state changes; a successful
result is always a converged SCF on the consensus Hamiltonian.
"""

import hashlib
import json
import os
import shutil
import time
from collections import Counter

import numpy as np

import mace_control

DEFAULT_MAX_ATOMS = 12
DEFAULT_TIMEOUT_SEC = 7200

# Solver ladder for a failed final CP2K run. Each rung overrides only the
# solver path (never the Hamiltonian: PBE-D3(BJ), basis, potential, cutoff,
# grid and the consensus eps_scf of the final result stay the same). `phase`
# is informational; `max_scf` and `timeout_sec` bound a rung so one stuck
# method cannot eat the whole retry.
RETRY_LADDER: tuple[dict, ...] = (
    # 1) continue from the failed attempt's state with the fuller OT
    # preconditioner: keeps the minutes already spent and usually closes a
    # slow open-shell/metal tail.
    {"name": "restart_full_all", "restart": True, "max_scf": 120,
     "timeout_sec": 1800,
     "overrides": {"ot_minimizer": "DIIS",
                   "ot_preconditioner": "FULL_ALL"}},
    # 2) CG + FULL_ALL with the 2-point line search from the same state.
    {"name": "ot_cg_full_all", "restart": True, "max_scf": 160,
     "timeout_sec": 1800,
     "overrides": {"ot_minimizer": "CG",
                   "ot_preconditioner": "FULL_ALL",
                   "ot_linesearch": "2PNT"}},
    # 3) preparation only: Fermi-Dirac smearing (direct P mixing, 3000 K)
    # from atoms gives a smooth density guess. Never a result: extra smeared
    # MOs with fractional occupations are not a consensus state.
    {"name": "smear_prepare", "preparation": True, "max_scf": 25,
     "timeout_sec": 600, "eps_scf": 1e-4,
     "overrides": {"scf_solver": "SMEAR",
                   "mix_method": "DIRECT_P_MIXING",
                   "mix_alpha": 0.05,
                   "smear_temperature": 3000.0}},
    # 4) consensus OT from the smeared density (FULL_ALL preconditioner).
    {"name": "smear_finalize", "requires_wfn": True, "restart": True,
     "max_scf": 120, "timeout_sec": 1800,
     "overrides": {"ot_minimizer": "DIIS",
                   "ot_preconditioner": "FULL_ALL"}},
    # 5) fresh atomic guess, CG with the 3-point line search.
    {"name": "ot_cg_3pnt", "max_scf": 160, "timeout_sec": 1800,
     "overrides": {"ot_minimizer": "CG",
                   "ot_linesearch": "3PNT"}},
    # 6) last resort: the consensus OT again, from the best state left.
    {"name": "consensus_again", "restart": True, "max_scf": 200,
     "timeout_sec": 2400, "overrides": {}},
)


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
               charge: int = 0, pause_file: str | None = None) -> dict:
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
    if pause_file:
        cfg["pause_file"] = str(pause_file)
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


def _usable_wfn(path) -> str | None:
    """The path when this is a CP2K restart state the build can read."""
    if not path:
        return None
    try:
        from dftnet.worker.cp2k import wfn_usable
        return str(path) if wfn_usable(path) else None
    except Exception:  # noqa: BLE001 - no dftnet path (unit tests): trust the file
        return str(path) if os.path.exists(str(path)) else None


def existing_wfn(coords, species, multiplicity, element, out_dir, n,
                 charge: int = 0) -> str | None:
    """The RESTART.wfn (or .bak-1) a previous attempt on this geometry left."""
    from dftnet.worker import cp2k as cp2k_worker
    cfg = worker_cfg(element, species, multiplicity, out_dir,
                     DEFAULT_TIMEOUT_SEC, charge)
    try:
        project = cp2k_worker.project_name(coords, n, f"mace_n{n}", cfg)
    except Exception as e:  # noqa: BLE001 - no state is better than a crash
        print(f"  ! final CP2K n={n}: cannot resolve the state name: {e}")
        return None
    base = os.path.join(out_dir, project + "-RESTART.wfn")
    for cand in (base, base + ".bak-1"):
        usable = _usable_wfn(cand)
        if usable:
            return usable
    return None


def _newest_project_file(out_dir: str, n: int, suffix: str) -> str | None:
    """Newest CP2K project file of size n (<Element><n>_mace_n<n>_<hash>)."""
    tag = f"_mace_n{int(n)}_"
    try:
        names = [name for name in os.listdir(out_dir)
                 if tag in name and name.endswith(suffix)
                 and not name.startswith("final_n")
                 and not name.endswith(".failed.json")]
    except OSError:
        return None
    if not names:
        return None
    paths = [os.path.join(out_dir, name) for name in names]
    paths.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return paths[0]


def _scf_tail(out_dir: str, n: int) -> str:
    """Last 64 KiB of the CP2K output of size n (empty when there is none)."""
    path = _newest_project_file(out_dir, n, ".out")
    if not path:
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 65536))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _steps_in_tail(tail: str) -> int | None:
    """Last SCF step number printed by CP2K in the tail (OT or diagonalization)."""
    import re
    rows = re.findall(r"^\s*(\d+)\s+(?:OT\s+\S+|\S+/Diag\.)", tail,
                      flags=re.MULTILINE)
    return int(rows[-1]) if rows else None


def legacy_scf_state(out_dir: str, n: int) -> dict:
    """Convergence of a final run recorded before `scf_converged` was stored.

    The old final_n<n>.json said ok=True and scf_steps but no scf_converged:
    CP2K with IGNORE_CONVERGENCE_FAILURE exits 0 after MAX_SCF ("SCF run NOT
    converged"), and the old code accepted it. The worker's own project JSON
    (<Element><n>_mace_n<n>_<hash>.json) and the CP2K output have the truth.
    Returns {"converged": True/False/None, "steps": int|None}.
    """
    import re
    json_state = None
    path = _newest_project_file(out_dir, n, ".json")
    if path:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("scf_converged"), bool):
                steps = data.get("scf_steps")
                json_state = {"converged": data["scf_converged"],
                              "steps": int(steps) if steps is not None else None}
        except (OSError, ValueError, TypeError):
            json_state = None
    tail = _scf_tail(out_dir, n)
    if json_state is not None:
        if json_state["steps"] is None:
            # A non-converged run has no "SCF run converged in N steps": the
            # step count is the last SCF row of the output (the MAX_SCF limit).
            steps = _steps_in_tail(tail)
            if steps is None:
                m = re.search(r"SCF run converged in\s+(\d+)\s+steps", tail)
                steps = int(m.group(1)) if m else None
            json_state["steps"] = steps
        return json_state
    if "SCF run NOT converged" in tail:
        return {"converged": False, "steps": _steps_in_tail(tail)}
    m = re.search(r"SCF run converged in\s+(\d+)\s+steps", tail)
    if m:
        return {"converged": True, "steps": int(m.group(1))}
    return {"converged": None, "steps": None}


def reconcile_final_convergence(results: dict, out_dir: str, log=print) -> int:
    """Mark final CP2K records whose SCF did not converge as failed.

    A record written before `scf_converged` existed can say ok=True after CP2K
    hit MAX_SCF ("SCF run NOT converged"). Such a result must be shown as
    failed with Retry, not as a finished calculation. Also repairs a record
    that already carries scf_converged=False next to ok=True. Returns the
    number of records changed (the caller persists the checkpoint).
    """
    changed = 0
    for key, row in list(results.items()):
        if not isinstance(row, dict):
            continue
        fin = row.get("final")
        if not isinstance(fin, dict):
            continue
        try:
            n = int(fin.get("n") if fin.get("n") is not None else key)
        except (TypeError, ValueError):
            continue
        steps = fin.get("scf_steps")
        if fin.get("scf_converged") is False:
            if fin.get("ok"):
                fin["ok"] = False
                fin["error"] = ("final CP2K failed (SCF did not converge"
                                + (f" ({steps} steps)" if steps else "") + ")")
                row.pop("final_e_per_atom", None)
                changed += 1
                log(f"  final CP2K n={n}: marked failed - the SCF did not converge")
            continue
        if not (fin.get("ok") and fin.get("scf_converged") is None):
            continue
        state = legacy_scf_state(out_dir, n)
        if state.get("converged") is None:
            continue
        steps = state.get("steps") or steps
        fin["scf_converged"] = bool(state["converged"])
        if steps is not None:
            fin["scf_steps"] = int(steps)
        if not state["converged"]:
            fin["ok"] = False
            fin["error"] = ("final CP2K failed (SCF did not converge"
                            + (f" ({steps} steps)" if steps else "") + ")")
            row.pop("final_e_per_atom", None)
            log(f"  final CP2K n={n}: legacy result marked failed - "
                "the SCF did not converge (MAX_SCF limit)")
        changed += 1
    return changed


def _gap_pass(coords, worker_cfg_: dict, wfn_path: str, out_dir: str,
              n: int, timeout_sec: int, log) -> dict:
    """Deterministic diagonalization from the converged state: gap and spectrum."""
    from dftnet.protocol import consensus
    from dftnet.worker import cp2k_input
    from dftnet.worker.cp2k_run import run_cp2k_with_live_log
    from dftnet.worker.observables import parse_eigenvalues

    mace_control.wait_if_paused(worker_cfg_.get("pause_file"), log)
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
                      restart_wfn: str | None = None,
                      pause_file: str | None = None,
                      rung: str | None = None) -> dict | None:
    """CP2K single point + gap pass on one relaxed geometry (cached).

    Returns None when n > max_atoms. Otherwise a dict with ok, energy_ev,
    formation_per_atom_ev (when iso_map has every species), gap, gap_alpha_ev,
    gap_beta_ev, mag, mulliken_total_spin, s2 and the run metadata. Works for
    any composition/charge (species list from the system, not a Cu-only path).
    A run that exits without a converged SCF is a failure (ok=False): the
    forces of a non-stationary state are not a final result.

    force_recompute / overrides / restart_wfn are the retry path of a failed
    SCF (a different OT minimizer or preconditioner, continuation from the
    produced .wfn); the normal pipeline call leaves them at their defaults.
    pause_file stops/continues the CP2K child while the flag file exists.
    `rung` only labels the attempt in the result.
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
                and cached.get("scf_converged") is not False
                and cached.get("species") == [str(s) for s in species]
                and int(cached.get("multiplicity") or 0) == int(multiplicity)
                and int(cached.get("charge") or 0) == int(charge)):
            log(f"  final CP2K n={n}: taken from cache ({ghash})")
            return cached
    except (OSError, ValueError):
        pass

    mace_control.wait_if_paused(pause_file, log)
    from dftnet.worker import cp2k as cp2k_worker

    element = str(species[0]) if species else str(element)
    cfg = worker_cfg(element, species, multiplicity, out_dir, timeout_sec,
                     charge=charge, pause_file=pause_file)
    if overrides:
        cfg.update(overrides)
    label = f" [{rung}]" if rung else ""
    log(f"  final CP2K n={n}{label}: single point on the MACE minimum "
        f"(mult={multiplicity}, charge={int(charge)}, "
        f"profile {cfg['cutoff']} Ry, timeout {int(timeout_sec)} s)...")
    t0 = time.time()
    res = cp2k_worker.run_dft_for_single_structure(
        coords, n, 3, f"mace_n{n}", cfg,
        force_recompute=bool(force_recompute or restart_wfn),
        save_wfn=True, restart_wfn=restart_wfn)
    converged = bool(res.get("scf_converged", True))
    if res.get("error") or not converged:
        rc = res.get("rc")
        why = [f"rc={rc}"] if rc is not None else []
        if res.get("timeout"):
            why.append("timeout")
        if res.get("diverged"):
            why.append("SCF diverged")
        if res.get("cancelled"):
            why.append("cancelled")
        if res.get("error") and not why:
            why.append("CP2K did not finish")
        if not res.get("error"):
            steps = res.get("scf_steps")
            why.append(f"SCF did not converge ({steps} steps)" if steps
                       else "SCF did not converge")
        data = {"ok": False, "n": n, "hash": ghash,
                "geometry": [[float(x) for x in row] for row in coords],
                "species": [str(s) for s in species],
                "multiplicity": int(multiplicity), "charge": int(charge),
                "rung": rung or "consensus",
                "scf_converged": converged,
                "scf_steps": res.get("scf_steps"),
                "wfn_path": _usable_wfn(res.get("wfn_path")),
                "rc": rc,
                "timeout": bool(res.get("timeout")),
                "diverged": bool(res.get("diverged")),
                "restart_read_failed": bool(res.get("restart_read_failed")),
                "error": "final CP2K failed (" + ", ".join(why) + ")"}
        _atomic_json(cache_path, data)
        log(f"  ! final CP2K n={n}{label} failed: {data['error']}")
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
        "rung": rung or "consensus",
        "scf_converged": True,
        "scf_steps": res.get("scf_steps"),
        "wfn_path": wfn,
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
        "elapsed_sec": round(time.time() - t0, 1),
    }
    _atomic_json(cache_path, data)
    log(f"  final CP2K n={n}{label}: E={energy:.4f} eV, gap={gap}, mag={mag}, "
        f"dt={data['elapsed_sec']} s")
    return data


def _prepare_wfn(coords, species, multiplicity, element, out_dir, *,
                 overrides: dict, timeout_sec: int, charge: int = 0,
                 pause_file: str | None = None, log=print) -> dict:
    """One smearing preparation run: a density guess for the next ladder rung.

    Its energy/forces are NOT a result (fractional occupations, extra MOs): the
    caller only takes the restart wavefunction it leaves.
    """
    mace_control.wait_if_paused(pause_file, log)
    from dftnet.worker import cp2k as cp2k_worker
    n = len(coords)
    cfg = worker_cfg(element, species, multiplicity, out_dir, timeout_sec,
                     charge=charge, pause_file=pause_file)
    cfg.update(overrides)
    log(f"  final CP2K n={n}: smear preparation (density guess only, "
        f"timeout {int(timeout_sec)} s)...")
    t0 = time.time()
    res = cp2k_worker.run_dft_for_single_structure(
        coords, n, 3, f"mace_n{n}", cfg, force_recompute=True, save_wfn=True)
    return {"error": res.get("error"), "rc": res.get("rc"),
            "timeout": bool(res.get("timeout")),
            "diverged": bool(res.get("diverged")),
            "scf_steps": res.get("scf_steps"),
            "wfn_path": _usable_wfn(res.get("wfn_path")),
            "elapsed_sec": round(time.time() - t0, 1)}


def retry_final_dft(coords, species, multiplicity: int, element: str,
                    out_dir: str, *, max_atoms: int = DEFAULT_MAX_ATOMS,
                    timeout_sec: int = DEFAULT_TIMEOUT_SEC,
                    iso_map: dict | None = None, charge: int = 0,
                    log=print, pause_file: str | None = None,
                    on_event=None, ladder=None) -> dict | None:
    """Retry one final CP2K calculation through the solver ladder.

    Returns the first converged result, or (when every rung fails) the last
    failure carrying the whole attempt log in `retry_history`. The chosen
    result/failure is written to `final_n<n>.json` with the retry history.
    `on_event(kind, info)` is called as `rung_start` / `rung_end` for live
    progress in the state file.
    """
    n = len(coords)
    if n > int(max_atoms):
        return None
    os.makedirs(out_dir, exist_ok=True)
    steps = tuple(ladder) if ladder is not None else RETRY_LADDER
    history: list[dict] = []
    last = None
    wfn = existing_wfn(coords, species, multiplicity, element, out_dir, n,
                       charge=charge)
    for step in steps:
        name = str(step.get("name") or "rung")
        overrides = dict(step.get("overrides") or {})
        if step.get("max_scf"):
            overrides["max_scf"] = int(step["max_scf"])
        if step.get("eps_scf"):
            overrides["eps_scf"] = float(step["eps_scf"])
        rung_timeout = int(step.get("timeout_sec") or timeout_sec)
        mace_control.wait_if_paused(pause_file, log)
        if step.get("requires_wfn") and not wfn:
            row = {"rung": name, "ok": False, "skipped": True,
                   "error": "no usable wavefunction for this rung"}
            history.append(row)
            log(f"  final CP2K n={n} [{name}]: skipped - {row['error']}")
            continue
        use_wfn = wfn if step.get("restart") else None
        t0 = time.time()
        if on_event is not None:
            on_event("rung_start", {"n": n, "rung": name})
        if step.get("preparation"):
            prep = _prepare_wfn(coords, species, multiplicity, element,
                                out_dir, overrides=overrides,
                                timeout_sec=rung_timeout, charge=charge,
                                pause_file=pause_file, log=log)
            got = prep.get("wfn_path")
            if got:
                wfn = got
            row = {"rung": name, "ok": False, "preparation": True,
                   "elapsed_sec": round(time.time() - t0, 1),
                   "error": None if got else (
                       str(prep.get("error") or "no wavefunction produced"))}
            history.append(row)
            if on_event is not None:
                on_event("rung_end", {"n": n, "rung": name, "ok": False,
                                      "row": row})
            continue
        data = compute_final_dft(
            coords, species, multiplicity, element, out_dir,
            max_atoms=max_atoms, timeout_sec=rung_timeout,
            iso_map=iso_map, charge=charge, log=log,
            force_recompute=True, overrides=overrides,
            restart_wfn=use_wfn, pause_file=pause_file, rung=name)
        spent = round(time.time() - t0, 1)
        ok = bool(isinstance(data, dict) and data.get("ok"))
        got = _usable_wfn((data or {}).get("wfn_path"))
        if got:
            wfn = got
        row = {"rung": name, "ok": ok, "elapsed_sec": spent,
               "restart_wfn": bool(use_wfn),
               "error": None if ok else str((data or {}).get("error") or "")}
        history.append(row)
        if on_event is not None:
            on_event("rung_end", {"n": n, "rung": name, "ok": ok, "row": row})
        if ok:
            data = dict(data)
            data["rung"] = name
            data["retry_history"] = history
            _atomic_json(os.path.join(out_dir, f"final_n{n}.json"), data)
            log(f"  final CP2K n={n}: retry converged on rung {name} "
                f"({len(history)} attempt(s))")
            return data
        last = data
    if last is None:
        last = {"ok": False, "n": n, "hash": geometry_hash(coords),
                "geometry": [[float(x) for x in row] for row in coords],
                "species": [str(s) for s in species],
                "multiplicity": int(multiplicity), "charge": int(charge),
                "error": "final CP2K retry failed: no rung could run"}
    last = dict(last)
    last["ok"] = False
    last["retry_history"] = history
    _atomic_json(os.path.join(out_dir, f"final_n{n}.json"), last)
    log(f"  ! final CP2K n={n}: all {len(history)} retry rung(s) failed")
    return last
