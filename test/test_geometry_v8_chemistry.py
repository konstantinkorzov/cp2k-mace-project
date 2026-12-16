#!/usr/bin/env python3
"""GEOM_VERSION 8 chemistry: valences, allowed bonds, universal 2D/3D draws.

Pure protocol checks, no CP2K. Run: python3 test/test_geometry_v8_chemistry.py
"""

import hashlib
import os
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master import templates as mt  # noqa: E402
from dftnet.protocol import chemistry  # noqa: E402
from dftnet.protocol import geometry_v8 as g8  # noqa: E402
from dftnet.protocol import geometry_v301 as g7  # noqa: E402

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


def cfg_for(comp, diameter=2.0):
    return {"element": sorted(comp)[0], "composition": comp,
            "atom_diameter": diameter, "box_padding": 4.0,
            "min_cell_size": 12.0, "cell_padding_frac": 0.2,
            "cell_max_factor": 4.0}


def draw_problems(comp, n, dim, diameter, seed):
    """All chemistry/draw invariants of one structure; [] when valid."""
    cfg = cfg_for(comp, diameter)
    try:
        pts = g8.generate_for_seed(seed, n, dim, cfg)
    except Exception as e:  # noqa: BLE001
        return [f"draw failed: {e}"]
    sp = g7.assign_species(n, cfg, seed=seed)
    chem = chemistry.SystemChemistry(sp)
    unit = sum(comp.values())
    want = {s: c * (n // unit) for s, c in comp.items()}
    got = {}
    for s in sp:
        got[s] = got.get(s, 0) + 1
    problems = []
    if got != want:
        problems.append(f"species {got} != {want}")
    if dim == 2 and not np.allclose(pts[:, 2], 0.0):
        problems.append("2D draw has non-zero z")
    if not np.isfinite(pts).all():
        problems.append("non-finite coordinates")
    near = [[] for _ in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            d = float(np.linalg.norm(pts[i] - pts[j]))
            if d < g8._pair_min(sp[i], sp[j], cfg, chem) - 1e-6:
                problems.append(f"pair {sp[i]}-{sp[j]} too close: {d:.3f}")
            if (chem.bond_allowed(sp[i], sp[j])
                    and d <= g8._bond_cutoff(sp[i], sp[j], cfg, chem)):
                near[i].append(j)
                near[j].append(i)
    for i in range(n):
        if len(near[i]) < chem.required(sp[i]):
            problems.append(
                f"{sp[i]}#{i} has {len(near[i])} bonds, needs "
                f"{chem.required(sp[i])}")
        for j in near[i]:
            if not chem.bond_allowed(sp[i], sp[j]):
                problems.append(f"forbidden bond {sp[i]}-{sp[j]}")
    if len(g8._components([list(p) for p in pts], sp, cfg, chem)) != 1:
        problems.append("cluster is not one connected component")
    return problems


def main():
    print("--- 1. oxidation states and valences ---")
    ox = chemistry.oxidation_states({"Al": 2, "O": 3})
    check("Al2O3: Al +3, O -2", ox == {"Al": 3, "O": -2}, ox)
    check("MgO: Mg +2, O -2",
          chemistry.oxidation_states({"Mg": 1, "O": 1})
          == {"Mg": 2, "O": -2})
    check("NaCl: Na +1, Cl -1",
          chemistry.oxidation_states({"Na": 1, "Cl": 1})
          == {"Na": 1, "Cl": -1})
    check("Fe2O3: Fe +3, O -2",
          chemistry.oxidation_states({"Fe": 2, "O": 3})
          == {"Fe": 3, "O": -2})
    check("FeO: Fe +2 (formula picks the neutral state)",
          chemistry.oxidation_states({"Fe": 1, "O": 1})
          == {"Fe": 2, "O": -2})
    check("CuO: Cu +2, Cu2O: Cu +1",
          chemistry.oxidation_states({"Cu": 1, "O": 1})["Cu"] == 2
          and chemistry.oxidation_states({"Cu": 2, "O": 1})["Cu"] == 1)
    check("H2O: H +1, O -2",
          chemistry.oxidation_states({"H": 2, "O": 1})
          == {"H": 1, "O": -2})
    check("CH4: C -4, H +1",
          chemistry.oxidation_states({"C": 1, "H": 4})
          == {"C": -4, "H": 1})
    check("CO2: C +4, O -2",
          chemistry.oxidation_states({"C": 1, "O": 2})
          == {"C": 4, "O": -2})
    check("metals are neutral (Cu, Au, Fe, Cu-Au alloy)",
          chemistry.oxidation_states({"Cu": 1}) == {"Cu": 0}
          and chemistry.oxidation_states({"Au": 1}) == {"Au": 0}
          and chemistry.oxidation_states({"Fe": 1}) == {"Fe": 0}
          and chemistry.oxidation_states({"Cu": 1, "Au": 1})
          == {"Au": 0, "Cu": 0})

    need_al = chemistry.SystemChemistry(["Al"] * 4 + ["O"] * 6)._need
    need_mgo = chemistry.SystemChemistry(["Mg"] * 4 + ["O"] * 4)._need
    need_nacl = chemistry.SystemChemistry(["Na"] * 4 + ["Cl"] * 4)._need
    need_cu2o = chemistry.SystemChemistry(["Cu"] * 4 + ["O"] * 2)._need
    need_h2o = chemistry.SystemChemistry(["H"] * 2 + ["O"] * 1)._need
    need_co2 = chemistry.SystemChemistry(["C"] * 1 + ["O"] * 2)._need
    check("Al2O3 (4 Al, 6 O): Al needs 3, O needs 2",
          need_al == {"Al": 3, "O": 2}, need_al)
    check("MgO (4 Mg, 4 O): both divalent",
          need_mgo == {"Mg": 2, "O": 2}, need_mgo)
    check("NaCl (4 Na, 4 Cl): monovalent ions",
          need_nacl == {"Na": 1, "Cl": 1}, need_nacl)
    check("Cu2O (4 Cu, 2 O): O needs 2 Cu, Cu needs 1 O",
          need_cu2o == {"Cu": 1, "O": 2}, need_cu2o)
    check("H2O: O 2, H 1", need_h2o == {"H": 1, "O": 2}, need_h2o)
    check("CO2 molecule: C 2 O neighbours, O terminal",
          need_co2 == {"C": 2, "O": 1}, need_co2)

    print("--- 2. allowed bond partners ---")
    al = {"Al": 2, "O": 3}
    nacl = {"Na": 1, "Cl": 1}
    check("Al2O3: Al-O allowed, Al-Al and O-O forbidden",
          chemistry.bond_allowed("Al", "O", al)
          and not chemistry.bond_allowed("Al", "Al", al)
          and not chemistry.bond_allowed("O", "O", al))
    check("NaCl: Na-Cl allowed, Na-Na and Cl-Cl forbidden",
          chemistry.bond_allowed("Na", "Cl", nacl)
          and not chemistry.bond_allowed("Na", "Na", nacl)
          and not chemistry.bond_allowed("Cl", "Cl", nacl))
    mg = {"Mg": 1, "O": 1}
    check("MgO: Mg-O allowed, Mg-Mg and O-O forbidden",
          chemistry.bond_allowed("Mg", "O", mg)
          and not chemistry.bond_allowed("Mg", "Mg", mg)
          and not chemistry.bond_allowed("O", "O", mg))
    check("Cu clusters: Cu-Cu allowed",
          chemistry.bond_allowed("Cu", "Cu", {"Cu": 1}))
    check("metal alloy Cu-Au: all pairs allowed",
          all(chemistry.bond_allowed(a, b, {"Cu": 1, "Au": 1})
              for a in ("Cu", "Au") for b in ("Cu", "Au")))
    check("H2O: H-O allowed, H-H and O-O forbidden",
          chemistry.bond_allowed("H", "O", {"H": 2, "O": 1})
          and not chemistry.bond_allowed("H", "H", {"H": 2, "O": 1})
          and not chemistry.bond_allowed("O", "O", {"H": 2, "O": 1}))

    print("--- 3. universal 2D/3D compound draws ---")
    CASES = [
        ("Cu", {"Cu": 1}, 3, 2.56, (2, 3), 2),
        ("Au", {"Au": 1}, 4, 2.72, (2, 3), 2),
        ("Fe", {"Fe": 1}, 4, 2.64, (2, 3), 2),
        ("Al2O3", {"Al": 2, "O": 3}, 5, 1.8, (3,), 2),
        ("Al2O3", {"Al": 2, "O": 3}, 10, 1.8, (2, 3), 2),
        ("MgO", {"Mg": 1, "O": 1}, 4, 2.0, (2, 3), 2),
        ("MgO", {"Mg": 1, "O": 1}, 8, 2.0, (2, 3), 2),
        ("NaCl", {"Na": 1, "Cl": 1}, 4, 2.4, (2, 3), 2),
        ("NaCl", {"Na": 1, "Cl": 1}, 8, 2.4, (2, 3), 2),
        ("Fe2O3", {"Fe": 2, "O": 3}, 5, 1.8, (3,), 1),
        ("Fe2O3", {"Fe": 2, "O": 3}, 10, 1.8, (2, 3), 1),
        ("CuO", {"Cu": 1, "O": 1}, 4, 1.8, (2, 3), 2),
        ("H2O", {"H": 2, "O": 1}, 3, 1.4, (2, 3), 2),
        ("CO2", {"C": 1, "O": 2}, 3, 1.6, (2, 3), 2),
        ("CH4", {"C": 1, "H": 4}, 5, 1.4, (3,), 2),
    ]
    for name, comp, n, diam, dims, seeds in CASES:
        for dim in dims:
            problems = []
            for seed in range(seeds):
                s = seed * 7919 + n
                for p in draw_problems(comp, n, dim, diam, s):
                    problems.append((seed, p))
            check(f"{name} n={n} {dim}D: chemistry valid "
                  f"({seeds} seed(s))", not problems, problems[:3])

    # oxygen is divalent in every oxide draw, including 2D
    o_deg = []
    for name, comp, n, diam, dims in (
            ("Al2O3", {"Al": 2, "O": 3}, 10, 1.8, (2, 3)),
            ("MgO", {"Mg": 1, "O": 1}, 8, 2.0, (2, 3)),
            ("CuO", {"Cu": 1, "O": 1}, 4, 1.8, (2, 3)),
            ("Fe2O3", {"Fe": 2, "O": 3}, 10, 1.8, (2,))):
        for dim in dims:
            cfg = cfg_for(comp, diam)
            pts = g8.generate_for_seed(3 * 7919 + n, n, dim, cfg)
            sp = g7.assign_species(n, cfg, seed=3 * 7919 + n)
            chem = chemistry.SystemChemistry(sp)
            for i, sym in enumerate(sp):
                if sym != "O":
                    continue
                deg = sum(1 for j in range(n) if j != i
                          and chem.bond_allowed(sym, sp[j])
                          and np.linalg.norm(pts[i] - pts[j])
                          <= g8._bond_cutoff(sym, sp[j], cfg, chem))
                o_deg.append(deg)
    check("oxygen is divalent (degree >= 2) in every oxide draw",
          o_deg and min(o_deg) >= 2, min(o_deg) if o_deg else None)

    print("--- 4. metal draws stay byte-identical to the prototype ---")
    checks = [
        ("Cu", {"Cu": 1}, 4, 3, 2.56, 42, "1816a950ed6f"),
        ("Au", {"Au": 1}, 4, 2, 2.72, 1, "5d4e2ba6fda4"),
        ("Fe", {"Fe": 1}, 5, 3, 2.64, 7, "e4577fe1d95e"),
    ]
    for elem, comp, n, dim, diam, seed, want in checks:
        cfg = cfg_for(comp, diam)
        pts = g8.generate_for_seed(seed * 7919 + n, n, dim, cfg)
        h = hashlib.sha256(np.round(pts, 3).tobytes()).hexdigest()[:12]
        check(f"{elem} {dim}D n={n} seed={seed} draw unchanged",
              h == want, f"{h} != {want}")

    print("--- 5. dimension fallback for chemically impossible 2D ---")
    al_cfg = cfg_for({"Al": 2, "O": 3}, 1.8)
    check("Al2O3 n=5 has no valid 2D draw (K2,3 cannot fit a 2D lens)",
          not g8.can_draw(5, 2, al_cfg))
    check("Al2O3 n=5 3D is drawable", g8.can_draw(5, 3, al_cfg))
    check("Al2O3 n=10 2D is drawable", g8.can_draw(10, 2, al_cfg))
    cu_cfg = cfg_for({"Cu": 1}, 2.56)
    check("Cu n=4 2D is drawable", g8.can_draw(4, 2, cu_cfg))
    ch4_cfg = cfg_for({"C": 1, "H": 4}, 1.4)
    check("planar CH4 is not offered (tetrahedral carbon)",
          not g8.can_draw(5, 2, ch4_cfg)
          and g8.can_draw(5, 3, ch4_cfg))
    check("v8 2d policy falls back to 3D where chemistry forbids 2D",
          mt.choose_dim(policy="2d", block_seq=1, n_atoms=5,
                        atom_diameter=1.8, composition={"Al": 2, "O": 3},
                        geom_version=8) == 3)
    check("v8 2d policy keeps 2D where chemistry allows it",
          mt.choose_dim(policy="2d", block_seq=1, n_atoms=10,
                        atom_diameter=1.8, composition={"Al": 2, "O": 3},
                        geom_version=8) == 2
          and mt.choose_dim(policy="2d", block_seq=1, n_atoms=4,
                            atom_diameter=2.56, composition={"Cu": 1},
                            geom_version=8) == 2)
    check("v7 policy ignores chemistry probes (old blocks unchanged)",
          mt.choose_dim(policy="2d", block_seq=1, n_atoms=5,
                        atom_diameter=1.8, composition={"Al": 2, "O": 3},
                        geom_version=7) == 2)

    print()
    print(f"RESULT: {'PASS' if FAILED == 0 else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
