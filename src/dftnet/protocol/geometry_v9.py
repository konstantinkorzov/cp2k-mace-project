#!/usr/bin/env python3
"""Fragment-mode compact sampler (GEOM_VERSION 9).

The v8 compact sampler grows ONE covalent graph for the whole cluster. For a
molecular system with several formula units that is not the physical object:
(H2O)2 is two water molecules held by dispersion, not one H-O-H-H-O-H chain,
and the v8 chemistry rules cannot connect it (O-O and H-H are forbidden).

v9 keeps the v8 draw for a single formula unit and for every non-molecular
composition (metals, ionic compounds: the same code path, byte-for-byte), and
adds a fragment mode for a metal-free molecular composition with
n_atoms = units * formula_size, units >= 2:

* every unit is a deterministic v8 molecule (its own seed);
* the units are placed in the compact ellipsoid at a van der Waals separation:
  every inter-molecular pair is at least 0.70 * (vdW_i + vdW_j) (the
  forbidden-clash factor of the chemistry rules) and every atom stays inside
  the domain;
* coordinates are canonicalised to 1e-3 A like v8.

`geom_version` is in the template body and hash, so v8 blocks keep their draw;
only a block that carries geom_version 9 is drawn this way.
"""

from __future__ import annotations

import math
import random

import numpy as np

from . import chemistry, consensus
from . import geometry_v8 as v8
from . import geometry_v301 as base

GEOM_VERSION = consensus.GEOM_VERSION_V9
DRAW_DIAMETER_ANG = base.DRAW_DIAMETER_ANG
DRAW_TOL_ANG = base.DRAW_TOL_ANG

FRAGMENT_MAX_ATTEMPTS = 64
FRAGMENT_PLACE_TRIES = 256
FRAGMENT_CENTER_SCALE = 0.60
FRAGMENT_VDW_FACTOR = v8.FORBIDDEN_CLASH_FACTOR
UNIT_SEED_STEP = 104729


def _fragment_units(n_atoms: int, cfg: dict) -> tuple[int, int] | None:
    """(formula size, units) when this is a multi-unit molecular cluster."""
    comp = base.composition(cfg)
    formula = sum(comp.values())
    if formula <= 0 or int(n_atoms) % formula:
        return None
    units = int(n_atoms) // formula
    if units < 2:
        return None
    symbols = [s for s, count in comp.items() for _ in range(int(count))]
    chem = chemistry.SystemChemistry(symbols)
    if chem.metallic or any(s in chemistry.METALS for s in comp):
        return None
    return formula, units


def _unit_seeds(seed: int, units: int) -> list[int]:
    """Seeds of the unit molecules (independent of the placement attempt)."""
    return [int(seed) + k * UNIT_SEED_STEP for k in range(units)]


def _domain_radius(n_atoms: int, dim: int, cfg: dict,
                   species: list[str], chem=None) -> float:
    """Compact domain, never smaller than a vdW-fragment packing needs."""
    base_r = v8.domain_radius(n_atoms, dim, cfg, species, chem)
    comp = base.composition(cfg)
    symbols = sorted(set(comp) | set(species))
    vdw_ref = max(
        FRAGMENT_VDW_FACTOR * (base._vdw_radius(a, cfg)
                               + base._vdw_radius(b, cfg))
        for a in symbols for b in symbols)
    n = max(1, int(n_atoms))
    if int(dim) == 2:
        fragment_r = 0.85 * vdw_ref * math.sqrt(n)
    elif int(dim) == 1:
        fragment_r = 0.85 * vdw_ref * n
    else:
        fragment_r = 0.95 * vdw_ref * (n ** (1.0 / 3.0))
    return max(base_r, fragment_r)


def _rotate(points: np.ndarray, dim: int, rng: random.Random) -> np.ndarray:
    """A random proper rotation of a molecule in the draw dimension."""
    out = np.array(points, dtype=np.float64, copy=True)
    if int(dim) == 2:
        angle = rng.uniform(0.0, 2.0 * math.pi)
        c, s = math.cos(angle), math.sin(angle)
        x = out[:, 0] * c - out[:, 1] * s
        y = out[:, 0] * s + out[:, 1] * c
        out[:, 0], out[:, 1] = x, y
        return out
    # Uniform random unit quaternion (Shoemake) -> rotation matrix.
    u1, u2, u3 = rng.random(), rng.random(), rng.random()
    r1, r2 = math.sqrt(1.0 - u1), math.sqrt(u1)
    a, b = 2.0 * math.pi * u2, 2.0 * math.pi * u3
    qx, qy, qz, qw = r1 * math.sin(a), r1 * math.cos(a), r2 * math.sin(b), r2 * math.cos(b)
    rot = np.array([
        [1 - 2 * (qy * qy + qz * qz), 2 * (qx * qy - qz * qw), 2 * (qx * qz + qy * qw)],
        [2 * (qx * qy + qz * qw), 1 - 2 * (qx * qx + qz * qz), 2 * (qy * qz - qx * qw)],
        [2 * (qx * qz - qy * qw), 2 * (qy * qz + qx * qw), 1 - 2 * (qx * qx + qy * qy)],
    ])
    return out @ rot.T


def _pad(point, dim: int) -> list[float]:
    """A dim-dimensional point padded to 3 coordinates."""
    return [float(point[i]) if i < int(dim) else 0.0 for i in range(3)]


def _generate_fragments(seed: int, n_atoms: int, dim: int, cfg: dict,
                        formula: int, units: int) -> np.ndarray:
    """Place `units` v8 molecules at a vdW separation inside one domain."""
    seed = int(seed)
    dim = int(dim)
    species = species_for_seed(seed, n_atoms, dim, cfg)
    chem = chemistry.SystemChemistry(species)
    radius = _domain_radius(n_atoms, dim, cfg, species, chem)
    unit_seeds = _unit_seeds(seed, units)
    molecules = []
    for k, unit_seed in enumerate(unit_seeds):
        pts = np.asarray(
            v8.generate_for_seed(unit_seed, formula, dim, cfg), dtype=np.float64)
        unit_species = list(
            base.assign_species(formula, cfg, seed=unit_seed))
        molecules.append((unit_species, pts))
    last_error: Exception | None = None
    for attempt in range(FRAGMENT_MAX_ATTEMPTS):
        rng = random.Random(seed ^ (attempt * 0x9E3779B1))
        axes = v8._aspect_axes(dim, rng)
        placed_points: list[list[float]] = []
        placed_species: list[str] = []
        ok = True
        for unit_species, pts in molecules:
            placed_unit = False
            for _ in range(FRAGMENT_PLACE_TRIES):
                rotated = _rotate(pts, dim, rng)
                center_raw = v8._sample_point(
                    dim, radius * FRAGMENT_CENTER_SCALE, axes, rng)
                center = np.asarray(_pad(center_raw, dim), dtype=np.float64)
                cand = rotated + center
                if not all(v8._inside(_pad(p, dim), radius, axes, dim)
                           for p in cand):
                    continue
                good = True
                for i, point in enumerate(cand):
                    sym_i = unit_species[i]
                    for j, other in enumerate(placed_points):
                        sym_j = placed_species[j]
                        need = FRAGMENT_VDW_FACTOR * (
                            base._vdw_radius(sym_i, cfg)
                            + base._vdw_radius(sym_j, cfg)) + v8.CANON_MARGIN
                        if v8._distance(point, other) < need:
                            good = False
                            break
                    if not good:
                        break
                if good:
                    placed_points.extend(_pad(p, dim) for p in cand)
                    placed_species.extend(unit_species)
                    placed_unit = True
                    break
            if not placed_unit:
                ok = False
                last_error = RuntimeError("could not place a molecule without a clash")
                break
        if not ok:
            continue
        arr = np.asarray(placed_points, dtype=np.float64)
        arr = arr - arr.mean(axis=0)
        return base.canonical_points(arr)
    raise RuntimeError(
        f"could not draw fragment cluster n={n_atoms}, dim={dim}: {last_error}")


def species_for_seed(seed: int, n_atoms: int, dim: int, cfg: dict) -> list[str]:
    """Species list of a v9 draw (unit order, deterministic per seed)."""
    fm = _fragment_units(n_atoms, cfg)
    if fm is None:
        return base.assign_species(n_atoms, cfg, seed=seed)
    formula, units = fm
    out: list[str] = []
    for unit_seed in _unit_seeds(seed, units):
        out.extend(base.assign_species(formula, cfg, seed=unit_seed))
    return out


def generate_for_seed(seed: int, n_atoms: int, dim: int, cfg: dict) -> np.ndarray:
    """The v9 draw of `(seed, n_atoms, dim, composition)`."""
    seed = int(seed)
    n_atoms = int(n_atoms)
    dim = int(dim)
    if dim not in (1, 2, 3):
        raise ValueError("dim must be 1, 2 or 3")
    base.atom_diameter(cfg)
    fm = _fragment_units(n_atoms, cfg)
    if fm is None:
        return v8.generate_for_seed(seed, n_atoms, dim, cfg)
    formula, units = fm
    return _generate_fragments(seed, n_atoms, dim, cfg, formula, units)


_DRAW_FEASIBLE_CACHE: dict[tuple, bool] = {}


def can_draw(n_atoms: int, dim: int, cfg: dict,
             probes: tuple = (0, 1, 2)) -> bool:
    """Deterministic probe: can this composition/size/dim be drawn at all?"""
    if _fragment_units(int(n_atoms), cfg) is None:
        return v8.can_draw(n_atoms, dim, cfg, probes=probes)
    comp = tuple(sorted(base.composition(cfg).items()))
    try:
        diameter = base.atom_diameter(cfg)
    except ValueError:
        return False
    key = (int(n_atoms), int(dim), comp, diameter, "v9")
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


def _draw_cfg(species: list[str]) -> dict:
    return base.draw_cfg(species)


def draw_from_species(seed: int, species, dim: int = 3) -> np.ndarray:
    """The v9 structure of a species list under a seed (v8 fallback path)."""
    species = [str(s) for s in (species or [])]
    if not species:
        raise ValueError("draw: no atoms")
    return generate_for_seed(int(seed), len(species), int(dim),
                             _draw_cfg(species))


def _template_cfg(template: dict) -> dict:
    return base._draw_cfg_from_header(template)


def expected_template_geometry(template: dict) -> tuple[list[str], np.ndarray]:
    """(species, coordinates) a v9 template must draw."""
    from .template import template_seed

    cfg = _template_cfg(template)
    seed = template_seed(template)
    species = species_for_seed(seed, int(template["n_atoms"]),
                               int(template["dim"]), cfg)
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
    """Coordinates a v9 block must have: the draw of its template hash."""
    from .template import template_seed_from_hash

    return generate_for_seed(
        template_seed_from_hash(str(header["template_hash"])),
        int(header["n_atoms"]), int(header["dim"]),
        _template_cfg(header))


def expected_header_species(header: dict) -> list[str]:
    """Species of a v9 block: the unit seeds' deterministic shuffle."""
    from .template import template_seed_from_hash

    return species_for_seed(
        template_seed_from_hash(str(header["template_hash"])),
        int(header["n_atoms"]), int(header["dim"]), _template_cfg(header))


# Version-independent helpers shared with geometry_v301 (dispatcher facade).
draw_diameter = base.draw_diameter
check_coords = base.check_coords


def geometry_for_header(header: dict) -> np.ndarray:
    return expected_header_geometry(header)


def species_for_header(header: dict) -> list[str]:
    return expected_header_species(header)
