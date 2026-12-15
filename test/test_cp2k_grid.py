#!/usr/bin/env python3
"""The CP2K input pins the CPU grid backend by default.

CP2K issue #3925: the GPU GRID backend is pathologically slow for forces with
high angular momenta (the Cu DZVP basis has f functions); a GPU-node
verification took ~6 min per block while the same input on the CPU backend
took 75 s.  The developers' workaround is &GRID BACKEND CPU.  A node with a
fast FP64 card can still opt into AUTO/GPU via CP2K_GRID_BACKEND.

No CP2K. Run: python3 test/test_cp2k_grid.py
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.worker import cp2k_input  # noqa: E402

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


def render(cfg_extra=None):
    cfg = {"element": "Cu", "composition": {"Cu": 1}, "charge": 0,
           "multiplicity": 1, "potential": cp2k_input.get_potential("Cu"),
           "atom_diameter": 2.56}
    cfg.update(cfg_extra or {})
    return cp2k_input.render_cp2k_input(
        "grid_test", [[0.0, 0.0, 0.0], [2.56, 0.0, 0.0]], cfg)


def main():
    old_env = os.environ.pop("CP2K_GRID_BACKEND", None)
    try:
        print("--- 1. the default is the CPU grid backend ---")
        text = render()
        check("the input has a GRID section with BACKEND CPU",
              "  &GRID\n    BACKEND CPU\n  &END GRID\n" in text, text[:300])
        check("GRID is inside GLOBAL",
              text.index("&GRID") < text.index("&END GLOBAL"),
              text[:300])
        check("there is exactly one GRID section",
              text.count("&GRID") == 1)

        print("--- 2. a node can override it ---")
        check("cfg grid_backend AUTO is honoured",
              "BACKEND AUTO" in render({"grid_backend": "auto"}))
        check("cfg grid_backend GPU is honoured",
              "BACKEND GPU" in render({"grid_backend": "GPU"}))
        os.environ["CP2K_GRID_BACKEND"] = "gpu"
        check("the CP2K_GRID_BACKEND env is honoured",
              "BACKEND GPU" in render())
        del os.environ["CP2K_GRID_BACKEND"]

        print("--- 3. a bad value is refused, not pasted into the input ---")
        try:
            render({"grid_backend": "GPU\n&END"})
            raised = None
        except ValueError as e:
            raised = str(e)
        check("a garbage backend raises ValueError", raised is not None, raised)
    finally:
        if old_env is not None:
            os.environ["CP2K_GRID_BACKEND"] = old_env

    print()
    print(f"TOTAL: {TOTAL - FAILED}/{TOTAL} checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
