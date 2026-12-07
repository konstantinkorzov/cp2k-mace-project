#!/usr/bin/env python3
"""
Random cluster generator Cu_n (n = 2..N) in 1D, 2D, 3D.

Public functions:
  * generate_structures(config) -> str          - batch generation (old scheme);
  * generate_random_cluster(n_atoms, dim, cfg)  - ONE random structure of the
    given size. The worker (worker.py) calls it when the master sends only the
    desired number of atoms in the cluster.

All constants come from cfg (dict) passed by the main module/master.
"""

import math
import os
import random

import numpy as np

from ..core.elements import COVALENT_RADIUS, VDW_RADIUS
from . import consensus
from .hashing import geometry_seed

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
    """Formula unit of the system, for example {'Al': 2, 'O': 3}."""
    comp = cfg.get("composition") or {}
    if comp:
        return {str(k): int(v) for k, v in comp.items()}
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

def generate_extra_structures(config: dict, n_atoms: int, count: int, start_index: int = 0) -> str:
    """
    Generate `count` additional structures for the given n_atoms and return the
    path to a separate XYZ file with them.

    struct_id: f"{n_atoms}_{dim}_{start_index+i}_seed{seed}_d{d}_extra"
    """
    random_seed = RANDOM_SEED
    atom_diameter = config["atom_diameter"]
    dims = config["dimensions_per_n"].get(str(n_atoms), [3])
    # config["dimensions_per_n"] may have int keys if already converted from JSON
    if isinstance(list(config["dimensions_per_n"].keys())[0], int):
        dims = config["dimensions_per_n"].get(n_atoms, [3])

    output_xyz = config["output_xyz"].replace(
        ".xyz", f"_extra_n{n_atoms}.xyz"
    )

    random.seed(random_seed + 1000 * (start_index + 1))

    if os.path.exists(output_xyz):
        os.remove(output_xyz)

    total_written = 0
    for dim in dims:
        box_size = _compute_box_size(n_atoms, config, dim)
        structures_with_id = []
        for i in range(count):
            idx = start_index + i
            struct_id = f"{n_atoms}_{dim}_{idx}_seed{random_seed}_d{atom_diameter}_extra"
            try:
                s, _ = _generate_structure_sequential(n_atoms, dim, config)
                structures_with_id.append((struct_id, s))
            except RuntimeError as e:
                print(f"  [warn] {e}")
                continue
        _write_xyz(structures_with_id, n_atoms, dim, box_size, config["element"], output_xyz)
        total_written += len(structures_with_id)

    print(f"[extra] Generated {total_written} structures for n={n_atoms} -> {output_xyz}")
    return output_xyz

# ---------- coordinate canonicalization (consensus) ----------
# The generator computes coordinates through float (sqrt/pow/sums), and on
# different architectures (amd64/arm64, different libm) the last bits may
# differ. dft_sha256 includes geometry, so a ULP difference gave a DIFFERENT
# block_id for the "same" geometry - i.e. two nodes with one seed computed
# different chains. The cure is the same as for atom_diameter: 3 digits after
# the point, truncation (not rounding). Trailing zeros are not needed for
# numbers: 2.5 and 2.500 are one double and one canonical JSON spelling.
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


def generate_random_cluster(n_atoms: int, dim: int, cfg: dict, seed: int | None = None,
                            max_attempts: int = 1) -> np.ndarray:
    """
    Generate ONE random structure of `n_atoms` atoms in dimension `dim` and
    return an np.ndarray of shape (n_atoms, 3).

    Uses the same parameters as batch generation:
      atom_diameter from cfg; min_dist = diameter, max_dist = 2*diameter
      (module constants)

    :param seed: if set, fixes the generator (for reproducible tests).
    :param max_attempts: how many times to retry generation when atoms cannot
        be placed.
    :raises RuntimeError: if the structure cannot be assembled.
    """
    if dim not in (1, 2, 3):
        raise ValueError("dim must be 1, 2 or 3")

    last_error = None
    for attempt in range(max(1, max_attempts)):
        # A local generator, not random.seed(): the master calls generation from
        # FastAPI threads, and a shared RNG would race and give irreproducible
        # frames.
        rng = random.Random(seed + attempt if seed is not None else None)
        try:
            points, _box_size = _generate_structure_sequential(n_atoms, dim, cfg, rng=rng)
            return np.asarray(points, dtype=np.float64)
        except RuntimeError as e:
            last_error = e
    raise RuntimeError(f"could not generate cluster n={n_atoms}, dim={dim}: {last_error}")


def _generate_structure_sequential(n_atoms: int, dim: int, cfg: dict, rng=random):
    """
    Place atoms sequentially. Rule: the distance to the NEAREST neighbour must
    lie in [min_dist, max_dist]. Distances to distant atoms are not limited and
    may exceed max_dist.
    """
    box_size = _compute_box_size(n_atoms, cfg, dim)
    d_min = min_dist(cfg)
    d_max = max_dist(cfg)

    points = [_random_point(dim, box_size, rng)]

    for atom_idx in range(1, n_atoms):
        placed = False
        for _ in range(MAX_ATTEMPTS_PER_ATOM):
            candidate = _random_point(dim, box_size, rng)
            nearest = min(float(np.linalg.norm(candidate - p)) for p in points)
            if d_min <= nearest <= d_max:
                points.append(candidate)
                placed = True
                break
        if not placed:
            raise RuntimeError(
                f"could not place atom {atom_idx + 1} of {n_atoms} "
                f"for dim={dim} in {MAX_ATTEMPTS_PER_ATOM} attempts. "
                f"BOX_SIZE={box_size:.2f} A, MIN_DIST={d_min:.2f}, MAX_DIST={d_max:.2f}."
            )

    points = np.array(points)
    points = points - points.mean(axis=0) + box_size / 2.0
    # Canonicalization AFTER centering: these are the numbers that go into the
    # task, into .inp and into dft.json -> dft_sha256 -> block_id.
    points = canonical_points(points)
    return points, box_size


def _write_xyz(structures_with_id, n_atoms, dim, box_size, element, path):
    parent_dir = os.path.dirname(path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    with open(path, "a") as f:
        for struct_id, points in structures_with_id:
            n = len(points)
            comment = (
                f'Lattice="{box_size:.4f} 0.0 0.0 0.0 {box_size:.4f} 0.0 0.0 0.0 {box_size:.4f}" '
                f'Properties=species:S:1:pos:R:3 '
                f'n_atoms={n_atoms} dim={dim} struct_id={struct_id} '
                f'pbc="F F F"'
            )
            f.write(f"{n}\n{comment}\n")
            for p in points:
                f.write(f"{element} {p[0]:.8f} {p[1]:.8f} {p[2]:.8f}\n")


def generate_structures(config: dict) -> str:
    """
    Public entry point. Generates structures and writes them to XYZ.

    :param config: dict with parameters (see config.json).
    :return: path to the written XYZ file.
    """
    random_seed = RANDOM_SEED
    atom_diameter = config["atom_diameter"]
    structures_per_n = {int(k): v for k, v in config["structures_per_n"].items()}
    dimensions_per_n = {int(k): v for k, v in config["dimensions_per_n"].items()}

    output_xyz = config["output_xyz"]
    random.seed(random_seed)

    print("Generation parameters:")
    print(f"  ATOM_DIAMETER = {atom_diameter} A")
    print(f"  RANDOM_SEED = {random_seed}")
    print(f"  STRUCTURES_PER_N = {structures_per_n}")
    print(f"  DIMENSIONS_PER_N = {dimensions_per_n}")
    print()

    if os.path.exists(output_xyz):
        os.remove(output_xyz)

    total_written = 0

    for n_atoms, n_structs in structures_per_n.items():
        dims = dimensions_per_n.get(n_atoms, [3])
        box_size = _compute_box_size(n_atoms, config, dims[0] if dims else 3)
        for dim in dims:
            print(f"Generating {n_structs} structures for n={n_atoms}, dim={dim}...")
            structures_with_id = []
            for i in range(n_structs):
                struct_id = f"{n_atoms}_{dim}_{i}_seed{random_seed}_d{atom_diameter}"
                try:
                    s, _ = _generate_structure_sequential(n_atoms, dim, config)
                    structures_with_id.append((struct_id, s))
                except RuntimeError as e:
                    print(f"  [warn] {e}")
                    continue
            _write_xyz(structures_with_id, n_atoms, dim, box_size, config["element"], output_xyz)
            total_written += len(structures_with_id)
            print(f"  OK: wrote {len(structures_with_id)} structures")

    print(f"\nDone. {total_written} structures written to {output_xyz}")
    return output_xyz


# Geometry generator version: part of the block header (geom_version).
# Peers must reproduce the geometry with the same algorithm.
# v2: coordinates are canonicalized to 1e-3 A (truncation) - stable block_id
#     across architectures; v1 blocks are not recomputed by this rule.
GEOM_VERSION = consensus.GEOM_VERSION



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

    Since GEOM_VERSION 4 the cluster is grown with covalent radii and
    species-aware hosts (see `_grow_points`), not scattered uniformly; since
    GEOM_VERSION 5 every bond length is jittered by a few percent from the
    seed, so a homonuclear trimer is not a symmetric, degenerate triangle.
    """
    seed = int(seed)
    species = assign_species(n_atoms, cfg, seed=seed)
    return generate_grown_cluster(n_atoms, dim, cfg, seed=seed, species=species,
                                  max_attempts=5)


def expected_geometry(header: dict) -> np.ndarray:
    """Which geometry a block must have for its prev_id/nonce/parameters."""
    comp = header.get("composition")
    if not isinstance(comp, dict) or not comp:
        comp = {str(header.get("system") or "X"): 1}
    comp = {str(k): int(v) for k, v in comp.items()}
    # Not `or 2.0`: an empty string/None means the field is absent, while an
    # explicit zero is a header error and must not be replaced by a default (audit 8, L3).
    raw_diameter = header.get("atom_diameter")
    cfg = {"atom_diameter": 2.0 if raw_diameter in (None, "")
           else float(raw_diameter),
           "composition": comp}
    return generate_for_seed(
        geometry_seed(str(header["prev_id"]), int(header["nonce"])),
        int(header["n_atoms"]), int(header["dim"]), cfg)
