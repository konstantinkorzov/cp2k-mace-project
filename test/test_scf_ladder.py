#!/usr/bin/env python3
"""SCF ladder, stats and canary: offline checks (no CP2K, no network).

Run: python3 test/test_scf_ladder.py
"""

import json
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.protocol import geometry  # noqa: E402
from dftnet.worker import cp2k_input as ci  # noqa: E402
from dftnet.worker import (
    cp2k_log,  # noqa: E402
    cp2k_verify,  # noqa: E402
    scf_canary,  # noqa: E402
)
from dftnet.worker import runner as worker_runner  # noqa: E402
from dftnet.worker import scf_ladder as sl  # noqa: E402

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


class FakeLogger:
    def __init__(self):
        self.lines = []
        self.resets = 0
        self.phases = []

    def set_phase(self, fraction):
        self.phases.append(fraction)

    def info(self, message, *args, **kwargs):
        self.lines.append(("info", str(message)))

    def warning(self, message, *args, **kwargs):
        self.lines.append(("warning", str(message)))

    def error(self, message, *args, **kwargs):
        self.lines.append(("error", str(message)))

    def exception(self, message, *args, **kwargs):
        self.lines.append(("exception", str(message)))

    def reset(self):
        self.resets += 1


def out_stub():
    return {
        "energy_ev": -2.5, "energy_hartree": -0.09,
        "forces_ev_ang": [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]],
        "gap": 0.8, "mag": 0.0, "elapsed": 0.01, "hash": "h",
        "cell_size": 12.0, "cached": False,
        "scf_converged": True, "scf_steps": 7,
    }



def _adaptive_row(strategy, outcome, *, version=2, reason_kind="",
                  reason="", system="Cu", composition=None, n=4, dim=3,
                  mult=1, charge=0, solver="OT", ts="2026-12-21T00:00:00Z"):
    """One synthetic scf.attempt row for the adaptive-ladder tests."""
    return {"ts": ts, "event": "scf.attempt", "stats_version": version,
            "system": system, "composition": composition or {system: 1},
            "n_atoms": n, "dim": dim, "multiplicity": mult, "charge": charge,
            "solver": solver, "strategy": strategy, "outcome": outcome,
            "reason": reason, "reason_kind": reason_kind}


def adaptive_tests(tmp):
    print("--- adaptive first rung from scf_stats.jsonl ---")
    base_cfg = {"output_dir": os.path.join(tmp, "adaptive", "Cu"),
                "scf_solver": "OT"}
    os.makedirs(os.path.dirname(base_cfg["output_dir"]), exist_ok=True)
    stats = os.path.join(os.path.dirname(base_cfg["output_dir"]),
                         "scf_stats.jsonl")
    base_cfg["scf_stats_file"] = stats
    ctx = {"system": "Cu", "composition": {"Cu": 1}, "n_atoms": 4,
           "dim": 3, "multiplicity": 1, "charge": 0, "solver": "OT"}
    steps = sl.LADDER_STEPS

    def judge(rows, cfg=None, context=None, stat_path=None):
        with open(stat_path or stats, "w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row) + "\n")
        return sl.choose_ladder(steps, cfg or base_cfg,
                                context or ctx, stats_path=stat_path)

    # 1. baseline 0/4, FULL_ALL 3/4 -> FULL_ALL first, all rungs kept.
    rows = ([_adaptive_row("baseline", "cancelled", reason_kind="scf",
                           reason="cancelled: the SCF is projected to miss "
                                  "the worker deadline")] * 4
            + [_adaptive_row("ot_diis_full", "converged")] * 3
            + [_adaptive_row("ot_diis_full", "cancelled", reason_kind="scf")])
    picked, note = judge(rows)
    names = [s["name"] for s in picked]
    check("baseline failures + FULL_ALL wins switch the first rung",
          names[0] == "ot_diis_full" and names[1] == "baseline"
          and sorted(names) == sorted(s["name"] for s in steps)
          and "adaptive first rung 'ot_diis_full'" in note
          and "n=4 dim=3 mult=1" in note, (names, note))
    check("the chosen rung keeps its overrides",
          picked[0]["overrides"].get("ot_preconditioner") == "FULL_ALL",
          picked[0])

    # 2. baseline healthy -> untouched.
    rows = ([_adaptive_row("baseline", "converged")] * 5
            + [_adaptive_row("ot_diis_full", "converged")] * 3)
    picked, note = judge(rows)
    check("a healthy baseline stays first",
          [s["name"] for s in picked] == [s["name"] for s in steps]
          and note == "", (picked[0]["name"], note))

    # 3. too few baseline samples -> no switch.
    rows = ([_adaptive_row("baseline", "cancelled", reason_kind="scf")] * 3
            + [_adaptive_row("ot_diis_full", "converged")] * 4)
    picked, note = judge(rows)
    check("fewer than 4 baseline attempts do not switch",
          picked[0]["name"] == "baseline" and note == "", note)

    # 4. too few FULL_ALL samples -> no switch.
    rows = ([_adaptive_row("baseline", "cancelled", reason_kind="scf")] * 5
            + [_adaptive_row("ot_diis_full", "converged")])
    picked, note = judge(rows)
    check("one FULL_ALL attempt is not enough evidence",
          picked[0]["name"] == "baseline" and note == "", note)

    # 5. FULL_ALL weak -> no switch.
    rows = ([_adaptive_row("baseline", "cancelled", reason_kind="scf")] * 5
            + [_adaptive_row("ot_diis_full", "converged")]
            + [_adaptive_row("ot_diis_full", "cancelled", reason_kind="scf")] * 3)
    picked, note = judge(rows)
    check("a weak FULL_ALL record does not switch",
          picked[0]["name"] == "baseline" and note == "", note)

    # 6. system failures and old phase-share cancels are ignored.
    rows = ([_adaptive_row("baseline", "failed", reason_kind="system",
                           reason="CP2K error (rc=-9)")] * 6
            + [_adaptive_row("baseline", "cancelled", version=1,
                             reason_kind="scf",
                             reason="cancelled: the SCF is projected to "
                                    "miss the worker deadline")] * 6
            + [_adaptive_row("ot_diis_full", "converged")] * 4)
    picked, note = judge(rows)
    check("OOM and pre-fix phase cancellations do not count as baseline failures",
          picked[0]["name"] == "baseline" and note == "",
          [s["name"] for s in picked[:2]])

    # 7. real solver failures on new rows do count (failed scf).
    rows = ([_adaptive_row("baseline", "failed", reason_kind="scf",
                           reason="state is not stationary")] * 4
            + [_adaptive_row("ot_diis_full", "converged")] * 2)
    picked, note = judge(rows)
    check("new-version solver failures switch the first rung",
          picked[0]["name"] == "ot_diis_full" and note, note)

    # 8. another class (n, dim, mult, composition, solver) does not leak.
    for label, other in (
            ("n", dict(n=5)), ("dim", dict(dim=2)), ("mult", dict(mult=2)),
            ("composition", dict(composition={"Cu": 2})),
            ("solver", dict(solver="SMEAR"))):
        rows = ([_adaptive_row("baseline", "cancelled", reason_kind="scf",
                               **other)] * 6
                + [_adaptive_row("ot_diis_full", "converged", **other)] * 4)
        picked, note = judge(rows)
        check(f"stats of another {label} do not affect this class",
              picked[0]["name"] == "baseline" and note == "",
              (label, note))

    # 9. switch off by env.
    rows = ([_adaptive_row("baseline", "cancelled", reason_kind="scf")] * 6
            + [_adaptive_row("ot_diis_full", "converged")] * 4)
    os.environ[sl.ADAPTIVE_SWITCH_ENV] = "0"
    try:
        picked, note = judge(rows)
    finally:
        os.environ.pop(sl.ADAPTIVE_SWITCH_ENV, None)
    check("WORKER_ADAPTIVE_LADDER=0 keeps the old order",
          picked[0]["name"] == "baseline" and note == "", note)

    # 10. missing / corrupt / truncated stats never raise.
    missing = os.path.join(tmp, "adaptive", "missing.jsonl")
    picked, note = sl.choose_ladder(steps, base_cfg, ctx,
                                    stats_path=missing)
    check("a missing stats file keeps baseline",
          picked[0]["name"] == "baseline" and note == "", note)
    corrupt = os.path.join(tmp, "adaptive", "corrupt.jsonl")
    with open(corrupt, "wb") as f:
        f.write(b"\xff\xfe not json\n{\"event\": \"scf.attempt\"\n")
        f.write((json.dumps(_adaptive_row("ot_diis_full", "converged")) + "\n").encode())
    try:
        picked, note = sl.choose_ladder(steps, base_cfg, ctx,
                                        stats_path=corrupt)
        ok = picked[0]["name"] == "baseline"
    except Exception as e:  # noqa: BLE001
        ok, note = False, f"{type(e).__name__}: {e}"
    check("a corrupt stats file is skipped without raising", ok, note)

    # 11. the runner picks the adaptive first rung and logs the reason.
    stats_run = os.path.join(tmp, "adaptive", "runner_stats.jsonl")
    with open(stats_run, "w", encoding="utf-8") as f:
        for row in ([_adaptive_row("baseline", "cancelled", reason_kind="scf",
                                   n=2)] * 4
                    + [_adaptive_row("ot_diis_full", "converged", n=2)] * 3):
            f.write(json.dumps(row) + "\n")
    wfn = os.path.join(tmp, "adaptive", "state.wfn")
    with open(wfn, "wb") as f:
        f.write(b"wfn")
    calls = []
    orig_run = worker_runner.cp2k_runner.run_dft_for_single_structure
    orig_verify = worker_runner.cp2k_verify.verify_state_from_wfn

    def fake_run(coords, n_atoms, dim, struct_id, cfg, **kw):
        calls.append(dict(cfg))
        out = out_stub()
        out["wfn_path"] = wfn
        return out

    worker_runner.cp2k_runner.run_dft_for_single_structure = fake_run
    worker_runner.cp2k_verify.verify_state_from_wfn = (
        lambda coords, path, cfg, **kw: {"ok": True})
    try:
        task = {"struct_id": "tadaptive", "n_atoms": 2, "dim": 3,
                "geometry": [[0, 0, 0], [2.5, 0, 0]],
                "species": ["Cu", "Cu"], "seed": None}
        rcfg = {"element": "Cu", "composition": {"Cu": 1},
                "potential": "GTH-PBE-q11", "charge": 0, "multiplicity": 1,
                "output_dir": os.path.join(tmp, "adaptive", "Cu"),
                "hartree_to_ev": 27.211, "hartree_bohr_to_ev_ang": 51.422,
                "cp2k_timeout_sec": 60, "verbose_cp2k": False,
                "scf_stats_file": stats_run}
        logger = FakeLogger()
        cancel = threading.Event()
        cancel.deadline_at = time.monotonic() + 100.0
        cancel.deadline_expired = False
        ok, data = worker_runner.run_task(task, rcfg, logger, cancel=cancel)
        check("run_task starts with FULL_ALL when the class history says so",
              ok and calls
              and calls[0].get("ot_preconditioner") == "FULL_ALL",
              (ok, calls[:1]))
        check("the adaptive choice is logged",
              any("adaptive first rung 'ot_diis_full'" in msg
                  for kind, msg in logger.lines if kind == "info"),
              [m for k, m in logger.lines if k == "info"][:3])
    finally:
        worker_runner.cp2k_runner.run_dft_for_single_structure = orig_run
        worker_runner.cp2k_verify.verify_state_from_wfn = orig_verify



def deadline_policy_tests():
    print("--- max_scf removed, restart grace, eps sync ---")
    from dftnet.worker.template_compute import (
        _StallWatch, compute_with_runner, ESTIMATE_AFTER_STEPS)

    class Q:
        def __init__(self):
            self.warns = []
            self.infos = []

        def info(self, message="", *a, **k):
            self.infos.append(str(message))

        def warning(self, message="", *a, **k):
            self.warns.append(str(message))

    coords = [[0.0, 0.0, 0.0], [2.5, 0.0, 0.0]]
    base = {"element": "Cu", "species": ["Cu", "Cu"], "output_dir": "/tmp",
            "hartree_to_ev": 27.211}
    text = ci.render_cp2k_input("p", coords, base)
    check("a production run without max_scf gets the non-binding CP2K ceiling",
          f"MAX_SCF {ci.SCF_STEP_CEILING}" in text
          and ci.SCF_STEP_CEILING >= 100_000,
          [ln.strip() for ln in text.splitlines() if "MAX_SCF" in ln])
    check("an explicit max_scf (preparation/verification) is still honored",
          "MAX_SCF 20" in ci.render_cp2k_input("p", coords, base, max_scf=20))

    seen = {}

    def fake_run_task(task, cfg, logger, cancel=None):
        seen.update(cfg)
        return False, {"error": True, "message": "probe"}

    tmpl = {"template_hash": "ab" * 32, "n_atoms": 2,
            "cp2k_params": {"eps_scf": 1e-5, "max_scf": 200}}
    compute_with_runner(fake_run_task, {"output_dir": "/tmp", "element": "Cu"},
                        Q(), deadline_sec=30)(tmpl, ["Cu", "Cu"], coords)
    check("the legacy template-profile max_scf is not passed to the run",
          "max_scf" not in seen, seen.get("max_scf"))
    with open(os.path.join(ROOT, "src", "worker.json"), encoding="utf-8") as f:
        wj = json.load(f)
    check("worker.json no longer has the obsolete max_scf setting",
          "max_scf" not in wj.get("cp2k", {}), wj.get("cp2k"))

    # After a WFN restart the stats are reset and the projection is logged
    # and applied already at the first 5-step window (no grace window): the
    # panel shows its live progress line even on short resumed runs.
    check("projection starts at the first ESTIMATE_AFTER_STEPS window",
          ESTIMATE_AFTER_STEPS == 5, ESTIMATE_AFTER_STEPS)
    ev = threading.Event()
    q = Q()
    w = _StallWatch(q, ev, eps_scf=1e-5, deadline_sec=100.0,
                    estimate_steps=5)
    w._run_started = time.monotonic() - 90.0
    w.restart_projection()
    conv = 0.1
    for i in range(1, 6):
        w.info(f"  | {i:4d}   {conv:.3e}    -100.00000000    -1.00e-03   10.0")
        conv *= 0.8
    check("projection is logged at the 5th step after a WFN restart",
          any("SCF projection after 5 steps:" in m and "elapsed" in m
              and "eta" in m for m in q.infos),
          q.infos[-3:])
    check("the 5-step projection cancels a run that misses the deadline",
          ev.is_set() and getattr(ev, "reason", "") == "estimate",
          (getattr(ev, "reason", ""), q.warns))

    # Five step-to-step rises of conv in a row cancel the run even while the
    # energy still falls (live 2026-12-24: ot_diis_full crept up ~2%/step).
    ev3 = threading.Event()
    q3 = Q()
    w3 = _StallWatch(q3, ev3, eps_scf=1e-5, deadline_sec=100000.0,
                     estimate_steps=5)
    conv3 = 2.0e-5
    for i in range(1, 6):          # steps 1..5: 4 rises, not enough
        w3.info(f"  | {i:4d}   {conv3:.3e}    -100.00000000    -1.00e-05   10.0")
        conv3 *= 1.02
    check("four rising steps in a row do not cancel yet",
          not ev3.is_set(), (getattr(ev3, "reason", ""), q3.warns))
    w3.info(f"  |    6   {conv3:.3e}    -100.00000000    -1.00e-05   10.0")
    check("the fifth rising step in a row cancels the run as scf_rising",
          ev3.is_set() and getattr(ev3, "reason", "") == "scf_rising"
          and any("SCF convergence is rising" in m for m in q3.warns),
          (getattr(ev3, "reason", ""), q3.warns[-2:]))

    # A drop resets the counter; reset() (a new ladder rung) does too.
    ev4 = threading.Event()
    q4 = Q()
    w4 = _StallWatch(q4, ev4, eps_scf=1e-5, deadline_sec=100000.0,
                     estimate_steps=1000)
    conv4 = 5.0e-5
    for i in range(1, 5):
        w4.info(f"  | {i:4d}   {conv4:.3e}    -100.00000000    -1.00e-06   10.0")
        conv4 *= 1.02
    conv4 *= 0.9
    w4.info(f"  |    5   {conv4:.3e}    -100.00000000    -1.00e-06   10.0")
    for i in range(6, 10):
        w4.info(f"  | {i:4d}   {conv4:.3e}    -100.00000000    -1.00e-06   10.0")
        conv4 *= 1.02
    check("a single drop resets the rising counter",
          not ev4.is_set(), (getattr(ev4, "reason", ""), q4.warns))
    w4.reset()
    w4.info(f"  |   11   {conv4:.3e}    -100.00000000    -1.00e-06   10.0")
    check("reset() (a new rung) clears the rising counter too",
          not ev4.is_set(), getattr(ev4, "reason", ""))

    ev2 = threading.Event()
    q2 = Q()
    w2 = _StallWatch(q2, ev2, eps_scf=1e-5, deadline_sec=100000.0,
                     estimate_steps=1000)
    w2.set_eps(1e-6)
    for i in range(1, 17):
        w2.info(f"  | {i:4d}   2.000e-05    -100.00000000    -0.00e+00   1.0")
    check("set_eps makes the stall guard use the attempt eps (1e-6 retry)",
          ev2.is_set() and getattr(ev2, "reason", "") == "scf_stall",
          (getattr(ev2, "reason", ""), q2.warns))

    # Live 2026-12-25: a slowing tail. The average over 30 steps said ~4 steps
    # left (fits 5400 s); the last 10 steps (0.95x each) say ~18 steps.
    ev11 = threading.Event()
    quiet11 = Q()
    w11 = _StallWatch(quiet11, ev11, eps_scf=1e-5, deadline_sec=5400.0,
                      estimate_steps=5)
    w11.set_phase(0.45)
    w11.reset()
    conv = 3.75e-2
    for i in range(1, 31):
        if i == 30:
            w11._run_started = time.monotonic() - 3740.0
        if i <= 20:
            if i > 1:
                conv *= 0.7
        else:
            conv *= 0.95
        w11.info(f"  | {i:4d}   {conv:.3e}    -288.28{i:06d}    -1.00e-05   120.0")
    check("the projection uses the recent window, not the first step",
          ev11.is_set() and getattr(ev11, "reason", "") == "estimate"
          and any("(last 10 step(s))" in m for m in quiet11.infos),
          (getattr(ev11, "reason", ""), quiet11.infos[-2:]))

    # Live 2026-12-25 ot_diis_full rung: 5227 s spent, ~3 SCF steps left,
    # projected 6238 s with the 3-step check; SCF progress 91% -> grace.
    ev12 = threading.Event()
    base12 = time.monotonic()
    setattr(ev12, "deadline_at", base12 - 5227.0 + 5400.0)
    quiet12 = Q()
    w12 = _StallWatch(quiet12, ev12, eps_scf=1e-5, deadline_sec=5400.0,
                      estimate_steps=5)
    w12._run_started = base12 - 5227.0
    w12.reset()
    vals12 = [(2.61e-4, 262.7), (1.96e-4, 229.8), (1.22e-4, 118.8),
              (5.22e-5, 115.5), (4.00e-5, 121.8)]
    for i, (cv12, dt12) in enumerate(vals12, 1):
        w12.info(f"  | {i:4d}   {cv12:.3e}    -288.282{i:05d}    -1.00e-05   {dt12:.1f}")
    check("SCF progress past 90% gets the final stretch even when the check misses",
          not ev12.is_set()
          and float(getattr(ev12, "deadline_at", 0.0)) > base12 + 600.0
          and any("done: finishing" in m for m in quiet12.infos),
          (ev12.is_set(), quiet12.warns[-2:], quiet12.infos[-2:]))

    # Live 2026-12-30 Cu11: the SCF converged in 57 steps at 4831 s; the local
    # 3-step check ended 94 s before the 5400 s deadline and failed (residual
    # 1.98e-5 > 1e-5); the eps/10 retry was killed by the timer and the whole
    # run was lost. A converged SCF finishes its local check tail past the
    # 5400 s deadline, up to FINAL_STRETCH_CAP (1.5x from the template start).
    ev13 = threading.Event()
    base13 = time.monotonic()
    setattr(ev13, "deadline_at", base13 + 240.0)     # 5160 s of 5400 s spent
    quiet13 = Q()
    w13 = _StallWatch(quiet13, ev13, eps_scf=1e-5, deadline_sec=5400.0,
                      estimate_steps=5)
    w13._run_started = base13 - 5160.0
    w13.info("    |   *** SCF run converged in    57 steps ***")
    check("a converged SCF moves the hard deadline out to the tail budget",
          float(getattr(ev13, "deadline_at", 0.0)) > base13 + 2500.0
          and not ev13.is_set()
          and any("finishing the local check" in m for m in quiet13.infos),
          (float(getattr(ev13, "deadline_at", 0.0)) - base13,
           quiet13.infos[-2:]))
    check("finish_tail is idempotent",
          w13.finish_tail() is True
          and float(getattr(ev13, "deadline_at", 0.0)) > base13 + 2500.0
          and sum("finishing the local check" in m
                  for m in quiet13.infos) == 1, quiet13.infos[-3:])
    # The eps/10 retry is a slow SCF from the converged state: its projection
    # is far past the 5400 s deadline, but inside the tail budget (8100 s)
    # it must never cancel the run.
    w13.set_eps(1e-6)
    w13.restart_projection()
    conv13 = 8.0e-5
    stop13 = 0
    for i in range(1, 11):
        conv13 *= 0.95
        w13.info(f"  | {i:4d}   {conv13:.3e}    -576.0{i:05d}    "
                 f"-1.00e-05   85.0")
        if ev13.is_set():
            stop13 = i
            break
    check("the local check tail is not cancelled by the SCF projection",
          stop13 == 0 and not ev13.is_set(),
          (stop13, getattr(ev13, "reason", ""), quiet13.warns[-2:]))
    check("the tail projection keeps the panel line and names the tail budget",
          any("SCF projection after 5 steps:" in m and "tail budget" in m
              and "eta " in m for m in quiet13.infos),
          quiet13.infos[-3:])


def tail_grace_tests(tmp):
    print("--- a converged SCF finishes its local check tail past the deadline ---")
    from dftnet.worker.template_compute import _StallWatch

    wfn = os.path.join(tmp, "tail_state.wfn")
    with open(wfn, "wb") as f:
        f.write(b"wfn")
    calls = []
    checks = []
    orig_run = worker_runner.cp2k_runner.run_dft_for_single_structure
    orig_verify = worker_runner.cp2k_verify.verify_state_from_wfn

    def fake_run(coords, n_atoms, dim, struct_id, cfg, **kw):
        calls.append({"cfg": dict(cfg), "restart": kw.get("restart_wfn")})
        logger = cfg.get("progress")
        if len(calls) == 1 and callable(logger):
            # CP2K steps, then convergence: the step lines stop there and the
            # forces + local check remain, exactly as in the live Cu11 run.
            for i in range(1, 6):
                logger(f"    | {i:4d}   {1e-2 * 0.3 ** (i - 1):.2e}    "
                       f"-576.0{i}    -1.00e-05   85.0")
            logger("    |   *** SCF run converged in    57 steps ***")
        out = out_stub()
        out["wfn_path"] = wfn
        return out

    def fake_verify(coords, path, cfg, **kw):
        checks.append(dict(kw))
        if len(checks) == 1:
            return {"ok": False,
                    "reason": "the state does not converge in 3 steps "
                              "(last residual 1.977e-05, eps_scf=1e-05); "
                              "not stationary for this geometry/method"}
        return {"ok": True}

    worker_runner.cp2k_runner.run_dft_for_single_structure = fake_run
    worker_runner.cp2k_verify.verify_state_from_wfn = fake_verify
    try:
        task = {"struct_id": "ttail", "n_atoms": 2, "dim": 3,
                "geometry": [[0, 0, 0], [2.5, 0, 0]],
                "species": ["Cu", "Cu"], "seed": None}
        rcfg = {"element": "Cu", "composition": {"Cu": 1},
                "potential": "GTH-PBE-q11", "charge": 0, "multiplicity": 1,
                "output_dir": os.path.join(tmp, "Cu"),
                "hartree_to_ev": 27.211, "hartree_bohr_to_ev_ang": 51.422,
                "eps_scf": 1e-5,
                "cp2k_timeout_sec": 60, "verbose_cp2k": False,
                "scf_stats_file": os.path.join(tmp, "tail_stats.jsonl")}
        os.makedirs(rcfg["output_dir"], exist_ok=True)
        cancel = threading.Event()
        cancel.deadline_at = time.monotonic() + 240.0
        cancel.deadline_expired = False
        base_logger = FakeLogger()
        watch = _StallWatch(base_logger, cancel, eps_scf=1e-5,
                            deadline_sec=5400.0, estimate_steps=5)
        watch._run_started = time.monotonic() - 5160.0
        ok, data = worker_runner.run_task(task, rcfg, watch, cancel=cancel)
        check("the failed local check is retried and the run is submitted",
              ok and data.get("scf_converged") and len(calls) == 2,
              (ok, data, len(calls)))
        check("the eps/10 retry continues from the converged state",
              len(calls) == 2 and calls[1]["restart"] == wfn
              and abs(float(calls[1]["cfg"].get("eps_scf") or 0)
                      - 1e-6) < 1e-12,
              calls[1:])
        check("both local checks receive the cancel event",
              len(checks) == 2 and all(c.get("cancel") is cancel
                                       for c in checks), checks)
        check("the deadline is moved out to the 1.5x tail budget",
              float(getattr(cancel, "deadline_at", 0.0))
              > time.monotonic() + 2500.0 and not cancel.is_set(),
              (float(getattr(cancel, "deadline_at", 0.0)) - time.monotonic(),
               getattr(cancel, "reason", "")))
        check("the tail grace and the passed check are logged",
              any("finishing the local check" in m
                  for _k, m in base_logger.lines)
              and any("local 3-step check passed" in m
                      for _k, m in base_logger.lines),
              [m for _k, m in base_logger.lines][-6:])

        # A check stopped by the cancel event is a cancellation, not a
        # "not stationary" verdict: no eps/10 retry is started.
        calls.clear()
        checks.clear()

        def fake_verify_cancel(coords, path, cfg, **kw):
            checks.append(dict(kw))
            ev = kw.get("cancel")
            if ev is not None:
                ev.deadline_expired = True
                ev.reason = "deadline"
                ev.set()
            return {"ok": False, "cancelled": True,
                    "reason": "cancelled: the run deadline expired"}

        worker_runner.cp2k_verify.verify_state_from_wfn = fake_verify_cancel
        cancel2 = threading.Event()
        cancel2.deadline_at = time.monotonic() + 240.0
        cancel2.deadline_expired = False
        watch2 = _StallWatch(FakeLogger(), cancel2, eps_scf=1e-5,
                             deadline_sec=5400.0, estimate_steps=5)
        watch2._run_started = time.monotonic() - 5160.0
        ok2, data2 = worker_runner.run_task(task, rcfg, watch2, cancel=cancel2)
        check("a check stopped by the deadline cancels instead of retrying",
              not ok2 and len(calls) == 1 and len(checks) == 1
              and data2.get("message") == "cancelled: the run deadline expired"
              and data2.get("cancel_reason") == "deadline",
              (ok2, len(calls), len(checks), data2))
    finally:
        worker_runner.cp2k_runner.run_dft_for_single_structure = orig_run
        worker_runner.cp2k_verify.verify_state_from_wfn = orig_verify


def main():
    print("--- solver profile and CP2K input rungs ---")
    base = {"element": "Cu", "species": ["Cu", "Cu"], "output_dir": "/tmp",
            "hartree_to_ev": 27.211}
    solver = sl.consensus_solver_cfg({
        "ot_minimizer": "CG", "ot_preconditioner": "FULL_ALL",
        "ot_linesearch": "2PNT", "scf_solver": "SMEAR", "keep": 1})
    check("consensus_solver_cfg keeps the exact template profile solver",
          solver["ot_minimizer"] == "CG"
          and solver["ot_preconditioner"] == "FULL_ALL"
          and solver["ot_linesearch"] == "2PNT"
          and solver["scf_solver"] == "SMEAR" and solver["keep"] == 1, solver)
    defaults = sl.consensus_solver_cfg({"keep": 1})
    check("missing solver keys get the consensus defaults",
          defaults["scf_solver"] == ci.CP2K_PARAMS["scf_solver"]
          and defaults["ot_minimizer"] == ci.CP2K_PARAMS["ot_minimizer"]
          and defaults["ot_preconditioner"]
          == ci.CP2K_PARAMS["ot_preconditioner"], defaults)

    coords = [[0.0, 0.0, 0.0], [2.5, 0.0, 0.0]]
    ot_text = ci.render_cp2k_input("p", coords, base, max_scf=10)
    check("the default OT block still has the consensus minimizer",
          "      &OT\n" in ot_text
          and "        MINIMIZER DIIS\n" in ot_text
          and "        PRECONDITIONER FULL_SINGLE_INVERSE\n" in ot_text
          and "      &END OT\n" in ot_text, ot_text[:400])
    smear_text = ci.render_cp2k_input(
        "p", coords, dict(base, scf_solver="SMEAR"), max_scf=10)
    check("the SMEAR rung renders diagonalization + smearing",
          "&DIAGONALIZATION" in smear_text and "&MIXING" in smear_text
          and "&SMEAR ON" in smear_text
          and "ELECTRONIC_TEMPERATURE 300" in smear_text
          and "&OT" not in smear_text, smear_text[:500])
    smear_mult = ci.render_cp2k_input(
        "p", coords, dict(base, scf_solver="SMEAR", multiplicity=2), max_scf=10)
    check("the SMear block keeps integer per-spin electron counts",
          "FIXED_MAGNETIC_MOMENT -1" in smear_mult, smear_mult[:500])
    smear_singlet = ci.render_cp2k_input(
        "p", coords, dict(base, scf_solver="SMEAR", multiplicity=1), max_scf=10)
    check("a singlet SMear also keeps integer spin counts",
          "FIXED_MAGNETIC_MOMENT -1" in smear_singlet, smear_singlet[:500])
    smear_direct = ci.render_cp2k_input(
        "p", coords, dict(base, scf_solver="SMEAR",
                          mix_method="DIRECT_P_MIXING", mix_alpha=0.05,
                          smear_temperature=3000.0), max_scf=10)
    check("direct-P mixing renders without Broyden keys",
          "METHOD DIRECT_P_MIXING" in smear_direct
          and "ALPHA 0.05" in smear_direct
          and "ELECTRONIC_TEMPERATURE 3000" in smear_direct
          and "NBROYDEN" not in smear_direct, smear_direct[:700])
    smear_kerker = ci.render_cp2k_input(
        "p", coords, dict(base, scf_solver="SMEAR", multiplicity=2,
                          mix_method="KERKER_MIXING", mix_alpha=0.1,
                          mix_beta=1.5), max_scf=10)
    check("Kerker smearing renders BETA and the fixed moment",
          "METHOD KERKER_MIXING" in smear_kerker
          and "BETA 1.5" in smear_kerker
          and "FIXED_MAGNETIC_MOMENT -1" in smear_kerker, smear_kerker[:700])
    try:
        ci.render_cp2k_input("p", coords, dict(base, scf_solver="BAD"),
                             max_scf=10)
        bad_ok = False
    except ValueError:
        bad_ok = True
    check("an unknown solver is refused", bad_ok)

    check("ladder starts with the consensus baseline",
          sl.LADDER_STEPS[0]["name"] == "baseline"
          and not sl.LADDER_STEPS[0]["overrides"])
    check("ladder ends with the consensus polish",
          sl.LADDER_STEPS[-1]["name"] == "consensus_polish"
          and sl.LADDER_STEPS[-1].get("requires_wfn"))
    check("the smear rung is bounded by max_scf",
          any(s["overrides"].get("scf_solver") == "SMEAR"
              and int(s.get("max_scf") or 0) > 0 for s in sl.LADDER_STEPS))
    names = [s["name"] for s in sl.LADDER_STEPS]
    smear = sl.LADDER_STEPS[names.index("smear_prepare")]
    finalize = sl.LADDER_STEPS[names.index("smear_finalize")]
    check("the smear rung is a preparation, never a result",
          smear.get("preparation") is True
          and smear["overrides"].get("scf_solver") == "SMEAR"
          and float(smear.get("eps_scf") or 0) > 1e-6
          and not smear.get("requires_wfn"), smear)
    check("FULL_ALL and the final smearing OT are patient rungs",
          sl.LADDER_STEPS[names.index("ot_diis_full")].get("patient") is True
          and finalize.get("patient") is True,
          (sl.LADDER_STEPS[names.index("ot_diis_full")], finalize))
    check("the smear preparation uses stable direct-P mixing and 3000 K",
          smear["overrides"].get("mix_method") == "DIRECT_P_MIXING"
          and float(smear["overrides"].get("smear_temperature") or 0) == 3000.0
          and float(smear["overrides"].get("mix_alpha") or 0) == 0.05, smear)
    check("a consensus OT finalize (FULL_ALL preconditioner) follows the "
          "smear preparation",
          names.index("smear_finalize") == names.index("smear_prepare") + 1
          and finalize["overrides"].get("ot_preconditioner") == "FULL_ALL"
          and not finalize.get("preparation")
          and finalize.get("requires_wfn"), finalize)
    check("the final consensus polish has no solver overrides",
          not sl.LADDER_STEPS[-1]["overrides"])
    check("patient rungs are capped so fallbacks keep time",
          float(sl.LADDER_STEPS[names.index("ot_diis_full")]
                .get("patient_until") or 1.0) <= 0.70
          and float(finalize.get("patient_until") or 1.0) <= 0.95)
    check("FULL_ALL OT is an early rung before CG variants",
          "ot_diis_full" in names and names.index("ot_diis_full")
          < names.index("ot_cg")
          and sl.LADDER_STEPS[names.index("ot_diis_full")]["overrides"].get(
              "ot_preconditioner") == "FULL_ALL")
    phases = [float(s.get("phase") or 1.0) for s in sl.LADDER_STEPS]
    check("the ladder rungs have increasing deadline phases",
          phases == sorted(phases) and phases[0] < 1.0 and phases[-1] == 1.0,
          phases)

    print("--- deadline and cancellable rungs ---")
    ev = threading.Event()
    ev.reason = "estimate"
    ev.deadline_at = time.monotonic() + 10.0
    ev.set()
    left = sl.remaining_seconds(ev)
    check("remaining seconds come from the deadline attribute",
          left is not None and 0 < left <= 10.0, left)
    check("a solver stop is recoverable",
          sl.clear_recoverable_cancel(ev) and not ev.is_set()
          and ev.reason == "")
    ev2 = threading.Event()
    ev2.reason = "deadline"
    ev2.deadline_expired = True
    ev2.set()
    check("an expired deadline is terminal",
          not sl.clear_recoverable_cancel(ev2) and ev2.is_set())
    ev3 = threading.Event()
    ev3.reason = "master moved"
    ev3.set()
    check("an external cancel is terminal",
          not sl.clear_recoverable_cancel(ev3) and ev3.is_set())

    print("--- projection after a ladder reset does not double count time ---")
    from dftnet.worker.template_compute import _StallWatch

    class Quiet:
        def __init__(self):
            self.warns = []
            self.infos = []
            self.phases = []

        def info(self, message="", *a, **k):
            self.infos.append(str(message))

        def warning(self, message, *a, **k):
            self.warns.append(str(message))

        def set_phase(self, fraction):
            self.phases.append(fraction)

    ev4 = threading.Event()
    quiet = Quiet()
    watch = _StallWatch(quiet, ev4, eps_scf=1e-6, deadline_sec=1000.0,
                        estimate_steps=5)
    watch._run_started = time.monotonic() - 400.0
    watch.reset()
    conv = 0.1
    for i in range(1, 6):
        watch.info(f"  | {i:4d}   {conv:.3e}    -100.00000000    -1.00e-03   10.0")
        conv *= 0.1
    check("the projection compares total time against the full deadline",
          not ev4.is_set() and not quiet.warns, quiet.warns)

    ev5 = threading.Event()
    quiet5 = Quiet()
    w5 = _StallWatch(quiet5, ev5, eps_scf=1e-6, deadline_sec=1000.0,
                     estimate_steps=5)
    w5._run_started = time.monotonic() - 400.0
    w5.set_phase(0.5)          # phase cap 500 s: ~890 s total would miss it
    w5.reset()
    conv = 0.1
    for i in range(1, 6):
        w5.info(f"  | {i:4d}   {conv:.3e}    -100.00000000    -1.00e-03   10.0")
        conv *= 0.8
    check("a rung past its phase share keeps running while it fits the deadline",
          not ev5.is_set() and not quiet5.warns, quiet5.warns)
    # same trajectory with the full deadline is not cancelled (~890 < 1000)
    ev6 = threading.Event()
    quiet6 = Quiet()
    w6 = _StallWatch(quiet6, ev6, eps_scf=1e-6, deadline_sec=1000.0,
                     estimate_steps=5)
    w6._run_started = time.monotonic() - 400.0
    w6.set_phase(1.0)
    w6.reset()
    conv = 0.1
    for i in range(1, 6):
        w6.info(f"  | {i:4d}   {conv:.3e}    -100.00000000    -1.00e-03   10.0")
        conv *= 0.8
    check("the full phase still allows a run that fits the deadline",
          not ev6.is_set() and not quiet6.warns, quiet6.warns)

    ev7 = threading.Event()
    quiet7 = Quiet()
    w7 = _StallWatch(quiet7, ev7, eps_scf=1e-6, deadline_sec=1000.0,
                     estimate_steps=5)
    w7._run_started = time.monotonic() - 400.0
    w7.set_patient(True)
    w7.set_phase(0.5)          # phase 500 s, full deadline 1000 s
    w7.reset()
    conv = 0.1
    for i in range(1, 6):
        w7.info(f"  | {i:4d}   {conv:.3e}    -100.00000000    -1.00e-03   10.0")
        conv *= 0.8
    check("a patient rung is not killed by its phase if it fits the deadline",
          not ev7.is_set() and not quiet7.warns, quiet7.warns)
    ev8 = threading.Event()
    quiet8 = Quiet()
    w8 = _StallWatch(quiet8, ev8, eps_scf=1e-6, deadline_sec=1000.0,
                     estimate_steps=5)
    w8._run_started = time.monotonic() - 400.0
    w8.set_patient(True, 0.6)  # a patient rung capped at 600 s
    w8.set_phase(0.5)
    w8.reset()
    conv = 0.1
    for i in range(1, 6):
        w8.info(f"  | {i:4d}   {conv:.3e}    -100.00000000    -1.00e-03   10.0")
        conv *= 0.8
    check("a patient rung past patient_until keeps running while it fits the deadline",
          not ev8.is_set() and not quiet8.warns, quiet8.warns)

    # A run projected past the FULL deadline is still cancelled early, even
    # when the phase share is long gone (the fallback needs the remaining time).
    ev9 = threading.Event()
    quiet9 = Quiet()
    w9 = _StallWatch(quiet9, ev9, eps_scf=1e-6, deadline_sec=1000.0,
                     estimate_steps=5)
    w9._run_started = time.monotonic() - 950.0
    w9.set_phase(0.5)
    w9.reset()
    conv = 0.1
    for i in range(1, 6):
        w9.info(f"  | {i:4d}   {conv:.3e}    -100.00000000    -1.00e-03   10.0")
        conv *= 0.8
    check("a projection past the full deadline is cancelled",
          ev9.is_set() and getattr(ev9, "reason", "") == "estimate"
          and any("> 1000 s" in w for w in quiet9.warns), quiet9.warns)

    # Regression for live 2026-12-21: Cu4 baseline, 25 steps, 1820 s spent,
    # 72.8 s/step, conv 3.57e-02 -> 6.85e-05, projected ~2567 s of 5400 s,
    # phase 45% = 2430 s. The run MUST continue (7 steps left).
    ev10 = threading.Event()
    quiet10 = Quiet()
    w10 = _StallWatch(quiet10, ev10, eps_scf=1e-5, deadline_sec=5400.0,
                      estimate_steps=5)
    w10._run_started = time.monotonic() - 1820.0
    w10.set_phase(0.45)
    w10.reset()
    conv = 3.57e-2
    for i in range(1, 26):
        w10.info(f"  | {i:4d}   {conv:.3e}    -191.96{i:05d}    -1.00e-05   72.8")
        conv *= 0.7707
    check("live Cu4: 7 steps left of 5400 s is NOT cancelled by the 2430 s phase",
          not ev10.is_set() and not quiet10.warns
          and any("still fits the 5400 s deadline" in m
                  for m in quiet10.infos), (quiet10.warns, quiet10.infos[-3:]))

    print("--- structured failure statistics ---")
    tmp = tempfile.mkdtemp(prefix="scf-ladder-")
    stats = os.path.join(tmp, "stats.jsonl")
    cfg = {"output_dir": os.path.join(tmp, "Cu")}
    ctx = sl.task_context(
        {"struct_id": "t123", "n_atoms": 3, "dim": 2},
        {"element": "Cu", "composition": {"Cu": 1},
         "charge": 0, "multiplicity": 2})
    sl.record_attempt(cfg, ctx, strategy="baseline", step=0, ladder_size=5,
                      outcome="cancelled", reason="projected",
                      reason_kind="scf", scf_steps=5, elapsed_sec=12.5,
                      max_scf=200, eps_scf=1e-6)
    sl.record_result(cfg, ctx, outcome="failed", strategy="baseline",
                     attempts=1, elapsed_sec=12.5, reason="projected",
                     reason_kind="scf")
    used = sl.stats_path(cfg)
    check("stats default beside the results root",
          used == os.path.join(tmp, "scf_stats.jsonl"), used)
    rows = [json.loads(x) for x in open(used, encoding="utf-8")
            if x.strip()]
    check("an attempt row carries the canary fields",
          len(rows) == 2 and rows[0]["event"] == "scf.attempt"
          and rows[0]["system"] == "Cu" and rows[0]["n_atoms"] == 3
          and rows[0]["dim"] == 2 and rows[0]["multiplicity"] == 2
          and rows[0]["strategy"] == "baseline"
          and rows[0]["outcome"] == "cancelled", rows)
    check("a result row closes the attempt", rows[1]["event"] == "scf.result")
    os.environ[sl.STATS_ENV] = stats
    try:
        cfg2 = {"output_dir": os.path.join(tmp, "x")}
        check("the stats path can be overridden by env",
              sl.stats_path(cfg2) == stats)
    finally:
        os.environ.pop(sl.STATS_ENV, None)

    print("--- the runner climbs the ladder inside one deadline ---")
    wfn = os.path.join(tmp, "state.wfn")
    with open(wfn, "wb") as f:
        f.write(b"wfn")
    calls = []
    checks = []
    orig_run = worker_runner.cp2k_runner.run_dft_for_single_structure
    orig_verify = worker_runner.cp2k_verify.verify_state_from_wfn

    def fake_run(coords, n_atoms, dim, struct_id, cfg, **kw):
        calls.append({"cfg": dict(cfg), "force": kw.get("force_recompute"),
                      "restart": kw.get("restart_wfn")})
        if len(calls) == 1:
            cancel = kw.get("cancel")
            if cancel is not None:
                cancel.reason = "estimate"
                cancel.set()
            return {"error": True, "cancelled": True,
                    "cancel_reason": "estimate", "rc": -1, "wfn_path": None}
        out = out_stub()
        out["wfn_path"] = wfn
        return out

    def fake_verify(coords, path, cfg, **kw):
        checks.append(dict(cfg))
        return {"ok": True}

    worker_runner.cp2k_runner.run_dft_for_single_structure = fake_run
    worker_runner.cp2k_verify.verify_state_from_wfn = fake_verify
    try:
        task = {"struct_id": "tladder", "n_atoms": 2, "dim": 3,
                "geometry": [[0, 0, 0], [2.5, 0, 0]],
                "species": ["Cu", "Cu"], "seed": None}
        rcfg = {"element": "Cu", "composition": {"Cu": 1},
                "potential": "GTH-PBE-q11", "charge": 0, "multiplicity": 1,
                "output_dir": os.path.join(tmp, "Cu"),
                "hartree_to_ev": 27.211, "hartree_bohr_to_ev_ang": 51.422,
                "cp2k_timeout_sec": 60, "verbose_cp2k": False,
                "scf_stats_file": os.path.join(tmp, "ladder.jsonl")}
        os.makedirs(rcfg["output_dir"], exist_ok=True)
        cancel = threading.Event()
        cancel.deadline_at = time.monotonic() + 600.0
        cancel.deadline_expired = False
        logger = FakeLogger()
        ok, data = worker_runner.run_task(task, rcfg, logger, cancel=cancel)
        check("a cancelled baseline is rescued by the next rung",
              ok and data.get("scf_converged") and len(calls) == 2,
              (ok, data, len(calls)))
        check("the second rung uses the FULL_ALL OT strategy",
              calls[1]["cfg"].get("ot_preconditioner") == "FULL_ALL"
              and calls[1]["cfg"].get(
                  "ot_minimizer", ci.CP2K_PARAMS["ot_minimizer"]) == "DIIS",
              calls[1]["cfg"])
        check("a ladder rung ignores the old result cache",
              calls[1]["force"] is True, calls[1])
        check("the local 3-step check still uses the consensus solver",
              checks and checks[0].get("ot_minimizer") == "DIIS"
              and checks[0].get("ot_preconditioner") == "FULL_SINGLE_INVERSE"
              and checks[0].get("scf_solver") == "OT", checks[:1])
        check("the stall watch is reset between rungs", logger.resets == 1)
        check("each rung gets its deadline phase",
              logger.phases[:2] == [0.45, 0.60], logger.phases)
        lrows = [json.loads(x) for x in
                 open(rcfg["scf_stats_file"], encoding="utf-8") if x.strip()]
        check("both attempts and the final result are recorded",
              [r["event"] for r in lrows] == ["scf.attempt", "scf.attempt",
                                                "scf.result"]
              and lrows[0]["strategy"] == "baseline"
              and lrows[0]["outcome"] == "cancelled"
              and lrows[1]["strategy"] == "ot_diis_full"
              and lrows[1]["outcome"] == "converged"
              and lrows[2]["outcome"] == "converged", lrows)

        # Live 2026-12-25: a rung must not start with ~170 s of the deadline
        # left (ot_cg was killed by the timer without a single SCF step).
        calls.clear()
        cancel_short = threading.Event()
        cancel_short.deadline_at = time.monotonic() + 100.0
        cancel_short.deadline_expired = False
        logger_short = FakeLogger()
        ok_short, _data_short = worker_runner.run_task(
            task, rcfg, logger_short, cancel=cancel_short)
        check("a rung is not started with less than MIN_REMAINING_SEC left",
              not ok_short and len(calls) == 1
              and any("stopped before 'ot_diis_full'" in m
                      for _l, m in logger_short.lines)
              and sl.MIN_REMAINING_SEC >= 180.0,
              (ok_short, len(calls), sl.MIN_REMAINING_SEC,
               [m for _l, m in logger_short.lines][-3:]))
    finally:
        worker_runner.cp2k_runner.run_dft_for_single_structure = orig_run
        worker_runner.cp2k_verify.verify_state_from_wfn = orig_verify

    calls = []
    checks = []

    def fake_deadline(coords, n_atoms, dim, struct_id, cfg, **kw):
        calls.append(dict(cfg))
        cancel = kw.get("cancel")
        if cancel is not None:
            cancel.deadline_expired = True
            cancel.reason = "deadline"
            cancel.set()
        return {"error": True, "cancelled": True,
                "cancel_reason": "deadline", "rc": -1, "wfn_path": None}

    worker_runner.cp2k_runner.run_dft_for_single_structure = fake_deadline
    worker_runner.cp2k_verify.verify_state_from_wfn = fake_verify
    try:
        logger = FakeLogger()
        cancel = threading.Event()
        cancel.deadline_at = time.monotonic() + 100.0
        cancel.deadline_expired = False
        ok, data = worker_runner.run_task(task, rcfg, logger, cancel=cancel)
        check("an expired deadline stops the ladder",
              not ok and len(calls) == 1, (ok, len(calls)))
    finally:
        worker_runner.cp2k_runner.run_dft_for_single_structure = orig_run
        worker_runner.cp2k_verify.verify_state_from_wfn = orig_verify

    print("--- a converged smearing run is still only a preparation ---")
    calls2 = []
    checks2 = []

    def fake_smear_run(coords, n_atoms, dim, struct_id, cfg, **kw):
        calls2.append({"cfg": dict(cfg), "restart": kw.get("restart_wfn")})
        if len(calls2) <= 2:
            cancel = kw.get("cancel")
            if cancel is not None:
                cancel.reason = "estimate"
                cancel.set()
            return {"error": True, "cancelled": True,
                    "cancel_reason": "estimate", "rc": -1, "wfn_path": None}
        out = out_stub()
        out["wfn_path"] = wfn
        return out

    def fake_verify2(coords, path, cfg, **kw):
        checks2.append(dict(cfg))
        return {"ok": True}

    worker_runner.cp2k_runner.run_dft_for_single_structure = fake_smear_run
    worker_runner.cp2k_verify.verify_state_from_wfn = fake_verify2
    # The smearing ladder is a CP2K <= 2026.1 behaviour (2026.2 aborts an OT
    # restart with the extra smeared MOs); pin the version for this section.
    orig_version2 = worker_runner.cp2k_runner.cp2k_version
    worker_runner.cp2k_runner.cp2k_version = lambda cfg: "2024.3"
    try:
        task2 = {"struct_id": "tsmear", "n_atoms": 2, "dim": 3,
                 "geometry": [[0, 0, 0], [2.5, 0, 0]],
                 "species": ["Cu", "Cu"], "seed": None}
        stats2 = os.path.join(tmp, "smear.jsonl")
        rcfg2 = {"element": "Cu", "composition": {"Cu": 1},
                 "potential": "GTH-PBE-q11", "charge": 0, "multiplicity": 1,
                 "output_dir": os.path.join(tmp, "Cu"),
                 "hartree_to_ev": 27.211, "hartree_bohr_to_ev_ang": 51.422,
                 "cp2k_timeout_sec": 60, "verbose_cp2k": False,
                 "scf_stats_file": stats2}
        os.makedirs(rcfg2["output_dir"], exist_ok=True)
        logger2 = FakeLogger()
        cancel2 = threading.Event()
        cancel2.deadline_at = time.monotonic() + 600.0
        cancel2.deadline_expired = False
        ok, data = worker_runner.run_task(task2, rcfg2, logger2,
                                          cancel=cancel2)
        check("the ladder reaches the smearing preparation and finalizes it",
              ok and len(calls2) == 4, (ok, len(calls2)))
        prep_cfg = calls2[2]["cfg"]
        check("smear preparation runs loose and is never prechecked",
              prep_cfg.get("scf_solver") == "SMEAR"
              and prep_cfg.get("mix_method") == "DIRECT_P_MIXING"
              and float(prep_cfg.get("smear_temperature") or 0) == 3000.0
              and prep_cfg.get("mix_alpha") == 0.05
              and float(prep_cfg.get("max_scf") or 0) == 20
              and float(prep_cfg.get("eps_scf") or 0) == 1e-4, prep_cfg)
        check("a converged SMEAR WFN is not verified or submitted",
              len(checks2) == 1 and calls2[2]["cfg"].get("scf_solver")
              == "SMEAR", checks2)
        fin = calls2[3]["cfg"]
        check("the finalize rung is OT DIIS (FULL_ALL preconditioner) "
              "from the smeared WFN",
              fin.get("scf_solver", ci.CP2K_PARAMS["scf_solver"]) == "OT"
              and fin.get("ot_minimizer", ci.CP2K_PARAMS["ot_minimizer"])
              == "DIIS"
              and fin.get("ot_preconditioner",
                          ci.CP2K_PARAMS["ot_preconditioner"])
              == "FULL_ALL"
              and float(fin.get("eps_scf") or 0) == 1e-6
              and calls2[3]["restart"] == wfn, calls2[3])
        check("the local 3-step check runs on the consensus OT result",
              len(checks2) == 1 and checks2[0].get("scf_solver") == "OT"
              and checks2[0].get("ot_preconditioner") == "FULL_SINGLE_INVERSE")
        check("the logger says the smear rung was only a preparation",
              any("prepared a density" in m for _l, m in logger2.lines))
        rows2 = [json.loads(x) for x in open(stats2, encoding="utf-8")
                 if x.strip()]
        check("stats record prepared then converged",
              [r["outcome"] for r in rows2 if r["event"] == "scf.attempt"]
              == ["cancelled", "cancelled", "prepared", "converged"], rows2)
    finally:
        worker_runner.cp2k_runner.run_dft_for_single_structure = orig_run
        worker_runner.cp2k_verify.verify_state_from_wfn = orig_verify
        worker_runner.cp2k_runner.cp2k_version = orig_version2

    print("--- a validated SMEAR template profile: OT guess then exact profile ---")
    smear_calls = []
    smear_checks = []

    def fake_smear_profile(coords, n_atoms, dim, struct_id, cfg, **kw):
        smear_calls.append({"cfg": dict(cfg),
                            "restart": kw.get("restart_wfn")})
        out = out_stub()
        out["wfn_path"] = wfn
        return out

    def fake_smear_verify(coords, path, cfg, **kw):
        smear_checks.append({"cfg": dict(cfg),
                             "max_scf": kw.get("max_scf")})
        return {"ok": True}

    worker_runner.cp2k_runner.run_dft_for_single_structure = fake_smear_profile
    worker_runner.cp2k_verify.verify_state_from_wfn = fake_smear_verify
    try:
        task3 = {"struct_id": "tsmearprof", "n_atoms": 2, "dim": 3,
                 "geometry": [[0, 0, 0], [2.5, 0, 0]],
                 "species": ["Cu", "Cu"], "seed": None}
        rcfg3 = {"element": "Cu", "composition": {"Cu": 1},
                 "potential": "GTH-PBE-q11", "charge": 0, "multiplicity": 1,
                 "output_dir": os.path.join(tmp, "Cu"),
                 "hartree_to_ev": 27.211, "hartree_bohr_to_ev_ang": 51.422,
                 "cp2k_timeout_sec": 60, "verbose_cp2k": False,
                 "scf_solver": "SMEAR", "smear_temperature": 300.0,
                 "mix_method": "KERKER_MIXING", "mix_alpha": 0.05,
                 "mix_beta": 1.5, "mix_nbroyden": 8, "added_mos": 16,
                 "ot_minimizer": "DIIS", "ot_preconditioner":
                 "FULL_SINGLE_INVERSE"}
        os.makedirs(rcfg3["output_dir"], exist_ok=True)
        logger3 = FakeLogger()
        cancel3 = threading.Event()
        cancel3.deadline_at = time.monotonic() + 600.0
        cancel3.deadline_expired = False
        ok, data = worker_runner.run_task(task3, rcfg3, logger3,
                                          cancel=cancel3)
        check("a SMEAR profile runs a local OT guess then the exact profile",
              ok and len(smear_calls) == 2, (ok, len(smear_calls)))
        check("the preparation rung is an OT FULL_ALL guess and the profile "
              "restarts from its WFN",
              smear_calls[0]["cfg"].get("scf_solver") == "OT"
              and smear_calls[0]["cfg"].get("ot_preconditioner") == "FULL_ALL"
              and smear_calls[1].get("restart") == wfn, smear_calls)
        check("the SMEAR rung keeps the profile solver keys (not OT)",
              smear_calls[1]["cfg"].get("scf_solver") == "SMEAR"
              and smear_calls[1]["cfg"].get("mix_method") == "KERKER_MIXING"
              and smear_calls[1]["cfg"].get("added_mos") == 16)
        check("the local restart check uses the same SMEAR profile and 6 steps",
              len(smear_checks) == 1
              and smear_checks[0]["cfg"].get("scf_solver") == "SMEAR"
              and smear_checks[0]["cfg"].get("added_mos") == 16
              and smear_checks[0]["max_scf"] == 6, smear_checks)
    finally:
        worker_runner.cp2k_runner.run_dft_for_single_structure = orig_run
        worker_runner.cp2k_verify.verify_state_from_wfn = orig_verify

    print("--- WAVELET cell-boundary warning ---")
    warn_log = os.path.join(tmp, "boundary.out")
    with open(warn_log, "w", encoding="utf-8") as f:
        f.write("*** WARNING in pw/ps_wavelet_methods.F:238 :: Density non-zero on the ***\n")
        f.write("*** edges of the unit cell: wrong results in WAVELET solver ***\n")
    clean_log = os.path.join(tmp, "clean.out")
    with open(clean_log, "w", encoding="utf-8") as f:
        f.write("Efficient solution of Poisson's equation with free boundary conditions.\n")
    check("the WAVELET boundary warning is detected",
          cp2k_log.wavelet_boundary_warning(warn_log) is True
          and cp2k_log.wavelet_boundary_warning(clean_log) is False
          and cp2k_log.wavelet_boundary_warning(os.path.join(tmp, "missing")) is False)

    print("--- restart verification limit ---")
    check("OT keeps the 3-step restart check",
          cp2k_verify.restart_verify_steps({}) == 3
          and cp2k_verify.restart_verify_steps({"scf_solver": "OT"}) == 3)
    check("SMEAR allows the 6-step restart check",
          cp2k_verify.restart_verify_steps({"scf_solver": "SMEAR"}) == 6
          and cp2k_verify.restart_verify_steps({"scf_solver": "smear"}) == 6
          and cp2k_verify.RESTART_VERIFY_SCF_SMEAR == 6)

    print("--- the canary set ---")
    check("the canary covers metals, oxides, salt and molecules",
          len(scf_canary.CANARY_CASES) >= 10
          and {"Cu", "Fe", "Au", "MgO", "Al2O3", "Fe2O3", "CuO",
               "NaCl", "H2O", "CO2", "CH4"}
          <= {c["system"] for c in scf_canary.CANARY_CASES})
    for i, case in enumerate(scf_canary.CANARY_CASES):
        t = scf_canary.make_case_template(case, i)
        species, points = geometry.expected_template_geometry(t)
        cfg = scf_canary.case_cfg(case, os.path.join(tmp, "canary"))
        check(f"{case['system']} n={case['n_atoms']} draws deterministically",
              len(species) == case["n_atoms"]
              and points.shape == (case["n_atoms"], 3)
              and cfg["formula_size"] == sum(case["composition"].values())
              and cfg["multiplicity"] >= 1
              and cfg["ot_minimizer"] == "DIIS"
              and cfg.get("scf_solver", ci.CP2K_PARAMS["scf_solver"])
              == "OT",
              (case, len(species), points.shape, cfg.get("multiplicity")))
        species2, points2 = geometry.expected_template_geometry(
            scf_canary.make_case_template(case, i))
        check(f"{case['system']} uses the production v8 geometry",
              t["geom_version"] == scf_canary.CANARY_GEOM_VERSION == 8,
              t.get("geom_version"))
        check(f"{case['system']} draw is repeatable",
              species == species2 and (points == points2).all())

    tail_grace_tests(tmp)
    adaptive_tests(tmp)
    deadline_policy_tests()

    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
