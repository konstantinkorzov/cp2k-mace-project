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
import subprocess
import tempfile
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
    cp2k_version,
    run_cp2k_with_live_log,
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





# ---------- State acceptance policy (-RESTART.wfn) ----------
RESTART_VERIFY_SCF = 3                 # the SCF from the submitted state must converge in 3 steps
REQUIRE_RESTART_READ_CONFIRMATION = True
TOL_GRAD = 1e-4                        # frame metadata only, does not decide acceptance
CP2K_TIMEOUT = 3600                    # timeout of one CP2K run, seconds
# Deterministic failure cache: how long we remember "this geometry does not compute".
# Needed so a killed run is not repeated on the same machine (large systems take
# tens of minutes). Timeout and OOM are not written here: they depend on the machine.
FAIL_CACHE_TTL = 3600


# ---------- AO matrix parsing (moved from master-worker.py) ----------
# ============================================================
# Parsing the CP2K wavefunction file (-RESTART.wfn)
# ============================================================
# The format was established by the probe test/probe_wfn.py on CP2K 2024.3 and
# confirmed unchanged on 2026.2 (nao/nspin/columns read from the same records):
#   * Fortran unformatted, 4-byte length markers;
#   * a 20-byte record (5 int32): nspin, ?, nao, ?, ?
#   * 8*nao-byte blocks - columns of the coefficient matrix, nspin*n_occ of them;
#   * an 8*nspin*n_occ-byte record - eigenvalues;
#   * there is NO geometry, element name, basis or functional in the file.
# How many records we are ready to parse. A legitimate wfn has nspin*n_occ matrix
# blocks (for Cu at n=2000 that is 22 000) plus a dozen service ones. The cap is
# needed against a garbage file of 8-byte records: 64 MiB of that is 8M records,
# and parsing would cost more than CP2K itself.






def verify_state_from_wfn(coords, wfn_path: str, cfg: dict, project: str = "master_state",
                          max_scf: int | None = None, timeout: int | None = None,
                          verbose: bool = False) -> dict:
    """
    ONE CP2K run FROM the submitted state (SCF_GUESS RESTART +
    WFN_RESTART_FILE_NAME): checks that the state is stationary for MY task
    (element, basis, potential, cell, functional, geometry) and returns the
    energy, forces, gap, mag computed by the master.

    :param max_scf: how many OT steps are allowed (default RESTART_VERIFY_SCF = 3)
    :return: dict with keys ok/reason/energy_*/forces_*/gap/mag/scf_*/sysinfo/...
    """
    workdir = tempfile.mkdtemp(prefix="master_state_")
    try:
        project = re.sub(r"[^a-zA-Z0-9_]", "_", project)
        max_scf = int(max_scf or RESTART_VERIFY_SCF)
        timeout = int(timeout or cfg.get("cp2k_timeout_sec") or CP2K_TIMEOUT)

        local_wfn = os.path.join(workdir, f"{project}-RESTART.wfn")
        shutil.copyfile(wfn_path, local_wfn)
        submitted = parse_wfn_header(local_wfn)

        inp = os.path.join(workdir, f"{project}.inp")
        out = os.path.join(workdir, f"{project}.out")

        text = render_cp2k_input(
            project, coords, cfg,
            run_type="ENERGY_FORCE",
            max_scf=max_scf,
            ignore_convergence=True,
            scf_guess="RESTART",
            wfn_restart_file=os.path.basename(local_wfn),
        )
        with open(inp, "w", encoding="utf-8") as f:
            f.write(text)

        cmd = cp2k_argv(cfg)
        t0 = time.time()
        try:
            with open(out, "w", encoding="utf-8") as fout:
                proc = subprocess.run(cmd + ["-i", os.path.basename(inp)],
                                      cwd=workdir, stdout=fout,
                                      stderr=subprocess.STDOUT,
                                      text=True, timeout=timeout,
                                      env=cp2k_env(cfg))
                rc = int(proc.returncode)
        except subprocess.TimeoutExpired:
            return {"ok": False, "reason": f"timeout {timeout} s while verifying the state",
                    "submitted": submitted, "elapsed": time.time() - t0}
        except FileNotFoundError:
            return {"ok": False, "reason": f"CP2K command '{cmd}' not found",
                    "submitted": submitted}
        elapsed = time.time() - t0

        if cfg.get("cleanup_cubes", CP2K_PARAMS["cleanup_cubes"]):
            cleanup_cube_files(workdir, project)

        res = {
            "ok": False, "reason": "",
            # The return code is needed to distinguish "SCF did not converge" from
            # "CP2K crashed" - otherwise an ABORT verdict blamed non-convergence
            # while the SCF had not even started (audit 9, I3).
            "returncode": rc,
            "submitted": submitted,
            "sysinfo": parse_cp2k_system_info(out),
            "scf": parse_scf_status(out),
            "restart": check_restart_reading(out, os.path.basename(local_wfn)),
            "first_step": parse_first_ot_step(out),
            "log_path": out,
            "elapsed": elapsed,
        }

        if verbose:
            print(f"    | [state] log: {out}")

        # 1) the state was really read, without incompatibility warnings
        if res["restart"]["warnings"]:
            res["reason"] = ("CP2K warned about an incompatible restart: "
                             + " | ".join(res["restart"]["warnings"][:2]))
            return res
        if REQUIRE_RESTART_READ_CONFIRMATION and not res["restart"].get("read_ok"):
            res["reason"] = ("no confirmation of restart reading in the log "
                             "(ATOMIC guess or input echo instead of reading)")
            return res

        # 2) convergence certificate - BEFORE parsing energy: a non-converged run may
        #    have no energy at all, and then the reason "CP2K did not produce energy"
        #    is misleading (audit 6, F11).
        if not res["scf"]["converged"]:
            conv = res["scf"].get("last_conv")
            eps = _num(cfg, "eps_scf")
            if res.get("returncode"):
                res["reason"] = (f"CP2K exited with code {res['returncode']} before "
                                 f"SCF convergence - the state was not verified "
                                 f"(see log {os.path.basename(out)})")
            else:
                res["reason"] = (f"the state does not converge in {max_scf} steps "
                                 f"(last residual {conv}, eps_scf={eps}); "
                                 "not stationary for this geometry/method")
            return res

        # 3) energy of our own run
        try:
            energy_h = parse_energy(out)
        except Exception as e:
            res["reason"] = f"CP2K produced no energy: {e}"
            return res
        res["energy_hartree"] = energy_h
        res["energy_ev"] = energy_h * cfg["hartree_to_ev"]

        # 4) forces and metadata - computed by the master from the same state
        try:
            forces = read_forces(workdir, project, out)
        except Exception as e:
            res["reason"] = f"could not read forces: {e}"
            return res
        if len(forces) != len(coords):
            res["reason"] = f"{len(forces)} force rows, but {len(coords)} atoms"
            return res

        res["forces_ev_ang"] = [[fx * cfg["hartree_bohr_to_ev_ang"],
                                 fy * cfg["hartree_bohr_to_ev_ang"],
                                 fz * cfg["hartree_bohr_to_ev_ang"]] for fx, fy, fz in forces]
        res["gap"] = parse_homo_lumo(out, cfg["hartree_to_ev"])
        res["mag"] = parse_magnetic_moment(out)
        # Physical observables - from this master run (not from worker numbers).
        res["props"] = collect_physical_props(out, res["forces_ev_ang"],
                                              cfg["hartree_to_ev"])

        # 5) canonical wfn that CP2K wrote itself for this task
        canon = local_wfn
        if os.path.exists(canon):
            res["canonical"] = parse_wfn_header(canon)

        res["ok"] = True
        return res
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# ---------- Isolated atom energy ----------
# A single atom's OT gradient floors at ~2.6e-4 (degenerate open shell) while
# the energy is stable to ~1e-6 Ha per step. The reference stops at that
# floor deterministically; a cluster run keeps the consensus 1e-6.
ISOLATED_ATOM_EPS_SCF = 5e-4


def isolated_atom_config(cfg: dict, sym: str) -> dict:
    """Config of the E_iso reference: the neutral atom in its ground state.

    The system's charge and multiplicity must not leak in: a charged chain
    would compute an ion, and multiplicity=0 lets CP2K pick a closed shell by
    electron parity (O became a singlet and did not converge - live probe,
    BLOCK_VERSION 21).
    """
    piece = dict(cfg)
    piece["element"] = sym
    piece["potential"] = get_potential(sym)
    piece["charge"] = 0
    piece["multiplicity"] = ground_state_multiplicity(sym)
    piece["eps_scf"] = ISOLATED_ATOM_EPS_SCF
    return piece


def calculate_isolated_atom_energy(cfg: dict):
    """Computes (or takes from cache) the isolated atom energy, eV."""
    _emit(cfg, "\n" + "=" * 60)
    _emit(cfg, f"ISOLATED ATOM ENERGY {cfg['element']}")
    _emit(cfg, "=" * 60)

    cache = cfg["isolated_atom_energy_file"]
    if os.path.exists(cache):
        try:
            with open(cache, "r") as f:
                energy_ev = float(f.read().strip())
            _emit(cfg, f"OK from cache: {energy_ev:.6f} eV")
            return energy_ev
        except Exception as e:
            _emit(cfg, f"WARN cache error: {e}; recomputing")
            try:
                os.remove(cache)
            except OSError:
                pass

    project = f"{cfg['element']}_isolated_atom"
    inp_path = os.path.join(cfg["output_dir"], f"{project}.inp")
    out_path = os.path.join(cfg["output_dir"], f"{project}.out")

    half = resolve_cell_size([(0.0, 0.0, 0.0)], cfg) / 2.0
    coords = [(half, half, half)]
    write_cp2k_input(inp_path, project, coords, cfg)

    is_cp2k_error, rc = run_cp2k_with_live_log(
        inp_path, out_path, int(cfg.get("cp2k_timeout_sec") or CP2K_TIMEOUT),
        cfg["output_dir"], cfg
    )
    if cfg.get("cleanup_cubes", CP2K_PARAMS["cleanup_cubes"]):
        cleanup_cube_files(cfg["output_dir"], project)
    if is_cp2k_error or rc != 0:
        _emit(cfg, "FAIL could not compute the isolated atom - binding energy will be missing")
        return None

    try:
        energy_hartree = parse_energy(out_path)
        energy_ev = energy_hartree * cfg["hartree_to_ev"]
        _emit(cfg, f"OK E_iso = {energy_ev:.6f} eV ({energy_hartree:.8f} Ha)")
        with open(cache, "w") as f:
            f.write(f"{energy_ev:.8f}\n")
        return energy_ev
    except Exception as e:
        _emit(cfg, f"FAIL E_iso parse error: {e}")
        return None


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


def run_dft_for_single_structure(coords, n_atoms, dim, struct_id, cfg,
                                 force_recompute=False, save_wfn=True):
    """
    Computes DFT for one structure with caching.

    save_wfn=True - the result carries the path to <project>-RESTART.wfn, which
    CP2K writes itself; the worker sends it to the master.

    Returns a dict
        {energy_ev, energy_hartree, forces_ev_ang, gap, mag, cached, elapsed, hash,
         scf_converged, scf_steps, wfn_path}
    or a dict with "error": True on failure.
    """
    safe_id = re.sub(r"[^a-zA-Z0-9_]", "_", str(struct_id))
    ghash = _geometry_hash(coords, cfg)
    project = f"{cfg['element']}{n_atoms}_{safe_id}_{ghash}"

    inp_path = os.path.join(cfg["output_dir"], f"{project}.inp")
    out_path = os.path.join(cfg["output_dir"], f"{project}.out")
    result_json = os.path.join(cfg["output_dir"], f"{project}.json")
    fail_json = os.path.join(cfg["output_dir"], f"{project}.failed.json")

    # --- 1) cache check ---
    if not force_recompute and os.path.exists(result_json):
        try:
            with open(result_json, "r", encoding="utf-8") as f:
                cached = json.load(f)
            need_wfn = save_wfn and not cached.get("wfn_path")
            need_props = cached.get("props_version") != PROPS_VERSION
            if need_wfn or need_props:
                # cache from an old version/without the needed data - recomputing
                print(f"  WARN {struct_id}: cache lacks data, recomputing...")
            else:
                print(f"  OK {struct_id}: taken from cache (hash={ghash})")
                return cached
        except Exception as e:
            print(f"  WARN cache read error {result_json}: {e}. Recomputing...")

    # --- 1b) failure cache ---
    # If this very geometry already killed CP2K (divergence/internal error),
    # a rerun on this machine would spend the same minutes and give the same
    # result. Timeout and OOM are not here: they depend on the machine.
    if not force_recompute:
        fail = _fail_cache_read(fail_json)
        if fail is not None:
            print(f"  WARN {struct_id}: this geometry already failed "
                  f"(rc={fail.get('rc')}) - not starting CP2K")
            return {"error": True, "rc": fail.get("rc"), "is_cp2k_error": True,
                    "cached": True, "elapsed": 0.0}

    # --- 2) CP2K launch ---
    write_cp2k_input(inp_path, project, coords, cfg)
    t0 = time.time()
    kill: dict = {}
    is_cp2k_error, rc = run_cp2k_with_live_log(
        inp_path, out_path, int(cfg.get("cp2k_timeout_sec") or CP2K_TIMEOUT),
        cfg["output_dir"], cfg, kill_info=kill
    )
    elapsed = time.time() - t0

    if cfg.get("cleanup_cubes", CP2K_PARAMS["cleanup_cubes"]):
        cleanup_cube_files(cfg["output_dir"], project)

    if rc != 0:
        timed_out = bool(kill.get("timeout"))
        if is_cp2k_error and not timed_out:
            # Divergence/internal error are deterministic for this geometry.
            _write_fail_cache(fail_json, rc)
        return {
            "error": True,
            "rc": rc,
            "is_cp2k_error": is_cp2k_error,
            "timeout": timed_out,
            "diverged": bool(kill.get("diverged")),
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
    result.update(collect_physical_props(out_path, forces_ev_ang, cfg["hartree_to_ev"]))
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
