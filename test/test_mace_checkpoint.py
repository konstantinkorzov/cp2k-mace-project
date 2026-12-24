#!/usr/bin/env python3
"""MACE pipeline: atomic checkpoints, resume helpers and final-DFT fallback.

No MACE/CP2K/torch: the state file, the automatic max_atoms rule and the
report fallback labels are checked directly.

Run: python3 test/test_mace_checkpoint.py
"""

import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PIPE = os.path.join(ROOT, "mace_pipeline")
sys.path[:0] = [PIPE, os.path.join(ROOT, "src"), ROOT]

import checkpoint  # noqa: E402
import selection  # noqa: E402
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


def test_checkpoint():
    print("--- atomic checkpoint + backup ---")
    with tempfile.TemporaryDirectory() as tmp:
        path = checkpoint.state_path(tmp, "Fe/2")
        check("the state name is file-name-safe",
              os.path.basename(path) == "mace_state_Fe_2.json",
              os.path.basename(path))
        first = {"stage": "search", "complete": False,
                 "search_signature": "sig-a",
                 "results": {"2": {"energy": -1.0}}}
        saved = checkpoint.save_state(path, first)
        check("save_state fills version and timestamp",
              saved.get("version") == checkpoint.STATE_VERSION
              and saved.get("updated_at") is not None)
        check("the state file is written without temp leftovers",
              os.path.isfile(path)
              and not any(n.startswith(os.path.basename(path) + ".tmp-")
                          for n in os.listdir(tmp)))
        second = {"stage": "final_dft", "complete": False,
                  "search_signature": "sig-a",
                  "results": {"2": {"energy": -1.0}, "3": {"energy": -2.0}}}
        checkpoint.save_state(path, second)
        with open(path, encoding="utf-8") as f:
            main = json.load(f)
        with open(path + checkpoint.BAK_SUFFIX, encoding="utf-8") as f:
            backup = json.load(f)
        check("the previous good state is kept as .bak",
              main["stage"] == "final_dft" and backup["stage"] == "search",
              (main.get("stage"), backup.get("stage")))
        loaded, source = checkpoint.load_state(path)
        check("load_state returns the main state",
              loaded["stage"] == "final_dft" and source == path)
        with open(path, "w", encoding="utf-8") as f:
            f.write("{broken json")
        loaded, source = checkpoint.load_state(path)
        check("a corrupted main state falls back to the backup",
              loaded is not None and loaded["stage"] == "search"
              and str(source).endswith(checkpoint.BAK_SUFFIX),
              (loaded and loaded.get("stage"), source))
        checkpoint.remove_state(path)
        check("remove_state removes the state and its backup",
              not os.path.exists(path)
              and not os.path.exists(path + checkpoint.BAK_SUFFIX))


def test_final_dft_max():
    print("--- automatic max_atoms = largest non-extrapolated size ---")
    results = {n: {} for n in (2, 3, 4, 5, 6, 7, 8, 9, 10)}
    check("final DFT stops at the dataset maximum (7)",
          selection.final_dft_max_for(results, 7) == 7)
    check("an explicit limit may only lower the automatic one",
          selection.final_dft_max_for(results, 7, 5) == 5
          and selection.final_dft_max_for(results, 7, 12) == 7)
    check("extrapolated-only results get no final DFT",
          selection.final_dft_max_for({8: {}, 9: {}}, 7) == 0)
    check("a missing dataset maximum disables final DFT",
          selection.final_dft_max_for({2: {}}, 0) == 0)


def _row(n, **kw):
    row = {
        "n": n, "energy": -5.0 * n, "energy_per_atom": -5.0,
        "fmax": 0.01, "min_dist": 2.3, "starts": 20, "distinct": 1,
        "second_gap_ev": None, "delta2_ev": None, "extrapolated": False,
        "converged": True, "geometry_issues": [], "sane": True,
        "analysis": {}, "model": "trained",
        "dft_best": -5.0 * n, "dft_best_per_atom": -5.0,
        "dft_best_gap": 1.111, "dft_best_gap_alpha": None,
        "dft_best_gap_beta": None, "dft_best_mag": 0.5,
        "final_attempted": False, "final_dft": False,
        "final_e_per_atom": None, "final_gap": None,
        "final_gap_error": None, "final_mag": None, "final_error": None,
    }
    row.update(kw)
    return row


def test_report_escaping():
    """Operator/CLI strings never become markup or close the script tag."""
    print("--- report escapes note, atom labels and script JSON ---")
    with tempfile.TemporaryDirectory() as tmp:
        xyz = os.path.join(tmp, "m.xyz")
        label = "</script><script>alert('label')</script>"
        with open(xyz, "w", encoding="utf-8") as f:
            f.write("2\nenergy=-10 n_atoms=2 dim=3\n")
            f.write(f"{label} 0 0 0\n")
            f.write("Cu 2.3 0 0\n")
        note = "<img src=x onerror=alert(1)>"
        summary = [_row(2, geometry_issues=["<b>issue</b>"])]
        html = xyz_to_html.structure_to_html(
            xyz, os.path.join(tmp, "p.html"), summary=summary, note=note)
        text = open(html, encoding="utf-8").read()
        check("the model note is HTML-escaped",
              "<img src=x" not in text and "&lt;img src=x" in text)
        check("geometry issues are HTML-escaped",
              "<b>issue</b>" not in text and "&lt;b&gt;issue&lt;/b&gt;" in text)
        check("atom labels/formula are HTML-escaped in the info block",
              "&lt;/script&gt;" in text
              and "</script><script>alert" not in text)
        check("script JSON cannot contain a raw closing script tag",
              "<\\/script" in text
              and "</script><script>alert" not in text)


def test_report_fallbacks():
    print("--- final DFT failure falls back to pre-MACE DFT and is marked ---")
    with tempfile.TemporaryDirectory() as tmp:
        xyz = os.path.join(tmp, "m.xyz")
        with open(xyz, "w", encoding="utf-8") as f:
            for n in (2, 3, 4):
                f.write(f"{n}\nenergy={-2.0 * n} n_atoms={n} dim=3\n")
                for i in range(n):
                    f.write(f"Cu {2.3 * i:.2f} 0 0\n")
        summary = [
            _row(2, final_attempted=True, final_dft=False,
                 final_error="final CP2K failed (rc=1)",
                 dft_best_gap=1.234, dft_best_mag=0.25),
            _row(3, final_attempted=True, final_dft=True,
                 final_e_per_atom=-4.1, final_gap=0.47, final_mag=1.0,
                 dft_best_gap=9.99, dft_best_mag=0.0),
            _row(4, final_attempted=True, final_dft=True,
                 final_e_per_atom=-3.9, final_gap=None, final_mag=0.0,
                 final_gap_error="gap pass failed (rc=2)",
                 dft_best_gap=0.888),
        ]
        html = xyz_to_html.structure_to_html(
            xyz, os.path.join(tmp, "p.html"), summary=summary, note="n")
        text = open(html, encoding="utf-8").read()
        check("a failed final CP2K is marked in the structure info",
              "Final CP2K DFT on this BFGS minimum failed" in text
              and "rc=1" in text and "BEFORE MACE training" in text)
        check("failed final DFT falls back to the pre-MACE gap value",
              "HOMO-LUMO gap (DFT before MACE, best frame of this size)" in text
              and "1.2340 eV" in text)
        check("the table marks the failed final CP2K row",
              "CP2K(min) failed - pre-MACE DFT shown" in text)
        check("a successful final DFT is still used for the same structure",
              "HOMO-LUMO gap (CP2K on this minimum):</b> 0.4700 eV" in text
              and "Magnetic moment (CP2K on this minimum):</b> 1.0000" in text)
        check("a failed gap pass is marked and falls back to the chain gap",
              "Final CP2K on this minimum is incomplete" in text
              and "gap pass failed (rc=2)" in text
              and "0.8880 eV" in text
              and "CP2K(min) gap failed" in text)


def test_pipeline_helpers():
    print("--- fresh-start cleanup and run signature ---")
    try:
        import run_mace
    except Exception as e:  # noqa: BLE001 - ase is optional for this test
        print(f"  SKIP run_mace helpers: {e}")
        return
    with tempfile.TemporaryDirectory() as tmp:
        for name in ("Cu_start.xyz", "Cu_best_n2.xyz", "Cu_best_minima.xyz",
                     "Cu_train.xyz", "Cu_bfgs.log", "mace_Cu.model",
                     "structures.html", "other.txt"):
            with open(os.path.join(tmp, name), "w", encoding="utf-8") as f:
                f.write("x")
        os.makedirs(os.path.join(tmp, "checkpoints"))
        with open(os.path.join(tmp, "checkpoints", "mace_Cu_run-1.pt"),
                  "w", encoding="utf-8") as f:
            f.write("x")
        keep = os.path.join(tmp, "mace_Cu.model")
        removed = run_mace.clear_previous(tmp, "Cu", keep_model=keep)
        check("a fresh start erases previous MACE results",
              removed >= 6 and not os.path.exists(os.path.join(tmp, "Cu_best_n2.xyz"))
              and not os.path.exists(os.path.join(tmp, "structures.html"))
              and not os.path.exists(
                  os.path.join(tmp, "checkpoints", "mace_Cu_run-1.pt")),
              removed)
        check("an explicitly given model file is kept",
              os.path.exists(keep))
        check("unrelated files are kept",
              os.path.exists(os.path.join(tmp, "other.txt")))
        base = {"search": {"count": 20}, "device": "cpu", "seed": 42}
        sig1 = run_mace.run_signature(base, "Cu", [{"geometry": [[0, 0, 0]],
                                                    "energy": -1.0}], [],
                                      "formation", "per_size", "group", None)
        sig2 = run_mace.run_signature(dict(base, search={"count": 10}), "Cu",
                                      [{"geometry": [[0, 0, 0]],
                                        "energy": -1.0}], [],
                                      "formation", "per_size", "group", None)
        check("changing the search settings changes the checkpoint signature",
              sig1 != sig2)


def main():
    test_checkpoint()
    test_final_dft_max()
    test_report_fallbacks()
    test_report_escaping()
    test_pipeline_helpers()
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
