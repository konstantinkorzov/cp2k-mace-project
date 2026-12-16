"""Element catalogue: potentials, basis, valence, chemistry profile.

One source for the master, the worker and the panel: `src/elements.json` is
loaded here, and the chemistry profile goes into the block header.
"""

import json
import os
import re

from .paths import data_file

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

# Ground-state multiplicity (2S+1) of the neutral atom for the valence
# configuration the pseudopotential keeps. E_iso is the physical reference of
# E_binding, so an isolated atom must be the real atom: with multiplicity=0
# CP2K picks a closed shell for an even electron count (O: 6 -> singlet),
# which is not the ground state and did not converge (live probe, v21). A
# missing element is an error: the parity guess would change E_iso silently.
ATOM_GROUND_MULTIPLICITY = {
    "H": 2, "He": 1, "Li": 2, "Be": 1, "B": 2, "C": 3, "N": 4, "O": 3,
    "F": 2, "Ne": 1, "Na": 2, "Mg": 1, "Al": 2, "Si": 3, "P": 4, "S": 3,
    "Cl": 2, "Ar": 1, "K": 2, "Ca": 1, "Ti": 3, "V": 4, "Cr": 7, "Mn": 6,
    "Fe": 5, "Co": 4, "Ni": 3, "Cu": 2, "Zn": 1, "Br": 2, "Kr": 1,
    "Ag": 2, "Cd": 1, "I": 2, "Au": 2,
}

# Valence shell configuration of the neutral atom for the pseudopotential in
# PSEUDOPOTENTIALS, OUTERMOST SHELL FIRST: (subshell label, electrons). The
# sum is exactly the potential's valence (q number). The order is the
# ionisation order: a cation loses 4s before 3d (Fe3+ = 3s2 3p6 3d5), an
# anion gains electrons in p (O2- = 2s2 2p6). Comment: merged inner shells
# (e.g. Na 3s/2p/2s) are kept separate so an ion removes only the outer one.
# The open-shell multiplicity rule (protocol/spin.py) reads this table; the
# unpaired electrons of the neutral atom must give ATOM_GROUND_MULTIPLICITY.
VALENCE_SHELLS = {
    "H": (("s", 1),),
    "He": (("s", 2),),
    "Li": (("s", 1), ("s", 2)),
    "Be": (("s", 2), ("s", 2)),
    "B": (("p", 1), ("s", 2)),
    "C": (("p", 2), ("s", 2)),
    "N": (("p", 3), ("s", 2)),
    "O": (("p", 4), ("s", 2)),
    "F": (("p", 5), ("s", 2)),
    "Ne": (("p", 6), ("s", 2)),
    "Na": (("s", 1), ("p", 6), ("s", 2)),
    "Mg": (("s", 2), ("p", 6), ("s", 2)),
    "Al": (("p", 1), ("s", 2)),
    "Si": (("p", 2), ("s", 2)),
    "P": (("p", 3), ("s", 2)),
    "S": (("p", 4), ("s", 2)),
    "Cl": (("p", 5), ("s", 2)),
    "Ar": (("p", 6), ("s", 2)),
    "K": (("s", 1), ("p", 6), ("s", 2)),
    "Ca": (("s", 2), ("p", 6), ("s", 2)),
    "Ti": (("s", 2), ("d", 2), ("p", 6), ("s", 2)),
    "V": (("s", 2), ("d", 3), ("p", 6), ("s", 2)),
    "Cr": (("s", 1), ("d", 5), ("p", 6), ("s", 2)),
    "Mn": (("s", 2), ("d", 5), ("p", 6), ("s", 2)),
    "Fe": (("s", 2), ("d", 6), ("p", 6), ("s", 2)),
    "Co": (("s", 2), ("d", 7), ("p", 6), ("s", 2)),
    "Ni": (("s", 2), ("d", 8), ("p", 6), ("s", 2)),
    "Cu": (("s", 1), ("d", 10)),
    "Zn": (("s", 2), ("d", 10)),
    "Br": (("p", 5), ("s", 2)),
    "Kr": (("p", 6), ("s", 2)),
    "Ag": (("s", 1), ("d", 10)),
    "Cd": (("s", 2), ("d", 10)),
    "I": (("p", 5), ("s", 2)),
    "Au": (("s", 1), ("d", 10)),
}

# Single-bond covalent radii (A, Cordero et al.): the bond length of a new
# atom in a generated cluster is the sum for the pair. Van der Waals radii
# (Bondi/Alvarez) define non-bonded clashes. Both are protocol data: the
# geometry must be identical on every node (GEOM_VERSION 5).
COVALENT_RADIUS = {
    "H": 0.31, "He": 0.28, "Li": 1.28, "Be": 0.96, "B": 0.84, "C": 0.76,
    "N": 0.71, "O": 0.66, "F": 0.57, "Ne": 0.58, "Na": 1.66, "Mg": 1.41,
    "Al": 1.21, "Si": 1.11, "P": 1.07, "S": 1.05, "Cl": 1.02, "Ar": 1.06,
    "K": 2.03, "Ca": 1.76, "Ti": 1.60, "V": 1.53, "Cr": 1.39, "Mn": 1.39,
    "Fe": 1.32, "Co": 1.26, "Ni": 1.24, "Cu": 1.32, "Zn": 1.22, "Br": 1.20,
    "Kr": 1.16, "Ag": 1.45, "Cd": 1.44, "I": 1.39, "Au": 1.36,
}

VDW_RADIUS = {
    "H": 1.20, "He": 1.40, "Li": 1.82, "Be": 1.53, "B": 1.92, "C": 1.70,
    "N": 1.55, "O": 1.52, "F": 1.47, "Ne": 1.54, "Na": 2.27, "Mg": 1.73,
    "Al": 1.84, "Si": 2.10, "P": 1.80, "S": 1.80, "Cl": 1.75, "Ar": 1.88,
    "K": 2.75, "Ca": 2.31, "Ti": 2.15, "V": 2.05, "Cr": 2.05, "Mn": 2.05,
    "Fe": 2.04, "Co": 2.00, "Ni": 1.97, "Cu": 1.96, "Zn": 2.01, "Br": 1.85,
    "Kr": 2.02, "Ag": 2.11, "Cd": 2.18, "I": 1.98, "Au": 2.14,
}


def ground_state_multiplicity(element: str) -> int:
    """Ground-state 2S+1 of the neutral atom; a missing entry is an error."""
    try:
        return int(ATOM_GROUND_MULTIPLICITY[element])
    except KeyError:
        raise KeyError(
            f"no ground-state multiplicity for {element!r}: add it to "
            "elements.ATOM_GROUND_MULTIPLICITY (the parity guess is not a rule)"
        ) from None


ELEMENTS_JSON = data_file(os.path.dirname(os.path.abspath(__file__)),
                         "elements.json")


def load_elements() -> dict:
    """Element catalogue (panel + CP2K). An empty file is a configuration error."""
    with open(ELEMENTS_JSON, "r", encoding="utf-8") as f:
        return json.load(f)


ELEMENTS = load_elements()


ELEMENT_DEFAULTS = ELEMENTS.get("elements") or {}


DEFAULT_BASIS = ELEMENTS.get("basis") or "DZVP-MOLOPT-SR-GTH"


PSEUDOPOTENTIALS.update({sym: data["pseudopotential"]
                         for sym, data in ELEMENT_DEFAULTS.items()})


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


def get_potential(element: str) -> str:
    potential = PSEUDOPOTENTIALS.get(element)
    if potential is None:
        raise KeyError(
            f"Element {element} has no pseudopotential. "
            f"Available: {list(PSEUDOPOTENTIALS.keys())}"
        )
    return potential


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
