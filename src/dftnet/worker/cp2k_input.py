#!/usr/bin/env python3
"""CP2K input rendering: the one template both the master and the worker use.

Nothing here starts CP2K. Values from the task are numbers or keywords, never
raw text: a profile string like "400\n&END MGRID" used to add arbitrary CP2K
sections, i.e. the master could run directives on the worker machine (audit 5,
M2). The cell, basis, pseudopotential and cutoffs are derived here from the
geometry and the network profile, so the master and a peer compute them
identically.
"""

import hashlib
import json
import math
import os
import re

import numpy as np

from ..core.elements import (
    PSEUDOPOTENTIALS,
    get_basis,
    get_potential,
)
from ..protocol import consensus

TEMPLATE = """&GLOBAL
  PROJECT {project}
  RUN_TYPE {run_type}
  PRINT_LEVEL {print_level}
{diag_line}{grid_line}&END GLOBAL

&FORCE_EVAL
  METHOD Quickstep
  &DFT
    BASIS_SET_FILE_NAME BASIS_MOLOPT
    POTENTIAL_FILE_NAME GTH_POTENTIALS
{wfn_restart_line}    LSD
{charge_line}{multiplicity_line}
    &MGRID
      CUTOFF {cutoff}
      REL_CUTOFF {rel_cutoff}
    &END MGRID
    &QS
      EPS_DEFAULT {eps_default}
    &END QS
    &SCF
      SCF_GUESS {scf_guess}
      EPS_SCF {eps_scf}
      MAX_SCF {max_scf}
      {ignore_convergence}
{scf_solver_block}{restart_print_block}    &END SCF
    &XC
      &XC_FUNCTIONAL PBE
      &END XC_FUNCTIONAL
{vdw_block}    &END XC
    &POISSON
      POISSON_SOLVER WAVELET
      PERIODIC NONE
    &END POISSON
    &PRINT
{print_blocks}    &END PRINT
  &END DFT

  &SUBSYS
    &CELL
      ABC {cell_size} {cell_size} {cell_size}
      PERIODIC NONE
    &END CELL
    &COORD
{coords_block}
    &END COORD
{kinds_block}
  &END SUBSYS
{force_print_block}&END FORCE_EVAL
"""

# ============================================================
# CP2K computational parameters - the ONLY place to change them.
# They are deliberately not in config.json: these are rare "hardware" settings
# and they must match between the worker and the master.
# A key can be overridden in cfg when needed (tests/experiments).
# ============================================================
# Numerical parameters the block numbers depend on (grid, functional,
# tolerances, solver, rank count) live in consensus.py - that is the network
# profile, checked by every peer. A parameter needed for reproducibility must
# be there, not here.
#
# Here are the other "hardware" settings: they can be changed locally and do
# not affect the block numbers (printing, timeout, cube cleanup, thread count).
#
# box_padding: vacuum around the cluster, box = diameter + 2*box_padding (A).
#   20 A for Cu2 gives dE = 0; 14 A already gives +8.6 meV (periodic images).
# cell_padding_frac / cell_max_factor: cell = diameter + 2*padding, where
#   padding >= frac*diameter (the cell is "much larger" than the cluster so
#   the wavefunction decays at the edges), and the upper bound is a factor of
#   the required size (garbage guard, not a physical limit).
CP2K_PARAMS = {
    **consensus.CP2K_PROFILE,
    "print_level": "LOW",
    "cp2k_timeout_sec": 86400,
    # Execution (not consensus, not in the header): how many ranks and threads,
    # log verbosity. Worker values come from src/worker.json -> cp2k (or env),
    # see worker._local_cfg; the master's come from config.json -> cluster ->
    # execution (main._apply_cluster_settings).
    "mpi_ranks": int(consensus.EXECUTION_DEFAULTS["mpi_ranks"]),
    "ot_energy_gap": 0.0,      # 0 - do not print (CP2K default 0.08 Ha)
    "ot_linesearch": "",       # empty - do not print (for example 3POINT)
    # Solver path for a local SCF ladder rung (not part of the block header):
    # "OT" is the consensus profile; "SMEAR" is a temporary diagonalization +
    # Fermi-Dirac smearing density preparation, always followed by consensus OT.
    "scf_solver": "OT",
    "smear_temperature": 300.0,
    "mix_method": "BROYDEN_MIXING",
    "mix_alpha": 0.2,
    "mix_beta": 1.5,
    "mix_nbroyden": 8,
    "added_mos": 0,            # 0 - auto for the smearing rung (16..4*n)
    # v31: the HOMO-LUMO gap is computed by the separate deterministic
    # diagonalization pass (render_cp2k_input(..., gap_diagonalization=True)).
    # The OT run does not ask CP2K for unoccupied orbitals: `&MO_CUBES NLUMO`
    # calls `ot_eigensolver` with a random start, which is not reproducible
    # and may converge to a higher virtual state.
    "print_mo_cubes": False,
    # Write the wavefunction restart file every N SCF steps (0 - keep CP2K's
    # own default, QS_SCF 20). A killed run can then be resumed from its last
    # dump instead of starting from atoms; local I/O, not consensus.
    "restart_each_scf": 0,
    "cleanup_cubes": True,     # delete *.cube after parsing (saves disk)
    "omp_threads": 0,          # 0 - auto (local setting, not consensus)
}


# CP2K syntax requires MAX_SCF; it is NOT a convergence budget for a
# production worker run (the deadline projection, the stall guard and the
# template deadline stop the run). Set far above anything that can finish
# inside the deadline; preparation/verification paths pass explicit values.
SCF_STEP_CEILING = 1_000_000


# Print blocks specific to the role. MO_CUBES in a diagnostic run prints
# occupied eigenvalues only (NLUMO 0) and never writes cubes.
MO_CUBES_BLOCK = """      &MO_CUBES
        NHOMO 1
        NLUMO 0
        WRITE_CUBE F
      &END MO_CUBES
"""
GAP_MO_CUBES_BLOCK = """      &MO_CUBES
        NHOMO 1
        NLUMO 1
        WRITE_CUBE F
      &END MO_CUBES
"""

MULLIKEN_BLOCK = """      &MULLIKEN ON
      &END MULLIKEN
      &MOMENTS ON
      &END MOMENTS
"""


def _gap_solver_block() -> str:
    """The deterministic gap-pass solver: diagonalization + ADDED_MOS.

    No &MIXING block: MAX_SCF is 1, so the mixed density is never used, but
    Broyden mixing allocates full-grid buffers at initialization (+2.8 GB on
    a 15 A cell at 600 Ry: a 4-atom gap pass reached 7.65 GB and was OOM-killed
    on an 8 GB node). Without it the pass peaks at ~5 GB and gives identical
    eigenvalues for the same state.
    """
    return (
        f"      ADDED_MOS {consensus.GAP_DIAG_ADDED_MOS}\n"
        "      &DIAGONALIZATION\n"
        "        ALGORITHM STANDARD\n"
        "      &END DIAGONALIZATION\n"
    )




# Profile values (cutoff, eps, ot_minimizer...) come from the task and are
# substituted into .inp via TEMPLATE.format. While they travelled as raw
# strings, a value like "400\n&END MGRID\n &MGRID ..." added arbitrary CP2K
# sections - i.e. the master got its directives executed on the worker machine
# (audit 5, M2). Now a value must be a number (or a keyword from
# [A-Za-z0-9_]) and is rendered by the worker itself.
_NUMBER_RE = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")
_KEYWORD_RE = re.compile(r"^[A-Za-z0-9_]{1,32}$")
_SYMBOL_RE = re.compile(r"^[A-Z][a-z]?$")


def _as_number(key, value):
    """Number from the task. Any non-numeric text is a task error."""
    if isinstance(value, bool):
        raise ValueError(f"{key}: expected a number, got {value!r}")
    if isinstance(value, (int, float)):
        number = value
    elif isinstance(value, str) and _NUMBER_RE.match(value.strip()):
        text = value.strip()
        number = float(text)
        if number.is_integer() and "." not in text and "e" not in text.lower():
            number = int(text)
    else:
        raise ValueError(f"{key}: expected a number, got {value!r}")
    if isinstance(number, float) and not math.isfinite(number):
        raise ValueError(f"{key}: not a finite number")
    return number


def _num(cfg, key):
    """Numeric CP2K parameter: from cfg, otherwise the constant from CP2K_PARAMS."""
    value = cfg.get(key)
    return _as_number(key, CP2K_PARAMS[key] if value is None else value)


def _keyword(cfg, key):
    """CP2K keyword (DIIS, FULL_SINGLE_INVERSE, LOW...).

    Letters/digits/underscore only: a newline and a space are impossible, so
    "printing an extra section" via ot_minimizer cannot work.
    """
    value = cfg.get(key)
    if value is None:
        value = CP2K_PARAMS[key]
    text = str(value).strip()
    if text and not _KEYWORD_RE.match(text):
        raise ValueError(f"{key}: invalid value {value!r} "
                         f"(a CP2K keyword was expected)")
    return text


def force_print_block(project: str) -> str:
    """
    &PRINT &FORCES section.

    No FILENAME: CP2K adds the project prefix and the step suffix anyway, and
    with FILENAME we get garbage like '<project>-<FILENAME>-1_0.xyz'.
    The file is later located by pattern in locate_forces_file().
    """
    return """  &PRINT
    &FORCES ON
    &END FORCES
  &END PRINT

"""


def build_print_blocks(cfg: dict) -> str:
    """
    Builds the &PRINT section for the task.

    MO cubes are needed only for the HOMO-LUMO gap line in the log (files are deleted).
    """
    parts = []
    if cfg.get("print_mo_cubes", CP2K_PARAMS["print_mo_cubes"]):
        parts.append(MO_CUBES_BLOCK)
    parts.append(MULLIKEN_BLOCK)
    return "".join(parts)


# ============================================================
# Pseudopotentials / electron count
# ============================================================


def valence_electrons(potential: str) -> int:
    """Valence electron count per atom from the potential name, e.g. GTH-PBE-q11 -> 11."""
    m = re.search(r"-q(\d+)", potential or "")
    if not m:
        raise ValueError(f"Could not determine the valence electron count from '{potential}'")
    return int(m.group(1))


# ---------- Geometry hash ----------
def _geometry_hash(coords, cfg):
    """
    Hash of coordinates (to 1e-4 A) plus key calculation parameters.
    Same geometry + same parameters -> same hash -> the cache is valid.
    """
    coords_rounded = [[round(float(x), 4) for x in atom] for atom in coords]
    payload = {
        "coords": coords_rounded,
        "cell_size": resolve_cell_size(coords, cfg),
        "element": cfg.get("element"),
        "potential": cfg.get("potential") or PSEUDOPOTENTIALS.get(cfg.get("element"), ""),
    }
    s = json.dumps(payload, sort_keys=True)
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


# ---------- .inp generation ----------
def _sci(value) -> str:
    """1e-06 -> '1.0E-06' (a format CP2K definitely parses)."""
    return f"{float(value):.1E}"


def resolve_cell_size(coords, cfg: dict) -> float:
    """
    Cubic cell size: cluster diameter plus vacuum around it (A).

    Vacuum grows with the cluster: `padding = max(box_padding,
    cell_padding_frac * diameter)`. CP2K requires the cell to be noticeably
    larger than the cluster, otherwise the wavefunction does not decay at the
    edges. The static 100 A cap did not provide that: in 3D it truncated clusters
    from n~1100, and atoms ended up outside the cell (audit 19, H-04b). The upper
    bound is now `cell_max_factor` of the required size - a garbage guard.

    The size depends ONLY on the geometry and the network profile, so the worker,
    the master and a peer compute it identically.
    """
    arr = np.asarray(coords, dtype=np.float64)
    min_cell = float(_num(cfg, "min_cell_size"))
    if arr.size == 0:
        return min_cell
    centered = arr - arr.mean(axis=0)
    diameter = 2.0 * float(np.linalg.norm(centered, axis=1).max())
    pad = max(float(_num(cfg, "box_padding")),
              float(_num(cfg, "cell_padding_frac")) * diameter)
    need = diameter + 2.0 * pad
    size = max(need, min_cell)
    size = min(size, float(_num(cfg, "cell_max_factor")) * need)
    return float(np.ceil(size * 2.0) / 2.0)   # step 0.5 A


def _species_list(n_atoms, cfg) -> list[str]:
    """Per-atom symbol list: cfg['species'] or one element for all.

    Symbols go into &KIND and &COORD as text, so they are checked against the
    potential catalogue: an unknown species is a task error, not a reason to
    compute "something". Silently substituting the element for the submitted
    composition would give a different calculation that the master would reject
    anyway.
    """
    species = cfg.get("species")
    if species and len(species) == n_atoms:
        checked = []
        for sym in species:
            if not isinstance(sym, str) or not _SYMBOL_RE.match(sym) \
                    or sym not in PSEUDOPOTENTIALS:
                raise ValueError(f"atom species {sym!r} is not in the potential catalogue")
            checked.append(sym)
        return checked
    return [cfg["element"]] * n_atoms


def build_kinds_block(species: list[str]) -> str:
    """One &KIND per chemical element in the system."""
    seen, blocks = [], []
    for sym in species:
        if sym in seen:
            continue
        seen.append(sym)
        blocks.append(
            f"    &KIND {sym}\n"
            f"      BASIS_SET {get_basis(sym)}\n"
            f"      POTENTIAL {get_potential(sym)}\n"
            f"    &END KIND"
        )
    return "\n".join(blocks)


def _coords_block(coords, cfg, cell_size: float | None = None) -> str:
    """Text block &COORD with coordinates centred in the cell."""
    cell_size = float(cell_size if cell_size is not None else resolve_cell_size(coords, cfg))
    coords_arr = np.array(coords, dtype=np.float64)
    center_of_mass = coords_arr.mean(axis=0)
    cell_center = np.array([cell_size / 2.0] * 3)
    coords_arr = coords_arr - center_of_mass + cell_center
    species = _species_list(len(coords_arr), cfg)
    return "\n".join(
        f"      {symbol}  {x:.8f}  {y:.8f}  {z:.8f}"
        for symbol, (x, y, z) in zip(species, coords_arr)
    )


# D3(BJ) is consensus data: the block is built from CP2K_PROFILE, never from
# a task/config string (the same reason profile numbers are validated: a raw
# string could add arbitrary CP2K sections).
def build_vdw_block() -> str:
    """CP2K `&VDW_POTENTIAL` for the network's D3(BJ) correction ("" if off)."""
    if not consensus.CP2K_PROFILE.get("dftd3"):
        return ""
    kind = str(consensus.CP2K_PROFILE.get("dftd3_type") or "DFTD3(BJ)")
    if kind not in ("DFTD3", "DFTD3(BJ)"):
        raise ValueError(f"dftd3_type: unsupported value {kind!r}")
    reference = str(consensus.CP2K_PROFILE.get("dftd3_reference") or "PBE")
    if not _KEYWORD_RE.match(reference):
        raise ValueError(f"dftd3_reference: invalid value {reference!r}")
    cutoff = _as_number("dftd3_r_cutoff",
                        consensus.CP2K_PROFILE.get("dftd3_r_cutoff", 15.0))
    return f"""      &VDW_POTENTIAL
        POTENTIAL_TYPE PAIR_POTENTIAL
        &PAIR_POTENTIAL
          TYPE {kind}
          PARAMETER_FILE_NAME dftd3.dat
          REFERENCE_FUNCTIONAL {reference}
          R_CUTOFF {cutoff:g}
        &END PAIR_POTENTIAL
      &END VDW_POTENTIAL
"""


GRID_BACKENDS = ("CPU", "AUTO", "REFERENCE", "DGEMM", "GPU")


def _scf_solver_block(cfg: dict, n_atoms: int = 1) -> str:
    """The solver part of &SCF: consensus OT or a smearing preparation."""
    solver = _keyword(cfg, "scf_solver").upper() or "OT"
    if solver == "SMEAR":
        temp = float(_num(cfg, "smear_temperature"))
        alpha = float(_num(cfg, "mix_alpha"))
        beta = float(_num(cfg, "mix_beta"))
        nbroyden = int(float(_num(cfg, "mix_nbroyden")))
        added = int(float(_num(cfg, "added_mos") or 0))
        if added <= 0:
            # CP2K -1 = every basis function is an MO. The old
            # max(16, 4*n_atoms) left a 3d metal cluster without enough empty
            # states for a 3000 K smear: Fe4 (104 basis functions, 40/24
            # occupied) printed "the last MO => Add more MOs for proper
            # smearing" on every step and the density oscillated
            # (live 2026-12-23).
            added = -1
        # Keep the consensus spin state while smearing: without a fixed
        # magnetic moment Fermi-Dirac filling lets n(alpha)-n(beta) drift on
        # an open-shell cluster (CuO n=2 printed |spin| = 3.0 muB instead of
        # 1.0 and the total energy swung by several Ha between steps).
        mult = int(cfg.get("multiplicity") or 0)
        # -1 is CP2K's special value: keep the integer number of spin-up and
        # spin-down electrons (from MULTIPLICITY) while the occupations inside
        # each spin channel smear. An explicit number (mult - 1) lets the two
        # spin counts drift fractionally and made the open-shell SCF swing.
        fixed_mag = ("        FIXED_MAGNETIC_MOMENT -1\n"
                     if mult > 0 else "")
        mix_method = _keyword(cfg, "mix_method").upper() or "BROYDEN_MIXING"
        if mix_method not in ("BROYDEN_MIXING", "DIRECT_P_MIXING",
                              "PULAY_MIXING", "KERKER_MIXING"):
            raise ValueError(f"mix_method: unsupported value {mix_method!r}")
        mix_extra = ""
        if mix_method in ("BROYDEN_MIXING", "PULAY_MIXING"):
            mix_extra = (f"        BETA {beta:g}\n"
                         f"        NBROYDEN {nbroyden}\n")
        elif mix_method == "KERKER_MIXING":
            mix_extra = f"        BETA {beta:g}\n"
        return (
            f"      ADDED_MOS {added}\n"
            "      &DIAGONALIZATION\n"
            "        ALGORITHM STANDARD\n"
            "      &END DIAGONALIZATION\n"
            "      &MIXING\n"
            f"        METHOD {mix_method}\n"
            f"        ALPHA {alpha:g}\n"
            f"{mix_extra}"
            "      &END MIXING\n"
            "      &SMEAR ON\n"
            "        METHOD FERMI_DIRAC\n"
            f"        ELECTRONIC_TEMPERATURE {temp:g}\n"
            f"{fixed_mag}"
            "      &END SMEAR\n"
        )
    if solver != "OT":
        raise ValueError(f"scf_solver: unsupported value {solver!r}")
    ot_extra = ""
    gap = float(_num(cfg, "ot_energy_gap") or 0.0)
    if gap > 0:
        ot_extra += f"        ENERGY_GAP {gap:g}\n"
    linesearch = _keyword(cfg, "ot_linesearch")
    if linesearch:
        ot_extra += f"        LINESEARCH {linesearch}\n"
    return (
        "      &OT\n"
        f"        MINIMIZER {_keyword(cfg, 'ot_minimizer')}\n"
        f"        PRECONDITIONER {_keyword(cfg, 'ot_preconditioner')}\n"
        f"{ot_extra}      &END OT\n"
    )


def _restart_print_block(cfg: dict) -> str:
    """Periodic wavefunction dump inside &SCF (local I/O, never physics)."""
    value = int(_num(cfg, "restart_each_scf") or 0)
    if value <= 0:
        return ""
    return (
        "      &PRINT\n"
        "        &RESTART ON\n"
        "          BACKUP_COPIES 1\n"
        "          &EACH\n"
        f"            QS_SCF {value}\n"
        "          &END EACH\n"
        "        &END RESTART\n"
        "      &END PRINT\n"
    )


def render_cp2k_input(
    project: str,
    coords,
    cfg: dict,
    run_type: str = "ENERGY_FORCE",
    max_scf: int | None = None,
    ignore_convergence: bool = True,
    scf_guess: str = "ATOMIC",
    wfn_restart_file: str | None = None,
    print_blocks: str | None = None,
    gap_diagonalization: bool = False,
) -> str:
    """
    Single CP2K input template (worker and master).

    scf_guess/wfn_restart_file - start from the submitted state
                                 (SCF_GUESS RESTART + WFN_RESTART_FILE_NAME in &DFT).
    gap_diagonalization - the deterministic v31 gap pass: ENERGY-only,
        one diagonalization from the same state, ADDED_MOS virtuals, no
        forces and only the MO_CUBES eigenvalue print block.
    """
    element = cfg["element"]
    potential = cfg.get("potential") or get_potential(element)
    species = _species_list(len(coords), cfg)
    kinds_block = build_kinds_block(species)

    charge = int(cfg.get("charge") or 0)
    multiplicity = int(cfg.get("multiplicity") or 0)
    charge_line = f"    CHARGE {charge}\n" if charge else ""
    multiplicity_line = (f"    MULTIPLICITY {multiplicity}\n" if multiplicity > 0 else "")

    if gap_diagonalization:
        run_type = "ENERGY"
        max_scf = int(consensus.GAP_DIAG_MAX_SCF)
        ignore_convergence = True
        print_blocks = GAP_MO_CUBES_BLOCK
    elif print_blocks is None:
        print_blocks = build_print_blocks(cfg)

    wfn_line = ""
    if wfn_restart_file:
        # In CP2K 2024.3+/2026.2 this is a &DFT key, not &SCF (&SCF -> ABORT).
        wfn_line = f"    WFN_RESTART_FILE_NAME {wfn_restart_file}\n"

    ignore_kw = "IGNORE_CONVERGENCE_FAILURE T" if ignore_convergence else ""
    if max_scf is None:
        # max_scf is no longer a worker stopping rule (the deadline
        # projection/stall guards bound a production SCF). CP2K still needs a
        # numeric MAX_SCF keyword: a run without an explicit max_scf (the
        # preparation/verification paths pass one explicitly) gets this
        # non-binding ceiling instead of the legacy consensus profile value.
        raw_max = cfg.get("max_scf") if isinstance(cfg, dict) else None
        max_scf = (int(_num(cfg, "max_scf"))
                   if raw_max not in (None, "", 0)
                   else SCF_STEP_CEILING)

    scf_solver_block = (_gap_solver_block() if gap_diagonalization
                        else _scf_solver_block(cfg, n_atoms=len(coords)))

    cell_size = resolve_cell_size(coords, cfg)
    library = str(cfg.get("diag_library")
                  or os.environ.get("CP2K_DIAG_LIBRARY") or "").strip()
    diag_line = ""
    if library:
        if not re.fullmatch(r"[A-Za-z_]+", library):
            raise ValueError(f"invalid diagonalization library: {library!r}")
        diag_line = f"  PREFERRED_DIAG_LIBRARY {library}\n"

    # The GRID GPU backend is pathologically slow for forces with high angular
    # momenta (CP2K issue #3925; Cu DZVP has f functions: ~6 min per verifier
    # run on a GPU node vs 75 s on the CPU backend).  The developers' workaround
    # is the CPU backend; a node with a fast FP64 card may set AUTO/GPU via
    # CP2K_GRID_BACKEND (or cfg["grid_backend"]).  A backend choice does not
    # change the computed numbers, only the implementation.
    backend = str(cfg.get("grid_backend")
                  or os.environ.get("CP2K_GRID_BACKEND") or "CPU").strip().upper()
    if backend not in GRID_BACKENDS:
        raise ValueError(f"invalid grid backend: {backend!r}")
    grid_line = f"  &GRID\n    BACKEND {backend}\n  &END GRID\n"

    return TEMPLATE.format(
        project=project,
        run_type=run_type,
        print_level=_keyword(cfg, "print_level"),
        cutoff=_num(cfg, "cutoff"),
        rel_cutoff=_num(cfg, "rel_cutoff"),
        eps_default=_sci(_num(cfg, "eps_default")),
        eps_scf=_sci(_num(cfg, "eps_scf")),
        scf_solver_block=scf_solver_block,
        restart_print_block=_restart_print_block(cfg),
        max_scf=max_scf,
        ignore_convergence=ignore_kw,
        scf_guess=scf_guess,
        wfn_restart_line=wfn_line,
        print_blocks=print_blocks,
        force_print_block=("" if gap_diagonalization
                           else force_print_block(project)),
        cell_size=cell_size,
        coords_block=_coords_block(coords, cfg, cell_size),
        kinds_block=kinds_block,
        charge_line=charge_line,
        multiplicity_line=multiplicity_line,
        vdw_block=build_vdw_block(),
        element=element,
        potential=potential,
        diag_line=diag_line,
        grid_line=grid_line,
    )


def write_cp2k_input(inp_path: str, project: str, coords, cfg: dict, *,
                     scf_guess: str = "ATOMIC",
                     wfn_restart_file: str | None = None,
                     max_scf: int | None = None):
    """Writes .inp for a worker run (ENERGY_FORCE + forces).

    scf_guess/wfn_restart_file continue a run from its own state (the tighter
    eps_scf retry); the defaults are the normal atomic guess.
    """
    text = render_cp2k_input(project, coords, cfg, max_scf=max_scf,
                             scf_guess=scf_guess,
                             wfn_restart_file=wfn_restart_file)
    # The run directory is local state (results/<element>): a worker may be
    # asked for an element it has never computed before, so never assume the
    # directory already exists.
    parent = os.path.dirname(os.path.abspath(inp_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(inp_path, "w", encoding="utf-8") as f:
        f.write(text)


def data_dir() -> str:
    """CP2K data directory (BASIS_MOLOPT, GTH_POTENTIALS) or an empty string."""
    for cand in (os.environ.get("CP2K_DATA_DIR"),
                 os.environ.get("CP2K_DATA"),
                 "/opt/cp2k/data", "/usr/share/cp2k/data"):
        if cand and os.path.isdir(cand):
            return cand
    return ""


def check_data_files(chemistry: dict) -> list[str]:
    """Checks basis/potential names against the CP2K data files.

    The element catalogue may be ahead of the image: a basis missing from
    BASIS_MOLOPT crashes CP2K on the very first task. If the data files are not
    visible (not running in the container) the check is simply skipped.
    """
    root = data_dir()
    if not root:
        return []
    problems = []
    if consensus.CP2K_PROFILE.get("dftd3"):
        d3_path = os.path.join(root, "dftd3.dat")
        if not os.path.exists(d3_path):
            problems.append(f"dftd3.dat is not in the CP2K data directory {root}")
    basis_path = os.path.join(root, "BASIS_MOLOPT")
    pot_path = os.path.join(root, "GTH_POTENTIALS")
    basis_text = ""
    pot_text = ""
    try:
        with open(basis_path, "r", encoding="utf-8", errors="replace") as f:
            basis_text = f.read()
        with open(pot_path, "r", encoding="utf-8", errors="replace") as f:
            pot_text = f.read()
    except OSError:
        return []
    for sym, rec in (chemistry or {}).items():
        basis = str(rec.get("basis") or "")
        if basis and not re.search(rf"^\s*{re.escape(sym)}\s+{re.escape(basis)}\s",
                                   basis_text, re.M):
            problems.append(f"{sym}: basis {basis} is not in BASIS_MOLOPT")
        pot = str(rec.get("potential") or "")
        if pot and not re.search(rf"^\s*{re.escape(sym)}\s+{re.escape(pot)}\s",
                                 pot_text, re.M):
            problems.append(f"{sym}: potential {pot} is not in GTH_POTENTIALS")
    return problems


def dry_run_input(cfg: dict, composition: dict, out_path: str) -> str:
    """Builds .inp for the current system WITHOUT running CP2K.

    Catches at start what would otherwise surface an hour later: a missing
    basis/potential, an unknown element, a broken template. The geometry is the
    formula unit laid out in a row with atom_diameter spacing: enough to check
    the input, no energy or forces are computed.
    """
    syms = []
    for sym, cnt in composition.items():
        syms += [str(sym)] * int(cnt)
    if not syms:
        raise ValueError("dry_run_input: empty system composition")
    step = float(cfg.get("atom_diameter") or 2.0)
    coords = [[i * step, 0.0, 0.0] for i in range(len(syms))]
    piece = dict(cfg)
    piece["species"] = syms
    # master element is the system slug (al2o3), while get_potential expects a
    # symbol; the explicit potential of the first species removes the ambiguity.
    piece["potential"] = get_potential(syms[0])
    text = render_cp2k_input(f"{cfg.get('element') or 'system'}_dry",
                             coords, piece)
    parent = os.path.dirname(os.path.abspath(out_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(text)
    return out_path


