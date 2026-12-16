"""Deterministic spin multiplicity rule (the open-shell policy).

The multiplicity 2S+1 of a cluster is consensus data: it fixes the electronic
state the run describes, and the fingerprint treats another multiplicity as
another structure. The rule is a pure function of the composition, the
chemistry profile (valence electrons per element), the charge and the atom
count - every node computes the same number, a master cannot pick a convenient
excited state to make SCF converge.

The rule is an ionic electron-configuration model:

* oxidation states come from ``protocol.chemistry.oxidation_states`` (neutral
  atoms for an elemental metal or an alloy);
* each atom's valence shell configuration (``elements.VALENCE_SHELLS``) loses
  or gains electrons to reach that oxidation state; unpaired electrons follow
  Hund's rule (high-spin for the 3d shell, low-spin for 4d/5d);
* a system with a PARTIALLY FILLED d shell (1..9 d electrons) is open-shell:
  the unpaired electrons of all atoms couple ferromagnetically (high-spin), so
  multiplicity = 1 + sum(unpaired). Fe3 (d6 -> 4 each) gets 13, Fe2O3 (Fe3+
  d5 -> 5 each) gets 11, CuO (Cu2+ d9 -> 1) gets 2 (and 3 for two formula
  units);
* otherwise (closed-shell ions, molecules, s/p metals and d10 metals such as
  Cu, Ag, Au, Zn) the minimum spin is used: 1 for an even electron count, 2
  for an odd one. This keeps the v30.1 Cu chain unchanged (Cu2 singlet, Cu3
  doublet, Cu4 singlet).

The parity of the rule is checked: 2S has the same parity as the electron
count. If an unusual composition cannot be described by the model (unknown
shell, impossible oxidation state, parity mismatch), the caller falls back to
the parity rule - never to an arbitrary value.
"""

from __future__ import annotations

from ..core.elements import VALENCE_SHELLS
from . import chemistry as chem

# Hund's rule unpaired electrons for a subshell occupancy.
_P_UNPAIRED = {0: 0, 1: 1, 2: 2, 3: 3, 4: 2, 5: 1, 6: 0}
_D_UNPAIRED_HIGH = {0: 0, 1: 1, 2: 2, 3: 3, 4: 4, 5: 5,
                    6: 4, 7: 3, 8: 2, 9: 1, 10: 0}
# Low-spin d shell (4d/5d). d8 in these rows is square-planar (Au3+),
# diamagnetic, so it has no unpaired electrons.
_D_UNPAIRED_LOW = {0: 0, 1: 1, 2: 2, 3: 3, 4: 2, 5: 1,
                   6: 0, 7: 1, 8: 0, 9: 1, 10: 0}
_THREE_D = frozenset({"Ti", "V", "Cr", "Mn", "Fe", "Co", "Ni", "Cu", "Zn"})


def ion_shells(element: str, oxidation: int) -> list[list] | None:
    """Outer-to-inner [[label, occupancy], ...] of an ion, or None.

    Cations lose electrons from the outermost shell first (4s before 3d for a
    transition metal, 3p before 3s for Al). Anions gain electrons into the p
    shell (H- gets them in 1s). An impossible oxidation state returns None.
    """
    element = str(element)
    raw = VALENCE_SHELLS.get(element)
    if not raw:
        return None
    shells = [[str(label), int(count)] for label, count in raw]
    ox = int(oxidation)
    if ox > 0:
        left = ox
        for shell in shells:
            if left <= 0:
                break
            take = min(shell[1], left)
            shell[1] -= take
            left -= take
        if left > 0:
            return None
    elif ox < 0:
        add = -ox
        for shell in shells:
            if shell[0] == "p":
                take = min(max(0, 6 - shell[1]), add)
                shell[1] += take
                add -= take
                break
        if add > 0:
            for shell in shells:
                if shell[0] == "s":
                    take = min(max(0, 2 - shell[1]), add)
                    shell[1] += take
                    add -= take
                    break
        if add > 0:
            return None
    return shells


def d_electrons(element: str, oxidation: int) -> int | None:
    """Number of d electrons in the ion, or None when the shell is unknown."""
    shells = ion_shells(element, oxidation)
    if shells is None:
        return None
    return sum(int(count) for label, count in shells if label == "d")


def unpaired_electrons(element: str, oxidation: int) -> int | None:
    """Unpaired electrons of the ion in its ground state (Hund's rule)."""
    shells = ion_shells(element, oxidation)
    if shells is None:
        return None
    total = 0
    for label, count in shells:
        count = int(count)
        if label == "s":
            total += count % 2
        elif label == "p":
            if not 0 <= count <= 6:
                return None
            total += _P_UNPAIRED[count]
        elif label == "d":
            if not 0 <= count <= 10:
                return None
            table = (_D_UNPAIRED_HIGH if str(element) in _THREE_D
                     else _D_UNPAIRED_LOW)
            total += table[count]
        else:
            return None
    return total


def open_shell_multiplicity(composition: dict, chemistry: dict,
                            n_atoms: int, charge: int = 0) -> int | None:
    """Consensus multiplicity of a cluster, or None if the model cannot say.

    ``composition`` is the formula unit, ``chemistry`` the header profile
    ``{element: {basis, potential, valence}}``. None means "fall back to the
    parity rule" (legacy callers, incomplete data).
    """
    try:
        comp = {str(k): int(v) for k, v in (composition or {}).items()
                if int(v) > 0}
    except (TypeError, ValueError):
        return None
    if not comp or not isinstance(chemistry, dict):
        return None
    n_atoms = int(n_atoms or 0)
    formula = sum(comp.values())
    if n_atoms < formula or n_atoms % formula:
        return None
    units = n_atoms // formula
    try:
        oxidation = chem.oxidation_states(comp)
    except (TypeError, ValueError):
        return None
    total_electrons = 0
    total_unpaired = 0
    partial_d = False
    for sym, count in comp.items():
        rec = chemistry.get(sym)
        if not isinstance(rec, dict):
            return None
        valence = rec.get("valence")
        if type(valence) is not int:
            return None
        atoms = count * units
        total_electrons += valence * atoms
        ox = int(oxidation.get(sym, 0))
        unpaired = unpaired_electrons(sym, ox)
        d_count = d_electrons(sym, ox)
        if unpaired is None or d_count is None:
            return None
        if 0 < d_count < 10:
            partial_d = True
        total_unpaired += unpaired * atoms
    total_electrons -= int(charge or 0)
    if total_electrons < 0:
        return None
    parity_mult = 1 if total_electrons % 2 == 0 else 2
    if not partial_d:
        return parity_mult
    if (total_unpaired % 2) != (total_electrons % 2):
        return parity_mult
    mult = total_unpaired + 1
    if mult < 1 or mult > total_electrons + 1:
        return parity_mult
    return int(mult)
