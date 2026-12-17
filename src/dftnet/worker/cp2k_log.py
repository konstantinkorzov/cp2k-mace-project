#!/usr/bin/env python3
"""Parsing of CP2K output: energy, forces, gap, spin, SCF status.

These functions only read files; they never start CP2K and never look at the
task config. That keeps them usable for the master's acceptance run and for a
post-mortem of any log, and it keeps cp2k.py about execution.
"""

import glob
import os
import re
from typing import Any


# ============================================================
# Parsing
# ============================================================
def parse_energy(outfile: str) -> float:
    # With SMEAR this total includes CP2K's electronic entropic term -T*S
    # (the `ENERGY|` line equals the SCF `Total energy`, including
    # `Electronic entropic energy`), i.e. the free energy at smear_temperature.
    # 2024.3: "ENERGY| Total FORCE_EVAL ( QS ) energy [a.u.]:   -96.04..."
    # 2026.2: "ENERGY| Total FORCE_EVAL ( QS ) energy [hartree] -47.99..."
    # The unit label and the colon moved; both spellings are accepted.
    pattern = re.compile(
        r"ENERGY\|\s+Total FORCE_EVAL.*?energy\s+\[(?:hartree|a\.u\.)\]\s*:?\s*(-?\d+\.\d+(?:[Ee][-+]?\d+)?)"
    )
    with open(outfile, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = pattern.search(line)
            if m:
                return float(m.group(1))
    raise ValueError(f"Energy not found in {outfile}")


# Fortran "E" or decimal, e.g. -1.12222125E-12 / 0.001000.
_FORCES_NUMBER_RE = re.compile(
    r"^[-+]?(\d+(\.\d*)?|\.\d+)([Ee][-+]?\d+)?$")


def parse_forces(forcefile: str):
    forces: list[list[float]] = []
    with open(forcefile, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    # CP2K 2026.2 prints the block in the log itself (no .forces file):
    #   FORCES| Atomic forces [hartree/bohr]
    #   FORCES|   Atom     x               y               z               |f|
    #   FORCES|      1  1.12222125E-12  1.12246480E-12  1.12540421E-12   1.94572413E-12
    in_new = False
    for line in lines:
        s = line.strip()
        if s.startswith("FORCES| Atomic forces ["):
            in_new = True
            continue
        if not in_new:
            continue
        if not s.startswith("FORCES|"):
            if forces:
                break
            continue
        body = s[len("FORCES|"):].strip()
        if body.startswith(("Atom", "Sum", "Total")):
            continue
        parts = body.split()
        if len(parts) < 4 or not all(_FORCES_NUMBER_RE.match(p)
                                     for p in parts[1:4]):
            continue
        forces.append([float(parts[1]), float(parts[2]), float(parts[3])])
    if forces:
        return forces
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




def parse_cp2k_system_info(log_path: str) -> dict:
    """Authoritative expectations from the CP2K log: nao, nMO, occupied orbitals, electrons.

    With UKS the log prints one block per spin ("Spin 1", "Spin 2") and for an
    odd electron count the blocks differ: 33 electrons -> 17 + 16 occupied
    orbitals. The wavefunction stores one column per spin orbital, so the column
    count is their SUM, not nspin * n_occ (that product is right only for an
    even count and rejected every Cu3 state). The per-spin values are returned
    as n_occ_all, their sum as n_occ_sum; the first values keep the old names
    for the callers that need a single number.
    """
    pats = {
        "nao": r"Number of orbital functions\s*:?\s*(\d+)",
        "nmo": r"Number of molecular orbitals\s*:?\s*(\d+)",
        "n_occ": r"Number of occupied orbitals\s*:?\s*(\d+)",
        "nelec": r"Number of electrons\s*:?\s*(\d+)",
        "nspin": r"Number of spin channels\s*:?\s*(\d+)",
    }
    info: dict[str, Any] = {}
    per_spin: dict[int, dict[str, int]] = {}
    spin = None
    if not os.path.exists(log_path):
        return info
    spin_re = re.compile(r"^\s*Spin\s+(\d+)\s*$")
    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = spin_re.match(line)
            if m:
                spin = int(m.group(1))
                per_spin.setdefault(spin, {})
                continue
            for key, pat in pats.items():
                m = re.search(pat, line, re.IGNORECASE)
                if not m:
                    continue
                value = int(m.group(1))
                if key not in info:
                    info[key] = value
                if key in ("n_occ", "nelec") and spin is not None:
                    # first value per spin wins: a repeated SCF header must
                    # not inflate the sum
                    per_spin[spin].setdefault(key, value)
    occ = [per_spin[s]["n_occ"] for s in sorted(per_spin) if "n_occ" in per_spin[s]]
    if len(occ) > 1:
        info["n_occ_all"] = occ
        info["n_occ_sum"] = sum(occ)
    elec = [per_spin[s]["nelec"] for s in sorted(per_spin) if "nelec" in per_spin[s]]
    if len(elec) > 1:
        info["nelec_all"] = elec
        info["nelec_sum"] = sum(elec)
    return info


def parse_scf_status(log_path: str) -> dict:
    """
    Convergence certificate from the log: "*** SCF run converged in N steps ***"
    (as opposed to "*** SCF run NOT converged ***"), plus the last OT residual
    (for diagnostics: if it is slightly above EPS_SCF, the convergence tail is visible).
    """
    out: dict[str, Any] = {"converged": False, "steps": None,
                           "not_converged": False, "last_conv": None}
    if not os.path.exists(log_path):
        return out
    conv_re = re.compile(r"SCF run converged in\s+(\d+)\s+steps", re.IGNORECASE)
    ot_row_re = re.compile(
        r"^\s*\d+\s+(?:OT\s+(?:DIIS|CG|SD|BFGS)|\S+/Diag\.)\s*(.*)$",
        re.IGNORECASE)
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


WAVELET_BOUNDARY_MARKERS = (
    "Density non-zero on the",
    "edges of the unit cell: wrong results in WAVELET solver",
)


def wavelet_boundary_warning(log_path: str) -> bool:
    """Did CP2K warn that the density does not vanish on the cell edge?

    With PERIODIC NONE + WAVELET a non-zero density at the cell boundary
    makes the Poisson solver produce wrong results.  CP2K 2024.3/2026.2
    print this warning on two lines and still exit 0, so the worker and
    the master verification must reject such a state instead of writing a
    block with a wrong energy.
    """
    if not log_path or not os.path.exists(log_path):
        return False
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            return any(m in line for line in f
                       for m in WAVELET_BOUNDARY_MARKERS)
    except OSError:
        return False


def check_restart_reading(log_path: str, wfn_name: str = "") -> dict:
    """
    Checks that CP2K REALLY read the submitted restart and did not fall back
    to the ATOMIC guess. Otherwise the master would "verify" not the worker state.

    What CP2K 2024.3/2026.2 print (verified by live runs):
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
    res: dict[str, Any] = {"mentioned": False, "configured": False,
                           "fallback": False, "read_ok": False,
                           "warnings": [], "lines": []}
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
    out: dict[str, Any] = {"grad": None, "energy_hartree": None, "line": None}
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

