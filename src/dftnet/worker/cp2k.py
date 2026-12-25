#!/usr/bin/env python3
"""
Module for working with CP2K.

Two roles:

    * WORKER - generates .inp, runs CP2K until the SCF converges, parses
                          E/forces/gap/mag and hands the state file
               (<project>-RESTART.wfn) to the master.
               * MASTER - writes its own input (element/basis/potential/cell/functional/
                          geometry), starts from the submitted density and computes

             trust worker numbers.
The CP2K input template is the SAME for the master and the worker
(render_cp2k_input), so worker state applies to a master task unchanged.
The master only lowers MAX_SCF to 1 and prints only OVERLAP; the cell,
PERIODIC, basis, pseudopotential, CUTOFF and REL_CUTOFF stay identical,
otherwise the S_master matrix would stop matching the worker matrices and
an honest calculation would be rejected.
"""

import json
import os
import re
import shutil
import time

from ..core.elements import (  # element catalogue and chemistry, re-exported
    BASIS_BY_ELEMENT,
    DEFAULT_BASIS,
    ELEMENT_DEFAULTS,
    ELEMENTS,
    ELEMENTS_JSON,
    PSEUDOPOTENTIALS,
    chemistry_for,
    get_basis,
    get_potential,
    get_valence,
    ground_state_multiplicity,
    load_elements,
)
from .cp2k_input import (  # noqa: F401 - re-exported for workers and tests
    CP2K_PARAMS,
    _geometry_hash,
    _num,
    _species_list,
    build_kinds_block,
    check_data_files,
    dry_run_input,
    render_cp2k_input,
    resolve_cell_size,
    valence_electrons,
    write_cp2k_input,
)
from .cp2k_log import (  # noqa: F401 - re-exported for workers and tests
    check_restart_reading,
    cleanup_cube_files,
    locate_forces_file,
    parse_cp2k_system_info,
    parse_energy,
    parse_first_ot_step,
    parse_forces,
    parse_homo_lumo,
    parse_magnetic_moment,
    parse_scf_status,
    read_forces,
    wavelet_boundary_warning,
)
from .cp2k_run import (  # noqa: F401 - re-exported for workers and tests
    CP2K_BUILD_CPU,
    CP2K_BUILD_EXPECTED,
    CP2K_BUILD_GPU,
    _emit,
    cp2k_argv,
    cp2k_build,
    cp2k_build_allowed,
    cp2k_build_identified,
    cp2k_env,
    cp2k_threads,
    cp2k_version,
    run_cp2k_with_live_log,
)
from .cp2k_verify import (  # noqa: F401 - re-exported for workers and tests
    CP2K_TIMEOUT,
    MASTER_LIVE_DIR,
    RESTART_VERIFY_SCF,
    RESTART_VERIFY_SCF_SMEAR,
    calculate_isolated_atom_energy,
    isolated_atom_config,
    restart_verify_steps,
    verify_state_from_wfn,
)
from .observables import (  # noqa: F401  re-exported for workers and tests
    PROPS_VERSION,
    collect_physical_props,
    energy_decomposition_residual_hartree,
    force_stats,
    parse_dipole,
    parse_eigenvalues,
    parse_energy_decomposition,
    parse_mulliken,
    props_from_result,
    parse_spin_diagnostics,
)
from .wfn import (
    WFN_MAX_RECORDS,
    WfnError,
    parse_wfn_header,
    read_fortran_records,
)

# Re-exported on purpose: config_load, main and the tests reach the element
# catalogue and the wfn limits through this module (cp2k_runner.chemistry_for).
__all__ = [
    "BASIS_BY_ELEMENT", "DEFAULT_BASIS", "ELEMENT_DEFAULTS", "ELEMENTS",
    "ELEMENTS_JSON", "PSEUDOPOTENTIALS", "chemistry_for", "get_basis",
    "get_potential", "get_valence", "ground_state_multiplicity",
    "isolated_atom_config", "load_elements",
    "WFN_MAX_RECORDS", "WfnError", "parse_wfn_header", "read_fortran_records",
]


# Pseudopotential table for the elements (qN = number of valence electrons)
# Pseudopotential table (GTH-PBE-qN = N valence electrons).
# Adding an element is one line; the DZVP-MOLOPT-SR-GTH basis exists for H-Kr and part of the heavy ones.
# The full table is needed for composite systems (Al2O3: O, NaCl: Na/Cl).
# For elements from src/elements.json the values come from the catalogue:
# diameter, valence and basis are there too, and the panel builds lists from it.

# src/dftnet/worker/cp2k.py -> src; in the sandbox ENV/dftnet/worker -> ENV.


# The catalogue wins over the table: one edit and both CP2K and the panel see the same.
# The basis is a property of the element too: DZVP-MOLOPT-SR-GTH does not exist for all
# elements, and "one basis for everything" would break such systems in CP2K input.





# Deterministic failure cache: how long we remember "this geometry does not compute".
# Needed so a killed run is not repeated on the same machine (large systems take
# tens of minutes). Timeout and OOM are not written here: they depend on the machine.
FAIL_CACHE_TTL = 3600


def build_xyz_record(coords, energy_ev, forces_ev_ang, n_atoms, dim, struct_id,
                     cfg: dict, gap_ev=None, mag_moment=None,
                     e_binding_per_atom=None, e_isolated_atom=None,
                     extra_comment=""):
    extra = ""
    if gap_ev is not None:
        extra += f"homo_lumo_gap={gap_ev:.6f} "
    if mag_moment is not None:
        extra += f"magnetic_moment={mag_moment:.6f} "
    if e_isolated_atom is not None:
        extra += f"e_isolated_atom={e_isolated_atom:.8f} "
    if e_binding_per_atom is not None:
        extra += f"binding_energy_per_atom={e_binding_per_atom:.8f} "
    extra += extra_comment

    # struct_id comes from the task (ready path - from the worker): without
    # cleaning, a newline would add extra "frames" to the dataset.
    safe_id = re.sub(r"[^A-Za-z0-9_.:-]", "_", str(struct_id))[:80]
    comment = (
        f'Lattice="{cfg["lattice_str"]}" '
        f'Properties=species:S:1:pos:R:3:forces:R:3 '
        f'energy={energy_ev:.8f} '
        f'n_atoms={n_atoms} dim={dim} struct_id={safe_id} '
        f'{extra}'
        f'pbc="F F F"'
    )
    lines = [str(n_atoms), comment]
    species = cfg.get("species") or [cfg["element"]] * n_atoms
    for (x, y, z), (fx, fy, fz), symbol in zip(coords, forces_ev_ang, species):
        lines.append(
            f"{symbol} {x:.8f} {y:.8f} {z:.8f} "
            f"{fx:.8f} {fy:.8f} {fz:.8f}"
        )
    return "\n".join(lines) + "\n"


# ---------- Deterministic geometry failure cache ----------
def _write_fail_cache(path: str, rc) -> None:
    """Marks the geometry as "does not compute" (deterministic failure only).

    The key is the project name; it already contains element/n_atoms/struct_id/ghash,
    so the mark refers exactly to this geometry and these calculation parameters.
    """
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"rc": rc, "at": time.time()}, f)
    except Exception:
        pass


def _fail_cache_read(path: str):
    """Fresh failure mark or None (no file / corrupt / expired)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            rec = json.load(f)
        age = time.time() - float(rec.get("at") or 0.0)
    except Exception:
        return None
    if age < 0 or age > FAIL_CACHE_TTL:
        return None
    return rec if rec.get("rc") is not None else None


def _drop_fail_cache(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def project_name(coords, n_atoms: int, struct_id: str, cfg: dict) -> str:
    """The CP2K project name: element, size, struct id and geometry hash."""
    safe_id = re.sub(r"[^a-zA-Z0-9_]", "_", str(struct_id))
    ghash = _geometry_hash(coords, cfg)
    return f"{cfg['element']}{n_atoms}_{safe_id}_{ghash}"


def cached_result(result_json: str, save_wfn: bool = True):
    """(record, problem): the complete cached result, or None and why not."""
    try:
        with open(result_json, encoding="utf-8") as f:
            cached = json.load(f)
    except OSError as e:
        return None, f"cache read error: {e}"
    except ValueError as e:
        return None, f"cache is not JSON: {e}"
    if not isinstance(cached, dict):
        return None, "cache is not an object"
    if save_wfn and not cached.get("wfn_path"):
        return None, "cache lacks the state path"
    if cached.get("props_version") != PROPS_VERSION:
        return None, "cache has an old properties version"
    # Old caches kept the observables at the top level only: restore the map so
    # the template result can carry them to a trusted local master.
    cached["props"] = props_from_result(cached)
    return cached, ""


def wfn_usable(path) -> bool:
    """Is this a non-empty restart state file? A killed CP2K can leave a
    0-byte -RESTART.wfn while .bak-1 holds the last good state
    (live 2026-12-23, Fe4 on 5.175.217.57)."""
    try:
        return (bool(path) and os.path.isfile(str(path))
                and os.path.getsize(str(path)) > 0)
    except OSError:
        return False


_RESTART_READ_ERRORS = (
    "Wrong ncol value",          # CP2K 2026.2: restart WFN has extra MOs
    "qs_mo_io.F (",              # CP2K error opening/reading the WFN
    "read_mo_set_from_restart",
    "read_mos_restart",
)


def _restart_read_failed(out_path: str) -> bool:
    """Did CP2K die while opening/reading the restart WFN?"""
    try:
        size = os.path.getsize(out_path)
        with open(out_path, "rb") as f:
            f.seek(max(0, size - 16384))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return False
    return any(marker in text for marker in _RESTART_READ_ERRORS)


def run_dft_for_single_structure(coords, n_atoms, dim, struct_id, cfg,
                                 force_recompute=False, save_wfn=True,
                                 restart_wfn: str | None = None,
                                 cancel=None):
    """
    Computes DFT for one structure with caching.

    save_wfn=True - the result carries the path to <project>-RESTART.wfn, which
    CP2K writes itself; the worker sends it to the master.
    restart_wfn - continue THIS geometry from its own state (SCF_GUESS RESTART)
    with a tighter eps_scf; the caches are bypassed.

    Returns a dict
        {energy_ev, energy_hartree, forces_ev_ang, gap, mag, cached, elapsed, hash,
         scf_converged, scf_steps, wfn_path}
    or a dict with "error": True on failure.
    """
    ghash = _geometry_hash(coords, cfg)
    project = project_name(coords, n_atoms, struct_id, cfg)

    inp_path = os.path.join(cfg["output_dir"], f"{project}.inp")
    out_path = os.path.join(cfg["output_dir"], f"{project}.out")
    result_json = os.path.join(cfg["output_dir"], f"{project}.json")
    fail_json = os.path.join(cfg["output_dir"], f"{project}.failed.json")

    # --- 1) cache check ---
    if not force_recompute and not restart_wfn and os.path.exists(result_json):
        cached, why = cached_result(result_json, save_wfn=save_wfn)
        if cached is None:
            # cache from an old version/without the needed data - recomputing
            print(f"  WARN {struct_id}: cache unusable ({why}), recomputing...")
        else:
            print(f"  OK {struct_id}: taken from cache (hash={ghash})")
            return cached

    # --- 1b) failure cache ---
    # If this very geometry already killed CP2K (divergence/internal error),
    # a rerun on this machine would spend the same minutes and give the same
    # result. Timeout and OOM are not here: they depend on the machine.
    if not force_recompute and not restart_wfn:
        fail = _fail_cache_read(fail_json)
        if fail is not None:
            print(f"  WARN {struct_id}: this geometry already failed "
                  f"(rc={fail.get('rc')}) - not starting CP2K")
            return {"error": True, "rc": fail.get("rc"), "is_cp2k_error": True,
                    "cached": True, "elapsed": 0.0}

    # --- 2) CP2K launch ---
    write_cp2k_input(
        inp_path, project, coords, cfg,
        scf_guess="RESTART" if restart_wfn else "ATOMIC",
        wfn_restart_file=(os.path.basename(restart_wfn) if restart_wfn else None),
        max_scf=(int(cfg.get("max_scf") or 0) or None),
    )
    t0 = time.time()
    kill: dict = {}
    is_cp2k_error, rc = run_cp2k_with_live_log(
        inp_path, out_path, int(cfg.get("cp2k_timeout_sec") or CP2K_TIMEOUT),
        cfg["output_dir"], cfg, kill_info=kill, cancel=cancel
    )
    elapsed = time.time() - t0

    if cfg.get("cleanup_cubes", CP2K_PARAMS["cleanup_cubes"]):
        cleanup_cube_files(cfg["output_dir"], project)

    if rc != 0:
        timed_out = bool(kill.get("timeout"))
        restart_bad = (not timed_out) and _restart_read_failed(out_path)
        if is_cp2k_error and not timed_out and not restart_bad:
            # Divergence/internal error are deterministic for this geometry.
            # A restart-read abort is not a property of the geometry: the
            # same geometry started from atoms or another state may work.
            _write_fail_cache(fail_json, rc)
        state_path = os.path.join(cfg["output_dir"], f"{project}-RESTART.wfn")
        bak_path = state_path + ".bak-1"
        if restart_bad:
            # The state this attempt read is not usable by this CP2K: 2026.2
            # aborts an OT restart with extra MOs left by a smearing
            # preparation ("Wrong ncol value"), and a killed run may leave a
            # 0-byte main file. Never hand the bad state back: restore the
            # previous good backup (or quarantine the bad file and start from
            # atoms).
            if wfn_usable(bak_path):
                try:
                    shutil.copyfile(bak_path, state_path)
                except OSError as e:
                    print(f"  WARN could not restore the backup state: {e}")
                usable = state_path if wfn_usable(state_path) else bak_path
            else:
                usable = None
                if os.path.exists(state_path):
                    try:
                        if wfn_usable(state_path):
                            os.replace(state_path, state_path + ".bad")
                        else:
                            os.remove(state_path)
                    except OSError:
                        usable = None
        else:
            usable = state_path if wfn_usable(state_path) else (
                bak_path if wfn_usable(bak_path) else None)
        return {
            "error": True,
            "rc": rc,
            "is_cp2k_error": is_cp2k_error,
            "timeout": timed_out,
            "cancelled": bool(kill.get("cancelled")),
            "cancel_reason": str(kill.get("cancel_reason") or ""),
            "diverged": bool(kill.get("diverged")),
            "restart_read_failed": restart_bad,
            # A killed run may still have written a restart state; the SCF
            # ladder may continue from it instead of starting from atoms.
            "wfn_path": usable,
            "elapsed": elapsed,
        }

    # --- 3) parsing ---
    try:
        energy = parse_energy(out_path)
        forces = read_forces(cfg["output_dir"], project, out_path)
        gap = parse_homo_lumo(out_path, cfg["hartree_to_ev"])
        mag = parse_magnetic_moment(out_path)
    except Exception as e:
        print(f"  FAIL parse error {struct_id}: {e}")
        _write_fail_cache(fail_json, 0)
        return {"error": True, "rc": 0, "is_cp2k_error": True, "elapsed": elapsed}

    if len(forces) != n_atoms:
        print(f"  FAIL {struct_id}: expected {n_atoms} atoms, got {len(forces)}")
        _write_fail_cache(fail_json, 0)
        return {"error": True, "rc": 0, "is_cp2k_error": True, "elapsed": elapsed}

    energy_ev = energy * cfg["hartree_to_ev"]
    forces_ev_ang = [
        [fx * cfg["hartree_bohr_to_ev_ang"],
         fy * cfg["hartree_bohr_to_ev_ang"],
         fz * cfg["hartree_bohr_to_ev_ang"]]
        for fx, fy, fz in forces
    ]

    if wavelet_boundary_warning(out_path):
        _write_fail_cache(fail_json, 0)
        return {"error": True, "rc": 0, "is_cp2k_error": True,
                "boundary_warning": True,
                "message": "CP2K WAVELET: density non-zero at the cell boundary; "
                           "increase the cell/vacuum"}
    scf = parse_scf_status(out_path)

    result = {
        "energy_ev": energy_ev,
        "energy_hartree": energy,
        "forces_ev_ang": forces_ev_ang,
        "gap": gap,
        "mag": mag,
        "cached": False,
        "elapsed": elapsed,
        "hash": ghash,
        "cell_size": resolve_cell_size(coords, cfg),
        "scf_converged": bool(scf["converged"]),
        "scf_steps": scf["steps"],
    }
    # Physical observables from the same run: dipole, charges/spins,
    # energy decomposition, occupied spectrum, Koopmans IP/EA.
    props = collect_physical_props(out_path, forces_ev_ang,
                                   cfg["hartree_to_ev"])
    result.update(props)
    result["props"] = props
    result["props_version"] = PROPS_VERSION

    # --- 3a) the state file CP2K writes itself (restart-state mode) ---
    if save_wfn:
        wfn_path = os.path.join(cfg["output_dir"], f"{project}-RESTART.wfn")
        result["wfn_path"] = wfn_path if os.path.exists(wfn_path) else None

    # The run succeeded - the old failure mark is no longer relevant.
    _drop_fail_cache(fail_json)

    # --- 4) save the cache ---
    try:
        with open(result_json, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"  WARN could not save cache {result_json}: {e}")

    return result


def run_dft_for_structures(structures, xyz_path, done_ids, failed_ids, cfg: dict):
    with open(xyz_path, "a") as xyz:
        for idx, s in enumerate(structures):
            n_atoms = s["n_atoms"]
            dim = s["dim"]
            struct_id = s["struct_id"]

            if struct_id in done_ids:
                print(f"\n[{idx+1}/{len(structures)}] {struct_id} - already computed, skipping")
                continue

            if struct_id in failed_ids:
                print(f"\n[{idx+1}/{len(structures)}] {struct_id} - previously marked failed, skipping")
                continue

            coords = s["coords"]
            print(f"\n[{idx+1}/{len(structures)}] {struct_id} (n={n_atoms}, dim={dim})")

            res = run_dft_for_single_structure(coords, n_atoms, dim, struct_id, cfg)

            if res.get("error"):
                rc = res.get("rc", 0)
                elapsed = res.get("elapsed", 0)
                if rc > 0 or res.get("is_cp2k_error"):
                    print(f"  FAIL CP2K internal error (code {rc}) after {elapsed:.1f} s")
                    print(f"  ! Marking {struct_id} as failed")
                    _mark_as_failed(struct_id, cfg["failed_ids_file"])
                    failed_ids.add(struct_id)
                else:
                    print(f"  WARN system error (code {rc}) after {elapsed:.1f} s")
                    print(f"  ! Structure {struct_id} is NOT marked as failed.")
                continue

            energy_ev = res["energy_ev"]
            forces_ev_ang = res["forces_ev_ang"]
            gap = res["gap"]
            mag = res["mag"]
            e_per_atom = energy_ev / n_atoms

            # Binding energy per atom
            e_iso = cfg.get("e_isolated_atom")
            be_per_atom = None
            if e_iso is not None:
                be_per_atom = (e_iso * n_atoms - energy_ev) / n_atoms

            msg = f"  OK: E = {energy_ev:.6f} eV"
            if res.get("cached"):
                msg += " (from cache)"
            else:
                msg += f" in {res['elapsed']:.1f} s"
            if be_per_atom is not None:
                msg += f", E_binding/atom = {be_per_atom:.6f} eV"
            else:
                msg += f", E/atom = {e_per_atom:.6f} eV"
            if gap is not None:
                msg += f", Gap = {gap:.4f} eV"
            if mag is not None:
                msg += f", MagMom = {mag:.4f} uB"
            print(msg)

            xyz.write(build_xyz_record(
                coords, energy_ev, forces_ev_ang, n_atoms, dim, struct_id,
                cfg, gap, mag,
            ))
            xyz.flush()
            done_ids.add(struct_id)


def _mark_as_failed(struct_id, filepath):
    with open(filepath, "a") as f:
        f.write(f"{struct_id}\n")


def read_failed_ids(filepath):
    failed = set()
    if os.path.exists(filepath):
        with open(filepath, "r") as f:
            for line in f:
                line = line.strip()
                if line:
                    failed.add(line)
    return failed
