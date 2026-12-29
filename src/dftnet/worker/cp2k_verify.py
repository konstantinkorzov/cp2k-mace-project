#!/usr/bin/env python3
"""Acceptance: one CP2K run from the submitted state, and the E_iso reference.

The master does not take worker numbers as truth. It copies the submitted
-RESTART.wfn into a scratch directory, runs its own SCF from that density for a
few steps (RESTART_VERIFY_SCF), and takes E/forces/gap/mag only from that run.
A state that is not stationary for this exact geometry/method is rejected.

The isolated-atom reference is the same kind of run: the neutral atom in its
ground state, with its own SCF floor (ISOLATED_ATOM_EPS_SCF).
"""

import contextlib
import os
import re
import shutil
import tempfile
import time

from ..core.elements import get_potential, ground_state_multiplicity
from .cp2k_input import (
    CP2K_PARAMS,
    _num,
    render_cp2k_input,
    resolve_cell_size,
    write_cp2k_input,
)
from .cp2k_log import (
    check_restart_reading,
    cleanup_cube_files,
    parse_cp2k_system_info,
    parse_energy,
    parse_first_ot_step,
    parse_magnetic_moment,
    parse_scf_status,
    read_forces,
    wavelet_boundary_warning,
)
from .cp2k_run import (
    _emit,
    cleanup_stale_mpich_shm,
    cp2k_argv,
    run_cp2k_with_live_log,
)
from .observables import collect_physical_props, parse_eigenvalues
from .wfn import parse_wfn_header

# ---------- State acceptance policy (-RESTART.wfn) ----------
RESTART_VERIFY_SCF = 3                 # the SCF from the submitted state must converge in 3 steps
# SMEAR stores n_occ + added_mos columns and rebuilds fractional occupations
# when a WFN is read.  On open-shell CuO (300 K) CP2K 2024.3 needs 4 steps
# from its own converged SMEAR WFN to fall below eps_scf=1e-5 (direct-P
# alpha 0.05); OT keeps the 3-step limit.  6 covers the SMEAR restart with
# margin.  The rule is consensus: master and worker use the same helper.
RESTART_VERIFY_SCF_SMEAR = 6
REQUIRE_RESTART_READ_CONFIRMATION = True
CANCELLED_REASON = "cancelled: the block is verified by a trusted master"
TOL_GRAD = 1e-4                        # frame metadata only, does not decide acceptance
CP2K_TIMEOUT = 3600                    # timeout of one CP2K run, seconds
# The master's verification runs keep their CP2K output in
# results/<element>/master_cp2k/<project>.out so the panel's Master tab can show
# the live SCF steps (the scratch workdir itself is removed after the run).
MASTER_LIVE_DIR = "master_cp2k"
MASTER_LIVE_KEEP = 24


def _prune_live_logs(live_dir: str, keep: int = MASTER_LIVE_KEEP,
                     young_sec: float = 300.0) -> None:
    """Drop the oldest kept .out files; never touch a file changed just now."""
    with contextlib.suppress(OSError):
        now = time.time()
        rows = []
        for name in os.listdir(live_dir):
            if not name.endswith(".out"):
                continue
            path = os.path.join(live_dir, name)
            with contextlib.suppress(OSError):
                rows.append((os.path.getmtime(path), path))
        rows.sort(reverse=True)
        for mtime, path in rows[keep:]:
            if now - mtime < young_sec:
                continue
            with contextlib.suppress(OSError):
                os.remove(path)


def _live_out_path(live_dir: str | None, project: str) -> str | None:
    """The stable .out path under results when live_dir is given (None - temp)."""
    if not live_dir:
        return None
    with contextlib.suppress(OSError):
        os.makedirs(live_dir, exist_ok=True)
    if not os.path.isdir(live_dir):
        return None
    _prune_live_logs(live_dir)
    return os.path.join(str(live_dir), f"{project}.out")


def restart_verify_steps(cfg: dict | None) -> int:
    """How many restart steps the verification run of this profile gets."""
    solver = str((cfg or {}).get("scf_solver") or "OT").upper()
    return RESTART_VERIFY_SCF_SMEAR if solver == "SMEAR" else RESTART_VERIFY_SCF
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






def _gap_spectrum(workdir: str, coords, cfg: dict, source_wfn: str,
                  project: str, timeout: int, run_cfg: dict,
                  out_path: str | None = None, cancel=None) -> dict:
    """Deterministic diagonalization pass from the converged state.

    CP2K OT does not diagonalize virtual orbitals: `&MO_CUBES NLUMO` calls
    `ot_eigensolver` with a random initial guess and can land on a higher
    virtual state. A single diagonalization of the KS matrix with ADDED_MOS
    evaluates the true lowest virtual levels; the pass is ENERGY-only,
    MAX_SCF 1 (the submitted density is already converged) and writes no
    cubes. It returns both occupied and unoccupied eigenvalues for each spin.
    """
    gap_project = f"{project}_gap"
    gap_wfn = os.path.join(workdir, f"{gap_project}-RESTART.wfn")
    shutil.copyfile(source_wfn, gap_wfn)
    inp = os.path.join(workdir, f"{gap_project}.inp")
    out = out_path or os.path.join(workdir, f"{gap_project}.out")
    text = render_cp2k_input(
        gap_project, coords, cfg,
        run_type="ENERGY",
        scf_guess="RESTART",
        wfn_restart_file=os.path.basename(gap_wfn),
        gap_diagonalization=True,
    )
    with open(inp, "w", encoding="utf-8") as f:
        f.write(text)
    gap_cfg = dict(run_cfg)
    gap_cfg["progress"] = lambda _text: None
    gap_cfg.pop("scf_guard_progress", None)
    if cancel is not None and cancel.is_set():
        return {"ok": False, "cancelled": True,
                "reason": CANCELLED_REASON, "elapsed": 0.0}
    kill: dict = {}
    t0 = time.time()
    _is_error, rc = run_cp2k_with_live_log(
        inp, out, timeout, workdir, gap_cfg, kill_info=kill, cancel=cancel)
    elapsed = time.time() - t0
    if kill.get("cancelled"):
        return {"ok": False, "cancelled": True,
                "reason": CANCELLED_REASON, "elapsed": elapsed}
    if kill.get("timeout"):
        return {"ok": False, "system": True,
                "reason": f"timeout {timeout} s in the gap diagonalization"}
    if rc == -2:
        return {"ok": False, "system": True,
                "reason": f"CP2K command '{cp2k_argv(cfg)}' not found"}
    if rc != 0:
        return {"ok": False, "system": True,
                "reason": f"gap diagonalization exited with code {rc} "
                          f"(see {os.path.basename(out)})"}
    if wavelet_boundary_warning(out):
        return {"ok": False, "boundary_warning": True,
                "reason": ("CP2K WAVELET: density non-zero at the unit-cell "
                           "edge (wrong results); increase the cell/vacuum")}
    spec = parse_eigenvalues(out, cfg["hartree_to_ev"])
    if not spec or spec.get("homo_lumo_gap_ev") is None:
        return {"ok": False, "system": True,
                "reason": "gap diagonalization produced no virtual eigenvalues"}
    return {"ok": True, "spectrum": spec, "elapsed": elapsed}


def verify_state_from_wfn(coords, wfn_path: str, cfg: dict, project: str = "master_state",
                          max_scf: int | None = None, timeout: int | None = None,
                          verbose: bool = False, compute_gap: bool = False,
                          live_dir: str | None = None, cancel=None) -> dict:
    """
    ONE CP2K run FROM the submitted state (SCF_GUESS RESTART +
    WFN_RESTART_FILE_NAME): checks that the state is stationary for MY task
    (element, basis, potential, cell, functional, geometry) and returns the
    energy, forces, mag computed by the master. With compute_gap=True a
    second deterministic diagonalization pass adds the occupied/unoccupied
    spectrum and the global HOMO-LUMO gap (v31).

    :param max_scf: how many SCF steps are allowed (default
        restart_verify_steps(cfg): 3 for OT, 6 for SMEAR)
    :param compute_gap: run the deterministic gap diagonalization pass too
    :param live_dir: keep the CP2K .out files there (results/<element>/
        master_cp2k) instead of the removed scratch workdir, for the panel
    :return: dict with keys ok/reason/energy_*/forces_*/gap/mag/scf_*/sysinfo/...
    """
    workdir = tempfile.mkdtemp(prefix="master_state_")
    try:
        project = re.sub(r"[^a-zA-Z0-9_]", "_", project)
        max_scf = int(max_scf or restart_verify_steps(cfg))
        timeout = int(timeout or cfg.get("cp2k_timeout_sec") or CP2K_TIMEOUT)

        local_wfn = os.path.join(workdir, f"{project}-RESTART.wfn")
        shutil.copyfile(wfn_path, local_wfn)
        submitted = parse_wfn_header(local_wfn)

        inp = os.path.join(workdir, f"{project}.inp")
        out = (_live_out_path(live_dir, project)
               or os.path.join(workdir, f"{project}.out"))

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
        cleanup_stale_mpich_shm()
        t0 = time.time()
        # The 3/6-step checkpoint runs its own CP2K and can take minutes on a
        # large cluster. It used to be silent (output went only to the temp
        # file), so the worker looked hung between the run and "check passed".
        # Stream CP2K's SCF steps and a heartbeat into the worker log instead.
        run_cfg = dict(cfg)
        progress = run_cfg.get("progress")
        if callable(progress):
            run_cfg["scf_guard_progress"] = True
            _emit(run_cfg, f"    | local {max_scf}-step checkpoint: CP2K "
                           f"started from the state ({project})")
        else:
            run_cfg["progress"] = lambda _text: None
        if cancel is not None and cancel.is_set():
            return {"ok": False, "cancelled": True,
                    "reason": CANCELLED_REASON, "submitted": submitted,
                    "elapsed": 0.0}
        kill: dict = {}
        _is_error, rc = run_cp2k_with_live_log(
            inp, out, timeout, workdir, run_cfg, kill_info=kill, cancel=cancel)
        elapsed = time.time() - t0
        if callable(progress):
            status = ("cancelled" if kill.get("cancelled") else
                      "timeout" if kill.get("timeout")
                      else f"rc={rc}, {elapsed:.0f} s")
            _emit(run_cfg, f"    | local {max_scf}-step checkpoint: CP2K "
                           f"finished ({status})")
        if kill.get("cancelled"):
            return {"ok": False, "cancelled": True,
                    "reason": CANCELLED_REASON, "submitted": submitted,
                    "elapsed": elapsed}
        if kill.get("timeout"):
            return {"ok": False, "system": True,
                    "reason": f"timeout {timeout} s while verifying the state",
                    "submitted": submitted, "elapsed": elapsed}
        if rc == -2:
            return {"ok": False, "system": True,
                    "reason": f"CP2K command '{cmd}' not found",
                    "submitted": submitted}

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

        if wavelet_boundary_warning(out):
            res["boundary_warning"] = True
            res["reason"] = ("CP2K WAVELET: density non-zero at the unit-cell "
                             "edge (wrong results); increase the cell/vacuum")
            return res

        if rc < 0:
            # Killed by a signal (OOM killer and the like): the machine failed,
            # not the block. Callers must retry, not drop the block/peer.
            res["system"] = True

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
        res["gap"] = None
        res["mag"] = parse_magnetic_moment(out)
        # Physical observables - from this master run (not from worker numbers).
        res["props"] = collect_physical_props(out, res["forces_ev_ang"],
                                              cfg["hartree_to_ev"])
        if compute_gap:
            solver = str(cfg.get("scf_solver") or "OT").upper()
            if solver == "SMEAR":
                # SMEAR already diagonalizes the KS matrix; its occupations are
                # fractional, so the OT/global integer gap pass is not defined.
                # Keep the gap absent rather than invent a random number.
                res["props"].pop("homo_lumo_gap_ev", None)
            else:
                gap_out = _live_out_path(live_dir, f"{project}_gap")
                gap = _gap_spectrum(workdir, coords, cfg, local_wfn,
                                    project, timeout, run_cfg,
                                    out_path=gap_out, cancel=cancel)
                if not gap.get("ok"):
                    res["reason"] = str(gap.get("reason") or "gap pass failed")
                    if gap.get("cancelled"):
                        res["cancelled"] = True
                    if gap.get("system"):
                        res["system"] = True
                    if gap.get("boundary_warning"):
                        res["boundary_warning"] = True
                    return res
                spec = gap["spectrum"]
                props = dict(res.get("props") or {})
                for key, value in spec.items():
                    if value is not None:
                        props[key] = value
                res["props"] = props
                res["gap"] = props.get("homo_lumo_gap_ev")
                res["gap_elapsed"] = gap.get("elapsed")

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
# floor deterministically; a cluster run keeps the consensus eps_scf
# (CP2K_PROFILE["eps_scf"], 1e-5 since v30.2).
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


