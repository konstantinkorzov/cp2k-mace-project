#!/usr/bin/env python3
"""Cross-build acceptance check: compute on one CP2K build, verify on another.

  python3 scripts/cross_build_check.py compute WORKDIR
  python3 scripts/cross_build_check.py verify  WORKDIR

The case is the tiny H2O n=3 v8 template (dim 3, nonce 8) with the consensus
profile. `compute` runs the worker DFT path on the local CP2K build and writes
WORKDIR/state.wfn + WORKDIR/cross.json (energy, geometry). `verify` runs the
master 3-step state acceptance on the local (other) build from that WFN and
requires: ok, and |dE| <= 0.02 eV (the peer tolerance). Exit code 0/1.
"""

import json
import os
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from dftnet.protocol import geometry, template as tpl  # noqa: E402
from dftnet.worker import cp2k as cp2k_runner, scf_canary  # noqa: E402

CASE = {"system": "H2O", "composition": {"H": 2, "O": 1}, "n_atoms": 3, "dim": 3}
TOL_EV = 0.02


def _case(workdir: str, tag: str):
    """(template, species, points, worker cfg) of the fixed cross-build case."""
    template = tpl.make_template(
        system="H2O", composition={"H": 2, "O": 1}, dim=3, n_atoms=3, nonce=8,
        base_id="ab" * 32, worker_address=scf_canary.payable(), geom_version=8)
    species, points = geometry.expected_template_geometry(template)
    cfg = scf_canary.case_cfg(CASE, os.path.join(workdir, tag),
                              deadline_sec=900.0)
    cfg["species"] = list(species)
    return template, species, points, cfg


def compute(workdir: str) -> int:
    """Compute the case on this build; save its WFN and energy."""
    template, species, points, cfg = _case(workdir, "build_a")
    t0 = time.time()
    res = cp2k_runner.run_dft_for_single_structure(
        points.tolist(), 3, 3, "xbuild", cfg, force_recompute=True,
        save_wfn=True)
    if res.get("error") or not res.get("scf_converged"):
        print("FAIL compute:", res.get("error"), res.get("scf_converged"),
              res.get("message"))
        return 1
    wfn = res.get("wfn_path")
    if not wfn or not os.path.exists(str(wfn)):
        print("FAIL compute: no WFN file")
        return 1
    shutil.copyfile(str(wfn), os.path.join(workdir, "state.wfn"))
    meta = {"energy_ev": res["energy_ev"],
            "energy_hartree": res.get("energy_hartree"),
            "gap": res.get("gap"), "scf_steps": res.get("scf_steps"),
            "coords": points.tolist(), "species": species,
            "template_hash": template["template_hash"],
            "elapsed": round(time.time() - t0, 1)}
    with open(os.path.join(workdir, "cross.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)
    print(f"computed: E = {meta['energy_ev']:.6f} eV in {meta['scf_steps']} "
          f"steps, {meta['elapsed']} s")
    return 0


def verify(workdir: str) -> int:
    """Accept the saved WFN on this build and compare the energy."""
    with open(os.path.join(workdir, "cross.json"), encoding="utf-8") as f:
        meta = json.load(f)
    wfn = os.path.join(workdir, "state.wfn")
    _template, _species, _points, cfg = _case(workdir, "build_b")
    t0 = time.time()
    res = cp2k_runner.verify_state_from_wfn(
        meta["coords"], wfn, cfg, project="xbuild_verify")
    if not res.get("ok"):
        print("FAIL verify: the state was refused:", res.get("reason"))
        return 1
    delta = abs(float(res["energy_ev"]) - float(meta["energy_ev"]))
    ok = delta <= TOL_EV
    steps = (res.get("scf") or {}).get("steps")
    print(f"verify: E = {res['energy_ev']:.6f} eV, dE = {delta:.6f} eV "
          f"(tol {TOL_EV}), scf steps {steps}, {time.time() - t0:.1f} s -> "
          + ("PASS" if ok else "FAIL"))
    with open(os.path.join(workdir, "verify.json"), "w", encoding="utf-8") as f:
        json.dump({"ok": bool(ok), "energy_a": meta["energy_ev"],
                   "energy_b": res["energy_ev"], "delta_ev": delta,
                   "scf": res.get("scf")}, f, indent=2)
    return 0 if ok else 1


def main(argv: list[str]) -> int:
    """CLI: compute WORKDIR | verify WORKDIR."""
    if len(argv) != 2 or argv[0] not in ("compute", "verify"):
        print(__doc__)
        return 2
    workdir = os.path.abspath(argv[1])
    os.makedirs(workdir, exist_ok=True)
    return compute(workdir) if argv[0] == "compute" else verify(workdir)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
