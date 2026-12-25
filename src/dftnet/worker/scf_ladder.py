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

from ..core import log as applog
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

# Do not start another rung with less time than this left in the deadline:
# a rung needs CP2K startup, several SCF steps and the local 3-step check.
# Live 2026-12-25: ot_cg was started with ~170 s of 5400 s left and was killed
# by the deadline timer without printing a single SCF step.
MIN_REMAINING_SEC = 180.0

# --- adaptive first rung ----------------------------------------------------
# The ladder is ordered for the average case. A class that repeatedly fails
# baseline while FULL_ALL succeeds should not pay for baseline every time: the
# worker reads its own results/scf_stats.jsonl and, when the recorded history
# of THIS class is clear enough, starts with ot_diis_full instead.
#
# Rows written from version 2 on have correct cancellation semantics (the
# projection cancels only past the full deadline, 2026-12-21); old cancelled
# rows were killed by phase shares and are ignored, so the old bug cannot
# poison the policy. System failures (OOM, rc=-9, deadline expiry) are
# ignored too: they say nothing about the solver.
ADAPTIVE_STATS_VERSION = 2
ADAPTIVE_ALT = "ot_diis_full"
ADAPTIVE_WINDOW = 40             # last N informative attempts per class
ADAPTIVE_MIN_BASELINE = 4        # baseline informative attempts needed
ADAPTIVE_MAX_BASELINE_RATE = 0.35
ADAPTIVE_MIN_ALT = 2             # ot_diis_full informative attempts needed
ADAPTIVE_MIN_ALT_RATE = 0.50
ADAPTIVE_ALT_MARGIN = 0.15       # alt must beat baseline by this much
ADAPTIVE_TAIL_BYTES = 512 * 1024  # read the tail of a large stats file
ADAPTIVE_SWITCH_ENV = "WORKER_ADAPTIVE_LADDER"


def adaptive_enabled(cfg: dict | None = None) -> bool:
    """Worker-local switch: WORKER_ADAPTIVE_LADDER, then cfg, default on."""
    raw = os.environ.get(ADAPTIVE_SWITCH_ENV)
    if raw is None:
        raw = (cfg or {}).get("adaptive_ladder")
    if raw is None:
        return True
    return str(raw).strip().lower() not in ("0", "false", "off", "no", "")


def _read_stats_rows(path: str, max_bytes: int = ADAPTIVE_TAIL_BYTES) -> list:
    """Read the tail of a JSONL stats file; bad lines and IO errors are skipped."""
    rows: list = []
    if not path:
        return rows
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - max(0, int(max_bytes)))
            f.seek(start)
            data = f.read()
    except OSError as e:
        applog.event(f"scf stats are not readable for the adaptive ladder: {e}",
                     event="scf.stats_read_failed", level="debug", path=path)
        return rows
    if start > 0:
        nl = data.find(b"\n")
        data = data[nl + 1:] if nl >= 0 else b""
    for line in data.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (ValueError, OverflowError, RecursionError):
            applog.event("scf stats line skipped by the adaptive ladder",
                         event="scf.stats_bad_line", level="debug")
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _row_informative(row: dict) -> bool:
    """Did the solver (not the machine or an old phase cap) decide the attempt?"""
    if row.get("event") != "scf.attempt":
        return False
    outcome = row.get("outcome")
    if outcome in ("converged", "prepared"):
        return True
    if outcome == "failed":
        return str(row.get("reason_kind") or "") not in ("system", "task")
    if outcome == "cancelled":
        try:
            version = int(row.get("stats_version") or 0)
        except (TypeError, ValueError):
            version = 0
        if version < ADAPTIVE_STATS_VERSION:
            return False     # pre-fix rows: phase-share kills, not a slow solver
        return str(row.get("reason_kind") or "") not in ("system", "task")
    return False


def _composition_key(value) -> tuple:
    """Stable composition tuple for comparing config and stats rows."""
    if not isinstance(value, dict):
        return ()
    out = []
    for key, count in value.items():
        try:
            n = int(count)
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            out.append((str(key), n))
    return tuple(sorted(out))


def _class_key(values: dict) -> tuple:
    """The class an attempt belongs to (composition included)."""
    try:
        n_atoms = int(values.get("n_atoms") or 0)
    except (TypeError, ValueError):
        n_atoms = 0
    try:
        dim = int(values.get("dim") or 3)
    except (TypeError, ValueError):
        dim = 3
    try:
        multiplicity = int(values.get("multiplicity") or 0)
    except (TypeError, ValueError):
        multiplicity = 0
    try:
        charge = int(values.get("charge") or 0)
    except (TypeError, ValueError):
        charge = 0
    return (str(values.get("system") or values.get("element") or ""),
            _composition_key(values.get("composition")),
            n_atoms, dim, multiplicity, charge,
            str(values.get("solver") or "OT").upper())


def _success_rate(rows: list) -> tuple:
    if not rows:
        return 0, 0.0
    ok = sum(1 for row in rows
             if row.get("outcome") in ("converged", "prepared"))
    return ok, ok / float(len(rows))


def choose_ladder(steps, cfg: dict | None, context: dict | None,
                  stats_path: str | None = None):
    """Maybe move ot_diis_full first using the worker's own history.

    Returns (steps, note). `steps` keeps every rung: the chosen one is moved
    to the front and the rest keep their order (baseline becomes second).
    The default order is untouched unless the class has enough informative
    attempts and the evidence is clear:
      baseline: n >= 4, success <= 35%;
      ot_diis_full: n >= 2, success >= 50%, and better than baseline by >= 15
      percentage points.
    """
    steps = tuple(steps or ())
    if not adaptive_enabled(cfg):
        return steps, ""
    names = [str(step.get("name") or "") for step in steps]
    if "baseline" not in names or ADAPTIVE_ALT not in names:
        return steps, ""
    rows = _read_stats_rows(stats_path or stats_path_of(cfg))
    if not rows:
        return steps, ""
    ctx = dict(context or {})
    ctx.setdefault("solver", str((cfg or {}).get("scf_solver") or "OT"))
    key = _class_key(ctx)
    base_rows = []
    alt_rows = []
    for row in rows:
        if not _row_informative(row):
            continue
        if _class_key(row) != key:
            continue
        strat = str(row.get("strategy") or "")
        if strat == "baseline":
            base_rows.append(row)
        elif strat == ADAPTIVE_ALT:
            alt_rows.append(row)
    base_rows = base_rows[-ADAPTIVE_WINDOW:]
    alt_rows = alt_rows[-ADAPTIVE_WINDOW:]
    b_ok, b_rate = _success_rate(base_rows)
    a_ok, a_rate = _success_rate(alt_rows)
    if len(base_rows) < ADAPTIVE_MIN_BASELINE:
        return steps, ""
    if b_rate > ADAPTIVE_MAX_BASELINE_RATE:
        return steps, ""
    if len(alt_rows) < ADAPTIVE_MIN_ALT:
        return steps, ""
    if a_rate < ADAPTIVE_MIN_ALT_RATE:
        return steps, ""
    if a_rate < b_rate + ADAPTIVE_ALT_MARGIN:
        return steps, ""
    alt = steps[names.index(ADAPTIVE_ALT)]
    rest = tuple(step for i, step in enumerate(steps)
                 if i != names.index(ADAPTIVE_ALT))
    note = (f"SCF ladder: adaptive first rung '{ADAPTIVE_ALT}' for "
            f"{key[0]} n={key[2]} dim={key[3]} mult={key[4]} "
            f"(baseline {b_ok}/{len(base_rows)} converged, "
            f"{ADAPTIVE_ALT} {a_ok}/{len(alt_rows)})")
    return (alt,) + rest, note


def stats_path_of(cfg: dict | None) -> str:
    """stats_path without the env override (kept as one name for callers)."""
    return stats_path(cfg or {})
# A non-convergence refusal that another strategy may fix.
RECOVERABLE_CANCEL = ("scf_stall", "scf_plateau", "scf_rising", "estimate",
                      "diverged")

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
        "stats_version": ADAPTIVE_STATS_VERSION,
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
        "stats_version": ADAPTIVE_STATS_VERSION,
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
