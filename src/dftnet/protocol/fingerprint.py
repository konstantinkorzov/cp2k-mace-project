"""Structural fingerprint: the one state the novelty rule is defined on.

Two results are the same when their composition, charge and multiplicity match
and every interatomic distance (grouped by the pair of elements) differs by at
most NOVELTY_DELTA_ANG. Distances are sorted inside each group, so the
comparison is permutation-invariant and needs no alignment or SVD: master and
peer reach the same verdict from the same geometry.

Mirror images share every distance: for a homonuclear cluster they have the
same energy, so they are one result on purpose. A compound whose elements are
arranged differently gives different element pairs, so it is not a duplicate.

v30.1: the master checks a template before issuing it and a result before
queueing it; the same functions are the rule a peer repeats over the prefix.
"""

import math

from . import consensus


def composition_of(species: list) -> dict:
    """Element counts of the per-atom species list."""
    out: dict = {}
    for sym in species:
        out[str(sym)] = out.get(str(sym), 0) + 1
    return out


def _clean(value) -> float:
    """A coordinate as a float with -0.0 canonicalised."""
    x = float(value)
    return 0.0 if x == 0.0 else x


def _distance(p, q) -> float:
    """Rounded distance between two points (6 digits, canonical zero)."""
    dx = _clean(p[0]) - _clean(q[0])
    dy = _clean(p[1]) - _clean(q[1])
    dz = _clean(p[2]) - _clean(q[2])
    return round(math.sqrt(dx * dx + dy * dy + dz * dz), 6)


def fingerprint_of(geometry: list, species: list, charge: int,
                   multiplicity: int) -> dict:
    """Canonical JSON-safe description of one structure (see module docstring).

    geometry: [[x, y, z], ...]; species: per-atom symbols. charge and
    multiplicity are part of the key: the same shape in another spin state or
    charge is another result.
    """
    points = [[_clean(c) for c in point] for point in geometry]
    symbols = [str(s) for s in species]
    n_atoms = len(points)
    pairs: dict = {}
    for i in range(n_atoms):
        for j in range(i + 1, n_atoms):
            a, b = sorted((symbols[i], symbols[j]))
            pairs.setdefault(f"{a}-{b}", []).append(
                _distance(points[i], points[j]))
    for values in pairs.values():
        values.sort()
    return {
        "n_atoms": n_atoms,
        "charge": int(charge),
        "multiplicity": int(multiplicity),
        "composition": composition_of(symbols),
        "pairs": pairs,
    }


def same_structure(a: dict, b: dict, delta: float | None = None) -> bool:
    """Do two fingerprints describe one result (every distance within delta)?"""
    delta = float(consensus.NOVELTY_DELTA_ANG if delta is None else delta)
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    for key in ("n_atoms", "charge", "multiplicity", "composition"):
        if a.get(key) != b.get(key):
            return False
    left_pairs = a.get("pairs") or {}
    right_pairs = b.get("pairs") or {}
    if set(left_pairs) != set(right_pairs):
        return False
    for key, left in left_pairs.items():
        right = right_pairs.get(key) or []
        if len(left) != len(right):
            return False
        if any(abs(float(x) - float(y)) > delta
               for x, y in zip(sorted(left), sorted(right))):
            return False
    return True


def duplicate_of(fingerprint: dict, known: list,
                 delta: float | None = None) -> dict | None:
    """The known fingerprint that matches, or None."""
    for other in known or []:
        if same_structure(fingerprint, other, delta):
            return other
    return None


def is_novel(fingerprint: dict, known: list,
             delta: float | None = None) -> bool:
    """True when no known fingerprint is the same structure."""
    return duplicate_of(fingerprint, known, delta) is None
