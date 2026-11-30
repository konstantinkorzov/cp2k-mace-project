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
