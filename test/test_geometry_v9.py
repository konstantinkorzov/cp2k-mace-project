#!/usr/bin/env python3
"""Geometry v9: fragment mode for multi-unit molecular clusters.

Pure protocol checks (no CP2K): two independent v8 molecules at a van der
Waals separation, a deterministic draw, the v8 fallback for single units /
metals / ionic compounds and the template/header plumbing.

Run: python3 test/test_geometry_v9.py
"""

import os
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.protocol import chemistry, consensus, geometry  # noqa: E402
from dftnet.protocol import geometry_v8 as v8  # noqa: E402
from dftnet.protocol import geometry_v9 as v9  # noqa: E402
from dftnet.protocol import geometry_v301 as v301  # noqa: E402
from dftnet.protocol import template as tpl  # noqa: E402

TOTAL = 0
FAILED = 0


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def payable(seed_byte: int = 0x22) -> str:
    from dftnet.protocol import crypto, pq
    seed = bytes([seed_byte]) * 32
    return crypto.address_v2_from_keys(
        crypto.public_key_from_seed(seed),
        pq.public_from_seed(pq.seed_from_ed25519(seed)))


WORKER = payable()


def make(system: str, comp: dict, n: int, dim: int = 3, gv: int = 9,
         nonce: int = 8) -> dict:
    return tpl.make_template(
        system=system, composition=comp, dim=dim, n_atoms=n, nonce=nonce,
        base_id="ab" * 32, worker_address=WORKER, geom_version=gv)


def components(points, species, cfg) -> list[list[int]]:
    """Connected components under the v8 bond rule of the composition."""
    chem = chemistry.SystemChemistry(species)
    n = len(species)
    adj = {i: set() for i in range(n)}
    for i in range(n):
        for j in range(i + 1, n):
            if not chem.bond_allowed(species[i], species[j]):
                continue
            cut = v8._bond_cutoff(species[i], species[j], cfg, chem)
            d = float(np.linalg.norm(np.asarray(points[i])
                                     - np.asarray(points[j])))
            if d <= cut:
                adj[i].add(j)
                adj[j].add(i)
    seen: set[int] = set()
    out = []
    for start in range(n):
        if start in seen:
            continue
        stack, part = [start], []
        seen.add(start)
        while stack:
            node = stack.pop()
            part.append(node)
            for nx in adj[node]:
                if nx not in seen:
                    seen.add(nx)
                    stack.append(nx)
        out.append(sorted(part))
    return out


def fragment_checks(system, comp, total, dim):
    cfg = {"composition": comp, "element": sorted(comp)[0],
           "atom_diameter": 2.0}
    t = make(system, comp, total, dim)
    species, points = geometry.expected_template_geometry(t)
    species2, points2 = geometry.expected_template_geometry(t)
    check(f"{system} dim{dim}: deterministic draw",
          species == species2 and np.array_equal(points, points2))
    want = {sym: cnt * (total // sum(comp.values()))
            for sym, cnt in comp.items()}
    got = {s: species.count(s) for s in set(species)}
    check(f"{system} dim{dim}: composition is {total // sum(comp.values())} "
          f"units", got == want, (got, want))
    parts = components(points, species, cfg)
    check(f"{system} dim{dim}: two disconnected molecules",
          len(parts) == 2 and all(len(p) == sum(comp.values()) for p in parts),
          parts)
    worst = 1e9
    for i, pi in enumerate(points):
        for j, pj in enumerate(points):
            if i >= j or any(i in p and j in p for p in parts):
                continue
            need = v8.FORBIDDEN_CLASH_FACTOR * (
                v301._vdw_radius(species[i], cfg)
                + v301._vdw_radius(species[j], cfg))
            worst = min(worst, float(np.linalg.norm(np.asarray(pi)
                                                    - np.asarray(pj))) - need)
    check(f"{system} dim{dim}: inter-molecular vdW separation",
          worst >= -0.01, worst)
    check(f"{system} dim{dim}: template geometry check accepts the draw",
          v9.template_geometry_problems(t, points.tolist(), species) == [],
          v9.template_geometry_problems(t, points.tolist(), species))
    moved = np.asarray(points, dtype=float).copy()
    moved[0, 0] += 1.0
    problems = v9.template_geometry_problems(t, moved.tolist(), species)
    check(f"{system} dim{dim}: a moved atom is refused",
          any("not its draw" in str(p) for p in problems), problems)


def main():
    print("--- 1. one more accepted geometry version ---")
    check("consensus accepts 7, 8 and 9",
          consensus.TEMPLATE_GEOMETRY_VERSIONS == (7, 8, 9),
          consensus.TEMPLATE_GEOMETRY_VERSIONS)
    check("geometry.module_for(9) is geometry_v9",
          geometry.module_for(9) is v9)
    t8 = make("H2O", {"H": 2, "O": 1}, 6, 3, gv=8)
    t9 = make("H2O", {"H": 2, "O": 1}, 6, 3, gv=9)
    check("geom_version 9 is part of the template hash",
          t8["template_hash"] != t9["template_hash"]
          and t9["geom_version"] == 9)

    print("--- 2. fragment mode: (H2O)2 and (CO2)2 ---")
    fragment_checks("H2O", {"H": 2, "O": 1}, 6, 2)
    fragment_checks("H2O", {"H": 2, "O": 1}, 6, 3)
    fragment_checks("CO2", {"C": 1, "O": 2}, 6, 2)
    fragment_checks("CO2", {"C": 1, "O": 2}, 6, 3)

    print("--- 3. fallback: single units, metals and ionic compounds = v8 ---")
    for system, comp, n, dim in (
            ("H2O", {"H": 2, "O": 1}, 3, 3),
            ("Cu", {"Cu": 1}, 8, 3),
            ("Fe2O3", {"Fe": 2, "O": 3}, 5, 3),
            ("NaCl", {"Na": 1, "Cl": 1}, 8, 3)):
        cfg = {"composition": comp, "element": sorted(comp)[0],
               "atom_diameter": 2.56}
        seed = 1234567
        check(f"{system} n={n}: v9 fallback equals v8 at the same seed",
              v9.species_for_seed(seed, n, dim, cfg)
              == v301.assign_species(n, cfg, seed=seed)
              and np.allclose(
                  v9.generate_for_seed(seed, n, dim, cfg),
                  v8.generate_for_seed(seed, n, dim, cfg)))

    print("--- 4. dim policy and header plumbing ---")
    cfg_h2o = {"composition": {"H": 2, "O": 1}, "element": "H",
               "atom_diameter": 2.0}
    check("v9 can draw a 2D (H2O)2 in both dimensions",
          v9.can_draw(6, 2, cfg_h2o) and v9.can_draw(6, 3, cfg_h2o))
    cfg_al = {"composition": {"Al": 2, "O": 3}, "element": "Al",
              "atom_diameter": 2.0}
    check("v9 can_draw delegates to v8 for ionic compounds",
          v9.can_draw(5, 2, cfg_al) == v8.can_draw(5, 2, cfg_al))
    header = {"template_hash": t9["template_hash"], "n_atoms": 6, "dim": 3,
              "system": "H2O", "composition": {"H": 2, "O": 1},
              "atom_diameter": 2.0, "geom_version": 9}
    sp_h, pts_h = geometry.expected_template_geometry(t9)
    check("header geometry/species equal the template draw",
          np.allclose(geometry.expected_header_geometry(header), pts_h)
          and geometry.expected_header_species(header) == sp_h)

    print()
    print(f"RESULT: {'PASS' if FAILED == 0 else 'FAIL'} ({TOTAL - FAILED}/{TOTAL})")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
