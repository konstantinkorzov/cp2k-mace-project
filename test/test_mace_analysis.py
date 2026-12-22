#!/usr/bin/env python3
"""Structure and diversity analysis: CNA, coordination, surface, novelty, report.

Run: python3 test/test_mace_analysis.py
"""

import math
import os
import sys
import tempfile

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PIPE = os.path.join(ROOT, "mace_pipeline")
sys.path[:0] = [PIPE, os.path.join(ROOT, "src"), ROOT]

import analysis  # noqa: E402
import xyz_to_html  # noqa: E402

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


def _icosahedron():
    phi = (1 + math.sqrt(5)) / 2
    verts = []
    for a in (-1, 1):
        for b in (-phi, phi):
            verts += [[0, a, b], [a, b, 0], [b, 0, a]]
    verts = np.array(verts, dtype=float)
    verts /= np.linalg.norm(verts[0])
    return np.vstack([[0.0, 0.0, 0.0], verts * 2.5])


def _cuboctahedron():
    co = []
    for sx in (-1, 1):
        for sy in (-1, 1):
            co += [[sx, sy, 0], [sx, 0, sy], [0, sx, sy]]
    co = np.array(co, dtype=float) * (2.5 / math.sqrt(2))
    return np.vstack([[0.0, 0.0, 0.0], co])


def _hcp13():
    a, c = 2.5, 4.082
    pts = [[0.0, 0.0, 0.0]]
    for k in range(6):
        ang = k * math.pi / 3
        pts.append([a * math.cos(ang), a * math.sin(ang), 0.0])
    for k in range(3):
        ang = math.radians(30 + 120 * k)
        r = a / math.sqrt(3)
        pts.append([r * math.cos(ang), r * math.sin(ang), c / 2])
        pts.append([r * math.cos(ang), r * math.sin(ang), -c / 2])
    return np.array(pts, dtype=float)


def test_cna_and_descriptors():
    print("--- 1. CNA labels and structure descriptors")
    ico = analysis.analyze_structure(_icosahedron(), ["Cu"] * 13)
    cub = analysis.analyze_structure(_cuboctahedron(), ["Cu"] * 13)
    hcp = analysis.analyze_structure(_hcp13(), ["Cu"] * 13)
    check("icosahedron centre is labelled ico",
          ico["environments"]["ico"] == 1
          and ico["cna_by_class"]["ico"] >= 12, ico["environments"])
    check("cuboctahedron centre is labelled fcc",
          cub["environments"]["fcc"] == 1
          and cub["cna_by_class"]["fcc"] >= 12, cub["environments"])
    check("hcp centre is labelled hcp",
          hcp["environments"]["hcp"] == 1
          and hcp["cna_by_class"]["hcp"] >= 6, hcp["environments"])
    check("coordination of the centre is 12",
          ico["coordination"][0] == 12 and cub["coordination"][0] == 12
          and hcp["coordination"][0] == 12)
    check("surface fraction uses CN < 12 for a metal",
          0.9 < ico["surface_fraction"] <= 1.0, ico["surface_fraction"])
    check("centrosymmetry is finite and non-negative",
          ico["centrosymmetry_norm"] >= 0 and ico["centrosymmetry_ang2"] >= 0)
    check("CNA signature classifier maps standard signatures",
          analysis.classify_cna_signature("4,2,1") == "fcc"
          and analysis.classify_cna_signature("4,2,2") == "hcp"
          and analysis.classify_cna_signature("5,5,4") == "ico"
          and analysis.classify_cna_signature("3,2,2") == "other")

    tetra = [[1, 1, 1], [1, -1, -1], [-1, 1, -1], [-1, -1, 1]]
    t = analysis.analyze_structure(tetra, ["Cu"] * 4)
    check("tetrahedron: 6 bonds, CN 3, connected, 3D",
          t["bonds"] == 6 and t["coordination"] == [3, 3, 3, 3]
          and t["connected"] and not t["flat_2d"], t)


def test_compound_and_2d():
    print("--- 2. any composition and 2D/3D")
    pts = [[0, 0, 0], [2.5, 0, 0], [0, 2.5, 0], [2.5, 2.5, 0]]
    r = analysis.analyze_structure(pts, ["Na", "Cl", "Cl", "Na"])
    check("compound analysis runs and stays connected",
          r["connected"] and r["bonds"] > 0 and r["n_atoms"] == 4, r)
    check("flat square is flagged 2D", r["flat_2d"] is True, r["thickness"])


def test_novelty():
    print("--- 3. novelty/diversity fingerprints")
    tri = [[0, 0, 0], [2.4, 0, 0], [1.2, 2.0, 0]]
    fp1 = analysis.fingerprint_of(tri, ["Cu"] * 3, 0, 2)
    fp2 = analysis.fingerprint_of(
        [[0.02, 0, 0], [2.42, 0, 0], [1.22, 2.02, 0]], ["Cu"] * 3, 0, 2)
    fp3 = analysis.fingerprint_of(
        [[0, 0, 0], [2.4, 0, 0], [1.2, 2.9, 0]], ["Cu"] * 3, 0, 2)
    d12 = analysis.fingerprint_distance(fp1, fp2)
    d13 = analysis.fingerprint_distance(fp1, fp3)
    check("near duplicate has a small fingerprint distance",
          d12 is not None and d12 <= 0.1, d12)
    check("another shape is far", d13 is not None and d13 > 0.1, d13)
    nov_same = analysis.novelty_metrics(fp1, [fp2], None)
    nov_new = analysis.novelty_metrics(fp1, [fp3], [fp3])
    check("same as chain is marked",
          nov_same["same_as_chain"] and not nov_same["same_as_reference"],
          nov_same)
    check("novel against chain and reference is marked",
          not nov_new["same_as_chain"] and not nov_new["same_as_reference"]
          and nov_new["nearest_reference_ang"] > 0.1, nov_new)
    iso = analysis.isomer_summary([-1.0, -1.2, -0.9])
    check("isomer summary: count and energy range",
          iso["count"] == 3 and abs(iso["energy_range"] - 0.3) < 1e-9, iso)


def test_report():
    print("--- 4. report section and info panel")
    with tempfile.TemporaryDirectory() as tmp:
        xyz = os.path.join(tmp, "m.xyz")
        with open(xyz, "w", encoding="utf-8") as f:
            f.write("3\nenergy=-4.0 n_atoms=3 dim=3\n"
                    "Cu 0 0 0\nCu 2.4 0 0\nCu 1.2 2.0 0\n")
        a = analysis.analyze_structure(
            [[0, 0, 0], [2.4, 0, 0], [1.2, 2.0, 0]], ["Cu"] * 3)
        a["diversity"] = analysis.novelty_metrics(
            analysis.fingerprint_of([[0, 0, 0], [2.4, 0, 0], [1.2, 2.0, 0]],
                                    ["Cu"] * 3, 0, 2),
            [], [analysis.fingerprint_of([[0, 0, 0], [2.4, 0, 0],
                                          [1.2, 3.0, 0]], ["Cu"] * 3, 0, 2)])
        a["isomer_energy"] = {"count": 2, "energy_range": 0.12}
        summary = [{"n": 3, "energy": -4.0, "energy_per_atom": -1.33,
                    "fmax": 0.01, "min_dist": 2.4, "starts": 2,
                    "distinct": 2, "analysis": a}]
        html = xyz_to_html.structure_to_html(
            xyz, os.path.join(tmp, "p.html"), summary=summary, note="n")
        with open(html, encoding="utf-8") as f:
            text = f.read()
        check("analysis section is in the report",
              "Structure and diversity (diagnostic)" in text)
        check("analysis table has CNA/environment/novelty columns",
              "ico/fcc/hcp/other" in text and "nearest chain" in text
              and "CSP norm" in text)
        check("environment fraction chart is drawn",
              "Local environments, fraction of atoms" in text
              and text.count("<svg") >= 1, text.count("<svg"))
        check("info panel shows coordination/surface/CNA/novelty",
              "Coordination:" in text and "Surface fraction:" in text
              and "Common-neighbor bonds:" in text
              and "Nearest reference fingerprint:" in text)


def main():
    test_cna_and_descriptors()
    test_compound_and_2d()
    test_novelty()
    test_report()
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
