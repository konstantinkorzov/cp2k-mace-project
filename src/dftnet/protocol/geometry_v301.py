#!/usr/bin/env python3
"""v30.1 cluster sampler: the v31 chemistry-aware draw, with 2D and 3D.

This module is new for v30.1 and leaves the v30 generator untouched: the old
chain and its tests keep their `generate_for_seed`, while a v30.1 template uses
this sampler. Geometry is a pure function of the template hash (which includes
the base block, the size, the species composition, the dimensionality and the
payout address), never of the moving head.
"""

import math
import random

import numpy as np

from ..core.elements import COVALENT_RADIUS, VDW_RADIUS
from . import consensus
from .template import template_seed, template_seed_from_hash, template_shape_problems

# ============================================================
# Structure generation parameters - constants (not in config.json).
# ============================================================
BOX_MARGIN = 1.5               # generation cube = max_dist * n^(1/3) * BOX_MARGIN
# 2D: atoms occupy area, so the square side grows as sqrt(n), not n^(1/3).
# The 1.6 factor gives a density of ~1/(1.6*d)^2 ~ 0.06 atom/A^2 - below the
# random packing limit (~0.09), so atoms fit for any n.
DIM2_BOX_FACTOR = consensus.DIM2_BOX_FACTOR  # one source in protocol/consensus
# It used to be max_dist*sqrt(n)*4: for 55 atoms that is ~118 A - atoms flew
# away into a cloud, and the CP2K cell hit the limit. A cluster grows as n^(1/3).
RANDOM_SEED = 42               # reproducibility
MAX_ATTEMPTS_PER_ATOM = 10000  # attempts to place one atom

# Distances are set through the atom diameter (config.json: atom_diameter, A):
#   min_dist = diameter      - atoms are never placed closer than this;
#   max_dist = diameter * 2  - every atom must have AT LEAST ONE neighbour no
#                              further than this. This is NOT a limit on the
#                              distances to all other atoms: distant atoms may
#                              be further than max_dist.
MIN_DIST_FACTOR = 1.0
MAX_DIST_FACTOR = 2.0
# Growth: a new atom bonds to a host at the covalent-radii sum; every other
# atom must stay outside CLASH_FACTOR * (vdw_i + vdw_j).
CLASH_FACTOR = 0.7
GROW_ATTEMPTS = 2000

# Bond-length jitter (GEOM_VERSION 5), HOMONUCLEAR clusters only. With exact
# covalent lengths a homonuclear trimer is a perfect equilateral triangle:
# maximum symmetry, a doubly degenerate open-shell level, and OT crawls (live
# Cu3: 33 electrons, alpha gap -0.034 eV, 100-200 SCF steps, one run in six
# never converged). Two rules break it:
#   * the FIRST bond of a new atom is jittered by +-BOND_LENGTH_JITTER;
#   * when an atom is placed on two bonded hosts, the two new bonds are
#     stretched/compressed by BOND_SPLIT_MIN..MAX relative to the host-host
#     distance, so a trimer is always scalene (>= 3 % between every two sides).
# Compounds keep the exact covalent network of version 4: their bonds are
# already heteroatomic, and a split there only spoiled the coordination.
# Both factors come from the same seeded rng as the growth, so the geometry is
# still a pure function of the seed and every peer reproduces it.
BOND_LENGTH_JITTER = 0.03
BOND_SPLIT_MIN = 0.03
BOND_SPLIT_MAX = 0.07

# ---- the sampler (GEOM_VERSION 6) ----
# The chain stores raw single points of RANDOM structures, so the generator is
# a sampler, not a builder: grown clusters were all one minimum family (a
# trimer of one element is one triangle whatever the seed), and a dataset needs
# the whole range - stretched bonds, compressed ones, coordination the ground
# state never visits.
SCATTER_SPREAD = 1.2      # scatter cube vs the compact grown cluster
SCATTER_TRIES = 64        # placement attempts per atom before falling back
BOND_CUTOFF = 1.2         # (r_i + r_j) * this counts as a chemical bond
CHEM_MIN_NEIGHBOURS = {"O": 2}   # oxygen bridges; a monovalent O is not chemistry
MIN_NEIGHBOURS = 1        # nothing floats alone in a cluster
REPAIR_PASSES = 5

# The v31 draw must not depend on config.json: the generation cube uses this
# fixed diameter, and the real bond lengths come from the element radii. A
# node with "atom_diameter": 2.568 therefore draws the same structure as one
# with 2.0, and the diameter is a rule (genesis), not a setting.
DRAW_DIAMETER_ANG = 2.0
GEOM_VERSION = consensus.GEOM_VERSION_V301
DRAW_TOL_ANG = 1e-6


def atom_diameter(cfg: dict) -> float:
    """Diameter from cfg. Canonicalized exactly as in the block header
    (consensus: 3 digits, truncation), otherwise a local run with diameter
    "2.5689" would give a different geometry than acceptance with "2.568"."""
    raw = cfg.get("atom_diameter")
    if raw is None or raw == "":
        raw = 2.0
    # ValueError (garbage, diameter below the minimum) is deliberately not
    # swallowed: silently computing a cluster with another diameter is another
    # dataset.
    return consensus.canonical_diameter(raw)


def composition(cfg: dict) -> dict:
    """Formula unit of the system, for example {'Al': 2, 'O': 3}.

    Sorted by symbol on purpose: the species shuffle starts from this order,
    so two nodes that wrote the same formula in another order still draw the
    same structure (the v31 draw is canonical, see generate_for_anchor).
    """
    comp = cfg.get("composition") or {}
    if comp:
        return {str(k): int(v) for k, v in sorted(comp.items())}
    return {str(cfg.get("element") or "X"): 1}


def formula_size(cfg: dict) -> int:
    """How many atoms are in one formula unit."""
    return sum(composition(cfg).values())


def assign_species(n_atoms: int, cfg: dict, seed: int | None = None) -> list[str]:
    """
    Spread the formula over `n_atoms` atoms and shuffle.

    For example Al2O3 at n_atoms=10 means 4 Al and 6 O in random order:
    coordinates are generated without regard to species, so any permutation
    gives a new valid structure of the same composition.
    """
    comp = composition(cfg)
    unit = sum(comp.values())
    if n_atoms % unit != 0:
        raise ValueError(f"n_atoms={n_atoms} is not a multiple of {comp} "
                         f"({unit} atoms)")
    mult = n_atoms // unit
    species = []
    for symbol, count in comp.items():
        species.extend([symbol] * (count * mult))
    random.Random(seed).shuffle(species)
    return species


def min_dist(cfg: dict) -> float:
    return atom_diameter(cfg) * MIN_DIST_FACTOR


def max_dist(cfg: dict) -> float:
    return atom_diameter(cfg) * MAX_DIST_FACTOR


# ---- per-pair geometry (the sampler) ----
# One atom diameter cannot describe a compound: in Al2O3 the Al-O bond is
# 1.87 A, Al-Al 2.86 and O-O 1.42, and a single number either forbids the real
# bond or allows an overlap. The radii are already in the element catalogue
# (Cordero), so the geometry is derived from them and the config keeps ONE
# range: a bond length as a multiple of the covalent radii sum.
def pair_length(symbol_a: str, symbol_b: str, cfg: dict) -> float:
    """The covalent bond length of one pair of elements."""
    return _bond_radius(symbol_a, cfg) + _bond_radius(symbol_b, cfg)


def min_pair(symbol_a: str, symbol_b: str, cfg: dict) -> float:
    """The closest this pair may come (never an overlap)."""
    return max(float(consensus.MIN_ATOM_DISTANCE_ANG),
               consensus.BOND_RANGE[0] * pair_length(symbol_a, symbol_b, cfg))


def max_pair(symbol_a: str, symbol_b: str, cfg: dict) -> float:
    """The farthest apart this pair can be and still count as bonded."""
    return consensus.BOND_RANGE[1] * pair_length(symbol_a, symbol_b, cfg)


def scatter_side(n_atoms: int, dim: int, cfg: dict) -> float:
    """Side of the scatter cube.

    Scaled by the LONGEST bond of the composition and by n^(1/dim) like the
    old generation cube, so the cell that resolve_cell_size derives from the
    cluster diameter stays reasonable for every system.
    """
    symbols = list(composition(cfg)) or [str(cfg.get("element") or "X")]
    longest = max(pair_length(a, b, cfg) for a in symbols for b in symbols)
    n = max(1, int(n_atoms))
    scale = n ** (1.0 / max(1, int(dim)))
    return (consensus.BOND_RANGE[1] * longest * scale * BOX_MARGIN
            * SCATTER_SPREAD)


def box_side(n_atoms: int, dim: int, cfg: dict) -> float:
    """Side of the generation cube (A).

    3D - like the radius of a sphere: max_dist * n^(1/3), so the cluster does
    not fly apart. 2D - like sqrt(n): for a flat cluster the "volume" is area,
    and n^(1/3) gives it to the power 2/3. That is where the chain broke: at
    n~280 every seed failed with "could not place atom" (audit 19, H-04).
    1D - like n.
    """
    n = max(1, int(n_atoms))
    d = atom_diameter(cfg)
    if int(dim) == 2:
        return DIM2_BOX_FACTOR * d * math.sqrt(n)
    if int(dim) == 1:
        return DIM2_BOX_FACTOR * d * n
    return max_dist(cfg) * (n ** (1.0 / 3.0)) * BOX_MARGIN


def _compute_box_size(n_atoms: int, cfg: dict, dim: int = 3) -> float:
    return box_side(n_atoms, dim, cfg)


def _random_point(dim, box_size, rng=random):
    """Random point. rng - the random module (legacy) or random.Random
    (thread-safe)."""
    if dim == 1:
        return np.array([rng.uniform(0, box_size), 0.0, 0.0])
    elif dim == 2:
        return np.array([rng.uniform(0, box_size), rng.uniform(0, box_size), 0.0])
    elif dim == 3:
        return np.array([rng.uniform(0, box_size),
                         rng.uniform(0, box_size),
                         rng.uniform(0, box_size)])
    else:
        raise ValueError("dim must be 1, 2 or 3")


COORD_DECIMALS = 3
COORD_UNITS = 10 ** COORD_DECIMALS


def canonical_coordinate(value) -> float:
    """Coordinate in thousandths of an A: truncation toward zero, no rounding."""
    from decimal import Decimal

    if isinstance(value, bool):
        raise ValueError(f"coordinate {value!r} is not a number")
    d = value if isinstance(value, Decimal) else Decimal(str(float(value)))
    if not d.is_finite():
        raise ValueError(f"coordinate {value!r} is not a finite number")
    units = int(d * COORD_UNITS)      # int() truncates toward zero: 2.5689 -> 2568
    return units / COORD_UNITS


def canonical_points(points) -> np.ndarray:
    """Coordinate matrix truncated to COORD_DECIMALS digits."""
    arr = np.asarray(points, dtype=np.float64)
    return np.array([[canonical_coordinate(v) for v in row] for row in arr],
                    dtype=np.float64)




def _bond_radius(symbol: str, cfg: dict) -> float:
    """Covalent radius for a bond length (diameter/2 for an unknown symbol)."""
    value = COVALENT_RADIUS.get(symbol)
    return float(value) if value is not None else atom_diameter(cfg) / 2.0


def _vdw_radius(symbol: str, cfg: dict) -> float:
    """Van der Waals radius for a non-bonded clash."""
    value = VDW_RADIUS.get(symbol)
    return float(value) if value is not None else atom_diameter(cfg)


def _jitter(rng) -> float:
    """Bond-length factor in 1 +- BOND_LENGTH_JITTER, drawn from the seed."""
    return 1.0 + BOND_LENGTH_JITTER * (2.0 * rng.random() - 1.0)


def _split(rng) -> float:
    """Bond factor 1 +- [BOND_SPLIT_MIN, BOND_SPLIT_MAX], random sign.

    Used for the two bonds an atom makes to two hosts: the sign is random, so
    the two lengths always differ from each other and from the host-host
    distance by at least BOND_SPLIT_MIN (a scalene triangle for a trimer).
    """
    magnitude = BOND_SPLIT_MIN + (BOND_SPLIT_MAX - BOND_SPLIT_MIN) * rng.random()
    return 1.0 + (magnitude if rng.random() < 0.5 else -magnitude)


def _unit_vector(dim: int, rng) -> np.ndarray:
    if dim == 1:
        return np.array([1.0 if rng.random() < 0.5 else -1.0, 0.0, 0.0])
    if dim == 2:
        angle = rng.uniform(0.0, 2.0 * math.pi)
        return np.array([math.cos(angle), math.sin(angle), 0.0])
    z = rng.uniform(-1.0, 1.0)
    angle = rng.uniform(0.0, 2.0 * math.pi)
    r = math.sqrt(max(0.0, 1.0 - z * z))
    return np.array([r * math.cos(angle), r * math.sin(angle), z])


def _two_host_positions(p1, p2, r1, r2, dim: int):
    """Points at distance r1 from p1 and r2 from p2 (2D: at most two)."""
    delta = p2 - p1
    d = float(np.linalg.norm(delta))
    if d < 1e-9 or d > r1 + r2 or d < abs(r1 - r2):
        return []
    a = (r1 * r1 - r2 * r2 + d * d) / (2.0 * d)
    h2 = r1 * r1 - a * a
    if h2 <= 1e-12:
        return []
    h = math.sqrt(h2)
    u = delta / d
    centre = p1 + a * u
    if dim == 2:
        v = np.array([-u[1], u[0], 0.0])
        return [centre + h * v, centre - h * v]
    tmp = np.array([0.0, 0.0, 1.0]) if abs(u[2]) < 0.9 else np.array([1.0, 0.0, 0.0])
    v = np.cross(u, tmp)
    v = v / np.linalg.norm(v)
    w = np.cross(u, v)
    return [centre + h * (math.cos(t) * v + math.sin(t) * w)
            for t in (2.0 * math.pi * k / 12.0 for k in range(12))]


def _grow_points(n_atoms: int, dim: int, cfg: dict, species: list[str], rng):
    """Grow a connected cluster with a real coordination network.

    Every new atom is placed at the intersection of two bond spheres (two
    hosts) when possible; in 3D the point that also comes close to a third
    host wins, so Al ends up 2-4-coordinate and O 1-3-coordinate instead of
    the one-bond "tree" that left dangling bonds and no gap. In 2D the
    intersection is a pair of in-plane points (a flat sheet cannot hold a
    third bond at placement time); a chain (1D) keeps one host.

    Scattering atoms uniformly (the pre-v4 rule) ignored chemistry; a
    one-bond tree (v4) fixed distances but not coordination - both gave
    unphysical oxide clusters.
    """
    box = _compute_box_size(n_atoms, cfg, dim)
    min_sep = float(consensus.MIN_ATOM_DISTANCE_ANG)
    multi = len(composition(cfg)) > 1
    points = [np.array([box / 2.0] * 3)]
    coord = [0] * n_atoms          # bonds formed so far, for host choice

    def fits(candidate, symbol, exclude) -> bool:
        if np.any(candidate < 0.0) or np.any(candidate > box):
            return False
        for j, point in enumerate(points):
            if j in exclude:
                continue
            limit = CLASH_FACTOR * (_vdw_radius(symbol, cfg)
                                    + _vdw_radius(species[j], cfg))
            if float(np.linalg.norm(candidate - point)) < limit:
                return False
        return True

    for idx in range(1, n_atoms):
        symbol = species[idx]
        hetero = [j for j in range(idx) if species[j] != symbol] if multi else []
        pool = hetero if multi else list(range(idx))
        placed = False

        if dim != 1 and len(pool) >= 2:
            for _attempt in range(GROW_ATTEMPTS):
                # Prefer under-coordinated hosts: otherwise a terminal O can be
                # left with no Al neighbour at all.
                low = sorted(pool, key=lambda x: (coord[x], x))
                half = max(1, len(low) // 2)
                i = rng.choice(low[:half])
                rest = [x for x in low if x != i]
                j = rng.choice(rest[:max(1, len(rest) // 2)])
                base_i = max(_bond_radius(symbol, cfg)
                             + _bond_radius(species[i], cfg), min_sep)
                base_j = max(_bond_radius(symbol, cfg)
                             + _bond_radius(species[j], cfg), min_sep)
                if not multi:
                    # Homonuclear: split the two new bonds around the real
                    # host-host distance, so a trimer cannot be equilateral.
                    d_ij = float(np.linalg.norm(points[j] - points[i]))
                    if abs(d_ij - max(base_i, base_j)) <= 0.1 * max(base_i, base_j):
                        r_i = d_ij * _split(rng)
                        r_j = d_ij * _split(rng)
                    else:
                        r_i = base_i * _split(rng)
                        r_j = base_j * _split(rng)
                else:
                    r_i, r_j = base_i, base_j      # compounds: v4 network
                best, best_bonds = None, -1
                for candidate in _two_host_positions(points[i], points[j],
                                                     r_i, r_j, dim):
                    if not fits(candidate, symbol, {i, j}):
                        continue
                    bonds = 2
                    for k, point in enumerate(points):
                        if k in (i, j):
                            continue
                        want = max(_bond_radius(symbol, cfg)
                                   + _bond_radius(species[k], cfg), min_sep)
                        if float(np.linalg.norm(candidate - point)) < 1.25 * want:
                            bonds += 1
                    if bonds > best_bonds:
                        best, best_bonds = candidate, bonds
                if best is not None:
                    points.append(best)
                    coord[idx] = best_bonds
                    coord[i] += 1
                    coord[j] += 1
                    for k, point in enumerate(points[:-1]):
                        if k in (i, j):
                            continue
                        want = max(_bond_radius(symbol, cfg)
                                   + _bond_radius(species[k], cfg), min_sep)
                        if float(np.linalg.norm(best - point)) < 1.25 * want:
                            coord[k] += 1
                    placed = True
                    break

        if not placed:
            # One host: the first atoms of a compound have no partner of the
            # other species yet, so they sit at a van der Waals distance
            # instead of forming a fake same-species bond.
            hosts = pool or list(range(idx))
            for _attempt in range(GROW_ATTEMPTS):
                low = sorted(hosts, key=lambda x: (coord[x], x))
                host = rng.choice(low[:max(1, len(low) // 2)])
                length = max(_bond_radius(symbol, cfg)
                             + _bond_radius(species[host], cfg), min_sep)
                if not multi:
                    length *= _jitter(rng)
                if multi and not hetero:
                    length = max(length,
                                 CLASH_FACTOR * (_vdw_radius(symbol, cfg)
                                                 + _vdw_radius(species[host], cfg)))
                candidate = points[host] + length * _unit_vector(dim, rng)
                if fits(candidate, symbol, {host}):
                    points.append(candidate)
                    coord[idx] += 1
                    coord[host] += 1
                    placed = True
                    break
        if not placed:
            raise RuntimeError(f"could not place atom {idx + 1} of {n_atoms}")

    arr = np.array(points)
    arr = arr - arr.mean(axis=0) + box / 2.0
    return canonical_points(arr), box


def _distance(a, b) -> float:
    """Euclidean distance between two points of the same dimension."""
    return math.sqrt(sum((float(x) - float(y)) ** 2 for x, y in zip(a, b)))


def _scatter(n_atoms: int, dim: int, cfg: dict, seed: int,
             species: list[str]) -> list[list[float]]:
    """Uniform random points, never closer than the pair minimum.

    The cube is the system's own scatter cube (the longest bond of the
    composition, times n^(1/dim)), and the floor is the PAIR minimum: Al-O may
    come to 1.6 A while Cu-Cu may not, which one number per system cannot say.
    An atom that cannot be placed in SCATTER_TRIES attempts is bonded to a
    random host instead of being dropped: a full structure of n atoms is the
    contract, not "as many as fitted".
    """
    rng = random.Random(int(seed) ^ 0x5CA77E)
    side = scatter_side(n_atoms, dim, cfg)
    points: list[list[float]] = []
    for index in range(n_atoms):
        symbol = species[index]
        placed = False
        for _ in range(SCATTER_TRIES):
            point = [rng.uniform(0.0, side) for _ in range(dim)]
            if all(_distance(point, points[other])
                   >= min_pair(symbol, species[other], cfg)
                   for other in range(len(points))):
                points.append(point)
                placed = True
                break
        if placed:
            continue
        host_index = rng.randrange(len(points)) if points else None
        host = points[host_index] if host_index is not None else [0.0] * dim
        host_symbol = species[host_index] if host_index is not None else symbol
        step = 0.5 * (min_pair(symbol, host_symbol, cfg)
                      + max_pair(symbol, host_symbol, cfg))
        direction = _unit_vector(dim, rng)
        points.append([host[axis] + step * direction[axis]
                       for axis in range(dim)])
    return points


def _required_neighbours(symbol: str) -> int:
    """How many partners this element needs to look like chemistry."""
    return int(CHEM_MIN_NEIGHBOURS.get(str(symbol), MIN_NEIGHBOURS))


def _nearby(points, species, cfg, index: int) -> list[int]:
    """Partners of `index`: pairs close enough to be bonded (their own limit)."""
    symbol = species[index]
    return [other for other, point in enumerate(points)
            if other != index
            and _distance(points[index], point) <= max_pair(symbol,
                                                            species[other], cfg)]


def _bridge_point(pa, pb, radius: float, dim: int):
    """A point at `radius` from both `pa` and `pb` (None when impossible).

    The midpoint is not usable when the pair is closer than 2*radius: the
    bridging atom would sit inside the minimum distance. So the point is built
    on the circle around the pair: cos(theta) = d/(2*radius).
    """
    axis = [float(pb[i]) - float(pa[i]) for i in range(dim)]
    span = math.sqrt(sum(component * component for component in axis))
    if span < 1e-9 or span / 2.0 > radius:
        return None
    unit = [component / span for component in axis]
    # a direction perpendicular to the pair, chosen deterministically
    basis = [1.0, 0.0, 0.0][:dim] if dim <= 3 else [1.0] + [0.0] * (dim - 1)
    dot = sum(unit[i] * basis[i] for i in range(dim))
    perp = [basis[i] - dot * unit[i] for i in range(dim)]
    norm = math.sqrt(sum(component * component for component in perp))
    if norm < 1e-9:
        basis = [0.0, 1.0, 0.0][:dim] if dim >= 2 else [1.0]
        dot = sum(unit[i] * basis[i] for i in range(dim))
        perp = [basis[i] - dot * unit[i] for i in range(dim)]
        norm = math.sqrt(sum(component * component for component in perp))
        if norm < 1e-9:
            return None
    perp = [component / norm for component in perp]
    cos_theta = span / (2.0 * radius)
    sin_theta = math.sqrt(max(0.0, 1.0 - cos_theta * cos_theta))
    middle = [(float(pa[i]) + float(pb[i])) / 2.0 for i in range(dim)]
    return [middle[i] + radius * sin_theta * perp[i] for i in range(dim)]


def _legal(candidate, points, species, symbol: str, cfg: dict,
           index: int) -> bool:
    """Is `candidate` a legal position for `index` (no pair too close)?"""
    return all(_distance(candidate, other_point)
               >= min_pair(symbol, species[other], cfg)
               for other, other_point in enumerate(points) if other != index)


def _repair_neighbours(points: list[list[float]], species: list[str],
                       cfg: dict) -> list[list[float]]:
    """Give every atom the partners its element needs.

    The rule is per PAIR: two atoms count as bonded when they are closer than
    `max_pair` of their own covalent radii (BOND_RANGE[1] = twice the sum), and
    no atom may come closer than `min_pair` (0.85 of the sum). One number per
    system could not do this - in Al2O3 the Al-O pair is allowed to be much
    closer than Al-Al.

    Every atom needs a partner and oxygen needs two: a monovalent oxygen in an
    oxide is not a row anyone wants to learn from. A short atom is moved onto a
    point that satisfies its pair limits; the move is refused if it would put
    any pair closer than its own minimum, so the structure stays legal.
    """
    if not points:
        return points
    dim = len(points[0])
    for _ in range(REPAIR_PASSES):
        changed = False
        for index in range(len(points)):
            symbol = species[index]
            need = _required_neighbours(symbol)
            if len(_nearby(points, species, cfg, index)) >= need:
                continue
            order = sorted((other for other in range(len(points))
                            if other != index),
                           key=lambda other: _distance(points[index],
                                                       points[other]))
            moved = None
            if need >= 2 and len(order) >= 2:
                # Two partners at once: try the closest PAIRS near this atom (a
                # midpoint alone is not enough - when the pair is closer than
                # twice the minimum the bridging atom would sit inside it) and
                # take the first bridge point that is legal for every other
                # pair. Crowded structures need more than one candidate.
                near = order[:min(len(order), 8)]
                couples = sorted(((a, b) for a in near for b in near if a < b),
                                 key=lambda ab: _distance(points[ab[0]],
                                                          points[ab[1]]))
                for first, second in couples[:4]:
                    span = _distance(points[first], points[second])
                    reach = min(max_pair(symbol, species[first], cfg),
                                max_pair(symbol, species[second], cfg))
                    floor = max(min_pair(symbol, species[first], cfg),
                                min_pair(symbol, species[second], cfg))
                    radius = min(0.95 * reach,
                                 max(floor * 1.02, span / 2.0 + 0.05))
                    candidate = _bridge_point(points[first], points[second],
                                              radius, dim)
                    if candidate is not None and _legal(candidate, points,
                                                        species, symbol, cfg,
                                                        index):
                        moved = candidate
                        break
            if moved is None:
                host = order[0]
                reach = max_pair(symbol, species[host], cfg)
                target = 0.95 * reach
                for attempt in range(8):
                    direction = [points[index][axis] - points[host][axis]
                                 for axis in range(dim)]
                    norm = math.sqrt(sum(component * component
                                         for component in direction))
                    if attempt or norm < 1e-9:
                        direction = list(_unit_vector(dim,
                                                      random.Random(index * 97 + attempt)))
                        norm = 1.0
                    candidate = [points[host][axis]
                                 + target * direction[axis] / norm
                                 for axis in range(dim)]
                    if _legal(candidate, points, species, symbol, cfg, index):
                        moved = candidate
                        break
            if moved is not None:
                points[index] = moved
                changed = True
        if not changed:
            break
    return points


def generate_grown_cluster(n_atoms: int, dim: int, cfg: dict, seed: int,
                           species: list[str], max_attempts: int = 5) -> np.ndarray:
    """Deterministic growth; retries with seed+attempt, like the old generator."""
    last_error = None
    for attempt in range(max(1, max_attempts)):
        rng = random.Random(seed + attempt)
        try:
            points, _box = _grow_points(n_atoms, dim, cfg, species, rng)
            return points
        except RuntimeError as e:
            last_error = e
    raise RuntimeError(f"could not grow cluster n={n_atoms}, dim={dim}: {last_error}")


def generate_for_seed(seed: int, n_atoms: int, dim: int, cfg: dict) -> np.ndarray:
    """
    THE ONLY generation path: the master, the worker (through the issued seed)
    and block verification all use it. Geometry is only a function of the seed
    and the system parameters: no templates and no external structures.

    GEOM_VERSION 6 samples instead of growing: atoms are scattered uniformly in
    the system's cube at or above the minimum distance, then a repair pass makes
    every atom bonded at least once (and oxygen at least twice), so the result
    is chemistry the model can learn from without being one minimum family.
    The cell is sized from the cluster's diameter by resolve_cell_size, so the
    wavefunction still decays at the edge.
    """
    seed = int(seed)
    # The diameter is only a fallback radius for elements outside the
    # catalogue, but a garbage value must still fail loudly: the block header
    # carries it, so "0.000" on one node would silently split the network.
    atom_diameter(cfg)
    species = assign_species(n_atoms, cfg, seed=seed)
    points = _scatter(int(n_atoms), int(dim), cfg, seed, species)
    points = _repair_neighbours(points, species, cfg)
    if int(dim) < 3:
        # The rest of the pipeline (CP2K input, cells) is written for three
        # coordinates: a flat system keeps z = 0, not a shorter row.
        points = [list(point) + [0.0] * (3 - int(dim)) for point in points]
    arr = np.asarray(points, dtype=np.float64)
    arr = arr - arr.mean(axis=0)
    return canonical_points(arr)


def species_counts(species) -> dict:
    """{symbol: count} of a species list, sorted: the draw's canonical formula."""
    counts: dict = {}
    for symbol in species or []:
        key = str(symbol)
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def draw_cfg(species) -> dict:
    """The only config a v31 draw sees: its own species and a fixed diameter.

    Composition, dimensionality and the fallback diameter used to come from
    config.json, so two nodes with different settings drew different
    structures and could not verify each other. The receipt carries its own
    species, and the rest is a rule.
    """
    return {"composition": species_counts(species),
            "atom_diameter": DRAW_DIAMETER_ANG}


def draw_from_species(seed: int, species, dim: int = 3) -> np.ndarray:
    """The structure of a species list under a seed (3D or a flat 2D draw).

    `dim` is a sampling mode, not another structure space: a 2D draw keeps
    z = 0, and every verifier of the same template gets the same coordinates.
    """
    species = [str(s) for s in (species or [])]
    if not species:
        raise ValueError("draw: no atoms")
    return generate_for_seed(int(seed), len(species), int(dim), draw_cfg(species))






def expected_template_geometry(template: dict) -> tuple[list[str], np.ndarray]:
    """(species, coordinates) a v30.1 template must draw.

    The species order comes from the same deterministic shuffle the sampler
    uses, so a verifier does not need the worker's species list: it recomputes
    it from the template's composition and seed.
    """
    composition = {str(k): int(v) for k, v in
                   (template.get("composition") or {}).items()}
    cfg = {"composition": dict(sorted(composition.items())),
           "atom_diameter": DRAW_DIAMETER_ANG}
    seed = template_seed(template)
    species = assign_species(int(template["n_atoms"]), cfg, seed=seed)
    points = generate_for_seed(seed, int(template["n_atoms"]),
                               int(template["dim"]), cfg)
    return species, points


def template_geometry_problems(template: dict, geometry, species,
                               *, tol: float = DRAW_TOL_ANG) -> list:
    """Is this result the draw of its own template, with the right species?

    Cheap (milliseconds, no CP2K, no chain, no config): it is the rule that
    stops a worker from hand-picking a structure or changing the payout after
    the fact - the payout and the base are inside the template hash.
    """
    from ..core import reasons as rc

    problems = list(template_shape_problems(template))
    if problems:
        return problems
    try:
        want_species, want_points = expected_template_geometry(template)
        got_species = [str(s) for s in (species or [])]
        if got_species != want_species:
            return [rc.problem(
                rc.DFT_SPECIES,
                "template: species do not match the template composition")]
        got = list(geometry or [])
        if len(got) != len(want_points):
            return [rc.problem(
                rc.BLOCK_GEOMETRY,
                f"template: geometry has {len(got)} atoms, expected "
                f"{len(want_points)}")]
        worst = 0.0
        for got_point, want_point in zip(got, want_points):
            try:
                point_ok = len(got_point) == len(want_point)
            except TypeError:
                point_ok = False
            if not point_ok:
                return [rc.problem(
                    rc.BLOCK_GEOMETRY,
                    "template: every coordinate must be 3 numbers")]
            for got_value, want_value in zip(got_point, want_point):
                try:
                    gv = float(got_value)
                    wv = float(want_value)
                except (TypeError, ValueError, OverflowError):
                    return [rc.problem(
                        rc.BLOCK_GEOMETRY,
                        "template: coordinate is not a number")]
                if not (math.isfinite(gv) and math.isfinite(wv)):
                    return [rc.problem(
                        rc.BLOCK_GEOMETRY,
                        "template: non-finite coordinate")]
                delta = abs(gv - wv)
                if not math.isfinite(delta):
                    return [rc.problem(
                        rc.BLOCK_GEOMETRY,
                        "template: non-finite coordinate")]
                worst = max(worst, delta)
        if not math.isfinite(worst) or worst > float(tol):
            return [rc.problem(
                rc.BLOCK_GEOMETRY,
                f"template: the geometry is not its draw (off by {worst:.3g} A)")]
    except (TypeError, ValueError, KeyError, OverflowError, RuntimeError) as e:
        return [rc.problem(rc.BLOCK_GEOMETRY,
                           f"template: the structure cannot be drawn: {e}")]
    return []


def _draw_cfg_from_header(header: dict) -> dict:
    """Draw config of a header: its own composition, the fixed diameter."""
    comp = header.get("composition")
    if not isinstance(comp, dict) or not comp:
        comp = {str(header.get("system") or "X"): 1}
    comp = {str(k): int(v) for k, v in sorted(comp.items())}
    return {"composition": comp, "atom_diameter": DRAW_DIAMETER_ANG}


def expected_header_species(header: dict) -> list[str]:
    """Species of a v30.1 block: the template seed's deterministic shuffle."""
    return assign_species(int(header["n_atoms"]), _draw_cfg_from_header(header),
                          seed=template_seed_from_hash(str(header["template_hash"])))


def expected_header_geometry(header: dict) -> np.ndarray:
    """Coordinates a v30.1 block must have: the draw of its template hash.

    The template's fields are header fields (`system`, `composition`, `dim`,
    `n_atoms`, `nonce`, `base`, `worker_address`) and the hash binds them, so a
    verifier recomputes the structure without an extra zip member.
    """
    return generate_for_seed(
        template_seed_from_hash(str(header["template_hash"])),
        int(header["n_atoms"]), int(header["dim"]),
        _draw_cfg_from_header(header))


def draw_diameter(points) -> float:
    """The cluster diameter of a draw: 2 * the farthest atom from the centroid.

    In v30.1 the header's `atom_diameter` is not a generation setting (the draw
    uses DRAW_DIAMETER_ANG and covalent radii); it is a label derived from the
    structure, so it cannot be used to draw another cluster.
    """
    arr = np.asarray(points, dtype=np.float64)
    if arr.size == 0:
        return consensus.MIN_DIAMETER_ANG
    centered = arr - arr.mean(axis=0)
    return consensus.canonical_diameter(
        2.0 * float(np.linalg.norm(centered, axis=1).max()))


def geometry_for_header(header: dict) -> np.ndarray:
    """The geometry a block must have: the draw of its template."""
    return expected_header_geometry(header)


def species_for_header(header: dict) -> list[str]:
    """Atom species of a block: from the template seed."""
    return expected_header_species(header)


def check_coords(coords, n_atoms: int, min_distance: float) -> tuple[bool, str]:
    """Cheap geometry checks: shape, finiteness, no stuck atoms.

    Blockwise distance minimum: an N x N x 3 matrix for n=10^4 is gigabytes,
    while only the minimum is needed (memory O(block^2), time O(N^2)).
    """
    try:
        arr = np.asarray(coords, dtype=float)
    except (TypeError, ValueError, OverflowError):
        return False, "non-numeric coordinates"
    if arr.ndim != 2 or arr.shape[1] != 3:
        return False, f"geometry shape {arr.shape}"
    if arr.shape[0] != int(n_atoms):
        return False, f"atom count {arr.shape[0]} != {n_atoms}"
    if not np.isfinite(arr).all():
        return False, "non-finite coordinates"
    if int(n_atoms) >= 2:
        step = 512
        d_min = float("inf")
        for i0 in range(0, int(n_atoms), step):
            a = arr[i0:i0 + step]
            for j0 in range(i0, int(n_atoms), step):
                b = arr[j0:j0 + step]
                d = np.linalg.norm(a[:, None, :] - b[None, :, :], axis=-1)
                if i0 == j0:
                    np.fill_diagonal(d, np.inf)
                m = float(d.min()) if d.size else float("inf")
                if m < d_min:
                    d_min = m
        if d_min < float(min_distance):
            return False, (f"atoms too close: d_min={d_min:.4f} < "
                           f"{min_distance} Å")
    return True, ""
