"""Physical observables parsed from one CP2K log.

Extracted from cp2k.py: pure functions over the text of a finished run -
no CP2K process and no filesystem beyond the log path. The master compares
these numbers with its own rerun, so a changed parser changes a protocol
decision; test_zero_trust and check_project pin them.
"""

import re
from typing import Any

import numpy as np

from ..protocol import consensus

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

PROPS_VERSION = consensus.PROPS_VERSION
# v2: `homo_lumo_gap_ev` is the GLOBAL gap from the deterministic diagonalization
# spectrum: min(unocc_a, unocc_b) - max(occ_a, occ_b); spin-resolved gaps are
# stored as gap_alpha_ev / gap_beta_ev. OT's random virtual eigensolver is not
# used for consensus props.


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
    charges: list[float] = []
    spins: list[float] = []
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
    occupied: dict[int, list[float]] = {}
    unoccupied: dict[int, list[float]] = {}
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
    res: dict[str, Any] = {"orbital_energies_ev": {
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
    if (alpha or beta) and unocc_values:
        # Global open-shell gap: the highest occupied orbital of either spin to
        # the lowest unoccupied orbital of either spin. CP2K's per-spin gap
        # lines are NOT this quantity (and come from the random OT eigensolver).
        res["homo_lumo_gap_ev"] = (min(unocc_values) - max(alpha + beta)) * hartree_to_ev
    unocc_a = unoccupied.get(1) or []
    unocc_b = unoccupied.get(2) or unocc_a
    if alpha and unocc_a:
        res["gap_alpha_ev"] = (min(unocc_a) - max(alpha)) * hartree_to_ev
    if beta and unocc_b:
        res["gap_beta_ev"] = (min(unocc_b) - max(beta)) * hartree_to_ev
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
    if s2 is not None and ideal is not None:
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


# Every key collect_physical_props can return. A cached result written by an
# older worker kept them at the top level only: props_from_result() rebuilds
# the nested map without recomputing CP2K.
PHYSICAL_PROP_KEYS = (
    "energy_components_hartree", "energy_components_residual_hartree",
    "charges_mulliken", "spins_mulliken", "mulliken_total_charge",
    "mulliken_total_spin", "dipole_debye", "dipole_total_debye",
    "orbital_energies_ev", "homo_ev", "ip_koopmans_ev", "lumo_ev",
    "ea_koopmans_ev", "homo_lumo_gap_ev", "gap_alpha_ev", "gap_beta_ev",
    "fermi_ev", "s2", "s2_ideal", "abs_spin_density",
    "force_max_ev_ang", "force_rms_ev_ang",
)


def props_from_result(result: dict) -> dict:
    """The observables map of a CP2K result (nested `props` or top-level)."""
    if not isinstance(result, dict):
        return {}
    props = result.get("props")
    if isinstance(props, dict):
        return dict(props)
    return {k: result[k] for k in PHYSICAL_PROP_KEYS if k in result}


def collect_physical_props(outfile: str, forces_ev_ang=None,
                           hartree_to_ev: float = 27.211386245988) -> dict:
    """
    Compact set of physical observables from ONE log (the same run the master
    uses to certify the density). Keys CP2K did not print are not in the result.
        are not included in the result.
    """
    props: dict[str, Any] = {}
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
