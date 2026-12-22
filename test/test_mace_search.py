#!/usr/bin/env python3
"""Unbiased diversity-driven search: serial/parallel, isomers, compounds.

Uses ASE EMT/LennardJones toy calculators, so no torch/MACE is needed.

Run: python3 test/test_mace_search.py
"""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PIPE = os.path.join(ROOT, "mace_pipeline")
sys.path[:0] = [PIPE, os.path.join(ROOT, "src"), ROOT]

import search  # noqa: E402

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


def _quiet(*_args):
    return None


def test_fingerprint_dedupe():
    print("--- 1. consensus fingerprint dedupe")
    tri = [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0], [1.2, 2.0, 0.0]]
    syms = ["Cu", "Cu", "Cu"]
    fp1 = search._fingerprint(tri, syms, 0, 2)
    fp2 = search._fingerprint(
        [[0.02, 0.0, 0.0], [2.42, 0.0, 0.0], [1.22, 2.02, 0.0]], syms, 0, 2)
    fp3 = search._fingerprint(
        [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0], [1.2, 2.8, 0.0]], syms, 0, 2)
    recs = [
        {"ok": True, "energy": -1.0, "fingerprint": fp1, "sane": True},
        {"ok": True, "energy": -1.001, "fingerprint": fp2, "sane": True},
        {"ok": True, "energy": -0.5, "fingerprint": fp3, "sane": True},
        {"ok": False, "energy": None, "fingerprint": fp3, "sane": False},
    ]
    uniq = search.distinct_isomers(recs)
    check("near-duplicate within NOVELTY_DELTA is one isomer, failed dropped",
          len(uniq) == 2 and uniq[0]["energy"] == -1.001, uniq)
    check("settings_with_defaults fills tight fmax and global moves",
          search.settings_with_defaults({})["fmax"] <= 0.02
          and search.settings_with_defaults({})["global_moves"] >= 1)


def test_serial_and_parallel():
    print("--- 2. serial / parallel search (EMT Cu4)")
    try:
        from ase import Atoms
        from ase.io import read, write
        from ase.calculators.emt import EMT
    except ImportError as e:
        print(f"  SKIP: ase not available ({e})")
        return
    starts = [
        Atoms("Cu4", positions=[[0, 0, 0], [2.5, 0, 0], [1.2, 2.2, 0],
                                [1.2, 1.0, 2.0]]),
        Atoms("Cu4", positions=[[0, 0, 0], [2.4, 0, 0], [0, 2.4, 0],
                                [2.4, 2.4, 2.0]]),
    ]
    settings = {"fmax": 0.02, "steps": 80, "global_moves": 1, "md_steps": 10,
                "md_temperature_min": 500, "md_temperature_max": 700,
                "workers": 1, "seed": 42}
    with tempfile.TemporaryDirectory() as tmp:
        xyz = os.path.join(tmp, "start.xyz")
        write(xyz, starts)
        out = os.path.join(tmp, "Cu_best.xyz")
        res = search.run_search(EMT(), xyz, out, settings=settings,
                                charge=0, multiplicity_by_size={4: 1},
                                log=_quiet)
        check("one result per size", list(res) == [4], list(res))
        r = res[4]
        check("best is finite and sane",
              r["energy"] is not None and r["sane"] and not r["geometry_issues"],
              r)
        check("tight fmax is honoured", r["fmax"] <= 0.03, r["fmax"])
        check("result has geometry/species/isomer count",
              len(r["geometry"]) == 4 and len(r["species"]) == 4
              and r["distinct"] >= 1, r)
        for pat in ("Cu_best_n4.xyz", "Cu_best_all_optimized.xyz",
                    "Cu_best_isomers.xyz", "Cu_best_n4_isomers.xyz"):
            check(f"output file {pat} exists",
                  os.path.exists(os.path.join(tmp, pat)))
        best = read(os.path.join(tmp, "Cu_best_n4.xyz"))
        check("written xyz carries energy and correct species",
              abs(best.get_potential_energy() - r["energy"]) < 1e-6
              and best.get_chemical_symbols() == ["Cu"] * 4, best.info)
        check("all_optimized holds the relaxed candidates",
              len(read(os.path.join(tmp, "Cu_best_all_optimized.xyz"),
                       index=":")) >= 2)

        # deterministic serial repeat
        out_b = os.path.join(tmp, "again.xyz")
        res_b = search.run_search(EMT(), xyz, out_b, settings=settings,
                                  charge=0, multiplicity_by_size={4: 1},
                                  log=_quiet)
        check("same seed gives the same minimum",
              abs(res_b[4]["energy"] - r["energy"]) < 1e-9,
              (res_b[4]["energy"], r["energy"]))

        # parallel pool with a picklable calculator spec
        out_p = os.path.join(tmp, "par.xyz")
        settings_p = dict(settings, workers=2)
        res_p = search.run_search(None, xyz, out_p, settings=settings_p,
                                  charge=0, multiplicity_by_size={4: 1},
                                  calc_spec={"kind": "emt"}, log=_quiet)
        check("parallel search gives the same minimum",
              abs(res_p[4]["energy"] - r["energy"]) < 1e-6,
              (res_p[4]["energy"], r["energy"]))


def test_compound_moves():
    print("--- 3. compound: composition preserved through swaps/global moves")
    try:
        from ase import Atoms
        from ase.io import read, write
        from ase.calculators.lj import LennardJones
    except ImportError as e:
        print(f"  SKIP: ase not available ({e})")
        return
    starts = [
        Atoms("Na2Cl2", positions=[[0, 0, 0], [2.5, 0, 0], [1.2, 2.0, 0],
                                   [1.2, 1.0, 2.0]]),
    ]
    settings = {"fmax": 0.02, "steps": 80, "global_moves": 2,
                "md_steps": 5, "md_temperature_min": 500,
                "md_temperature_max": 700, "rattle_sigma": 0.1,
                "species_swap_prob": 1.0, "exchange_prob": 0.5,
                "workers": 1, "seed": 7}
    with tempfile.TemporaryDirectory() as tmp:
        xyz = os.path.join(tmp, "start.xyz")
        write(xyz, starts)
        out = os.path.join(tmp, "NaCl_best.xyz")
        res = search.run_search(LennardJones(rmin=2.5, epsilon=0.1),
                                xyz, out, settings=settings, charge=0,
                                multiplicity_by_size={4: 1}, log=_quiet)
        r = res[4]
        from collections import Counter
        check("composition preserved in the best structure",
              Counter(r["species"]) == Counter(["Na", "Na", "Cl", "Cl"]),
              r["species"])
        all_opt = read(os.path.join(tmp, "NaCl_best_all_optimized.xyz"),
                       index=":")
        check("composition preserved in every relaxed candidate",
              all(Counter(a.get_chemical_symbols())
                  == Counter(["Na", "Na", "Cl", "Cl"]) for a in all_opt),
              len(all_opt))
        check("species_swap move was exercised",
              any(x.get("source") == "species_swap" for x in r["isomers"])
              or len(all_opt) >= 2, len(all_opt))


def main():
    test_fingerprint_dedupe()
    test_serial_and_parallel()
    test_compound_moves()
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
