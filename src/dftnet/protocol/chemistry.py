#!/usr/bin/env python3
"""Chemical rules for the compact sampler (GEOM_VERSION 8).

Pure protocol data and functions: given a composition (formula unit counts),
decide the oxidation states, which element pairs may form a bond and how many
partners each atom needs.  Nothing here reads config.json or the chain; the
same composition always gives the same rules on every node.

The model is deliberately simple and universal:

* an elemental system (Cu, Au, Fe, ...) or an alloy of metals is metallic:
  every pair may bond and every atom needs one partner (connectivity);
* an ionic/covalent compound with a metal (Al2O3, MgO, NaCl, Fe2O3, CuO)
  gets oxidation states from the formula; bonds are allowed only between
  opposite charges (no O-O in an oxide, no Na-Na in NaCl), and each atom
  needs at least min(|oxidation|, number of allowed partners) neighbours;
* a molecular compound without a metal (H2O, CO2, NH3, CH4, ...) allows
  heteronuclear bonds and homonuclear bonds only for catenating elements;
  the required coordination is again min(|oxidation|, allowed partners).

Missing elements fall back to the element catalogue (valence, electronegativity
is not needed): the oxidation search minimises the residual charge and then the
distance from the preferred state, so common formulas find a neutral integer
assignment without a lookup per system.
"""

from __future__ import annotations

import itertools

# Metals of the element catalogue.  A system made only of these is metallic:
# no ionic bookkeeping, all pairs may bond.  Al is a metal in alumina; Si/B are
# treated as nonmetals (covalent oxides).
METALS = frozenset({
    "Li", "Be", "Na", "Mg", "Al", "K", "Ca", "Ti", "V", "Cr", "Mn",
    "Fe", "Co", "Ni", "Cu", "Zn", "Ag", "Cd", "Au",
})

# Common integer oxidation states, most common first.  Each list is searched
# for a charge-neutral combination for the formula; order breaks ties.
OXIDATION_CANDIDATES = {
    "H": (1, -1), "He": (0,), "Li": (1,), "Be": (2,), "B": (3,),
    "C": (-4, 4, 2), "N": (-3, 3, 5), "O": (-2, -1, 1, 2),
    "F": (-1,), "Ne": (0,), "Na": (1,), "Mg": (2,), "Al": (3,),
    "Si": (4, 2), "P": (-3, 3, 5), "S": (-2, 4, 6), "Cl": (-1, 1, 3, 5, 7),
    "Ar": (0,), "K": (1,), "Ca": (2,), "Ti": (4, 3, 2), "V": (5, 4, 3),
    "Cr": (3, 6, 2), "Mn": (2, 4, 7, 3), "Fe": (3, 2), "Co": (3, 2),
    "Ni": (2, 3), "Cu": (2, 1), "Zn": (2,), "Br": (-1, 1, 5),
    "Kr": (0,), "Ag": (1,), "Cd": (2,), "I": (-1, 1, 5, 7),
    "Au": (3, 1),
}

# Homonuclear bonds allowed in a molecular (metal-free) compound.  O-O is not
# chemistry for an oxide, H-H is not water; C, N, S, Si, B, P do catenate.
SELF_BOND_ELEMENTS = frozenset({"B", "C", "N", "P", "S", "Si"})


def counts_of(species) -> dict[str, int]:
    """{symbol: count}, sorted: the canonical formula of a species list."""
    counts: dict[str, int] = {}
    for symbol in species or []:
        key = str(symbol)
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def _is_metallic(counts: dict[str, int]) -> bool:
    """Single element or a mixture of metals: every pair may bond."""
    return len(counts) <= 1 or all(s in METALS for s in counts)


def oxidation_states(composition: dict[str, int]) -> dict[str, int]:
    """Integer oxidation states of a composition (deterministic).

    Elemental and all-metal systems get 0.  A compound searches the candidate
    states of its elements for a neutral combination; if none exists (for
    example a non-stoichiometric formula) it takes the one with the smallest
    residual charge and the most common states.
    """
    counts = {str(k): int(v) for k, v in sorted((composition or {}).items())
              if int(v) > 0}
    if not counts:
        return {}
    if _is_metallic(counts):
        return {sym: 0 for sym in counts}
    symbols = list(counts)
    candidates = [OXIDATION_CANDIDATES.get(sym, (0,)) for sym in symbols]
    best = None
    best_key = None
    for combo in itertools.product(*candidates):
        total = sum(counts[sym] * ox for sym, ox in zip(symbols, combo))
        # Weight the commonness by the atom count: MnO2 is Mn+4/O-2 (one
        # uncommon Mn state) rather than Mn+2/O-1 (two oxygen atoms in a
        # peroxide-like state) - an unweighted index sum ties and broke the
        # tie by tuple order.
        key = (abs(total),
               sum(counts[sym] * candidates[i].index(ox)
                   for i, (sym, ox) in enumerate(zip(symbols, combo))),
               combo)
        if best_key is None or key < best_key:
            best_key = key
            best = combo
    assert best is not None
    return {sym: int(ox) for sym, ox in zip(symbols, best)}


def bond_allowed(a: str, b: str, composition: dict[str, int],
                 oxidation: dict[str, int] | None = None) -> bool:
    """May this element pair form a chemical bond in this composition?"""
    a, b = str(a), str(b)
    counts = {str(k): int(v) for k, v in (composition or {}).items()}
    if not counts:
        return True
    ox = oxidation if oxidation is not None else oxidation_states(counts)
    if _is_metallic(counts):
        return True
    has_metal = any(s in METALS for s in counts)
    if has_metal:
        if a == b:
            return False
        oa, ob = int(ox.get(a, 0)), int(ox.get(b, 0))
        if oa == 0 or ob == 0:
            # An unassigned element in a metal compound: no bond unless both
            # are zero (already handled by _is_metallic).
            return False
        return (oa > 0) != (ob > 0)
    # Metal-free molecular compound: heteronuclear bonds are allowed;
    # homonuclear bonds only for catenating elements.
    if a == b:
        return a in SELF_BOND_ELEMENTS
    return True


def allowed_partners(symbol: str, composition: dict[str, int],
                     oxidation: dict[str, int] | None = None) -> int:
    """How many other atoms in the cluster may bond to this element."""
    sym = str(symbol)
    counts = {str(k): int(v) for k, v in (composition or {}).items()}
    ox = oxidation if oxidation is not None else oxidation_states(counts)
    if _is_metallic(counts):
        return max(0, sum(counts.values()) - 1)
    total = 0
    for other, count in counts.items():
        if other == sym:
            if bond_allowed(sym, sym, counts, ox):
                total += max(0, int(count) - 1)
        elif bond_allowed(sym, other, counts, ox):
            total += int(count)
    return total


def required_neighbours(composition: dict[str, int],
                        oxidation: dict[str, int] | None = None
                        ) -> dict[str, int]:
    """Minimum number of bonded partners per element in this composition.

    Elemental/all-metal systems: 1 (connectivity).  A compound: the absolute
    oxidation state, capped by the number of allowed partners present - so O
    is divalent whenever at least two cations exist, Al trivalent in Al2O3,
    Na/Cl monovalent in NaCl, and a stoichiometric formula was chosen so the
    total required bonds match.
    """
    counts = {str(k): int(v) for k, v in sorted((composition or {}).items())
              if int(v) > 0}
    ox = oxidation if oxidation is not None else oxidation_states(counts)
    out: dict[str, int] = {}
    if not counts or _is_metallic(counts):
        return {sym: 1 for sym in counts}
    for sym in counts:
        valence = abs(int(ox.get(sym, 0)))
        if valence <= 0:
            out[sym] = 1
            continue
        partners = allowed_partners(sym, counts, ox)
        out[sym] = max(1, min(valence, partners))
    return out


class SystemChemistry:
    """Cached chemistry rules of one species list (a cluster composition)."""

    def __init__(self, species) -> None:
        self.counts = counts_of(species)
        self.oxidation = oxidation_states(self.counts)
        self.metallic = _is_metallic(self.counts)
        self._need = required_neighbours(self.counts, self.oxidation)
        self._allowed: dict[tuple[str, str], bool] = {}

    @property
    def composition(self) -> dict[str, int]:
        return dict(self.counts)

    def bond_allowed(self, a: str, b: str) -> bool:
        key = (str(a), str(b)) if str(a) <= str(b) else (str(b), str(a))
        if key not in self._allowed:
            self._allowed[key] = bool(bond_allowed(
                key[0], key[1], self.counts, self.oxidation))
        return self._allowed[key]

    def required(self, symbol: str) -> int:
        return int(self._need.get(str(symbol), 1))

    def reference_pairs(self) -> list[tuple[str, str]]:
        """Element pairs that can bond in this cluster (for the domain size)."""
        symbols = list(self.counts)
        pairs = []
        for i, a in enumerate(symbols):
            for j in range(i, len(symbols)):
                b = symbols[j]
                if self.bond_allowed(a, b):
                    if a == b and self.counts[a] < 2 and not self.metallic:
                        # a lone atom of this element still bonds to partners,
                        # but a same-element pair is not present
                        pass
                    pairs.append((a, b))
        return pairs
