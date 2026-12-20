#!/usr/bin/env python3
"""GEOM_VERSION 8 compact sampler: geometry, bounds, connectivity, cells.

The v30.1 sampler (v7) scatters atoms in a large cube; for Cu n=4-5 that
gives cells 19-31 A.  The compact sampler (v8) confines the draw to an
ellipsoid: a ball in 3D or an ellipse in 2D of radius
`factor * reference_bond * n^(1/dim)`, keeping cells ~12-15 A for n=2..5
while preserving 2D/3D coverage, compressed/stretched bonds and symmetry
breaking.  The CP2K cell is still derived from the diameter with the full
network padding (vacuum is not reduced).

No CP2K. Run: python3 test/test_geometry_v8.py
"""

import os
import statistics
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.protocol import (
    consensus,  # noqa: E402
    crypto,  # noqa: E402
    pq,  # noqa: E402
)
from dftnet.protocol import geometry_v8 as g8  # noqa: E402
from dftnet.protocol import geometry_v301 as g7  # noqa: E402
from dftnet.protocol import template as tpl  # noqa: E402
from dftnet.worker.cp2k_input import resolve_cell_size  # noqa: E402

TOTAL = 0
FAILED = 0
BASE = "a" * 64


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def payable(seed_byte: int = 0x11) -> str:
    seed = bytes([seed_byte]) * 32
    public = crypto.public_key_from_seed(seed)
    pq_public = pq.public_from_seed(pq.seed_from_ed25519(seed))
    return crypto.address_v2_from_keys(public, pq_public)


def valid_template(**changes):
    fields = {
        "system": "Cu", "composition": {"Cu": 1}, "dim": 3,
        "n_atoms": 3, "nonce": 7, "base_id": BASE,
        "worker_address": payable(),
    }
    fields.update(changes)
    return tpl.make_template(**fields)


def cu_cfg(dim: int = 3) -> dict:
    return {"element": "Cu", "composition": {"Cu": 1},
            "atom_diameter": 2.56, "box_padding": 4.0, "min_cell_size": 12.0,
            "cell_padding_frac": 0.2, "cell_max_factor": 4.0}


def main():
    cfg = cu_cfg()

    print("--- 1. version and determinism ---")
    check("GEOM_VERSION_V8 is 8", consensus.GEOM_VERSION_V8 == 8)
    check("the module carries the version", g8.GEOM_VERSION == 8)
    a = g8.generate_for_seed(12345, 4, 3, cfg)
    b = g8.generate_for_seed(12345, 4, 3, cfg)
    c = g8.generate_for_seed(12346, 4, 3, cfg)
    check("the draw is deterministic", np.array_equal(a, b))
    check("another seed draws another structure", not np.array_equal(a, c))
    check("shape is (n, 3)", a.shape == (4, 3), a.shape)
    check("2D keeps z exactly zero",
          np.allclose(g8.generate_for_seed(12345, 4, 2, cfg)[:, 2], 0.0))

    print("--- 2. pair limits, neighbours and connectedness ---")
    bad_pair = bad_neighbour = bad_comp = 0
    for dim in (2, 3):
        for n in (2, 3, 4, 5):
            for seed in range(12):
                pts = g8.generate_for_seed(seed * 7919 + n, n, dim, cfg)
                species = ["Cu"] * n
                for i in range(n):
                    for j in range(i + 1, n):
                        d = float(np.linalg.norm(pts[i] - pts[j]))
                        if d < g7.min_pair("Cu", "Cu", cfg):
                            bad_pair += 1
                for i in range(n):
                    if len(g8._nearby([list(p) for p in pts], species, cfg, i)) < 1:
                        bad_neighbour += 1
                if len(g8._components([list(p) for p in pts], species, cfg)) > 1:
                    bad_comp += 1
    check("no pair is closer than min_pair", bad_pair == 0, bad_pair)
    check("every atom has a partner", bad_neighbour == 0, bad_neighbour)
    check("the bond graph is connected", bad_comp == 0, bad_comp)

    print("--- 3. compact domain and cells ---")
    ratios = []
    for dim in (2, 3):
        for n in (2, 3, 4, 5):
            cells = []
            spans = []
            for seed in range(20):
                pts = g8.generate_for_seed(seed * 7919 + n, n, dim, cfg)
                cells.append(resolve_cell_size(pts, cfg))
                spans.append(float(pts.max(axis=0).max()
                                   - pts.min(axis=0).min()))
                radius = g8.domain_radius(n, dim, cfg, ["Cu"] * n)
                if spans[-1] > 2.0 * radius + 0.05:
                    check(f"span fits the domain dim={dim} n={n}",
                          False, spans[-1])
            check(f"n={n} dim={dim}: median cell <= 15.5 A",
                  statistics.median(cells) <= 15.5,
                  statistics.median(cells))
            check(f"n={n} dim={dim}: max cell <= 17 A",
                  max(cells) <= 17.0, max(cells))
            # compare to the v7 sampler on the same seeds
            old = [resolve_cell_size(
                g7.generate_for_seed(seed * 7919 + n, n, dim, cfg), cfg)
                for seed in range(8)]
            if statistics.median(old) > 0:
                ratios.append(statistics.median(cells) / statistics.median(old))
    check("compact cells are smaller than v7 scatter (median ratio < 0.85)",
          ratios and statistics.median(ratios) < 0.85,
          f"median ratio {statistics.median(ratios):.2f}")

    print("--- 4. compounds ---")
    acfg = {"element": "Al", "composition": {"Al": 2, "O": 3},
            "atom_diameter": 1.8, "box_padding": 4.0, "min_cell_size": 12.0,
            "cell_padding_frac": 0.2, "cell_max_factor": 4.0}
    for n in (5, 10):
        pts = g8.generate_for_seed(42 + n, n, 3, acfg)
        species = g8.expected_template_geometry(valid_template(
            system="Al2O3", composition={"Al": 2, "O": 3}, n_atoms=n))[0]
        check(f"Al2O3 n={n}: right formula", species.count("Al") == 2 * n // 5
              and species.count("O") == 3 * n // 5, species)
        check(f"Al2O3 n={n}: finite coordinates", np.isfinite(pts).all())

    print("--- 5. template and header helpers ---")
    t = valid_template()
    species, points = g8.expected_template_geometry(t)
    check("template draw reproduces generate_for_seed",
          np.array_equal(points, g8.generate_for_seed(
              tpl.template_seed(t), int(t["n_atoms"]), int(t["dim"]),
              g8._template_cfg(t))))
    check("a correct template geometry has no problems",
          g8.template_geometry_problems(t, points.tolist(), species) == [])
    moved = points.copy()
    moved[0, 0] += 0.5
    check("a moved atom is refused",
          bool(g8.template_geometry_problems(t, moved.tolist(), species)))
    wrong_species = list(species)
    wrong_species[0] = "Ag" if wrong_species[0] != "Ag" else "Au"
    check("a wrong species list is refused",
          bool(g8.template_geometry_problems(t, points.tolist(),
                                             wrong_species)))
    header = {"system": "Cu", "composition": {"Cu": 1}, "dim": 3,
              "n_atoms": 3, "nonce": 7, "base": BASE,
              "worker_address": t["worker_address"],
              "template_hash": t["template_hash"]}
    check("header geometry matches the template draw",
          np.array_equal(g8.expected_header_geometry(header), points))
    check("header species match the template draw",
          g8.expected_header_species(header) == species)

    print("--- 6. coverage over 24 seeds per case ---")
    seeds_per_case = 24
    fails = disconnected = min_pair_bad = 0
    cn_sets = set()
    bonds = []
    rg_values = []
    span_ranges = {}
    cu3_out = []
    trimer_relative = []
    cells_max = 0.0
    bond_cutoff = 1.2 * g7.pair_length("Cu", "Cu", cfg)
    for dim in (2, 3):
        for n in (2, 3, 4, 5):
            rgs, spans = [], []
            for seed in range(seeds_per_case):
                s = seed * 7919 + n
                try:
                    pts = g8.generate_for_seed(s, n, dim, cfg)
                except Exception:  # noqa: BLE001
                    fails += 1
                    continue
                if len(g8._components([list(p) for p in pts],
                                      ["Cu"] * n, cfg)) > 1:
                    disconnected += 1
                for i in range(n):
                    for j in range(i + 1, n):
                        d = float(np.linalg.norm(pts[i] - pts[j]))
                        if d < g7.min_pair("Cu", "Cu", cfg):
                            min_pair_bad += 1
                        if d <= bond_cutoff:
                            bonds.append(d)
                cn = tuple(sorted(
                    sum(1 for j in range(n) if j != i
                        and float(np.linalg.norm(pts[i] - pts[j]))
                        <= bond_cutoff)
                    for i in range(n)))
                cn_sets.add(cn)
                c = pts - pts.mean(axis=0)
                rgs.append(float(np.sqrt((c ** 2).sum(axis=1).mean())))
                spans.append(float(c.max(axis=0).max()
                                   - c.min(axis=0).min()))
                cells_max = max(cells_max, resolve_cell_size(pts, cfg))
                if dim == 3 and n == 3:
                    v1 = pts[1] - pts[0]
                    v2 = pts[2] - pts[0]
                    cu3_out.append(float(np.linalg.norm(np.cross(v1, v2))
                                         / np.linalg.norm(v1)))
                if n == 3:
                    tri = sorted(float(np.linalg.norm(pts[i] - pts[j]))
                                 for i, j in ((0, 1), (0, 2), (1, 2)))
                    trimer_relative.append(min(
                        (tri[1] - tri[0]) / tri[1],
                        (tri[2] - tri[1]) / tri[2]))
            rg_values.extend(rgs)
            if spans:
                span_ranges[(dim, n)] = max(spans) - min(spans)
    bonds.sort()
    check("many-seed draw: no failures", fails == 0, fails)
    check("many-seed draw: all bond graphs connected",
          disconnected == 0, disconnected)
    check("many-seed draw: no pair below min_pair",
          min_pair_bad == 0, min_pair_bad)
    check("coverage: compressed and stretched bonds (p5 < 2.4, p95 > 2.95 A)",
          bool(bonds) and bonds[len(bonds) // 20] < 2.4
          and bonds[len(bonds) * 19 // 20] > 2.95,
          (bonds[:1], bonds[-1:]))
    check("coverage: bond median near the covalent sum (2.55..2.75 A)",
          bool(bonds) and 2.55 <= statistics.median(bonds) <= 2.75,
          statistics.median(bonds) if bonds else None)
    check("coverage: coordination numbers are not one family (>= 8 distinct)",
          len(cn_sets) >= 8, len(cn_sets))
    check("coverage: Rg spans more than two values (spread >= 0.25 A)",
          max(rg_values) - min(rg_values) >= 0.25,
          max(rg_values) - min(rg_values))
    check("coverage: every size has shape diversity (span range >= 0.4 A)",
          all(v >= 0.4 for v in span_ranges.values()), span_ranges)
    check("coverage: all cells stay <= 17 A", cells_max <= 17.0, cells_max)
    check("coverage: homonuclear trimers are scalene "
          "(>= 3% between every two sides)",
          bool(trimer_relative)
          and min(trimer_relative) >= g8.TRIMER_SPLIT_MIN - 1e-9,
          min(trimer_relative) if trimer_relative else None)
    check("coverage: 3D Cu3 is never a flat symmetric triangle "
          "(out-of-plane > 0.05 A)",
          bool(cu3_out) and min(cu3_out) > 0.05,
          min(cu3_out) if cu3_out else None)
    check("coverage: 3D Cu3 includes genuinely 3D shapes "
          "(out-of-plane > 1.0 A)",
          bool(cu3_out) and max(cu3_out) > 1.0,
          max(cu3_out) if cu3_out else None)

    print()
    print(f"TOTAL: {TOTAL - FAILED}/{TOTAL} checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
