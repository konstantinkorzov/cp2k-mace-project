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

Chemistry (`protocol/chemistry.py`): an elemental metal cluster is drawn
metallically (all pairs allowed, one partner needed); a compound gets integer
oxidation states from its formula, bonds are allowed only between opposite
charges (no O-O in an oxide, no Na-Na in NaCl) and every atom needs at least
`min(|oxidation|, allowed partners)` bonds (oxygen is divalent whenever two
cations exist).  Compounds are built by valence-aware growth (an atom is
placed around allowed partners at the best legal position) and then repaired;
metallic/elemental draws keep the original prototype path byte-for-byte.
A composition/size/dimension with no chemically valid draw (for example
Al2O3 at n=5 in 2D: three bridging O cannot fit the two-Al lens without O-O
contacts) is refused by `can_draw`, and the master's dim policy falls back to
3D for v8 instead of issuing a template no worker could draw.
"""

from __future__ import annotations

import math
import random

import numpy as np

from . import chemistry, consensus
from . import geometry_v301 as base

# Geometry version carried by the block header once this draw is dispatched.
GEOM_VERSION = consensus.GEOM_VERSION_V8
DRAW_DIAMETER_ANG = base.DRAW_DIAMETER_ANG
DRAW_TOL_ANG = base.DRAW_TOL_ANG

# Radius of the draw domain: R = factor * reference_bond * n^(1/dim).
# For Cu (bond ~2.64 A) and n=2..5 this gives diameter <= ~5-7 A and cells
# ~12-15 A with the network padding of 5 A per side (v32; 4 A in v31).
COMPACT_3D = 0.70
COMPACT_2D = 0.62
COMPACT_1D = 0.62
# Compounds pack less densely inside their domain than metallic draws
# (ionic/valent partners cannot touch same-charge atoms); the domain is
# scaled up, never the cell padding (resolve_cell_size is unchanged).
COMPOUND_SCALE = 1.15
# Anisotropy of the ellipsoid/ellipse axes: one axis is the bounding radius,
# the others are stretched between ASPECT_MIN and 1.0 for shape diversity.
ASPECT_MIN = 0.65
ASPECT_MAX = 1.0
SCATTER_TRIES = 256
REPAIR_PASSES = 5
MAX_ATTEMPTS = 12
# Compounds have valence constraints and non-bonded clash limits, so they
# get more repair passes and placement attempts (metal draws keep the
# prototype's exact path and bounds).
COMPOUND_REPAIR_PASSES = 14
COMPOUND_MAX_ATTEMPTS = 128
COMPOUND_GROW_TRIES = 240
# v32 (2026-12-20): a homonuclear trimer must not be near-symmetric. The
# v7 sampler jitters a homonuclear trimer's bonds (>= 3% between every two
# sides) so the doubly degenerate open-shell level of an equilateral
# triangle never appears (geometry_v301.py: live Cu3 crawl). The v8 random
# scatter had no such rule: ~1-3% of Cu/Fe/Au trimers came out
# near-equilateral (bond spread < 0.1 A) and a live 2D Fe3 draw
# (2.64/2.65/2.69 A, mult 13) did not converge in OT. Such a draw is
# simply redrawn with the next attempt seed; other sizes and all
# compounds keep their draws byte-for-byte.
TRIMER_SPLIT_MIN = 0.03
TRIMER_ATTEMPTS = 48
# Chemical bond cutoff, as in geometry_v301 (1.2 * covalent-radii sum).
BOND_CUTOFF = base.BOND_CUTOFF
# Compounds may use a slightly stretched bond (up to 1.30 x covalent sum)
# when a planar or crowded valence network needs it; metal draws keep the
# prototype's 1.20 cutoff.
COMPOUND_BOND_CUTOFF = 1.30
# Keep a tiny margin from min_pair while placing/repairing so that the final
# canonical truncation to 1e-3 A cannot put a pair below its minimum.
CANON_MARGIN = 0.01
# Minimum distance of a pair that must NOT bond (same-charge ions, O-O in
# an oxide): a fraction of the van der Waals sum, like the grown sampler's
# clash factor.  Only compounds use it; metallic/elemental draws keep the
# prototype's vdW-free behaviour.
FORBIDDEN_CLASH_FACTOR = 0.70


def domain_radius(n_atoms: int, dim: int, cfg: dict,
                  species: list[str], chem=None) -> float:
    """Radius of the compact generation domain (A)."""
    chem = chem if chem is not None else chemistry.SystemChemistry(species)
    raw = [a for a in base.composition(cfg)]
    symbols = sorted(set(raw) | set(chem.counts)) or raw
    pairs = chem.reference_pairs()
    if not pairs:
        pairs = [(a, b) for a in symbols for b in symbols
                 if chem.bond_allowed(a, b)]
    if not pairs:
        pairs = [(a, b) for a in symbols for b in symbols]
    reference = max(base.pair_length(a, b, cfg) for a, b in pairs)
    n = max(1, int(n_atoms))
    if int(dim) == 2:
        radius = COMPACT_2D * reference * math.sqrt(n)
    elif int(dim) == 1:
        radius = COMPACT_1D * reference * n
    else:
        radius = COMPACT_3D * reference * (n ** (1.0 / 3.0))
    if not chem.metallic:
        radius *= COMPOUND_SCALE
    return radius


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


def _bond_cutoff(symbol_a: str, symbol_b: str, cfg: dict, chem=None) -> float:
    """Longest distance that counts as a chemical bond for this pair."""
    factor = (COMPOUND_BOND_CUTOFF
              if chem is not None and not chem.metallic else BOND_CUTOFF)
    return factor * base.pair_length(symbol_a, symbol_b, cfg)


def _pair_min(symbol_a: str, symbol_b: str, cfg: dict, chem=None) -> float:
    """Closest legal distance of a pair: bond minimum or non-bonded clash."""
    base_min = base.min_pair(symbol_a, symbol_b, cfg)
    if chem is None or chem.metallic or chem.bond_allowed(symbol_a, symbol_b):
        return base_min + CANON_MARGIN
    clash = FORBIDDEN_CLASH_FACTOR * (
        base._vdw_radius(symbol_a, cfg) + base._vdw_radius(symbol_b, cfg))
    return max(base_min, clash) + CANON_MARGIN


def _legal(candidate, points, species, symbol: str, cfg: dict,
           index: int, chem=None) -> bool:
    """No pair too close, with the canonicalization margin."""
    return all(_distance(candidate, other_point) >= _pair_min(
        symbol, species[other], cfg, chem)
        for other, other_point in enumerate(points) if other != index)


def _required_neighbours(symbol: str, chem=None) -> int:
    if chem is None:
        return base._required_neighbours(symbol)
    return chem.required(symbol)


def _nearby(points, species, cfg, index: int, chem=None) -> list[int]:
    symbol = species[index]
    if chem is None or chem.metallic:
        return [other for other, point in enumerate(points)
                if other != index
                and _distance(points[index], point)
                <= _max_pair(symbol, species[other], cfg)]
    return [other for other, point in enumerate(points)
            if other != index
            and chem.bond_allowed(symbol, species[other])
            and _distance(points[index], point)
            <= _bond_cutoff(symbol, species[other], cfg, chem)]


def _scatter(species: list[str], dim: int, cfg: dict, seed: int,
             radius: float, axes: list[float], chem=None) -> list[list[float]]:
    """Uniform points in the ellipsoid, never closer than the pair minimum."""
    rng = random.Random(int(seed) ^ 0x8C0A9E)
    points: list[list[float]] = []
    for index, symbol in enumerate(species):
        placed = False
        for _ in range(SCATTER_TRIES):
            point = _sample_point(dim, radius, axes, rng)
            if all(_distance(point, points[other]) >= _pair_min(
                    symbol, species[other], cfg, chem)
                   for other in range(len(points))):
                points.append(point)
                placed = True
                break
        if not placed:
            raise RuntimeError(
                f"compact scatter could not place atom {index + 1}/"
                f"{len(species)} in R={radius:.2f} A")
    return points


def _bridge_point_random(pa, pb, radius: float, dim: int,
                         rng: random.Random):
    """A random point at `radius` from both pa and pb (2D/3D).

    Unlike the single deterministic perpendicular used by the metallic
    prototype, this samples the circle/axis (3D) or the two sides (2D), so
    several bridging atoms do not all land on the same spot.
    """
    axis = [float(pb[i]) - float(pa[i]) for i in range(dim)]
    span = math.sqrt(sum(c * c for c in axis))
    if span < 1e-9 or span / 2.0 > radius + 1e-12:
        return None
    unit = [c / span for c in axis]
    # a basis vector not parallel to unit
    if dim == 1:
        return [0.5 * (float(pa[0]) + float(pb[0]))]
    if dim == 2:
        perp = [-unit[1], unit[0]]
        sign = 1.0 if rng.random() < 0.5 else -1.0
    else:
        basis = [1.0, 0.0, 0.0] if abs(unit[0]) < 0.9 else [0.0, 1.0, 0.0]
        dot = sum(unit[i] * basis[i] for i in range(3))
        v1 = [basis[i] - dot * unit[i] for i in range(3)]
        n1 = math.sqrt(sum(c * c for c in v1))
        v1 = [c / n1 for c in v1]
        v2 = [unit[1] * v1[2] - unit[2] * v1[1],
              unit[2] * v1[0] - unit[0] * v1[2],
              unit[0] * v1[1] - unit[1] * v1[0]]
        angle = rng.uniform(0.0, 2.0 * math.pi)
        perp = [math.cos(angle) * v1[i] + math.sin(angle) * v2[i]
                for i in range(3)]
        sign = 1.0
    h = math.sqrt(max(0.0, radius * radius - (span / 2.0) ** 2))
    mid = [0.5 * (float(pa[i]) + float(pb[i])) for i in range(dim)]
    return [mid[i] + sign * h * perp[i] for i in range(dim)]


def _repair_neighbours(points: list[list[float]], species: list[str],
                       cfg: dict, dim: int, radius: float,
                       axes: list[float], seed: int, chem=None) -> list[list[float]]:
    """Give every atom the partners its element needs, staying in the domain."""
    rng = random.Random(int(seed) ^ 0x5E7A1)
    compound = chem is not None and not chem.metallic
    passes = COMPOUND_REPAIR_PASSES if compound else REPAIR_PASSES
    for _ in range(passes):
        changed = False
        for index in range(len(points)):
            symbol = species[index]
            need = _required_neighbours(symbol, chem)
            if len(_nearby(points, species, cfg, index, chem)) >= need:
                continue
            if compound:
                others = [other for other in range(len(points))
                          if other != index
                          and chem.bond_allowed(symbol, species[other])]
            else:
                others = [other for other in range(len(points))
                          if other != index]
            order = sorted(others,
                           key=lambda other: _distance(points[index],
                                                       points[other]))
            moved = None
            if need >= 2 and len(order) >= 2:
                near = order[:min(len(order), 8)]
                couples = sorted(((a, b) for a in near for b in near if a < b),
                                 key=lambda ab: _distance(points[ab[0]],
                                                          points[ab[1]]))
                couple_limit = 8 if compound else 4
                for first, second in couples[:couple_limit]:
                    span = _distance(points[first], points[second])
                    if compound:
                        reach = min(
                            _bond_cutoff(symbol, species[first], cfg, chem),
                            _bond_cutoff(symbol, species[second], cfg, chem))
                        floor = max(
                            _pair_min(symbol, species[first], cfg, chem),
                            _pair_min(symbol, species[second], cfg, chem))
                    else:
                        reach = min(_max_pair(symbol, species[first], cfg),
                                    _max_pair(symbol, species[second], cfg))
                        floor = max(_min_pair(symbol, species[first], cfg),
                                    _min_pair(symbol, species[second], cfg))
                    lo_r = max(floor * 1.02, span / 2.0 + 1e-3)
                    hi_r = 0.95 * reach
                    if lo_r > hi_r:
                        continue
                    bridge_radius = min(hi_r, max(lo_r, span / 2.0 + 0.05))
                    if compound:
                        # random points on the bridge circle/axis, varied bond
                        # lengths in [lo_r, hi_r] so several bridges coexist
                        tries = 24
                        for _t in range(tries):
                            rad = (bridge_radius if _t < tries // 2
                                   else rng.uniform(lo_r, hi_r))
                            candidate = _bridge_point_random(
                                points[first], points[second], rad, dim, rng)
                            if (candidate is not None
                                    and _inside(candidate, radius, axes, dim)
                                    and _legal(candidate, points, species,
                                               symbol, cfg, index, chem)):
                                moved = candidate
                                break
                    else:
                        candidate = base._bridge_point(
                            points[first], points[second], bridge_radius, dim)
                        if (candidate is not None
                                and _inside(candidate, radius, axes, dim)
                                and _legal(candidate, points, species, symbol,
                                           cfg, index, chem)):
                            moved = candidate
                    if moved is not None:
                        break
            if moved is None and compound and need >= 3 and len(order) >= need:
                # a high-valence atom near the centroid of its closest hosts
                hosts = order[:min(len(order), max(need, 4))]
                for _t in range(48):
                    if _t == 0:
                        candidate = [sum(points[h][ax] for h in hosts)
                                     / len(hosts) for ax in range(dim)]
                    else:
                        base_host = hosts[rng.randrange(len(hosts))]
                        dist = rng.uniform(
                            0.4 * _pair_min(symbol, species[base_host], cfg, chem),
                            0.95 * _bond_cutoff(symbol, species[base_host], cfg, chem))
                        direction = base._unit_vector(dim, rng)
                        candidate = [points[base_host][ax]
                                     + dist * direction[ax]
                                     for ax in range(dim)]
                    if (not _inside(candidate, radius, axes, dim)
                            or not _legal(candidate, points, species, symbol,
                                          cfg, index, chem)):
                        continue
                    count = sum(
                        1 for other in others
                        if _distance(candidate, points[other])
                        <= _bond_cutoff(symbol, species[other], cfg, chem))
                    if count >= need:
                        moved = candidate
                        break
            if moved is None and order:
                host = order[0]
                if compound:
                    reach = _bond_cutoff(symbol, species[host], cfg, chem)
                    factors = (0.96, 0.85, 0.74)
                    attempt_limit = 48
                else:
                    reach = _max_pair(symbol, species[host], cfg)
                    factors = (0.95, 0.75, 0.55)
                    attempt_limit = 24
                for target_factor in factors:
                    target = max(_pair_min(symbol, species[host], cfg, chem),
                                 target_factor * reach)
                    for _attempt in range(attempt_limit):
                        direction = base._unit_vector(dim, rng)
                        candidate = [points[host][axis]
                                     + target * direction[axis]
                                     for axis in range(dim)]
                        if (_inside(candidate, radius, axes, dim)
                                and _legal(candidate, points, species, symbol,
                                           cfg, index, chem)):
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


def _bond_edge(symbol_a: str, symbol_b: str, cfg: dict, distance: float,
               chem=None) -> bool:
    """Chemically bonded: allowed pair within BOND_CUTOFF * covalent sum."""
    if chem is not None and not chem.bond_allowed(symbol_a, symbol_b):
        return False
    return distance <= _bond_cutoff(symbol_a, symbol_b, cfg, chem)


def _components(points, species, cfg, chem=None) -> list[list[int]]:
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
                              _distance(points[cur], points[other]), chem):
                    seen[other] = True
                    stack.append(other)
        comps.append(sorted(comp))
    return comps


def _connect(points: list[list[float]], species: list[str], cfg: dict,
             dim: int, radius: float, axes: list[float],
             seed: int, chem=None) -> bool:
    """Merge disconnected components by moving one atom of the smaller side."""
    rng = random.Random(int(seed) ^ 0xC0FFEE)
    for _ in range(REPAIR_PASSES * 2):
        comps = sorted(_components(points, species, cfg, chem),
                       key=lambda comp: (-len(comp), comp[0]))
        if len(comps) <= 1:
            return True
        main = comps[0]
        moved = False
        for comp in comps[1:]:
            best = None
            for i in comp:
                for j in main:
                    if (chem is not None and not chem.metallic
                            and not chem.bond_allowed(species[i],
                                                      species[j])):
                        continue
                    d = _distance(points[i], points[j])
                    if best is None or d < best[0]:
                        best = (d, i, j)
            if best is None:
                continue
            _d, i, j = best
            sym_i, sym_j = species[i], species[j]
            lo = _pair_min(sym_i, sym_j, cfg, chem) * 1.02
            hi = _bond_cutoff(sym_i, sym_j, cfg, chem) * 0.95
            target = min(hi, max(lo, 0.5 * (lo + hi)))
            for _attempt in range(96):
                direction = base._unit_vector(dim, rng)
                candidate = [points[j][axis] + target * direction[axis]
                             for axis in range(dim)]
                if (_inside(candidate, radius, axes, dim)
                        and _legal(candidate, points, species, sym_i, cfg, i,
                                   chem)):
                    points[i] = candidate
                    moved = True
                    break
            if moved:
                break
        if not moved:
            return False
    return len(_components(points, species, cfg, chem)) <= 1


def _valid_draw(points, species, cfg, dim: int, radius: float,
                axes: list[float], chem=None) -> bool:
    """All atoms inside, no pair too close, each atom needed, one component."""
    if any(not _inside(p, radius, axes, dim) for p in points):
        return False
    for i in range(len(points)):
        if len(_nearby(points, species, cfg, i, chem)) < _required_neighbours(
                species[i], chem):
            return False
        for j in range(i + 1, len(points)):
            if _distance(points[i], points[j]) < _pair_min(
                    species[i], species[j], cfg, chem):
                return False
    return len(_components(points, species, cfg, chem)) <= 1


def _homonuclear_trimer_symmetric(points) -> bool:
    """True when two sides of a homonuclear trimer are within 3 %."""
    d = sorted(_distance(points[i], points[j])
               for i, j in ((0, 1), (0, 2), (1, 2)))
    if d[0] <= 1e-9:
        return True
    return ((d[1] - d[0]) < TRIMER_SPLIT_MIN * d[1]
            or (d[2] - d[1]) < TRIMER_SPLIT_MIN * d[2])


def _grow_compound(species: list[str], dim: int, cfg: dict, seed: int,
                    radius: float, axes: list[float], chem):
    """Valence-aware growth: add atoms bonded to the cluster already built.

    The metallic sampler is a random scatter; for a compound that leaves too
    many isolated ions, and local repair cannot assemble a coordinated
    network.  Growth places one atom at a time around allowed partners,
    choosing the legal candidate with the most chemical bonds (up to its
    required coordination), so a stoichiometric formula reaches its valences
    naturally.  Returns positions or None when this attempt got stuck.
    """
    rng = random.Random(int(seed) ^ 0x9E37)
    n = len(species)
    points: list = [None] * n
    placed: list[int] = []
    remaining = list(range(n))
    first = remaining.pop(rng.randrange(len(remaining)))
    points[first] = _sample_point(dim, radius * 0.45, axes, rng)
    placed.append(first)
    while remaining:
        deficits: dict[int, int] = {}
        for i in placed:
            sym = species[i]
            deg = sum(
                1 for j in placed if j != i
                and chem.bond_allowed(sym, species[j])
                and _distance(points[i], points[j])
                <= _bond_cutoff(sym, species[j], cfg, chem))
            deficits[i] = max(0, chem.required(sym) - deg)
        eligible = []
        for idx in remaining:
            sym = species[idx]
            if any(chem.bond_allowed(sym, species[i]) for i in placed):
                score = (sum(deficits[i] for i in placed
                             if chem.bond_allowed(sym, species[i]))
                         + chem.required(sym))
                eligible.append((score, idx))
        if not eligible:
            return None
        max_score = max(score for score, _ in eligible)
        pool = [idx for score, idx in eligible if score == max_score]
        idx = pool[rng.randrange(len(pool))]
        sym = species[idx]
        need = chem.required(sym)
        allowed_hosts = [i for i in placed if chem.bond_allowed(sym, species[i])]
        if not allowed_hosts:
            return None
        hosts = sorted(allowed_hosts, key=lambda i: -deficits.get(i, 0))
        best = None
        best_cnt = -1
        for _ in range(COMPOUND_GROW_TRIES):
            if rng.random() < 0.72 or len(hosts) < 2:
                h = hosts[rng.randrange(min(len(hosts), 4))]
                lo = _pair_min(sym, species[h], cfg, chem) * 1.02
                hi = _bond_cutoff(sym, species[h], cfg, chem) * 0.97
                if lo > hi:
                    continue
                rad = rng.uniform(lo, hi)
                direction = base._unit_vector(dim, rng)
                cand = [points[h][axis] + rad * direction[axis]
                        for axis in range(dim)]
            else:
                a, b = rng.sample(hosts, 2)
                span = _distance(points[a], points[b])
                lo = max(_pair_min(sym, species[a], cfg, chem) * 1.02,
                         _pair_min(sym, species[b], cfg, chem) * 1.02,
                         span / 2.0 + 1e-3)
                hi = min(_bond_cutoff(sym, species[a], cfg, chem) * 0.97,
                         _bond_cutoff(sym, species[b], cfg, chem) * 0.97)
                if lo > hi:
                    continue
                rad = rng.uniform(lo, hi)
                cand = _bridge_point_random(points[a], points[b], rad, dim, rng)
                if cand is None:
                    continue
            if not _inside(cand, radius, axes, dim):
                continue
            if any(p is not None
                   and _distance(cand, p) < _pair_min(sym, species[o], cfg, chem)
                   for o, p in enumerate(points) if o != idx):
                continue
            cnt = sum(
                1 for o, p in enumerate(points)
                if p is not None and o != idx
                and chem.bond_allowed(sym, species[o])
                and _distance(cand, p)
                <= _bond_cutoff(sym, species[o], cfg, chem))
            if cnt > best_cnt:
                best_cnt = cnt
                best = cand
            if cnt >= need:
                break
        if best is None or best_cnt < 1:
            return None
        points[idx] = best
        placed.append(idx)
        remaining.remove(idx)
    return points


_DRAW_FEASIBLE_CACHE: dict[tuple, bool] = {}


def can_draw(n_atoms: int, dim: int, cfg: dict,
             probes: tuple = (0, 1, 2)) -> bool:
    """Deterministic probe: can this composition/size/dim be drawn at all?

    Used by the master's dim policy: a composition such as Al2O3 at n=5 has
    no chemically valid flat draw (O must bridge both Al, which cannot fit in
    a 2D lens without O-O contacts), so the master falls back to 3D instead of
    issuing a template every worker would fail to draw.  The result is cached
    per composition/size/dim; a composition is accepted only when all probe
    seeds draw, so a fragile dim is never offered.
    """
    comp = tuple(sorted(base.composition(cfg).items()))
    try:
        diameter = base.atom_diameter(cfg)
    except ValueError:
        return False
    key = (int(n_atoms), int(dim), comp, diameter)
    cached = _DRAW_FEASIBLE_CACHE.get(key)
    if cached is not None:
        return cached
    ok = True
    for probe in probes:
        seed = (0x9E3779B1 * (int(probe) + 1) + int(n_atoms) * 7919
                + int(dim) * 104729)
        try:
            generate_for_seed(seed, int(n_atoms), int(dim), cfg)
        except Exception:  # noqa: BLE001 - a verdict, not a crash
            ok = False
            break
    if len(_DRAW_FEASIBLE_CACHE) < 4096:
        _DRAW_FEASIBLE_CACHE[key] = ok
    return ok


def generate_for_seed(seed: int, n_atoms: int, dim: int, cfg: dict) -> np.ndarray:
    """The compact draw of `(seed, n_atoms, dim, composition)`."""
    seed = int(seed)
    n_atoms = int(n_atoms)
    dim = int(dim)
    if dim not in (1, 2, 3):
        raise ValueError("dim must be 1, 2 or 3")
    base.atom_diameter(cfg)
    species = base.assign_species(n_atoms, cfg, seed=seed)
    chem = chemistry.SystemChemistry(species)
    last_error = None

    def finish(points):
        if dim < 3:
            points = [list(point) + [0.0] * (3 - dim) for point in points]
        arr = np.asarray(points, dtype=np.float64)
        arr = arr - arr.mean(axis=0)
        return base.canonical_points(arr)

    if chem.metallic:
        # Metallic/elemental draws: the prototype path, byte-for-byte.
        homonuclear_trimer = (len(species) == 3
                              and len(set(species)) == 1)
        attempts = TRIMER_ATTEMPTS if homonuclear_trimer else MAX_ATTEMPTS
        for attempt in range(attempts):
            radius = domain_radius(n_atoms, dim, cfg, species, chem)
            rng = random.Random(seed ^ (attempt * 0x9E3779B1))
            axes = _aspect_axes(dim, rng)
            try:
                points = _scatter(species, dim, cfg, seed + attempt * 7919,
                                  radius, axes, chem)
            except RuntimeError as e:
                last_error = e
                continue
            points = _repair_neighbours(points, species, cfg, dim, radius, axes,
                                        seed + attempt * 7919, chem)
            if not _connect(points, species, cfg, dim, radius, axes,
                            seed + attempt * 7919, chem):
                last_error = RuntimeError("could not connect the cluster")
                continue
            if not _valid_draw(points, species, cfg, dim, radius, axes, chem):
                last_error = RuntimeError("draw failed its own validity check")
                continue
            if homonuclear_trimer and _homonuclear_trimer_symmetric(points):
                last_error = RuntimeError(
                    "homonuclear trimer is near-symmetric")
                continue
            return finish(points)
        raise RuntimeError(
            f"could not draw compact cluster n={n_atoms}, dim={dim}: {last_error}")

    for attempt in range(COMPOUND_MAX_ATTEMPTS):
        radius = domain_radius(n_atoms, dim, cfg, species, chem)
        rng = random.Random(seed ^ (attempt * 0x9E3779B1))
        axes = _aspect_axes(dim, rng)
        for strategy in ("grow", "scatter"):
            try:
                if strategy == "grow":
                    points = _grow_compound(
                        species, dim, cfg, seed + attempt * 7919,
                        radius, axes, chem)
                    if points is None:
                        last_error = RuntimeError(
                            "growth could not place every atom")
                        continue
                else:
                    points = _scatter(
                        species, dim, cfg, seed + attempt * 7919,
                        radius, axes, chem)
            except RuntimeError as e:
                last_error = e
                continue
            points = _repair_neighbours(points, species, cfg, dim, radius, axes,
                                        seed + attempt * 7919, chem)
            if not _connect(points, species, cfg, dim, radius, axes,
                            seed + attempt * 7919, chem):
                last_error = RuntimeError("could not connect the cluster")
                continue
            if not _valid_draw(points, species, cfg, dim, radius, axes, chem):
                last_error = RuntimeError("draw failed its own validity check")
                continue
            return finish(points)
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
