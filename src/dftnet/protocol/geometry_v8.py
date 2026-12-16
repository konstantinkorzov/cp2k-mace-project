#!/usr/bin/env python3
"""Compact v30.1 sampler (GEOM_VERSION 8).

The v30.1 sampler (geometry_v301) scatters atoms in a cube scaled by
`BOND_RANGE[1] * longest_bond * n^(1/3) * BOX_MARGIN * SCATTER_SPREAD`.
For Cu that gives cells 19-31 A at n=4-5: 4-5x the grid volume, memory and
time of the compact v30 grown clusters.  This module keeps the sampler's broad
coverage (2D and 3D shapes, compressed and stretched bonds, coordination) but
confines the draw to a compact ellipsoid: a ball in 3D or an ellipse in 2D of
radius `factor * reference_bond * n^(1/dim)`.  The CP2K cell is still derived
from the resulting cluster diameter by `resolve_cell_size` with the network
vacuum padding - the vacuum is NOT reduced.

The draw is deterministic in `(seed, n_atoms, dim, composition)`, so the
master, every worker and every verifier reproduce the same coordinates.
"""

from __future__ import annotations

import math
import random

import numpy as np

from . import consensus
from . import geometry_v301 as base

# Geometry version carried by the block header once this draw is dispatched.
GEOM_VERSION = consensus.GEOM_VERSION_V8
DRAW_DIAMETER_ANG = base.DRAW_DIAMETER_ANG
DRAW_TOL_ANG = base.DRAW_TOL_ANG

# Radius of the draw domain: R = factor * reference_bond * n^(1/dim).
# For Cu (bond ~2.64 A) and n=2..5 this gives diameter <= ~5-7 A and cells
# ~12-15 A with the network padding of 4 A per side.
COMPACT_3D = 0.70
COMPACT_2D = 0.62
COMPACT_1D = 0.62
# Anisotropy of the ellipsoid/ellipse axes: one axis is the bounding radius,
# the others are stretched between ASPECT_MIN and 1.0 for shape diversity.
ASPECT_MIN = 0.65
ASPECT_MAX = 1.0
SCATTER_TRIES = 256
REPAIR_PASSES = 5
MAX_ATTEMPTS = 12
# Chemical bond cutoff, as in geometry_v301 (1.2 * covalent-radii sum).
BOND_CUTOFF = base.BOND_CUTOFF
# Keep a tiny margin from min_pair while placing/repairing so that the final
# canonical truncation to 1e-3 A cannot put a pair below its minimum.
CANON_MARGIN = 0.01


def domain_radius(n_atoms: int, dim: int, cfg: dict,
                  species: list[str]) -> float:
    """Radius of the compact generation domain (A)."""
    symbols = sorted(set(str(s) for s in species)) or list(base.composition(cfg))
    reference = max(base.pair_length(a, b, cfg)
                    for a in symbols for b in symbols)
    n = max(1, int(n_atoms))
    if int(dim) == 2:
        return COMPACT_2D * reference * math.sqrt(n)
    if int(dim) == 1:
        return COMPACT_1D * reference * n
    return COMPACT_3D * reference * (n ** (1.0 / 3.0))


def _distance(a, b) -> float:
    """Euclidean distance between two points of the same dimension."""
    return math.sqrt(sum((float(x) - float(y)) ** 2 for x, y in zip(a, b)))


def _inside(point, radius: float, axes: list[float], dim: int) -> bool:
    """Is `point` inside the ellipsoid/ellipse of the draw domain?"""
    return sum((float(point[axis]) / (radius * axes[axis])) ** 2
               for axis in range(dim)) <= 1.0 + 1e-12


def _aspect_axes(dim: int, rng: random.Random) -> list[float]:
    """Axis ratios of the domain, max axis = radius, shuffled deterministically."""
    axes = [1.0] + [rng.uniform(ASPECT_MIN, ASPECT_MAX)
                    for _ in range(max(0, dim - 1))]
    rng.shuffle(axes)
    return axes


def _sample_point(dim: int, radius: float, axes: list[float],
                  rng: random.Random) -> list[float]:
    """A uniform point in the bounding box constrained to the ellipsoid."""
    for _ in range(512):
        point = [rng.uniform(-radius * axes[axis],
                             radius * axes[axis]) for axis in range(dim)]
        if _inside(point, radius, axes, dim):
            return point
    direction = base._unit_vector(dim, rng)
    scale = radius * (rng.random() ** (1.0 / max(1, dim)))
    return [scale * axes[axis] * direction[axis] for axis in range(dim)]


def _min_pair(symbol_a: str, symbol_b: str, cfg: dict) -> float:
    return base.min_pair(symbol_a, symbol_b, cfg) + CANON_MARGIN


def _max_pair(symbol_a: str, symbol_b: str, cfg: dict) -> float:
    return base.max_pair(symbol_a, symbol_b, cfg)


def _legal(candidate, points, species, symbol: str, cfg: dict,
           index: int) -> bool:
    """No pair too close, with the canonicalization margin."""
    return all(_distance(candidate, other_point) >= _min_pair(
        symbol, species[other], cfg)
        for other, other_point in enumerate(points) if other != index)


def _required_neighbours(symbol: str) -> int:
    return base._required_neighbours(symbol)


def _nearby(points, species, cfg, index: int) -> list[int]:
    symbol = species[index]
    return [other for other, point in enumerate(points)
            if other != index
            and _distance(points[index], point)
            <= _max_pair(symbol, species[other], cfg)]


def _scatter(species: list[str], dim: int, cfg: dict, seed: int,
             radius: float, axes: list[float]) -> list[list[float]]:
    """Uniform points in the ellipsoid, never closer than the pair minimum."""
    rng = random.Random(int(seed) ^ 0x8C0A9E)
    points: list[list[float]] = []
    for index, symbol in enumerate(species):
        placed = False
        for _ in range(SCATTER_TRIES):
            point = _sample_point(dim, radius, axes, rng)
            if all(_distance(point, points[other]) >= _min_pair(
                    symbol, species[other], cfg)
                   for other in range(len(points))):
                points.append(point)
                placed = True
                break
        if not placed:
            raise RuntimeError(
                f"compact scatter could not place atom {index + 1}/"
                f"{len(species)} in R={radius:.2f} A")
    return points


def _repair_neighbours(points: list[list[float]], species: list[str],
                       cfg: dict, dim: int, radius: float,
                       axes: list[float], seed: int) -> list[list[float]]:
    """Give every atom the partners its element needs, staying in the domain."""
    rng = random.Random(int(seed) ^ 0x5E7A1)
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
                near = order[:min(len(order), 8)]
                couples = sorted(((a, b) for a in near for b in near if a < b),
                                 key=lambda ab: _distance(points[ab[0]],
                                                          points[ab[1]]))
                for first, second in couples[:4]:
                    span = _distance(points[first], points[second])
                    reach = min(_max_pair(symbol, species[first], cfg),
                                _max_pair(symbol, species[second], cfg))
                    floor = max(_min_pair(symbol, species[first], cfg),
                                _min_pair(symbol, species[second], cfg))
                    bridge_radius = min(0.95 * reach,
                                        max(floor * 1.02, span / 2.0 + 0.05))
                    candidate = base._bridge_point(points[first], points[second],
                                                   bridge_radius, dim)
                    if (candidate is not None
                            and _inside(candidate, radius, axes, dim)
                            and _legal(candidate, points, species, symbol, cfg,
                                       index)):
                        moved = candidate
                        break
            if moved is None and order:
                host = order[0]
                reach = _max_pair(symbol, species[host], cfg)
                for target_factor in (0.95, 0.75, 0.55):
                    target = max(_min_pair(symbol, species[host], cfg),
                                 target_factor * reach)
                    for _attempt in range(24):
                        direction = base._unit_vector(dim, rng)
                        candidate = [points[host][axis]
                                     + target * direction[axis]
                                     for axis in range(dim)]
                        if (_inside(candidate, radius, axes, dim)
                                and _legal(candidate, points, species, symbol,
                                           cfg, index)):
                            moved = candidate
                            break
                    if moved is not None:
                        break
            if moved is not None:
                points[index] = moved
                changed = True
        if not changed:
            break
    return points


def _bond_edge(symbol_a: str, symbol_b: str, cfg: dict, distance: float) -> bool:
    """Chemically bonded: within BOND_CUTOFF * covalent-radii sum."""
    return distance <= BOND_CUTOFF * base.pair_length(symbol_a, symbol_b, cfg)


def _components(points, species, cfg) -> list[list[int]]:
    seen = [False] * len(points)
    comps: list[list[int]] = []
    for start in range(len(points)):
        if seen[start]:
            continue
        stack = [start]
        seen[start] = True
        comp: list[int] = []
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for other in range(len(points)):
                if seen[other] or other == cur:
                    continue
                if _bond_edge(species[cur], species[other], cfg,
                              _distance(points[cur], points[other])):
                    seen[other] = True
                    stack.append(other)
        comps.append(sorted(comp))
    return comps


def _connect(points: list[list[float]], species: list[str], cfg: dict,
             dim: int, radius: float, axes: list[float],
             seed: int) -> bool:
    """Merge disconnected components by moving one atom of the smaller side."""
    rng = random.Random(int(seed) ^ 0xC0FFEE)
    for _ in range(REPAIR_PASSES * 2):
        comps = sorted(_components(points, species, cfg),
                       key=lambda comp: (-len(comp), comp[0]))
        if len(comps) <= 1:
            return True
        main = comps[0]
        moved = False
        for comp in comps[1:]:
            best = None
            for i in comp:
                for j in main:
                    d = _distance(points[i], points[j])
                    if best is None or d < best[0]:
                        best = (d, i, j)
            if best is None:
                continue
            _d, i, j = best
            sym_i, sym_j = species[i], species[j]
            lo = _min_pair(sym_i, sym_j, cfg) * 1.02
            hi = (BOND_CUTOFF * base.pair_length(sym_i, sym_j, cfg)
                  * 0.95)
            target = min(hi, max(lo, 0.5 * (lo + hi)))
            for _attempt in range(96):
                direction = base._unit_vector(dim, rng)
                candidate = [points[j][axis] + target * direction[axis]
                             for axis in range(dim)]
                if (_inside(candidate, radius, axes, dim)
                        and _legal(candidate, points, species, sym_i, cfg, i)):
                    points[i] = candidate
                    moved = True
                    break
            if moved:
                break
        if not moved:
            return False
    return len(_components(points, species, cfg)) <= 1


def _valid_draw(points, species, cfg, dim: int, radius: float,
                axes: list[float]) -> bool:
    """All atoms inside, no pair too close, each atom needed, one component."""
    if any(not _inside(p, radius, axes, dim) for p in points):
        return False
    for i in range(len(points)):
        if len(_nearby(points, species, cfg, i)) < _required_neighbours(
                species[i]):
            return False
        for j in range(i + 1, len(points)):
            if _distance(points[i], points[j]) < _min_pair(
                    species[i], species[j], cfg):
                return False
    return len(_components(points, species, cfg)) <= 1


def generate_for_seed(seed: int, n_atoms: int, dim: int, cfg: dict) -> np.ndarray:
    """The compact draw of `(seed, n_atoms, dim, composition)`."""
    seed = int(seed)
    n_atoms = int(n_atoms)
    dim = int(dim)
    if dim not in (1, 2, 3):
        raise ValueError("dim must be 1, 2 or 3")
    base.atom_diameter(cfg)
    species = base.assign_species(n_atoms, cfg, seed=seed)
    last_error = None
    for attempt in range(MAX_ATTEMPTS):
        radius = domain_radius(n_atoms, dim, cfg, species)
        rng = random.Random(seed ^ (attempt * 0x9E3779B1))
        axes = _aspect_axes(dim, rng)
        try:
            points = _scatter(species, dim, cfg, seed + attempt * 7919,
                              radius, axes)
        except RuntimeError as e:
            last_error = e
            continue
        points = _repair_neighbours(points, species, cfg, dim, radius, axes,
                                    seed + attempt * 7919)
        if not _connect(points, species, cfg, dim, radius, axes,
                        seed + attempt * 7919):
            last_error = RuntimeError("could not connect the cluster")
            continue
        if not _valid_draw(points, species, cfg, dim, radius, axes):
            last_error = RuntimeError("draw failed its own validity check")
            continue
        if dim < 3:
            points = [list(point) + [0.0] * (3 - dim) for point in points]
        arr = np.asarray(points, dtype=np.float64)
        arr = arr - arr.mean(axis=0)
        return base.canonical_points(arr)
    raise RuntimeError(
        f"could not draw compact cluster n={n_atoms}, dim={dim}: {last_error}")


def _draw_cfg(species: list[str]) -> dict:
    return base.draw_cfg(species)


def draw_from_species(seed: int, species, dim: int = 3) -> np.ndarray:
    """The compact structure of a species list under a seed (2D or 3D)."""
    species = [str(s) for s in (species or [])]
    if not species:
        raise ValueError("draw: no atoms")
    return generate_for_seed(int(seed), len(species), int(dim),
                             _draw_cfg(species))


def _template_cfg(template: dict) -> dict:
    return base._draw_cfg_from_header(template)


def expected_template_geometry(template: dict) -> tuple[list[str], np.ndarray]:
    """(species, coordinates) a v8 template must draw."""
    from .template import template_seed

    cfg = _template_cfg(template)
    seed = template_seed(template)
    species = base.assign_species(int(template["n_atoms"]), cfg, seed=seed)
    points = generate_for_seed(seed, int(template["n_atoms"]),
                               int(template["dim"]), cfg)
    return species, points


def template_geometry_problems(template: dict, geometry, species,
                               *, tol: float = DRAW_TOL_ANG) -> list:
    """Is this result the draw of its own template, with the right species?"""
    from ..core import reasons as rc
    from .template import template_shape_problems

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
            for got_value, want_value in zip(got_point, want_point):
                worst = max(worst, abs(float(got_value) - float(want_value)))
        if worst > float(tol):
            return [rc.problem(
                rc.BLOCK_GEOMETRY,
                f"template: the geometry is not its draw (off by {worst:.3g} A)")]
    except (TypeError, ValueError, KeyError) as e:
        return [rc.problem(rc.BLOCK_GEOMETRY,
                           f"template: the structure cannot be drawn: {e}")]
    return []


def expected_header_geometry(header: dict) -> np.ndarray:
    """Coordinates a v8 block must have: the draw of its template hash."""
    from .template import template_seed_from_hash

    return generate_for_seed(
        template_seed_from_hash(str(header["template_hash"])),
        int(header["n_atoms"]), int(header["dim"]),
        _template_cfg(header))


def expected_header_species(header: dict) -> list[str]:
    """Species of a v8 block: the template seed's deterministic shuffle."""
    from .template import template_seed_from_hash

    return base.assign_species(
        int(header["n_atoms"]), _template_cfg(header),
        seed=template_seed_from_hash(str(header["template_hash"])))


# Version-independent helpers shared with geometry_v301 (dispatcher facade).
draw_diameter = base.draw_diameter
check_coords = base.check_coords


def geometry_for_header(header: dict) -> np.ndarray:
    return expected_header_geometry(header)


def species_for_header(header: dict) -> list[str]:
    return expected_header_species(header)
