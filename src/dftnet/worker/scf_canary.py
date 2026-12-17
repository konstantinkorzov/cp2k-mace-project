#!/usr/bin/env python3
"""Small, deterministic SCF canary set across the supported chemistry classes.

Not a declaration that every element is safe: it is a cheap representative
probe of the classes (metals, oxides, salt, open-shell oxides, molecules).
Run the real ladder on it after changing the SCF strategy or the profile:

    python3 -m dftnet.worker.scf_canary --quick --deadline 900
    python3 -m dftnet.worker.scf_canary            # full set

Every case uses a fixed template nonce, the production v8 geometry sampler
and the production consensus profile.  (The sampler default is v7 for old
callers; the canary must measure the production path, so it passes
geom_version=8 explicitly: v7 scatter cells are 20-30 A and 3-4x slower.)
Results and per-rung attempts go to ``results/scf_stats.jsonl`` inside the
chosen output directory (a temp dir by default) so a canary run never touches
the live chain.
"""

import argparse
import logging
import os
import sys
import tempfile

from ..core.elements import chemistry_for, get_potential
from ..protocol import consensus, crypto, geometry, pq
from ..protocol import template as tpl
from . import runner
from .cp2k_input import valence_electrons

# (system, composition, n_atoms, dim). n_atoms is a multiple of the formula
# unit; the list covers every class the v8 chemistry/geometry accepts.
CANARY_CASES = (
    {"system": "Cu", "composition": {"Cu": 1}, "n_atoms": 3, "dim": 3},
    {"system": "Cu", "composition": {"Cu": 1}, "n_atoms": 4, "dim": 2},
    {"system": "Fe", "composition": {"Fe": 1}, "n_atoms": 3, "dim": 3},
    {"system": "Au", "composition": {"Au": 1}, "n_atoms": 3, "dim": 2},
    {"system": "MgO", "composition": {"Mg": 1, "O": 1}, "n_atoms": 2,
     "dim": 3},
    {"system": "Al2O3", "composition": {"Al": 2, "O": 3}, "n_atoms": 5,
     "dim": 3},
    {"system": "Fe2O3", "composition": {"Fe": 2, "O": 3}, "n_atoms": 5,
     "dim": 3},
    {"system": "CuO", "composition": {"Cu": 1, "O": 1}, "n_atoms": 2,
     "dim": 3},
    {"system": "NaCl", "composition": {"Na": 1, "Cl": 1}, "n_atoms": 2,
     "dim": 2},
    {"system": "H2O", "composition": {"H": 2, "O": 1}, "n_atoms": 3,
     "dim": 3},
    {"system": "CO2", "composition": {"C": 1, "O": 2}, "n_atoms": 3,
     "dim": 3},
    {"system": "CH4", "composition": {"C": 1, "H": 4}, "n_atoms": 5,
     "dim": 3},
)

_WORKER_ADDRESS = None
CANARY_GEOM_VERSION = consensus.GEOM_VERSION_V8


def payable(seed_byte: int = 0x22) -> str:
    """A valid payout address for the template body (not a payment claim)."""
    seed = bytes([seed_byte]) * 32
    return crypto.address_v2_from_keys(
        crypto.public_key_from_seed(seed),
        pq.public_from_seed(pq.seed_from_ed25519(seed)))


def make_case_template(case: dict, index: int = 0) -> dict:
    """Deterministic template of one canary case."""
    global _WORKER_ADDRESS
    if _WORKER_ADDRESS is None:
        _WORKER_ADDRESS = payable()
    comp = {str(k): int(v) for k, v in (case.get("composition") or {}).items()}
    return tpl.make_template(
        system=str(case["system"]), composition=comp,
        dim=int(case.get("dim") or 3), n_atoms=int(case["n_atoms"]),
        nonce=int(case.get("nonce") or (index + 1)),
        base_id=str(case.get("base_id") or "ab" * 32),
        worker_address=_WORKER_ADDRESS,
        geom_version=CANARY_GEOM_VERSION)


def case_cfg(case: dict, results_root: str, worker_cfg: dict | None = None,
             deadline_sec: float = 900.0) -> dict:
    """Worker task cfg for one canary case (the production profile)."""
    comp = {str(k): int(v) for k, v in (case.get("composition") or {}).items()}
    syms = list(comp)
    potential = (get_potential(syms[0]) if len(syms) == 1 else
                 ", ".join(f"{sym}:{get_potential(sym)}" for sym in syms))
    n_atoms = int(case["n_atoms"])
    formula = sum(comp.values())
    n_valence = sum(valence_electrons(get_potential(sym)) * cnt
                    for sym, cnt in comp.items())
    mult = consensus.multiplicity_for(
        n_atoms, n_valence=n_valence, formula_size=formula,
        charge=0, multiplicity=0, composition=comp,
        chemistry=chemistry_for(comp))
    task_cfg = dict(consensus.CP2K_PROFILE)
    task_cfg.update({
        "hartree_to_ev": consensus.HARTREE_TO_EV,
        "hartree_bohr_to_ev_ang": consensus.HARTREE_BOHR_TO_EV_ANG,
        "element": str(case["system"]),
        "composition": comp,
        "formula_size": formula,
        "potential": potential,
        "charge": 0,
        "multiplicity": mult,
        "n_valence": n_valence,
        "template_deadline_sec": float(deadline_sec),
    })
    cfg = runner._local_cfg(
        task_cfg, runner.PROJECT_ROOT, str(results_root),
        verbose=False, worker_cfg={} if worker_cfg is None else worker_cfg)
    os.makedirs(cfg["output_dir"], exist_ok=True)
    return cfg


def run_case(case: dict, index: int, results_root: str, *,
             deadline_sec: float = 900.0, logger=None) -> dict:
    """Run one case through the live ladder + stall guard (no chain access)."""
    logger = logger or logging.getLogger("scf_canary")
    template = make_case_template(case, index)
    species, points = geometry.expected_template_geometry(template)
    cfg = case_cfg(case, results_root, deadline_sec=deadline_sec)
    from .template_compute import compute_with_runner
    compute = compute_with_runner(
        runner.run_task, cfg, logger, deadline_sec=float(deadline_sec))
    out = compute(template, species, points.tolist()) or {}
    return {
        "system": case["system"], "n_atoms": case["n_atoms"],
        "dim": case.get("dim") or 3, "template_hash": template["template_hash"],
        "ok": bool(out.get("state_path")),
        "error": out.get("error"), "reason_kind": out.get("reason_kind"),
        "scf_steps": out.get("scf_steps"),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="SCF canary set")
    parser.add_argument("--quick", action="store_true",
                        help="only the first five cases")
    parser.add_argument("--deadline", type=float, default=900.0,
                        help="template deadline per case, seconds")
    parser.add_argument("--out", default="",
                        help="results root (default: a new temp directory)")
    parser.add_argument("--list", action="store_true",
                        help="print the cases and exit")
    args = parser.parse_args(argv)
    cases = list(CANARY_CASES[:5] if args.quick else CANARY_CASES)
    if args.list:
        for case in cases:
            sys.stdout.write(str(case) + "\n")
        return 0
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    logger = logging.getLogger("scf_canary")
    out_dir = (os.path.abspath(args.out) if args.out else
               tempfile.mkdtemp(prefix="scf-canary-"))
    os.makedirs(out_dir, exist_ok=True)
    logger.info(f"canary: {len(cases)} cases, output {out_dir}, "
                f"deadline {args.deadline:.0f} s")
    failed = 0
    for i, case in enumerate(cases):
        res = run_case(case, i, out_dir, deadline_sec=args.deadline,
                       logger=logger)
        if not res["ok"]:
            failed += 1
        logger.info(f"canary case {i + 1}/{len(cases)}: {res}")
    stats = os.path.join(out_dir, "scf_stats.jsonl")
    logger.info(f"canary done: {len(cases) - failed}/{len(cases)} ok, "
                f"stats {stats}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
