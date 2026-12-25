#!/usr/bin/env python3
"""v31 deterministic gap pass: global open-shell gap and the CP2K input.

Run: python3 test/test_v31_gap.py
"""

import os
import struct
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.core.elements import get_potential  # noqa: E402
from dftnet.protocol import consensus  # noqa: E402
from dftnet.worker import cp2k_verify, observables  # noqa: E402
from dftnet.worker.cp2k_input import render_cp2k_input  # noqa: E402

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


def make_wfn(path, nspin=2, nao=50, n_occ=11, nset=7):
    """State file fixture in the CP2K Fortran-unformatted format."""
    def rec(data):
        return struct.pack("<i", len(data)) + data + struct.pack("<i", len(data))

    def f8(vals):
        return struct.pack(f"<{len(vals)}d", *vals)

    parts = [
        struct.pack("<5i", nspin, 2, nao, 1, nset),
        struct.pack("<2i", 1, 1),
        struct.pack("<2i", nset, nset),
        struct.pack("<14i", 1, 1, 3, 3, 5, 5, 7, 1, 1, 3, 3, 5, 5, 7),
        struct.pack("<4i", n_occ, n_occ, n_occ + 1, n_occ),
        f8([-0.5 - 0.01 * i for i in range(nspin * n_occ)]),
    ]
    for _spin in range(nspin):
        for _col in range(n_occ):
            parts.append(f8([0.1] * nao))
    parts.append(f8([0.0] * 25))
    with open(path, "wb") as f:
        f.write(b"".join(rec(p) for p in parts))


SPECTRUM_LOG = """
 Eigenvalues of the occupied subspace spin            1
 ---------------------------------------------
      -0.16096458
 Fermi Energy [eV] :   -4.380069

 Eigenvalues of the occupied subspace spin            2
 ---------------------------------------------
      -0.17174792
 Fermi Energy [eV] :   -4.673499

 Lowest Eigenvalues of the unoccupied subspace spin            1
 ---------------------------------------------
      -0.13637837

 Lowest Eigenvalues of the unoccupied subspace spin            2
 ---------------------------------------------
      -0.14965773
"""


def spectrum_tests():
    print("--- global open-shell gap from the diagonalization spectrum ---")
    tmp = tempfile.mkdtemp(prefix="v31_spec_")
    try:
        path = os.path.join(tmp, "gap.out")
        with open(path, "w", encoding="utf-8") as f:
            f.write(SPECTRUM_LOG)
        factor = 27.211386245988
        props = observables.parse_eigenvalues(path, factor)
        check("the spectrum parser returns a result", props is not None, props)
        check("props_version is 2", observables.PROPS_VERSION == 2)
        gap = props.get("homo_lumo_gap_ev")
        check("global gap is min(unocc_a, unocc_b) - max(occ_a, occ_b)",
              gap is not None and abs(gap - 0.307674) < 1e-3, gap)
        check("the spin alpha gap is kept",
              abs(props.get("gap_alpha_ev", 0) - 0.669023) < 1e-3,
              props.get("gap_alpha_ev"))
        check("the spin beta gap is kept",
              abs(props.get("gap_beta_ev", 0) - 0.601108) < 1e-3,
              props.get("gap_beta_ev"))
        check("HOMO is the highest occupied orbital of either spin",
              abs(props.get("homo_ev", 0) - (-4.380067)) < 1e-3,
              props.get("homo_ev"))
        check("LUMO is the lowest unoccupied orbital of either spin",
              abs(props.get("lumo_ev", 0) - (-4.072393)) < 1e-3,
              props.get("lumo_ev"))
        check("Koopmans IP/EA follow the global HOMO/LUMO",
              abs(props.get("ip_koopmans_ev", 0) + props["homo_ev"]) < 1e-9
              and abs(props.get("ea_koopmans_ev", 0) + props["lumo_ev"]) < 1e-9)
        # The old parser took min() of CP2K's per-spin gap lines; that is not
        # the global gap (0.601 vs 0.3077). The v31 parser must not use it.
        check("the gap is not the old min of per-spin gap lines",
              abs(gap - 0.601108) > 0.1)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def input_tests():
    print("--- CP2K gap input and the OT run without virtual orbitals ---")
    cfg = dict(consensus.CP2K_PROFILE)
    cfg.update({"element": "Cu", "potential": get_potential("Cu"),
                "charge": 0, "multiplicity": 1, "species": ["Cu", "Cu"],
                "print_level": "LOW", "grid_backend": "CPU"})
    coords = [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0]]
    gap_inp = render_cp2k_input("gap", coords, cfg, gap_diagonalization=True)
    check("gap pass is ENERGY-only", "RUN_TYPE ENERGY" in gap_inp and "FORCE" not in gap_inp.split("&END GLOBAL")[0])
    check("gap pass uses DIAGONALIZATION", "&DIAGONALIZATION" in gap_inp and "&OT" not in gap_inp)
    check("gap pass has ADDED_MOS from consensus",
          f"ADDED_MOS {consensus.GAP_DIAG_ADDED_MOS}" in gap_inp)
    check("gap pass has MAX_SCF 1",
          f"MAX_SCF {consensus.GAP_DIAG_MAX_SCF}" in gap_inp)
    check("gap pass prints one virtual per spin without cubes",
          "NLUMO 1" in gap_inp and "WRITE_CUBE F" in gap_inp)
    check("gap pass has no force or Mulliken print",
          "&FORCES ON" not in gap_inp and "MULLIKEN" not in gap_inp)
    check("gap pass has no mixing block (MAX_SCF 1 does not use it; saves ~3 GB)",
          "&MIXING" not in gap_inp and "BROYDEN_MIXING" not in gap_inp)
    ot_inp = render_cp2k_input("ot", coords, cfg)
    check("the OT run keeps the OT solver", "&OT" in ot_inp)
    check("the OT run does not ask for unoccupied orbitals",
          "MO_CUBES" not in ot_inp and "NLUMO" not in ot_inp)


FAKE_CP2K = r'''
import os, re, sys
args = sys.argv[1:]
inp = args[args.index("-i") + 1] if "-i" in args else "in.inp"
text = open(inp, encoding="utf-8").read()
m = re.search(r"PROJECT\s+(\S+)", text)
project = m.group(1) if m else "state"
if "DIAGONALIZATION" in text:
    print(" CP2K| version 2024.3 (fake gap)")
    print(" Eigenvalues of the occupied subspace spin            1")
    print(" ---------------------------------------------")
    print("      -0.16096458")
    print(" Fermi Energy [eV] :   -4.380069")
    print(" Eigenvalues of the occupied subspace spin            2")
    print(" ---------------------------------------------")
    print("      -0.17174792")
    print(" Fermi Energy [eV] :   -4.673499")
    print(" Lowest Eigenvalues of the unoccupied subspace spin            1")
    print(" ---------------------------------------------")
    print("      -0.13637837")
    print(" Lowest Eigenvalues of the unoccupied subspace spin            2")
    print(" ---------------------------------------------")
    print("      -0.14965773")
    sys.exit(0)
print(" CP2K| version 2024.3 (fake OT)")
print(" SCF PARAMETERS         Density guess:                                   RESTART")
print(" Number of orbital functions: 50")
print(" Number of molecular orbitals: 50")
print(" Number of occupied orbitals: 11")
print(" Number of electrons: 22")
print(" Number of spin channels: 2")
print("  SCF WAVEFUNCTION OPTIMIZATION")
print("   Step     Update method      Time    Convergence         Total energy    Change")
print("   ----------------------------------------------------------------")
print("      1 OT DIIS     0.15E+00    0.5     0.00000012     -2609.4767334953 -2.61E+03")
print("  *** SCF run converged in     1 steps ***")
print(" ENERGY| Total FORCE_EVAL ( QS ) energy [a.u.]:   -96.0987654321")
with open(project + ".forces", "w", encoding="utf-8") as f:
    f.write(" ATOMIC FORCES in [a.u.]\n")
    for i in range(2):
        f.write(" %6d      1   Cu     0.001000      -0.002000       0.003000\n" % (i + 1))
    f.write(" SUM OF ATOMIC FORCES           0.000000       0.000000       0.000000\n")
'''


def verify_tests():
    print("--- verify_state_from_wfn: OT verdict + deterministic gap pass ---")
    tmp = tempfile.mkdtemp(prefix="v31_gap_")
    try:
        fake = os.path.join(tmp, "fake_cp2k.py")
        with open(fake, "w", encoding="utf-8") as f:
            f.write(FAKE_CP2K)
        wfn = os.path.join(tmp, "state.wfn")
        make_wfn(wfn)
        cfg = {"cp2k_cmd": f"{sys.executable} {fake}",
               "cp2k_timeout_sec": 60,
               "harness": "test",
               "hartree_to_ev": 27.211386245988,
               "hartree_bohr_to_ev_ang": 51.4220674763,
               "element": "Cu", "potential": get_potential("Cu"),
               "charge": 0, "multiplicity": 1,
               "species": ["Cu", "Cu"], "print_level": "LOW",
               "grid_backend": "CPU", "output_dir": tmp,
               "require_restart_read_confirmation": True}
        cfg.update(consensus.CP2K_PROFILE)
        coords = [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0]]
        res = cp2k_verify.verify_state_from_wfn(
            coords, wfn, cfg, project="gapcheck", compute_gap=True)
        check("the state is accepted with the gap pass", res.get("ok"), res.get("reason"))
        check("the gap pass is a separate CP2K run",
              res.get("gap_elapsed") is not None, res.get("gap_elapsed"))
        props = res.get("props") or {}
        check("the deterministic global gap is exposed",
              abs((res.get("gap") or 0) - 0.307674) < 1e-3, res.get("gap"))
        check("the gap pass supplies the occupied spectrum",
              len((props.get("orbital_energies_ev") or {}).get("alpha") or []) == 1)
        no_gap = cp2k_verify.verify_state_from_wfn(
            coords, wfn, cfg, project="nogapcheck", compute_gap=False)
        check("without compute_gap the OT run has no virtual gap",
              no_gap.get("ok") and no_gap.get("gap") is None and no_gap.get("gap_elapsed") is None,
              no_gap.get("gap"))
        # The Master tab console: verify_state_from_wfn keeps its CP2K .out
        # files in live_dir (results/<element>/master_cp2k) for the panel.
        live = os.path.join(tmp, "master_cp2k")
        res_live = cp2k_verify.verify_state_from_wfn(
            coords, wfn, cfg, project="livecheck", compute_gap=True,
            live_dir=live)
        check("the master live CP2K log is kept in live_dir for the panel",
              res_live.get("ok")
              and os.path.getsize(os.path.join(live, "livecheck.out")) > 0
              and os.path.getsize(os.path.join(live, "livecheck_gap.out")) > 0,
              os.listdir(live) if os.path.isdir(live) else None)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def min_cell_tests():
    print("--- cell/vacuum rule: the smallest 2D and 3D clusters keep vacuum ---")
    import numpy as np

    from dftnet.worker.cp2k_input import resolve_cell_size
    cfg = dict(consensus.CP2K_PROFILE)
    # Tiny 2D and 3D pairs: the cell must still leave >= box_padding vacuum.
    cases = [
        [[0, 0, 0], [2.4, 0, 0]],
        [[0, 0, 0], [2.4, 0, 0], [1.2, 2.0, 0]],
        [[0, 0, 0], [2.4, 0, 0], [1.2, 2.0, 1.0]],
    ]
    pad = float(consensus.CP2K_PROFILE["box_padding"])
    for pts in cases:
        arr = np.asarray(pts, dtype=float)
        centered = arr - arr.mean(axis=0)
        diameter = 2.0 * float(np.linalg.norm(centered, axis=1).max())
        side = resolve_cell_size(pts, cfg)
        check(f"n={len(pts)}: cell >= min_cell_size",
              side >= float(consensus.CP2K_PROFILE["min_cell_size"]) - 1e-9, side)
        check(f"n={len(pts)}: vacuum >= box_padding",
              (side - diameter) / 2.0 >= pad - 1e-9,
              (side - diameter) / 2.0)
    check("dim=2 and dim=3 are both in the consensus cycle",
          set(consensus.DIM_CYCLE) == {2, 3})


def main():
    spectrum_tests()
    input_tests()
    verify_tests()
    min_cell_tests()
    print(f"\nTOTAL: {TOTAL - FAILED}/{TOTAL} checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
