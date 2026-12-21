#!/usr/bin/env python3
"""Bounded-time solver ladder: find a stationary WFN for the consensus SCF.

The consensus profile (``consensus.CP2K_PROFILE``: OT DIIS + FULL_SINGLE_INVERSE,
PBE-D3(BJ), cutoff 600, eps_scf 1e-5) is unchanged and stays in the block header.
The worker may only choose HOW it reaches a stationary state: the master (and
the worker's own precheck) always verifies the submitted WFN with the consensus
profile in ``RESTART_VERIFY_SCF`` steps.

Every rung is element-agnostic and is tried inside the same template deadline:
  * baseline        - the consensus OT DIIS from the start (byte-for-byte old path);
  * ot_diis_full    - OT DIIS with the FULL_ALL preconditioner (much faster on
                      small polar/open-shell clusters such as CuO n=2);
  * smear_prepare   - PREPARATION ONLY: diagonalization with Fermi-Dirac
                      smearing (temperature 3000 K, a fixed magnetic moment
                      mult-1, direct density mixing) for a bounded number of
                      steps. Its WFN has extra MO columns and fractional
                      occupations, so it is NEVER submitted as a result: it is
                      only a density guess for the next rung;
  * smear_finalize  - consensus OT from the smeared density: CP2K truncates the
                      extra MO columns, recalculates integer occupations and
                      runs the consensus profile, producing a consensus-valid
                      WFN (17 columns for CuO n=2) that must pass the local
                      3-step check;
  * ot_cg / ot_cg_full - OT CG variants (3PNT / FULL_ALL 2PNT) as fallbacks;
  * consensus_polish- ... the consensus OT profile from the prepared WFN
                      (the final state must pass the consensus 3-step check).

Each rung also carries a cumulative `phase` share of the template deadline
(and a patient rung may carry `patient_until`). These are SOFT expectations
shown in the projection log, not kill switches: a run is cancelled early only
when its projected finish exceeds the FULL deadline. A rung that is past its
phase share but still fits the deadline is allowed to finish - a live Cu4 run
on 2026-12-21 was killed at 2430 s (45% phase) with 7 steps left and a 2567 s
projection of 5400 s.

A rung is skipped if the previous run left no WFN where it requires one, or if
the remaining deadline is too short. Every attempt writes one JSON line to
``results/scf_stats.jsonl`` (or ``WORKER_SCF_STATS_FILE``): composition, size,
multiplicity, strategy, outcome, reason, steps and time. A failure log line
alone was not enough to see which classes systematically fail.
"""

import json
import os
import threading
import time

from .cp2k_input import CP2K_PARAMS

# Solver keys that a rung may override. They are numerical/path settings: the
# Hamiltonian (PBE-D3(BJ), basis, grid, eps) is untouched and the final WFN is
# always verified with the consensus values.
SOLVER_KEYS = ("scf_solver", "ot_minimizer", "ot_preconditioner",
               "ot_energy_gap", "ot_linesearch")

# `phase` is the cumulative share of the template deadline a rung may use:
# the baseline cannot eat the whole budget before the fallbacks start. The
# full deadline timer still bounds the whole run; `consensus_polish` gets 100%.
# FULL_ALL OT is tried early: on CuO n=2 (mult 2) it reached residual 3.5e-4
# by step 16 against 3.4e-3 for the consensus FULL_SINGLE_INVERSE (same state,
# energy -63.96325 Ha).
# v32 (2026-12-20): the deadline is 5400 s (grid 2.8x heavier) and the
# patient FULL_ALL rung is capped (`patient_until`) so the smear/CG rungs
# get time: live 2D Fe3 (mult 13) crawled with FULL_ALL at residual ~1.8e-4,
# while a 3000 K smear preparation followed by FULL_ALL OT reached 1e-5.
LADDER_STEPS: tuple[dict, ...] = (
    # 45%: the old 60% share wasted too much of a deadline on large
    # open-shell/oxide systems that baseline cannot close (Fe2O3 n=5, CuO n=4,
    # Al2O3 n=10), leaving FULL_ALL too little time; the quick canary results
    # stay the same at 0.45.
    {"name": "baseline", "overrides": {}, "phase": 0.45},
    # FULL_ALL is the best fallback for open-shell/metal systems. It is patient
    # up to 65% of the deadline: the Fe2O3 FULL_ALL rung was killed at the old
    # 85% phase cap 43 s before its estimated finish, but a rung that crawls
    # must leave time for the smear and CG fallbacks.
    {"name": "ot_diis_full", "overrides": {"ot_preconditioner": "FULL_ALL"},
     "phase": 0.60, "patient": True, "patient_until": 0.65},
    # Preparation only: direct-P mixing is the stable choice here; Broyden
    # swings the total energy by several Ha on the near-degenerate CuO dimer
    # (CP2K 2024.3, non-periodic WAVELET). 3000 K smears the near-degenerate
    # shell enough to give a useful density; eps_scf is loose because the
    # final state is verified only after smear_finalize.
    {"name": "smear_prepare",
     "overrides": {"scf_solver": "SMEAR",
                   "mix_method": "DIRECT_P_MIXING",
                   "mix_alpha": 0.05,
                   "smear_temperature": 3000.0},
     "max_scf": 20, "eps_scf": 1e-4, "preparation": True, "phase": 0.78},
    # Consensus OT (DIIS + FULL_ALL: the preconditioner is numerical, the
    # stationary state is verified with the consensus profile by the final
    # polish) from the smeared density; patient up to 95% of the deadline.
    {"name": "smear_finalize",
     "overrides": {"ot_preconditioner": "FULL_ALL"}, "requires_wfn": True,
     "phase": 0.93, "patient": True, "patient_until": 0.95},
    {"name": "ot_cg", "overrides": {"ot_minimizer": "CG",
                                    "ot_linesearch": "3PNT"},
     "phase": 0.96},
    {"name": "ot_cg_full", "overrides": {"ot_minimizer": "CG",
                                         "ot_preconditioner": "FULL_ALL",
                                         "ot_linesearch": "2PNT"},
     "phase": 0.98},
    {"name": "consensus_polish", "overrides": {}, "phase": 1.0,
     "requires_wfn": True},
)

# A template profile whose scf_solver is SMEAR is a validated FINAL solver.
# The OT rung below is only a local density guess (preparation, never
# submitted): at 300 K every tested diagonalisation mixer oscillates or
# crawls from the atomic guess on open-shell CuO (direct-P 0.05 residual
# ~0.2 after 25 steps, Kerker/Broyden 0.01-0.05), while the exact SMEAR
# profile converged in 2 steps (Broyden 0.1/1.5) to 4 steps (direct-P
# 0.05) from the consensus OT WFN (E = -63.972689 Ha, the same stationary
# point).  The final state is always the exact template profile and is
# verified with it (restart_verify_steps: 6 steps for SMEAR).
SMEAR_PROFILE_STEPS: tuple[dict, ...] = (
    # FULL_ALL is the best guess on open-shell/oxide clusters (it is the
    # second OT ladder rung for the same reason); only the density matters,
    # the rung is never submitted.
    {"name": "profile_smear_prep",
     "overrides": {"scf_solver": "OT",
                   "ot_preconditioner": "FULL_ALL"},
     "preparation": True, "phase": 0.70},
    {"name": "profile_smear", "overrides": {}, "patient": True,
     "phase": 1.0},
)

# Do not start another rung with less time than this left in the deadline.
MIN_REMAINING_SEC = 30.0
# A non-convergence refusal that another strategy may fix.
RECOVERABLE_CANCEL = ("scf_stall", "scf_plateau", "estimate", "diverged")

STATS_ENV = "WORKER_SCF_STATS_FILE"
_STATS_LOCK = threading.Lock()


def consensus_solver_cfg(cfg: dict) -> dict:
    """Copy of cfg with the missing solver defaults filled in.

    The v30.2 template profile is consensus data: its solver keys (OT with a
    non-default preconditioner, or the validated SMEAR solver) MUST be kept
    for the local 3-step precheck. Only keys absent from the profile fall
    back to the CP2K_PARAMS defaults, so legacy/direct callers still see the
    consensus OT settings.
    """
    out = dict(cfg or {})
    for key in SOLVER_KEYS:
        if key in CP2K_PARAMS and key not in out:
            out[key] = CP2K_PARAMS[key]
    return out


def remaining_seconds(cancel, now: float | None = None) -> float | None:
    """Seconds left before the template deadline (None when unknown)."""
    deadline_at = getattr(cancel, "deadline_at", None) if cancel is not None else None
    if deadline_at is None:
        return None
    now = time.monotonic() if now is None else float(now)
    return max(0.0, float(deadline_at) - now)


def deadline_expired(cancel) -> bool:
    if cancel is None:
        return False
    if getattr(cancel, "deadline_expired", False):
        return True
    return str(getattr(cancel, "reason", "") or "") == "deadline"


def clear_recoverable_cancel(cancel) -> bool:
    """Clear a solver-stop cancel so the next rung can run; False if terminal."""
    if cancel is None or not cancel.is_set():
        return True
    if deadline_expired(cancel):
        return False
    reason = str(getattr(cancel, "reason", "") or "")
    if reason and reason not in RECOVERABLE_CANCEL:
        return False
    cancel.clear()
    setattr(cancel, "reason", "")
    return True


def stats_path(cfg: dict) -> str:
    """Where the structured SCF attempts are recorded ('' - disabled)."""
    explicit = (os.environ.get(STATS_ENV)
                or (cfg or {}).get("scf_stats_file") or "")
    if str(explicit).strip():
        return str(explicit)
    out_dir = (cfg or {}).get("output_dir")
    if not out_dir:
        return ""
    return os.path.join(os.path.dirname(os.path.abspath(str(out_dir))),
                        "scf_stats.jsonl")


def task_context(task: dict, cfg: dict) -> dict:
    """Small, stable fields that identify a canary/worker failure."""
    task = task or {}
    cfg = cfg or {}
    comp = cfg.get("composition")
    if not isinstance(comp, dict):
        comp = {}
    return {
        "struct_id": str(task.get("struct_id") or ""),
        "system": str(cfg.get("element") or ""),
        "composition": {str(k): int(v) for k, v in comp.items()},
        "n_atoms": int(task.get("n_atoms") or 0),
        "dim": int(task.get("dim") or 3),
        "charge": int(cfg.get("charge") or 0),
        "multiplicity": int(cfg.get("multiplicity") or 0),
    }


def _append_jsonl(path: str, row: dict) -> bool:
    if not path:
        return False
    line = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
    try:
        with _STATS_LOCK:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        return True
    except OSError:
        return False


def record_attempt(cfg: dict, context: dict, *, strategy: str, step: int,
                   ladder_size: int, outcome: str, reason: str = "",
                   reason_kind: str = "", scf_steps=None,
                   elapsed_sec: float = 0.0, max_scf=None,
                   eps_scf=None) -> bool:
    """One JSON line per solver attempt (never raises)."""
    row = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "event": "scf.attempt",
        **dict(context or {}),
        "strategy": str(strategy),
        "solver": str((cfg or {}).get("scf_solver") or "OT").upper(),
        "step": int(step),
        "ladder_size": int(ladder_size),
        "outcome": str(outcome),
        "reason": str(reason or "")[:300],
        "reason_kind": str(reason_kind or ""),
        "scf_steps": scf_steps,
        "elapsed_sec": round(float(elapsed_sec or 0.0), 3),
        "max_scf": max_scf,
        "eps_scf": eps_scf,
    }
    return _append_jsonl(stats_path(cfg), row)


def record_result(cfg: dict, context: dict, *, outcome: str,
                  strategy: str = "", attempts: int = 0,
                  elapsed_sec: float = 0.0, reason: str = "",
                  reason_kind: str = "") -> bool:
    """Final ladder verdict for one structure (one more JSON line)."""
    row = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "event": "scf.result",
        **dict(context or {}),
        "outcome": str(outcome),
        "strategy": str(strategy or ""),
        "solver": str((cfg or {}).get("scf_solver") or "OT").upper(),
        "attempts": int(attempts),
        "elapsed_sec": round(float(elapsed_sec or 0.0), 3),
        "reason": str(reason or "")[:300],
        "reason_kind": str(reason_kind or ""),
    }
    return _append_jsonl(stats_path(cfg), row)
