#!/usr/bin/env python3
"""Validation module: pure metrics, dataset stats, reference archive, comparison.

No MACE/torch is imported here: `validate.py` imports them only when a model
evaluation is requested, so the checks run on the offline test image.

Run: python3 test/test_mace_validation.py
"""

import io
import json
import os
import sys
import tarfile
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PIPE = os.path.join(ROOT, "mace_pipeline")
sys.path[:0] = [PIPE, os.path.join(ROOT, "src"), ROOT]

import validate  # noqa: E402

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


def test_metrics():
    print("--- 1. pure metrics")
    st = validate.energy_force_stats([0.01, -0.01], [0.1, -0.1])
    check("energy RMSE is 10 meV/atom",
          abs(st["rmse_e_mev_atom"] - 10.0) < 1e-6, st)
    check("force RMSE is 100 meV/A",
          abs(st["rmse_f_mev_ang"] - 100.0) < 1e-6, st)
    check("empty input is not a crash",
          validate.energy_force_stats([], []) == {"n_energy": 0,
                                                   "n_force_components": 0})
    a = [[0.0, 0.0, 0.0], [2.0, 0.0, 0.0], [1.0, 2.0, 0.0]]
    b = [[0.0, 0.0, 0.0], [2.0, 0.0, 0.0], [1.0, 2.0, 0.0]]
    check("same geometry has zero distance RMSD",
          validate.distance_rmsd(a, b) == 0.0)


def test_dataset():
    print("--- 2. chain dataset stats")
    tri1 = [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0], [1.2, 2.0, 0.0]]
    tri2 = [[0.0, 0.0, 0.0], [2.5, 0.0, 0.0], [1.3, 2.2, 0.0]]
    frames = [
        {"geometry": tri1, "species": ["Cu"] * 3, "composition": {"Cu": 1},
         "energy": -10.0, "forces": [[0, 0, 0]] * 3, "multiplicity": 2,
         "dim": 3, "seq": 1, "binding_per_atom": 1.0, "gap": 0.3, "mag": 1.0},
        {"geometry": tri2, "species": ["Cu"] * 3, "composition": {"Cu": 1},
         "energy": -10.1, "forces": None, "multiplicity": 2,
         "dim": 2, "seq": 2, "binding_per_atom": 1.1, "gap": 0.4, "mag": 1.0},
    ]
    sysinfo = validate.selection.system_metadata(frames, "Cu", log=lambda *_: None)
    st = validate.dataset_stats(frames, sysinfo)
    check("two frames, two distinct fingerprints",
          st["n_frames"] == 2 and st["distinct_fingerprints"] == 2, st)
    check("missing forces counted", st["issues"]["missing_forces"] == 1, st)
    row = st["by_size"]["3"]
    check("size row has health/composition/multiplicity",
          row["sane"] == 2 and row["fragmented"] == 0 and row["too_close"] == 0
          and row["composition_ok"] == 2 and row["multiplicity"] == {2: 2},
          row)
    check("dims are counted", row["dims"] == {2: 1, 3: 1}, row)

    # compound with a wrong atom count is caught
    bad = [{"geometry": [[0.0, 0.0, 0.0]] * 4,
            "species": ["Al", "Al", "O", "O"],
            "composition": {"Al": 2, "O": 3}, "energy": -1.0,
            "forces": None}
           ]
    si2 = validate.selection.system_metadata(bad, "Al2O3", log=lambda *_: None)
    st2 = validate.dataset_stats(bad, si2)
    check("non-formula size and composition mismatch are counted",
          st2["issues"]["non_formula_size"] == 1
          and st2["issues"]["composition_mismatch"] == 1, st2["issues"])


def test_reference():
    print("--- 3. reference archive and comparison")
    tri = [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0], [1.2, 2.0, 0.0]]
    frames = [
        {"geometry": tri, "species": ["Cu"] * 3,
         "composition": {"Cu": 1}, "energy": -10.0, "forces": None,
         "binding_per_atom": 1.1, "gap": 0.3, "mag": 1.0,
         "e_iso_map": {"Cu": -4.0}, "seq": 1},
    ]
    sysinfo = validate.selection.system_metadata(frames, "Cu", log=lambda *_: None)
    reference = {"3": [
        {"id": "Cu/3/1", "energy_dft": -4.4, "energy_relative": 0.0,
         "gap": 0.2, "mag": 1.0, "coords": tri},
        {"id": "Cu/3/2", "energy_dft": -4.0, "energy_relative": 0.4,
         "gap": 0.1, "mag": 1.0, "coords": tri},
    ]}
    cmp = validate.compare_reference(frames, reference, sysinfo)
    row = cmp["rows"][0]
    check("compares the same size", cmp["sizes_compared"] == [3], cmp)
    check("binding difference uses positive binding vs -energy_dft/n",
          abs(row["ref_binding_per_atom_best"] - 4.4 / 3) < 1e-9
          and abs(row["diff_binding_per_atom_vs_best"] - (1.1 - 4.4 / 3)) < 1e-9,
          row)
    check("reference isomer count is kept", row["ref_isomers"] == 2, row)
    check("magnetic moment matches", cmp["summary"]["mag_match"] == 1, cmp)
    check("same geometry has zero rmsd", row["geom_rmsd_vs_ref_best"] == 0.0, row)

    # tiny archive with two elements: only the requested one is extracted
    doc = {
        "0": {"cluster_id": "Cu/3/1", "element_symbol": "Cu", "n_atoms": "3",
              "energy_dft": -4.4, "energy_relative": 0.0,
              "homo_lumo_gap": "0.2", "magnetic_moment": "1.0",
              "structure_xyz": "3;E;Cu 0 0 0;Cu 2.4 0 0;Cu 1.2 2.0 0"},
        "1": {"cluster_id": "Ag/3/1", "element_symbol": "Ag", "n_atoms": "3",
              "energy_dft": -3.0, "energy_relative": 0.0,
              "homo_lumo_gap": "0.3", "magnetic_moment": "1.0",
              "structure_xyz": "3;E;Ag 0 0 0;Ag 2.8 0 0;Ag 1.4 2.4 0"},
    }
    with tempfile.TemporaryDirectory() as tmp:
        raw = json.dumps(doc).encode("utf-8")
        tar_path = os.path.join(tmp, "data.tar.gz")
        with tarfile.open(tar_path, "w:gz") as tar:
            info = tarfile.TarInfo("data_json/data.json")
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
        cache = os.path.join(tmp, "cache")
        got = validate.reference_from_archive(tar_path, "Cu", cache_dir=cache)
        check("archive filters the requested element",
              list(got) == ["3"] and got["3"][0]["id"] == "Cu/3/1"
              and len(got["3"][0]["coords"]) == 3, got)
        check("compact cache is written",
              os.path.exists(os.path.join(cache, "reference_Cu.json")))
        got2 = validate.reference_from_archive(tar_path, "Cu", cache_dir=cache)
        check("second load comes from the cache", got2 == got)


def main():
    test_metrics()
    test_dataset()
    test_reference()
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
