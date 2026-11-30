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

import os
import math
import re
import sys
import json
import glob
import time
import shutil
import struct
import tempfile
import hashlib
import subprocess

import json

import numpy as np

import consensus


# Pseudopotential table for the elements (qN = number of valence electrons)
# Pseudopotential table (GTH-PBE-qN = N valence electrons).
# Adding an element is one line; the DZVP-MOLOPT-SR-GTH basis exists for H-Kr and part of the heavy ones.
# The full table is needed for composite systems (Al2O3: O, NaCl: Na/Cl).
# For elements from src/elements.json the values come from the catalogue:
# diameter, valence and basis are there too, and the panel builds lists from it.
PSEUDOPOTENTIALS = {
    "H": "GTH-PBE-q1", "He": "GTH-PBE-q2",
    "Li": "GTH-PBE-q3", "Be": "GTH-PBE-q4", "B": "GTH-PBE-q3",
    "C": "GTH-PBE-q4", "N": "GTH-PBE-q5", "O": "GTH-PBE-q6",
    "F": "GTH-PBE-q7", "Ne": "GTH-PBE-q8",
    "Na": "GTH-PBE-q9", "Mg": "GTH-PBE-q10", "Al": "GTH-PBE-q3",
    "Si": "GTH-PBE-q4", "P": "GTH-PBE-q5", "S": "GTH-PBE-q6",
    "Cl": "GTH-PBE-q7", "Ar": "GTH-PBE-q8",
    "K": "GTH-PBE-q9", "Ca": "GTH-PBE-q10",
    "Ti": "GTH-PBE-q12", "V": "GTH-PBE-q13", "Cr": "GTH-PBE-q14",
    "Mn": "GTH-PBE-q15", "Fe": "GTH-PBE-q16", "Co": "GTH-PBE-q17",
    "Ni": "GTH-PBE-q18", "Cu": "GTH-PBE-q11", "Zn": "GTH-PBE-q12",
    "Br": "GTH-PBE-q7", "Kr": "GTH-PBE-q8",
    "Ag": "GTH-PBE-q11", "Cd": "GTH-PBE-q12", "I": "GTH-PBE-q7",
    "Au": "GTH-PBE-q11",
}

ELEMENTS_JSON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "elements.json")


def load_elements() -> dict:
    """Element catalogue (panel + CP2K). An empty file is a configuration error."""
    with open(ELEMENTS_JSON, "r", encoding="utf-8") as f:
        return json.load(f)


ELEMENTS = load_elements()
ELEMENT_DEFAULTS = ELEMENTS.get("elements") or {}
DEFAULT_BASIS = ELEMENTS.get("basis") or "DZVP-MOLOPT-SR-GTH"
# The catalogue wins over the table: one edit and both CP2K and the panel see the same.
PSEUDOPOTENTIALS.update({sym: data["pseudopotential"]
                         for sym, data in ELEMENT_DEFAULTS.items()})
# The basis is a property of the element too: DZVP-MOLOPT-SR-GTH does not exist for all
# elements, and "one basis for everything" would break such systems in CP2K input.
BASIS_BY_ELEMENT = {sym: (data.get("basis") or DEFAULT_BASIS)
                    for sym, data in ELEMENT_DEFAULTS.items()}


def get_basis(element: str) -> str:
    """Element basis: from the catalogue, otherwise the shared DEFAULT_BASIS."""
    return BASIS_BY_ELEMENT.get(str(element)) or DEFAULT_BASIS


def get_valence(element: str) -> int:
    """Valence electron count: valence from the catalogue, otherwise the q number."""
    data = ELEMENT_DEFAULTS.get(str(element)) or {}
    value = data.get("valence")
    if type(value) is int and value > 0:
        return value
    m = re.search(r"-q(\d+)", get_potential(element))
    return int(m.group(1)) if m else 0


def chemistry_for(composition) -> dict:
    """Chemistry profile of the system: {element: basis, potential, valence}.

    It goes into the block header (protocol v9) and is part of block_id. So two
    nodes with different elements.json cannot "accidentally" compute different
    chemistry under one block_id: block_id itself diverges.

    An unknown element is an error HERE, at input time (master start or task
    creation), not an hour later inside CP2K.
    """
    out = {}
    for sym in sorted(composition):
        out[str(sym)] = {
            "basis": get_basis(sym),
            "potential": get_potential(sym),
            "valence": get_valence(sym),
        }
    return out


# ---------- CP2K template (shared by the worker and the master) ----------
TEMPLATE = """&GLOBAL
  PROJECT {project}
  RUN_TYPE {run_type}
  PRINT_LEVEL {print_level}
&END GLOBAL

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
      &OT
        MINIMIZER {ot_minimizer}
        PRECONDITIONER {ot_preconditioner}
{ot_extra}      &END OT
    &END SCF
    &XC
      &XC_FUNCTIONAL PBE
      &END XC_FUNCTIONAL
    &END XC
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
    # log verbosity. Values come from config.json -> cluster -> execution (or
    # env), see worker._local_cfg / main._apply_cluster_settings.
    "mpi_ranks": int(consensus.EXECUTION_DEFAULTS["mpi_ranks"]),
    "ot_energy_gap": 0.0,      # 0 - do not print (CP2K default 0.08 Ha)
    "ot_linesearch": "",       # empty - do not print (for example 3POINT)
    "print_mo_cubes": True,    # needed so CP2K prints the HOMO-LUMO gap
    "cleanup_cubes": True,     # delete *.cube after parsing (saves disk)
    "omp_threads": 0,          # 0 - auto (local setting, not consensus)
}


# Print blocks specific to the role
MO_CUBES_BLOCK = """      &MO_CUBES
        NHOMO 1
        NLUMO 1
      &END MO_CUBES
"""

MULLIKEN_BLOCK = """      &MULLIKEN ON
      &END MULLIKEN
      &MOMENTS ON
      &END MOMENTS
"""


# ---------- State acceptance policy (-RESTART.wfn) ----------
RESTART_VERIFY_SCF = 3                 # the SCF from the submitted state must converge in 3 steps
REQUIRE_RESTART_READ_CONFIRMATION = True
TOL_GRAD = 1e-4                        # frame metadata only, does not decide acceptance
CP2K_TIMEOUT = 3600                    # timeout of one CP2K run, seconds
# Deterministic failure cache: how long we remember "this geometry does not compute".
# Needed so a killed run is not repeated on the same machine (large systems take
# tens of minutes). Timeout and OOM are not written here: they depend on the machine.
FAIL_CACHE_TTL = 3600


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
def get_potential(element: str) -> str:
    potential = PSEUDOPOTENTIALS.get(element)
    if potential is None:
        raise KeyError(
            f"Element {element} has no pseudopotential. "
            f"Available: {list(PSEUDOPOTENTIALS.keys())}"
        )
    return potential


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
    element = cfg["element"]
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
) -> str:
    """
    Single CP2K input template (worker and master).

    scf_guess/wfn_restart_file - start from the submitted state
                                 (SCF_GUESS RESTART + WFN_RESTART_FILE_NAME in &DFT).
    """
    element = cfg["element"]
    potential = cfg.get("potential") or get_potential(element)
    species = _species_list(len(coords), cfg)
    kinds_block = build_kinds_block(species)

    charge = int(cfg.get("charge") or 0)
    multiplicity = int(cfg.get("multiplicity") or 0)
    charge_line = f"    CHARGE {charge}\n" if charge else ""
    multiplicity_line = (f"    MULTIPLICITY {multiplicity}\n" if multiplicity > 0 else "")

    if print_blocks is None:
        print_blocks = build_print_blocks(cfg)

    wfn_line = ""
    if wfn_restart_file:
        # In CP2K 2024.3 this is a &DFT key, not &SCF (in &SCF -> ABORT unknown keyword).
        wfn_line = f"    WFN_RESTART_FILE_NAME {wfn_restart_file}\n"

    ignore_kw = "IGNORE_CONVERGENCE_FAILURE T" if ignore_convergence else ""
    if max_scf is None:
        max_scf = int(_num(cfg, "max_scf"))

    ot_extra = ""
    gap = float(_num(cfg, "ot_energy_gap") or 0.0)
    if gap > 0:
        ot_extra += f"        ENERGY_GAP {gap:g}\n"
    linesearch = _keyword(cfg, "ot_linesearch")
    if linesearch:
        ot_extra += f"        LINESEARCH {linesearch}\n"

    cell_size = resolve_cell_size(coords, cfg)

    return TEMPLATE.format(
        project=project,
        run_type=run_type,
        print_level=_keyword(cfg, "print_level"),
        cutoff=_num(cfg, "cutoff"),
        rel_cutoff=_num(cfg, "rel_cutoff"),
        eps_default=_sci(_num(cfg, "eps_default")),
        eps_scf=_sci(_num(cfg, "eps_scf")),
        ot_minimizer=_keyword(cfg, "ot_minimizer"),
        ot_preconditioner=_keyword(cfg, "ot_preconditioner"),
        ot_extra=ot_extra,
        max_scf=max_scf,
        ignore_convergence=ignore_kw,
        scf_guess=scf_guess,
        wfn_restart_line=wfn_line,
        print_blocks=print_blocks,
        force_print_block=force_print_block(project),
        cell_size=cell_size,
        coords_block=_coords_block(coords, cfg, cell_size),
        kinds_block=kinds_block,
        charge_line=charge_line,
        multiplicity_line=multiplicity_line,
        element=element,
        potential=potential,
    )


def write_cp2k_input(inp_path: str, project: str, coords, cfg: dict):
    """Writes .inp for a worker run (ENERGY_FORCE + forces)."""
    with open(inp_path, "w", encoding="utf-8") as f:
        f.write(render_cp2k_input(project, coords, cfg))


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


# ============================================================
# Parsing
# ============================================================
def parse_energy(outfile: str) -> float:
    pattern = re.compile(
        r"ENERGY\|\s+Total FORCE_EVAL.*?energy\s+\[(?:hartree|a\.u\.)\]\s*:\s*(-?\d+\.\d+(?:[Ee][-+]?\d+)?)"
    )
    with open(outfile, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = pattern.search(line)
            if m:
                return float(m.group(1))
    raise ValueError(f"Energy not found in {outfile}")


def parse_forces(forcefile: str):
    forces = []
    with open(forcefile, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    start = None
    for i, line in enumerate(lines):
        if "ATOMIC FORCES in [a.u.]" in line:
            start = i + 1
            break
    if start is None:
        raise ValueError(f"ATOMIC FORCES section not found in {forcefile}")
    j = start
    while j < len(lines):
        s = lines[j].strip()
        if s == "" or s.startswith("#"):
            j += 1
            continue
        break
    for line in lines[j:]:
        s = line.strip()
        if s == "" or s.startswith("SUM OF ATOMIC FORCES"):
            break
        parts = s.split()
        if len(parts) < 6:
            break
        try:
            fx, fy, fz = float(parts[3]), float(parts[4]), float(parts[5])
        except ValueError:
            break
        forces.append([fx, fy, fz])
    return forces


def locate_forces_file(workdir: str, project: str) -> str:
    """
    Locates the CP2K forces file.

    Without FILENAME CP2K writes '<project>-1_0_1.forces' (and sometimes .xyz).
    With the old FILENAME the literal '{project}.forces' may remain.
    """
    direct = os.path.join(workdir, f"{project}.forces")
    if os.path.exists(direct) and os.path.getsize(direct) > 0:
        return direct

    patterns = [f"{project}*.forces", f"{project}*forces*", "*.forces", "*forces*"]
    for pattern in patterns:
        found = [p for p in sorted(glob.glob(os.path.join(workdir, pattern)))
                 if os.path.getsize(p) > 0]
        if found:
            return found[0]
    legacy = os.path.join(workdir, "{project}.forces")
    if os.path.exists(legacy):
        return legacy
    return direct


def read_forces(workdir: str, project: str, out_path: str):
    """
    Forces from the file, and if CP2K did not create it - from the 'ATOMIC FORCES' block in .out.

    With ENERGY_FORCE CP2K always prints forces into the log, while a separate
    &FORCES file is written unpredictably (it adds the project prefix and step suffix).
    """
    path = locate_forces_file(workdir, project)
    if os.path.exists(path) and os.path.getsize(path) > 0:
        try:
            forces = parse_forces(path)
            if forces:
                return forces
        except Exception:
            pass
    return parse_forces(out_path)


def cleanup_cube_files(workdir: str, project: str | None = None):
    """Deletes *.cube after parsing (CP2K writes 24 MB per orbital)."""
    pattern = f"{project}*.cube" if project else "*.cube"
    for path in glob.glob(os.path.join(workdir, pattern)):
        try:
            os.remove(path)
        except OSError:
            pass


def _cpu_count() -> int:
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:
        return os.cpu_count() or 1


def cp2k_argv(cfg: dict) -> list:
    """
    CP2K launch command taking mpi_ranks into account.

    cp2k.psmp is an MPI binary: 1 rank x N threads scales poorly on FFT,
    but mpirun in the container sometimes does not exit after CP2K, so 1 by default.
    """
    cmd = str(cfg.get("cp2k_cmd") or "cp2k").split()
    if not cmd:
        cmd = ["cp2k"]
    ranks = int(_num(cfg, "mpi_ranks") or 0)
    if ranks <= 0:
        ranks = 1
    exe = os.path.basename(cmd[0])
    # On a cluster the launch goes through SLURM/an MPI launcher: no prefix needed.
    launchers = ("mpirun", "mpiexec", "srun", "aprun", "jsrun")
    if ranks > 1 and not exe.startswith(launchers):
        cmd = ["mpirun", "-np", str(ranks)] + cmd
    return cmd


def cp2k_env(cfg: dict) -> dict:
    env = os.environ.copy()
    ranks = int(_num(cfg, "mpi_ranks") or 0)
    if ranks <= 0:
        ranks = 1
    threads = int(_num(cfg, "omp_threads") or 0)
    if threads <= 0:
        threads = max(1, _cpu_count() // max(1, ranks))
    env["OMP_NUM_THREADS"] = str(threads)
    return env


def cp2k_version(cfg: dict) -> str:
    """CP2K version (for the block header). Started once at startup."""
    base = str(cfg.get("cp2k_cmd") or "cp2k").split()
    if not base:
        return "unknown"
    for flag in ("--version", "-v"):
        try:
            out = subprocess.run(base + [flag], capture_output=True, text=True,
                                 timeout=60, env=cp2k_env(cfg)).stdout or ""
        except Exception:  # noqa: BLE001
            continue
        m = re.search(r"CP2K version\s+(\S+)", out)
        if m:
            return m.group(1)
    return "unknown"


# ---------- CP2K build fingerprint (consensus) ----------
# A string like "cp2k/cp2k:<tag>@sha256:<digest>" - the build the network
# computes with. Another build (MPI/flags/cores) means different arithmetic and
# a different log format, so the fingerprint is written to header.json and checked
# at startup. Changing this list means changing the protocol version (old blocks
CP2K_BUILD_CPU = ("cp2k/cp2k:2024.3_mpich_generic_psmp"
                  "@sha256:979e011c2ea15a2a56eae16b5f3a2d214142bb74fe644bfb302d366dddc2a443")
CP2K_BUILD_GPU = ("cp2k/cp2k:2024.3_mpich_generic_cuda_P100_psmp"
                  "@sha256:e18b06ef11df6593b88f4cc35e52678b80e9edebfc56de70e7bc5e3215625d3d")
CP2K_BUILD_EXPECTED = (CP2K_BUILD_CPU, CP2K_BUILD_GPU)


def cp2k_build(cfg: dict | None = None) -> str:
    """CP2K build fingerprint: CP2K_BUILD from the image (see Dockerfile).

    If the variable is missing (run outside the image or an old image) we return
    the version with a marker: the block writes it as is, and the master warns.
    """
    env = os.environ.get("CP2K_BUILD", "").strip()
    if env:
        return env
    return f"{cp2k_version(cfg or {})} (build not specified)"


def cp2k_build_identified(build: str) -> bool:
    """The build is identified: CP2K_BUILD with a digest was set in the image."""
    return "@sha256:" in str(build or "")


# Builds the node accepts as "its own" network. The standard list is the two
# project images (CPU/GPU), but a private cluster is usually built from its own
# Dockerfile: its digest is unknown to anyone until it is listed here.
# CP2K_ALLOW_BUILD=a@sha256:...,b@sha256:...   (comma/semicolon separated)
# CP2K_ALLOW_BUILD=*                          (any identified build)
BUILD_ALLOW_ENV = ("CP2K_ALLOW_BUILD", "MASTER_ALLOW_BUILD", "WORKER_ALLOW_BUILD")


def allowed_builds_extra() -> tuple:
    """Additional builds from the environment (CP2K_ALLOW_BUILD and synonyms)."""
    extra = []
    for name in BUILD_ALLOW_ENV:
        raw = os.environ.get(name, "")
        extra += [x.strip() for x in re.split(r"[,;\s]+", raw) if x.strip()]
    return tuple(extra)


def cp2k_build_allowed(build: str) -> bool:
    """The node considers the build its own: standard, from CP2K_ALLOW_BUILD or "any".

    This is the NODE's decision, not consensus: blocks of one chain must still be
    computed by one build (chain.verify_chain), and comparing different chains is
    pointless - each has its own dataset.
    """
    text = str(build or "")
    if text in CP2K_BUILD_EXPECTED:
        return True
    extra = allowed_builds_extra()
    if "*" in extra or "any" in extra:
        return bool(text) and (cp2k_build_identified(text)
                               or "build not specified" in text)
    return text in extra


def parse_homo_lumo(outfile: str, hartree_to_ev: float):
    """
    Looks for lines like:
      HOMO - LUMO gap [eV] :    1.384688
    Returns the minimum value in eV or None.
    """
    pattern = re.compile(
        r"HOMO\s*-\s*LUMO\s+gap\s*\[eV\]\s*:\s*(-?\d+\.\d+)",
        re.IGNORECASE,
    )
    gaps = []
    with open(outfile, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = pattern.search(line)
            if m:
                gaps.append(float(m.group(1)))
    return min(gaps) if gaps else None


def parse_magnetic_moment(outfile: str):
    """
    Looks for the magnetic moment in CP2K output.
    The main source is the line:
      # Total charge and spin       11.000000    11.000000    -0.000000     0.000000
    The last number is the total spin moment in uB.
    """
    with open(outfile, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if "Total charge and spin" in line:
                parts = line.split()
                try:
                    value = float(parts[-1])
                    return 0.0 if abs(value) < 1e-9 else value
                except (ValueError, IndexError):
                    continue

    # Fallback: older patterns
    with open(outfile, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()
    for pat in [
        r"Total\s+Magnetic\s+Moment\s*[:=]\s*(-?\d+\.\d+)",
        r"Integrated\s+absolute\s+spin\s+density\s*[:=]\s*(-?\d+\.\d+)",
        r"Magnetization\s*\(spin\)\s*[:=]\s*(-?\d+\.\d+)",
    ]:
        m = re.search(pat, content, re.IGNORECASE)
        if m:
            return float(m.group(1))
    return None


# ============================================================
# Physical observables from the CP2K log
# ============================================================
# Everything below is already printed by a standard run (PRINT_LEVEL LOW):
# only &MO_CUBES (occupied subspace diagonalization + OT eigensolver for LUMO),
# &MULLIKEN and &MOMENTS are needed - they are in the template anyway.
#
# Selection of quantities: (a) they take tens-hundreds of bytes in a block,
# (b) they have experimental counterparts in the literature:
#     * dipole - microwave/IR spectroscopy,
#     * IP/EA (Koopmans) - photoelectron spectroscopy (UPS/XPS),
#     * local spin moments - magnetometry, neutron diffraction, Mossbauer,
#     * atomic charge - core-level shifts in XPS,
#     * energy decomposition - an integrity check of the log itself.
# None of this adds an SCF step: the numbers come from the same run the master
# already uses to certify the submitted density.

PROPS_VERSION = 1


def _clean(value: float) -> float:
    """-0.0 and 1e-17 -> 0.0: JSON must not contain imaginary "negative zeros"."""
    return 0.0 if abs(value) < 1e-12 else value


def _numbers(line: str) -> list:
    """All tokens of a line that are numbers (E or D exponent)."""
    out = []
    for token in line.replace("D", "E").split():
        try:
            out.append(float(token))
        except ValueError:
            continue
    return out


_ENERGY_COMPONENTS = (
    ("overlap", "Overlap energy of the core charge distribution"),
    ("self_core", "Self energy of the core charge distribution"),
    ("core_hamiltonian", "Core Hamiltonian energy"),
    ("hartree", "Hartree energy"),
    ("xc", "Exchange-correlation energy"),
    ("ewald", "Ewald energy"),
    ("total", "Total energy"),
)


def parse_energy_decomposition(outfile: str) -> dict:
    """
    Full energy decomposition (Hartree) from the block after SCF convergence:

      Self energy of the core charge distribution:   -128.80554643260098
      Core Hamiltonian energy:                         43.95346139776483
      Hartree energy:                                   4.26681591588035
      Exchange-correlation energy:                    -15.42364192648134
      Total energy:                                   -96.00891104543712

    The last occurrence is taken (for GEO_OPT/MD - the final geometry).
    """
    found = {}
    with open(outfile, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            stripped = line.lstrip()
            for key, label in _ENERGY_COMPONENTS:
                if not stripped.startswith(label):
                    continue
                parts = stripped.split(":", 1)
                if len(parts) == 2:
                    values = _numbers(parts[1])
                    if values:
                        found[key] = values[0]
                break
    return found


def energy_decomposition_residual_hartree(parts: dict) -> float | None:
    """|sum of components - Total energy| in Hartree; None if data is missing."""
    if not parts or "total" not in parts:
        return None
    total = 0.0
    for key, _ in _ENERGY_COMPONENTS:
        if key == "total":
            continue
        total += parts.get(key, 0.0)
    return abs(total - parts["total"])


def parse_mulliken(outfile: str) -> dict | None:
    """
    Mulliken Population Analysis in the LSD setup:

     #  Atom  Element  Kind  Atomic population (alpha,beta) Net charge  Spin moment
           1     Cu       1         5.500000     5.500000     0.000000     0.000000
     # Total charge and spin       11.000000    11.000000    -0.000000    -0.000000

    Returns {'charges': [...], 'spins': [...], 'total_charge', 'total_spin'}.
    The last block is taken (final geometry).
    """
    charges, spins = [], []
    total_charge = total_spin = None
    inside = False
    with open(outfile, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            low = line.lower()
            if "atomic population" in low and "spin moment" in low:
                inside = True
                charges, spins = [], []
                total_charge = total_spin = None
                continue
            if not inside:
                continue
            if "total charge and spin" in low:
                values = _numbers(line)
                if len(values) >= 4:
                    total_charge, total_spin = values[2], values[3]
                inside = False
                continue
            tokens = line.split()
            if len(tokens) < 7:
                if charges:
                    inside = False
                continue
            try:
                index = int(tokens[0])
                charge = float(tokens[5])
                spin = float(tokens[6])
            except ValueError:
                if charges:
                    inside = False
                continue
            if index != len(charges) + 1:
                inside = False
                continue
            charges.append(charge)
            spins.append(spin)
    if not charges:
        return None
    if total_charge is None:
        total_charge = sum(charges)
    if total_spin is None:
        total_spin = sum(spins)
    return {"charges": [_clean(v) for v in charges],
            "spins": [_clean(v) for v in spins],
            "total_charge": _clean(total_charge),
            "total_spin": _clean(total_spin)}


_DIPOLE_RE = re.compile(r"X=\s*(\S+)\s+Y=\s*(\S+)\s+Z=\s*(\S+)\s+Total=\s*(\S+)")


def parse_dipole(outfile: str) -> dict | None:
    """
    Dipole moment from the ELECTRIC/MAGNETIC MOMENTS section:

      Dipole moment [Debye]
        X= -0.5660638E-06 Y= -0.6494626E-05 Z= -0.5209988E-05  Total=      0.0000083

    With PERIODIC NONE and a vacuum cell the dipole of an isolated cluster is
    well defined and comparable with microwave spectroscopy and other codes.
    """
    last = None
    with open(outfile, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if "Total=" not in line or "X=" not in line:
                continue
            m = _DIPOLE_RE.search(line)
            if not m:
                continue
            try:
                last = [float(m.group(i)) for i in range(1, 5)]
            except ValueError:
                continue
    if last is None:
        return None
    return {"dipole_debye": last[:3], "dipole_total_debye": last[3]}


_OCC_EIG_RE = re.compile(r"Eigenvalues of the occupied subspace spin\s+(\d+)", re.I)
_UNOCC_EIG_RE = re.compile(r"Lowest Eigenvalues of the unoccupied subspace spin\s+(\d+)", re.I)
_FERMI_RE = re.compile(r"Fermi Energy \[eV\]\s*:\s*(-?\d+\.\d+)")


def parse_eigenvalues(outfile: str, hartree_to_ev: float) -> dict | None:
    """
    Occupied subspace eigenvalues (Ha) and the lowest vacant orbital from the
    OT eigensolver; CP2K prints Fermi Energy in eV directly.

    Gives eps_HOMO/eps_LUMO -> Koopmans estimates IP = -eps_HOMO and EA = -eps_LUMO
    (comparable with photoelectron spectroscopy) and a compact occupied
    spectrum: 11 numbers per Cu2, ~5*n per cluster.
    """
    occupied, unoccupied = {}, {}
    fermi = None
    mode = None  # ("occ"|"unocc", spin)
    with open(outfile, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = _OCC_EIG_RE.search(line)
            if m:
                mode = ("occ", int(m.group(1)))
                occupied[mode[1]] = []
                continue
            m = _UNOCC_EIG_RE.search(line)
            if m:
                mode = ("unocc", int(m.group(1)))
                unoccupied[mode[1]] = []
                continue
            if mode is None:
                continue
            stripped = line.strip()
            if not stripped:
                mode = None
                continue
            m = _FERMI_RE.search(stripped)
            if m:
                fermi = float(m.group(1))
                mode = None
                continue
            values = _numbers(stripped)
            if values and len(values) == len(stripped.split()):
                target = occupied if mode[0] == "occ" else unoccupied
                target[mode[1]].extend(values)
    if not occupied:
        return None

    alpha = occupied.get(1) or []
    beta = occupied.get(2) or alpha
    res = {"orbital_energies_ev": {
        "alpha": [v * hartree_to_ev for v in alpha],
        "beta": [v * hartree_to_ev for v in beta],
    }}
    if alpha or beta:
        homo_h = max(alpha + beta)
        res["homo_ev"] = homo_h * hartree_to_ev
        res["ip_koopmans_ev"] = -res["homo_ev"]
    unocc_values = [v for values in unoccupied.values() for v in values]
    if unocc_values:
        res["lumo_ev"] = min(unocc_values) * hartree_to_ev
        res["ea_koopmans_ev"] = -res["lumo_ev"]
    if fermi is not None:
        res["fermi_ev"] = fermi
    return res


_S2_RE = re.compile(r"Ideal and single determinant S\*\*2\s*:\s*(-?\d+\.\d+)\s+(-?\d+\.\d+)")
_ABS_SPIN_RE = re.compile(r"Integrated absolute spin density\s*:\s*(-?\d+\.\d+)")


def parse_spin_diagnostics(outfile: str) -> dict:
    """
      Integrated absolute spin density  :   0.0000000000
      Ideal and single determinant S**2 :   0.000000      -0.000000

    Deviation of <S^2> from the ideal value - spin contamination (for Fe clusters
    a sign of an unphysical solution); the integral |m| is the fractional spin share.
    """
    s2 = ideal = abs_spin = None
    with open(outfile, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = _ABS_SPIN_RE.search(line)
            if m:
                abs_spin = float(m.group(1))
                continue
            m = _S2_RE.search(line)
            if m:
                ideal = float(m.group(1))
                s2 = float(m.group(2))
    res = {}
    if s2 is not None:
        res["s2"] = _clean(s2)
        res["s2_ideal"] = _clean(ideal)
    if abs_spin is not None:
        res["abs_spin_density"] = _clean(abs_spin)
    return res


def force_stats(forces_ev_ang) -> dict:
    """Max and RMS over atoms: how far the structure still is from a minimum."""
    if not forces_ev_ang:
        return {}
    norms = [float(np.linalg.norm(f)) for f in forces_ev_ang]
    return {"force_max_ev_ang": max(norms),
            "force_rms_ev_ang": float(np.sqrt(np.mean(np.square(norms))))}


def collect_physical_props(outfile: str, forces_ev_ang=None,
                           hartree_to_ev: float = 27.211386245988) -> dict:
    """
    Compact set of physical observables from ONE log (the same run the master
    uses to certify the density). Keys CP2K did not print are not in the result.
        are not included in the result.
    """
    props = {}
    components = parse_energy_decomposition(outfile)
    if components:
        props["energy_components_hartree"] = components
        residual = energy_decomposition_residual_hartree(components)
        if residual is not None:
            props["energy_components_residual_hartree"] = residual
    mulliken = parse_mulliken(outfile)
    if mulliken:
        props["charges_mulliken"] = mulliken["charges"]
        props["spins_mulliken"] = mulliken["spins"]
        props["mulliken_total_charge"] = mulliken["total_charge"]
        props["mulliken_total_spin"] = mulliken["total_spin"]
    props.update(parse_dipole(outfile) or {})
    props.update(parse_eigenvalues(outfile, hartree_to_ev) or {})
    props.update(parse_spin_diagnostics(outfile))
    props.update(force_stats(forces_ev_ang))
    return props


# ---------- AO matrix parsing (moved from master-worker.py) ----------
# ============================================================
# Parsing the CP2K wavefunction file (-RESTART.wfn)
# ============================================================
# The format was established by the probe test/probe_wfn.py on CP2K 2024.3:
#   * Fortran unformatted, 4-byte length markers;
#   * a 20-byte record (5 int32): nspin, ?, nao, ?, ?
#   * 8*nao-byte blocks - columns of the coefficient matrix, nspin*n_occ of them;
#   * an 8*nspin*n_occ-byte record - eigenvalues;
#   * there is NO geometry, element name, basis or functional in the file.
# How many records we are ready to parse. A legitimate wfn has nspin*n_occ matrix
# blocks (for Cu at n=2000 that is 22 000) plus a dozen service ones. The cap is
# needed against a garbage file of 8-byte records: 64 MiB of that is 8M records,
# and parsing would cost more than CP2K itself.
WFN_MAX_RECORDS = 200_000


class WfnError(Exception):
    """State (wfn) not accepted: the file has a wrong structure or is from another task."""


def read_fortran_records(path: str, max_records: int = WFN_MAX_RECORDS) -> list:
    """
    Parses the structure of Fortran unformatted records WITHOUT reading their bodies.

    The file used to be read whole, but not more than 64 MiB, and the matrix block
    count was derived from that slice: for Cu acceptance broke at n~174, for Fe at
    ~142, and only after a full CP2K run (audit 19, F-01). Record bodies are not
    needed at all here - only length markers, so the file is traversed via seek:
    memory O(1), time O(record count).

    Returns [(offset, length), ...]; [] - wrong structure or more records than max_records.
        more records than max_records.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    records = []
    with open(path, "rb") as f:
        off = 0
        while off + 8 <= size:
            f.seek(off)
            head = f.read(4)
            if len(head) < 4:
                break
            (length,) = struct.unpack("<i", head)
            end = off + 8 + length
            if length < 0 or end > size:
                break
            f.seek(off + 4 + length)
            tail = f.read(4)
            if len(tail) < 4 or struct.unpack("<i", tail)[0] != length:
                break
            records.append((off, length))
            if len(records) > max_records:
                return []
            off = end
    return records


def parse_wfn_header(path: str) -> dict:
    """
    Syntactic parse of the submitted -RESTART.wfn WITHOUT running CP2K.

    Gives: nspin, nao (number of AO functions) and the matrix column count
    (= nspin * n_occ). Changing element, basis, potential with another q or the
    atom count changes nao, hence the file size and structure.

    nao comes from the record header (checked against nao from the master CP2K log),
    columns are counted over the WHOLE file - the 64 MiB cut is gone.

    :return: {ok, reason, size, nspin, nao, nao_header, columns, header_ints, records}
    """
    info = {"ok": False, "reason": "", "size": 0, "nspin": None, "nao": None,
            "nao_header": None, "columns": 0, "header_ints": None, "records": []}
    if not path or not os.path.exists(path):
        info["reason"] = "state file not found"
        return info

    size = os.path.getsize(path)
    info["size"] = size
    if size < 32 or size % 4 != 0:
        info["reason"] = f"size {size} does not look like a wfn"
        return info

    records = read_fortran_records(path)
    lengths = [ln for _off, ln in records]
    info["records"] = lengths
    if not records:
        info["reason"] = ("not Fortran unformatted (no valid records) "
                          f"or more records than {WFN_MAX_RECORDS}")
        return info

    if lengths[0] == 20:
        with open(path, "rb") as f:
            f.seek(records[0][0] + 4)
            head = f.read(20)
        if len(head) == 20:
            ints = list(struct.unpack("<5i", head))
            info["header_ints"] = ints
            if ints[0] in (1, 2):
                info["nspin"] = ints[0]
            if 0 < ints[2] <= 100000:
                info["nao_header"] = ints[2]

    # nao from the header: the master checks it against nao of its own CP2K run.
    # If there is no header - use the longest record, as before.
    if info["nao_header"]:
        nao = int(info["nao_header"])
        col_len = 8 * nao
    else:
        col_len = max(lengths)
        if col_len % 8 != 0:
            info["reason"] = f"block length {col_len} is not a multiple of 8"
            return info
        nao = col_len // 8
    info["nao"] = nao
    info["columns"] = lengths.count(col_len) if col_len > 8 else 0
    if nao <= 0 or info["columns"] <= 0:
        info["reason"] = "coefficient matrix not found"
        return info

    info["ok"] = True
    return info


def parse_cp2k_system_info(log_path: str) -> dict:
    """Authoritative expectations from the CP2K log: nao, nMO, occupied orbitals, electrons."""
    pats = {
        "nao": r"Number of orbital functions\s*:?\s*(\d+)",
        "nmo": r"Number of molecular orbitals\s*:?\s*(\d+)",
        "n_occ": r"Number of occupied orbitals\s*:?\s*(\d+)",
        "nelec": r"Number of electrons\s*:?\s*(\d+)",
        "nspin": r"Number of spin channels\s*:?\s*(\d+)",
    }
    info = {}
    if not os.path.exists(log_path):
        return info
    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            for key, pat in pats.items():
                if key in info:
                    continue
                m = re.search(pat, line, re.IGNORECASE)
                if m:
                    info[key] = int(m.group(1))
    return info


def parse_scf_status(log_path: str) -> dict:
    """
    Convergence certificate from the log: "*** SCF run converged in N steps ***"
    (as opposed to "*** SCF run NOT converged ***"), plus the last OT residual
    (for diagnostics: if it is slightly above EPS_SCF, the convergence tail is visible).
    """
    out = {"converged": False, "steps": None, "not_converged": False, "last_conv": None}
    if not os.path.exists(log_path):
        return out
    conv_re = re.compile(r"SCF run converged in\s+(\d+)\s+steps", re.IGNORECASE)
    ot_row_re = re.compile(r"^\s*\d+\s+OT\s+(?:DIIS|CG|SD|BFGS)\s+(.*)$", re.IGNORECASE)
    float_re = re.compile(r"[-+]?\d+\.\d+(?:[Ee][-+]?\d+)?")
    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = conv_re.search(line)
            if m:
                out["converged"] = True
                out["steps"] = int(m.group(1))
            if re.search(r"SCF run NOT converged", line, re.IGNORECASE):
                out["not_converged"] = True
            m = ot_row_re.match(line)
            if m:
                # residual - the number before the energy (< -1 Ha), as in parse_first_ot_step
                vals = [float(v) for v in float_re.findall(m.group(1))]
                neg = [i for i, v in enumerate(vals) if v < -1.0]
                if neg and neg[0] > 0:
                    out["last_conv"] = vals[neg[0] - 1]
    return out


def check_restart_reading(log_path: str, wfn_name: str = "") -> dict:
    """
    Checks that CP2K REALLY read the submitted restart and did not fall back
    to the ATOMIC guess. Otherwise the master would "verify" not the worker state.

    What CP2K 2024.3 prints (verified by a live run):
        * on a successful QS state read - NOTHING (even at PRINT_LEVEL DEBUG);
        * on failure - `WARNING ... wavefunction from the file named: X ...
        does not exist ... continues using ATOMIC GUESS`.

    So "mentioned" is only a positive line from the log (if the build emits
    one; the current one does not), while the actual proof of reading is
    `configured and not fallback`: CP2K is set to start from the file AND did
    not report a failure (the only failure path is logged). Input echo
    (`WFN_RESTART_FILE_NAME`, `Density guess: RESTART`) is no longer proof -
    it used to give mentioned=True and "printed the input" was indistinguishable
    from "read the file" (audit 20, L-01). The convergence certificate
    (RESTART_VERIFY_SCF steps), impossible after an ATOMIC guess fallback,
    finally seals the reading.
    """
    res = {"mentioned": False, "configured": False, "fallback": False,
           "read_ok": False, "warnings": [], "lines": []}
    if not os.path.exists(log_path):
        return res
    # Real CP2K prints "READ RESTART : WARNING : DIFFERENT natom,
    # returning 2 ..." - none of the patterns matched it before,
    # and an incompatible restart passed as "read without warnings".
    warn_keys = ("NOT COMPATIBLE", "INCOMPATIBLE", "DIFFERENT NUMBER",
                 "DIFFERENT NATOM", "ATOMIC GUESS", "COULD NOT READ",
                 "CANNOT READ", "NOT FOUND", "IGNORED", "RETURNING")
    read_markers = ("RESTART HAS BEEN READ SUCCESSFULLY",
                    "RESTART FILE HAS BEEN READ",
                    "READ RESTART FILE",
                    "RESTARTING FROM FILE")
    # Starting from a file - only SCF parameters CP2K prints itself.
    # `WFN_RESTART_FILE_NAME` from the input echo is NOT included: it gave
    # a false confirmation (audit 20, L-01).
    setup_markers = ("DENSITY GUESS:",)
    fallback_markers = ("CONTINUES USING ATOMIC GUESS", "DOES NOT EXIST",
                        "COULD NOT BE READ", "CANNOT BE READ")
    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            up = line.upper()
            restartish = ("RESTART" in up or "WFN" in up
                          or "WAVEFUNCTION" in up)
            if restartish:
                res["lines"].append(line.strip())
            if any(m in up for m in setup_markers):
                res["configured"] = True
            if any(m in up for m in read_markers):
                res["mentioned"] = True
            if ("CONTINUES USING ATOMIC GUESS" in up
                    or (restartish and any(m in up for m in fallback_markers))):
                res["fallback"] = True
            if any(k in up for k in warn_keys) and (restartish or "GUESS" in up):
                res["warnings"].append(line.strip())
            elif "WARNING" in up and "READ RESTART" in up:
                # "READ RESTART : WARNING : ..." - a warning without our keys
                res["warnings"].append(line.strip())
    res["read_ok"] = bool(res["mentioned"] or
                          (res["configured"] and not res["fallback"]))
    return res


def parse_first_ot_step(log_path: str) -> dict:
    """
    Best effort to read the first OT table row: the residual (gradient) and the
    energy of the SUBMITTED state. Used as an informational metric; acceptance
    is decided by parse_scf_status (plus energy/forces of the master run).
    """
    out = {"grad": None, "energy_hartree": None, "line": None}
    if not os.path.exists(log_path):
        return out
    step_re = re.compile(r"^\s*1\s+OT\s+(?:DIIS|CG|SD|BFGS)\s+(.*)$", re.IGNORECASE)
    float_re = re.compile(r"[-+]?\d+\.\d+(?:[Ee][-+]?\d+)?")
    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = step_re.match(line)
            if not m:
                continue
            vals = [float(v) for v in float_re.findall(m.group(1))]
            neg = [(i, v) for i, v in enumerate(vals) if v < -1.0]
            if neg:
                i, energy = neg[0]
                out["grad"] = vals[i - 1] if i > 0 else None
                out["energy_hartree"] = energy
                out["line"] = line.strip()
                return out
    return out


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
        force_file = os.path.join(workdir, f"{project}.forces")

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


# ---------- CP2K launch (worker) ----------
def _emit(cfg: dict, text: str):
    """CP2K progress: to a callback (worker log) or stdout."""
    cb = cfg.get("progress")
    if callable(cb):
        cb(text)
    else:
        print(text, flush=True)


def run_cp2k_with_live_log(inp_file, out_file, timeout, workdir, cfg: dict,
                           kill_info: dict | None = None):
    """
    Returns (is_cp2k_error, returncode).
    - returncode > 0: CP2K internal error (mark the structure as failed).
    - returncode < 0: system error (SIGKILL/OOM), the structure must NOT be marked.
    - Timeout/SCF divergence: return (True, -1).
    - Success: (False, 0).

    An optional kill_info dict is filled with the kill reason: "timeout" or
    "diverged". Timeout is a property of the machine and worker settings,
    divergence is a property of the run; the worker passes this to the master (audit 18, A18-H1).
    """
    interesting = re.compile(
        r"(SCF run converged|ENERGY\||ABORT|WARNING|error|Error|"
        r"GEO_OPT|step number|Informations at step)"
    )

    scf_step_re = re.compile(
        r"^\s*(\d+)\s+OT\s+(\S+)\s+([\d.Ee+-]+)\s+([\d.]+)\s+"
        r"([\d.Ee+-]+)\s+(-?\d+\.\d+)\s+(-?[\d.Ee+-]+)"
    )

    with open(out_file, "w", encoding="utf-8", errors="replace") as fout:
        try:
            proc = subprocess.Popen(
                cp2k_argv(cfg) + ["-i", os.path.basename(inp_file)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, cwd=workdir, env=cp2k_env(cfg),
                encoding="utf-8", errors="replace",
            )
        except FileNotFoundError:
            _emit(cfg, f"    ! ERROR: command '{cfg['cp2k_cmd']}' not found in PATH.")
            return (False, -2)

        start_time = time.time()
        last_print = start_time
        scf_header_shown = False

        scf_convergence_history = []
        MAX_STALLED_STEPS = 10
        last_lines = []

        try:
            for line in proc.stdout:
                fout.write(line)
                fout.flush()

                last_lines.append(line.rstrip())
                if len(last_lines) > 15:
                    last_lines.pop(0)

                # do not print the raw CP2K table header - ours is printed below
                noisy = "Update method" in line or line.strip().startswith("-----")
                if cfg.get("verbose_cp2k") and interesting.search(line) and not noisy:
                    _emit(cfg, f"    | {line.rstrip()}")
                    last_print = time.time()

                m_scf = scf_step_re.match(line)
                if m_scf:
                    step = int(m_scf.group(1))
                    time_s = float(m_scf.group(4))
                    conv = float(m_scf.group(5))
                    energy = float(m_scf.group(6))
                    change = float(m_scf.group(7))
                    scf_convergence_history.append(conv)
                    if cfg.get("verbose_cp2k"):
                        if not scf_header_shown:
                            _emit(cfg, "    | SCF (OT): step / convergence / energy")
                            _emit(cfg, f"    | {'step':>4} {'conv':>10} {'E, Ha':>16} "
                                       f"{'dE, Ha':>10} {'t, s':>6}")
                            _emit(cfg, "    | " + "-" * 52)
                            scf_header_shown = True
                        _emit(cfg, f"    | {step:4d} {conv:10.2e} {energy:16.8f} "
                                   f"{change:+10.2e} {time_s:6.1f}")
                        last_print = time.time()

                    if len(scf_convergence_history) > MAX_STALLED_STEPS:
                        recent = scf_convergence_history[-MAX_STALLED_STEPS:]
                        if min(recent) >= scf_convergence_history[-MAX_STALLED_STEPS - 1]:
                            _emit(cfg, f"    ! SCF DIVERGENCE DETECTED at step {step}. Killing CP2K.")
                            if kill_info is not None:
                                kill_info["diverged"] = True
                            proc.kill()
                            return (True, -1)

                if time.time() - last_print > 60:
                    elapsed = int(time.time() - start_time)
                    _emit(cfg, f"    | ... (silent for {elapsed} s, CP2K is running)")
                    last_print = time.time()

                if timeout is not None and (time.time() - start_time) > timeout:
                    _emit(cfg, f"    ! TIMEOUT ({timeout} s) - killing CP2K")
                    if kill_info is not None:
                        kill_info["timeout"] = True
                    proc.kill()
                    return (True, -1)

            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            if kill_info is not None:
                kill_info["timeout"] = True
            proc.kill()
            return (True, -1)

        rc = proc.returncode

        if rc > 0:
            _emit(cfg, f"    ! CP2K exited with code {rc} (internal error).")
            _emit(cfg, "    ! Last output lines:")
            for l in last_lines:
                _emit(cfg, f"      > {l}")
            _emit(cfg, f"    ! Full log saved to: {out_file}")
            return (True, rc)

        if rc < 0:
            _emit(cfg, f"    ! CP2K was killed by signal {-rc} (system error, likely OOM).")
            _emit(cfg, "    ! The structure will NOT be marked as failed.")
            for l in last_lines:
                _emit(cfg, f"      > {l}")
            _emit(cfg, f"    ! Full log saved to: {out_file}")
            return (False, rc)

        return (False, 0)


# ---------- Isolated atom energy ----------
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


# ---------- High-level API ----------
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
