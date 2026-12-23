#!/usr/bin/env python3
"""MACE pipeline: dataset rules, search plan and the report page.

The pipeline used to drop two of the four cluster sizes from training (one spin
state per MODEL) and to search a single hard-coded size; the report then showed
ten dimers with different energies. The rules that fixed that live in
``mace_pipeline/selection.py`` - pure logic, no MACE/torch import - and are
checked here together with the report page (one row per size, E/n, d2E).

Run: python3 test/test_mace_selection.py
"""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PIPE = os.path.join(ROOT, "mace_pipeline")
sys.path[:0] = [PIPE, os.path.join(ROOT, "src"), ROOT]

import selection  # noqa: E402
import xyz_to_html  # noqa: E402

TOTAL = 0
FAILED = 0


def check(name, cond, detail=""):
    """One assertion with a readable line."""
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def frame(n, mult, energy=0.0):
    """A minimal chain frame: the rules only look at n, spin and energy."""
    return {"geometry": [[float(i), 0.0, 0.0] for i in range(n)],
            "multiplicity": mult, "energy": energy, "species": ["Cu"] * n}


def quiet(*_args):
    """A log sink for the rules under test."""


def test_select():
    """per_size keeps every size; auto keeps only the global majority."""
    print("--- 1. the dataset keeps each size's own ground state")
    frames = ([frame(2, 1) for _ in range(3)] + [frame(3, 2) for _ in range(4)]
              + [frame(4, 1) for _ in range(2)] + [frame(5, 2) for _ in range(5)])
    auto = selection.select_frames(frames, "auto", log=quiet)
    check("auto keeps only the global majority (3,5)",
          {len(f["geometry"]) for f in auto} == {3, 5},
          sorted({len(f["geometry"]) for f in auto}))
    per = selection.select_frames(frames, "per_size", log=quiet)
    check("per_size keeps every size 2..5",
          {len(f["geometry"]) for f in per} == {2, 3, 4, 5},
          sorted({len(f["geometry"]) for f in per}))
    check("and each size keeps its own multiplicity",
          all((len(f["geometry"]) in (2, 4)) == (f["multiplicity"] == 1)
              for f in per))
    pinned = selection.select_frames(frames, 2, log=quiet)
    check("an explicit number pins one spin state",
          {f["multiplicity"] for f in pinned} == {2})


def test_sizes():
    """The search covers the dataset and a marked band above it."""
    print("--- 2. the search plan")
    frames = [frame(2, 1), frame(3, 2), frame(4, 1), frame(5, 2)]
    sizes = selection.search_sizes(frames, {"n_atoms": "auto", "extra_sizes": 3},
                                   log=quiet)
    check("auto = dataset (2..5) + 3 above", sizes == [2, 3, 4, 5, 6, 7, 8], sizes)
    capped = selection.search_sizes(
        frames, {"n_atoms": "auto", "extra_sizes": 3, "max_n": 6}, log=quiet)
    check("max_n caps the band", capped == [2, 3, 4, 5, 6], capped)
    check("an explicit list is honoured",
          selection.search_sizes(frames, {"n_atoms": [3, 5]}, log=quiet) == [3, 5])
    check("an explicit number is honoured",
          selection.search_sizes(frames, {"n_atoms": 4}, log=quiet) == [4])
    default = selection.search_sizes(frames, {"n_atoms": "auto"}, log=quiet)
    check("default extra_sizes=0: dataset only, no extrapolation",
          default == [2, 3, 4, 5], default)


def test_health():
    """A minimum must be one cluster, not separate atoms or a collapse."""
    print("--- 2b. geometry sanity")
    chain = [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0], [4.8, 0.0, 0.0]]
    ok = selection.cluster_health(chain, ["Cu"] * 3)
    check("a bonded chain is sane", ok["sane"] and not ok["fragmented"]
          and not ok["too_close"], ok)
    apart = [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0], [10.0, 0.0, 0.0]]
    frag = selection.cluster_health(apart, ["Cu"] * 3)
    check("separate atoms are flagged as fragmented",
          frag["fragmented"] and not frag["sane"], frag)
    dime = [[0.0, 0.0, 0.0], [2.23, 0.0, 0.0]]
    d = selection.cluster_health(dime, ["Cu"] * 2)
    check("a relaxed Cu2 dimer (2.23 A) is sane",
          d["sane"] and not d["too_close"], d)
    close = [[0.0, 0.0, 0.0], [1.2, 0.0, 0.0], [2.4, 0.0, 0.0]]
    short = selection.cluster_health(close, ["Cu"] * 3)
    check("an unphysical short bond is flagged",
          short["too_close"] and not short["sane"], short)


def test_composition():
    """The pipeline works for any composition, not only a pure element."""
    print("--- 2c. arbitrary composition")
    frames = [{"geometry": [[0.0, 0.0, 0.0]] * 5,
               "species": ["Al", "Al", "O", "O", "O"],
               "composition": {"Al": 2, "O": 3},
               "charge": 0, "diameter": 1.8, "dim": 3,
               "multiplicity": 1},
              {"geometry": [[0.0, 0.0, 0.0]] * 10,
               "species": ["Al"] * 4 + ["O"] * 6,
               "composition": {"Al": 2, "O": 3},
               "charge": 0, "diameter": 1.8, "dim": 3,
               "multiplicity": 1}]
    sysinfo = selection.system_metadata(frames, "Al2O3", log=quiet)
    check("formula size and species come from the block composition",
          sysinfo["composition"] == {"Al": 2, "O": 3}
          and sysinfo["formula_size"] == 5
          and sysinfo["species"] == ["Al", "O"], sysinfo)
    sp10 = selection.species_for_size(sysinfo, 10)
    check("n=10 of Al2O3 is 4 Al + 6 O",
          sp10.count("Al") == 4 and sp10.count("O") == 6, sp10)
    try:
        selection.species_for_size(sysinfo, 7)
        bad = False
    except ValueError:
        bad = True
    check("a non-multiple size is refused, not silently made up", bad)
    sizes = selection.search_sizes(frames, {"n_atoms": "auto",
                                            "extra_sizes": 1, "max_n": 20},
                                   log=quiet, step=sysinfo["formula_size"])
    check("compound search sizes stay multiples of the formula (5,10,15)",
          sizes == [5, 10, 15], sizes)
    capped = selection.search_sizes(frames, {"n_atoms": "auto",
                                             "extra_sizes": 1, "max_n": 12},
                                    log=quiet, step=5)
    check("max_n caps compound sizes without inventing n=12",
          capped == [5, 10], capped)
    explicit = selection.search_sizes(frames, {"n_atoms": [5, 7, 10]},
                                     log=quiet, step=5)
    check("an explicit non-formula size is dropped", explicit == [5, 10],
          explicit)
    # an old cache without composition derives the formula from species
    bare = [{"geometry": [[0.0, 0.0, 0.0]] * 2,
             "species": ["Cu", "O"], "charge": 0}]
    s2 = selection.system_metadata(bare, "CuO", log=quiet)
    check("composition falls back to species when the header is missing",
          s2["composition"] == {"Cu": 1, "O": 1}
          and s2["formula_size"] == 2, s2)
    fr = {"geometry": [[0.0, 0.0, 0.0]] * 2}
    check("a frame without species uses the system composition",
          selection.species_for_frame(fr, "CuO", 2, s2) == ["Cu", "O"],
          selection.species_for_frame(fr, "CuO", 2, s2))


def test_fingerprint():
    """The shape fingerprint ignores the frame and catches another isomer."""
    print("--- 3. the minimum is a shape, not a frame")
    a = [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0]]
    b = [[1.0, 1.0, 1.0], [3.4, 1.0, 1.0]]
    check("a translation does not change the shape",
          selection.geometry_fingerprint(a) == selection.geometry_fingerprint(b))
    c = [[0.0, 0.0, 0.0], [3.0, 0.0, 0.0]]
    check("another distance is another shape",
          selection.geometry_fingerprint(a) != selection.geometry_fingerprint(c))
    tri1 = [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0], [1.2, 2.0, 0.0]]
    tri2 = [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0], [1.2, -2.0, 0.0]]
    check("a mirror image has the same fingerprint (distances only)",
          selection.geometry_fingerprint(tri1)
          == selection.geometry_fingerprint(tri2))


def test_distinct():
    """Different starts that fall into one basin are one minimum."""
    print("--- 4. distinct minima, not starts")
    tri = [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0], [1.2, 2.0, 0.0]]
    isomer = [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0], [1.2, 2.2, 0.0]]
    minima = selection.distinct_minima(
        [(-10.0, tri), (-10.0001, tri), (-9.9, isomer)])
    check("two starts of one basin collapse", len(minima) == 2,
          len(minima))
    check("sorted by energy", minima[0][0] <= minima[1][0], minima)


def test_page():
    """The page shows one structure per size and the report table above it."""
    print("--- 5. the report page")
    with tempfile.TemporaryDirectory() as tmp:
        xyz = os.path.join(tmp, "minima.xyz")
        with open(xyz, "w", encoding="utf-8") as f:
            f.write('2\nLattice="0 0 0" energy=-10.5 n_atoms=2 dim=3\n'
                    "Cu 0 0 0\nCu 2.4 0 0\n")
            f.write('3\nLattice="0 0 0" energy=-15.0 n_atoms=3 dim=3\n'
                    "Cu 0 0 0\nCu 2.4 0 0\nCu 1.2 2.0 0\n")
        summary = [
            {"n": 2, "energy": -10.5, "energy_per_atom": -5.25, "fmax": 0.01,
             "min_dist": 2.4, "starts": 4, "distinct": 1, "second_gap_ev": None,
             "delta2_ev": None, "extrapolated": False,
             "dft_best_per_atom": -5.0, "dft_best_gap": 1.25,
             "dft_best_gap_alpha": 1.25, "dft_best_gap_beta": 1.25,
             "dft_best_mag": 0.0, "geometry_issues": []},
            {"n": 3, "energy": -15.0, "energy_per_atom": -5.0, "fmax": 0.02,
             "min_dist": 2.3, "starts": 20, "distinct": 3,
             "second_gap_ev": 0.012, "delta2_ev": 0.002, "extrapolated": True,
             "converged": False, "dft_best_per_atom": None,
             "dft_best_gap": 0.31, "dft_best_mag": 1.0,
             "geometry_issues": ["fragmented"],
             "final_dft": True, "final_e_per_atom": -5.1,
             "final_gap": 0.47, "final_gap_alpha": 0.47,
             "final_gap_beta": 1.40, "final_mag": 0.9,
             "final_s2": 0.75, "model": "foundation"},
        ]
        html = xyz_to_html.structure_to_html(
            xyz, os.path.join(tmp, "p.html"), summary=summary, note="test note")
        with open(html, encoding="utf-8") as f:
            text = f.read()
        check("the report title is there", "Minima by size" in text)
        check("one row per size", text.count("<tr>") >= 3, text.count("<tr>"))
        check("the extrapolated size is marked", "extrapolation" in text)
        check("an unconverged minimum is marked", "BFGS not converged" in text)
        check("the note is shown", "test note" in text)
        check("the gallery holds exactly two structures",
              text.count('"formula"') == 2, text.count('"formula"'))
        check("E/n and d2E curves are drawn", text.count("<svg") >= 2,
              text.count("<svg"))
        check("DFT gap and magnetic moment are shown",
              "gap<sub>DFT</sub>" in text and "μ<sub>DFT</sub>" in text
              and "HOMO-LUMO gap (DFT" in text
              and "Magnetic moment (DFT" in text)
        check("the DFT gap value reaches the info panel",
              "1.2500 eV" in text and "0.4700 eV" in text,
              "DFT gap missing")
        check("the CP2K final single point is used for gap and moment",
              "HOMO-LUMO gap (CP2K on this minimum)" in text
              and "Magnetic moment (CP2K on this minimum)" in text
              and "CP2K(min) E/n" in text
              and "MACE-MP-0" in text, "final CP2K columns missing")
        check("the geometry warning is shown", "fragmented" in text)
        check("the info panel is selectable (panel events are enabled)",
              "pointer-events: auto; user-select: text" in text
              and "cursor: text" in text)
        style = text.split("<style>", 1)[1].split("</style>", 1)[0]
        bad_css = [line.strip() for line in style.splitlines()
                   if line.strip().startswith("# ")]
        check("the stylesheet has no bare '#' comment lines",
              not bad_css, bad_css)
        panel_css = (style.split("#panel {", 1)[1].split("}", 1)[0]
                     if "#panel {" in style else "")
        check("the info panel is a small absolute overlay, not a full-width block",
              "position: absolute" in panel_css
              and "width: 320px" in panel_css, panel_css)


def main():
    """Run the checks; the exit code is the verdict."""
    test_select()
    test_sizes()
    test_health()
    test_composition()
    test_fingerprint()
    test_distinct()
    test_page()
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
