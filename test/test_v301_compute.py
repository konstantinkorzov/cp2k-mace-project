#!/usr/bin/env python3
"""Template compute over the worker's run_task (no CP2K: the runner is faked).

Run: python3 test/test_v301_compute.py
"""

import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.protocol import crypto, pq  # noqa: E402
from dftnet.protocol import template as tpl  # noqa: E402
from dftnet.worker import template_compute as tc  # noqa: E402
from dftnet.worker.template_compute import compute_with_runner  # noqa: E402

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


def test_verify_progress_logging():
    """The local 3/6-step checkpoint streams progress into the worker log."""
    import tempfile

    from dftnet.worker import cp2k_verify
    print("--- the local restart checkpoint logs its progress ---")
    tmp = tempfile.mkdtemp(prefix="verify_log_")
    wfn = os.path.join(tmp, "state.wfn")
    with open(wfn, "wb") as f:
        f.write(b"wfn")
    lines = []
    seen = {}
    orig = {name: getattr(cp2k_verify, name) for name in (
        "render_cp2k_input", "cleanup_stale_mpich_shm",
        "run_cp2k_with_live_log")}

    def fake_render(*args, **kwargs):
        return "&GLOBAL\n&END GLOBAL\n"

    def fake_run(inp, out, timeout, workdir, cfg, kill_info=None, cancel=None):
        seen["cfg"] = dict(cfg)
        cfg["progress"]("    |    1   1.00e-02    -10.00000000   1.0")
        with open(out, "w", encoding="utf-8") as f:
            f.write("fake CP2K output\n")
        return False, 0

    try:
        cp2k_verify.render_cp2k_input = fake_render
        cp2k_verify.cleanup_stale_mpich_shm = lambda *a, **k: 0
        cp2k_verify.run_cp2k_with_live_log = fake_run
        cp2k_verify.verify_state_from_wfn(
            [[0, 0, 0]], wfn,
            {"progress": lines.append, "cleanup_cubes": False,
             "hartree_to_ev": 27.211, "cp2k_cmd": "cp2k"},
            project="tprog", max_scf=3)
    finally:
        for name, value in orig.items():
            setattr(cp2k_verify, name, value)
    check("the checkpoint announces its start in the log",
          any("local 3-step checkpoint: CP2K started" in line
              for line in lines), lines)
    check("the checkpoint passes live progress and enables SCF steps",
          seen.get("cfg", {}).get("scf_guard_progress") is True
          and any("1.00e-02" in line for line in lines),
          (seen.get("cfg", {}).get("scf_guard_progress"), lines))
    check("the checkpoint logs when CP2K finished",
          any("local 3-step checkpoint: CP2K finished" in line
              for line in lines), lines)


def payable(seed_byte: int) -> str:
    seed = bytes([seed_byte]) * 32
    return crypto.address_v2_from_keys(
        crypto.public_key_from_seed(seed),
        pq.public_from_seed(pq.seed_from_ed25519(seed)))


def template() -> dict:
    return tpl.make_template(system="Cu", composition={"Cu": 1}, dim=3,
                             n_atoms=3, nonce=5, base_id="ab" * 32,
                             worker_address=payable(0x22))


def projection_guard_tests():
    """Final stretch past the deadline and the hang guard."""
    print("--- final stretch and hang guard ---")

    class Lg:
        def __init__(self):
            self.lines = []

        def info(self, message, *a, **k):
            self.lines.append(("info", str(message)))

        def warning(self, message, *a, **k):
            self.lines.append(("warn", str(message)))

    orig_mono = time.monotonic
    try:
        clock = [1000.0]
        tc.time.monotonic = lambda: clock[0]

        # 1) projected just past the deadline, but > 90% of the job is done
        cancel = threading.Event()
        setattr(cancel, "deadline_at", 1000.0 + 5400.0)
        lg = Lg()
        w = tc._StallWatch(lg, cancel, eps_scf=1e-5,
                           deadline_sec=5400.0, estimate_steps=5)
        vals = [1.0e-2, 3.0e-3, 8.0e-4, 2.0e-4, 1.4e-5]
        for i, v in enumerate(vals, 1):
            if i == len(vals):
                clock[0] = 1000.0 + 5100.0
            w.info(f"  | {i:4d}   {v:.3e}    -100.000000    -1.00e-05   100.0")
        check("a projection >90% done past the deadline does not cancel",
              not cancel.is_set(), [m for _k, m in lg.lines])
        check("the hard deadline is moved for the last part",
              float(getattr(cancel, "deadline_at")) > 1000.0 + 5400.0,
              getattr(cancel, "deadline_at", None))
        check("the final stretch is logged",
              any("done: finishing" in m for _k, m in lg.lines),
              [m for _k, m in lg.lines][-2:])

        # 2) the window passed and the projection wants another full deadline:
        #    a hang, cancelled regardless
        clock[0] = 1000.0
        cancel2 = threading.Event()
        setattr(cancel2, "deadline_at", 1000.0 + 5400.0)
        lg2 = Lg()
        w2 = tc._StallWatch(lg2, cancel2, eps_scf=1e-5,
                            deadline_sec=5400.0, estimate_steps=5)
        vals2 = [1.0e-2, 9.5e-3, 9.2e-3, 9.0e-3, 8.9e-3]
        for i, v in enumerate(vals2, 1):
            if i == len(vals2):
                clock[0] = 1000.0 + 5500.0
            w2.info(f"  | {i:4d}   {v:.3e}    -100.000000    -1.00e-05   1000.0")
        check("a hang after the deadline is cancelled regardless",
              cancel2.is_set() and getattr(cancel2, "reason", "") == "estimate",
              (cancel2.is_set(), getattr(cancel2, "reason", "")))
        check("the hang is explained in the log",
              any("looks hung" in m for _k, m in lg2.lines),
              [m for _k, m in lg2.lines][-1:])
    finally:
        tc.time.monotonic = orig_mono

    # 3) a panel reset cancels the current run with its own reason
    calls = []

    def want_reset():
        calls.append(1)
        return True

    def run_task(task, cfg, logger, cancel=None, **kw):
        while cancel is not None and not cancel.is_set():
            time.sleep(0.01)
        return False, {"error": True, "reason_kind": "system",
                       "message": f"cancelled: {getattr(cancel, 'reason', '')}"}

    out = compute_with_runner(run_task, {}, Lg(), deadline_sec=30.0,
                              should_cancel=want_reset)(
        template(), ["Cu"] * 3, [[0, 0, 0]] * 3)
    check("a reset request cancels the current run as user_reset",
          bool(calls) and out.get("error") == "cancelled: user_reset", out)


def main():
    print("--- the template compute adapter ---")
    seen = {}

    def run_task(task, cfg, logger, **kw):
        seen.update(task=task, cfg=cfg)
        return True, {"wfn_path": "/tmp/t.wfn", "energy_ev": -2.5,
                      "energy_hartree": -0.0918,
                      "forces_ev_ang": [[0.1, 0.0, 0.0]] * 3,
                      "gap": 1.5, "mag": 2.0,
                      "props": {"homo_lumo_gap_ev": 1.5},
                      "scf": {"converged": True, "steps": 31},
                      "e_isolated_atom": None, "scf_steps": 31}

    compute = compute_with_runner(run_task, {"element": "Cu"}, "log")
    out = compute(template(), ["Cu", "Cu", "Cu"], [[0, 0, 0]] * 3)
    check("a converged run gives the state and the energy",
          out.get("state_path") == "/tmp/t.wfn"
          and out.get("energy_ev") == -2.5, out)
    check("the full DFT result travels with the record",
          out.get("forces_ev_ang") == [[0.1, 0.0, 0.0]] * 3
          and out.get("gap") == 1.5 and out.get("mag") == 2.0
          and out.get("props") == {"homo_lumo_gap_ev": 1.5}
          and out.get("energy_hartree") == -0.0918
          and (out.get("scf") or {}).get("steps") == 31, out)
    check("the task shapes the draw, not a local guess",
          seen["task"]["n_atoms"] == 3 and seen["task"]["dim"] == 3
          and seen["task"]["species"] == ["Cu", "Cu", "Cu"]
          and seen["task"]["geometry"] == [[0, 0, 0]] * 3
          and str(seen["task"]["struct_id"]).startswith("t"))
    check("the cfg is passed to the runner", seen["cfg"]["element"] == "Cu")
    check("the stall guard gets progress lines even with verbose off",
          seen["cfg"].get("scf_guard_progress") is True)

    compute2 = compute_with_runner(
        lambda t, c, lg, **kw: (True, {"wfn_path": "/tmp/t.wfn",
                                       "energy_ev": -2.5}),
        {"element": "Cu", "e_isolated_atom_by_element": {"Cu": -1.5}}, "log")
    out2 = compute2(template(), ["Cu", "Cu", "Cu"], [[0, 0, 0]] * 3)
    check("the offer's E_iso map is echoed",
          out2.get("e_isolated_atom") == {"Cu": -1.5}, out2)

    compute = compute_with_runner(run_task, lambda: {"element": "Zn"}, "log")
    compute(template(), ["Cu", "Cu", "Cu"], [[0, 0, 0]] * 3)
    check("a cfg getter is read per run", seen["cfg"]["element"] == "Zn")

    def failed(task, cfg, logger, **kw):
        return False, {"error": True, "message": "SCF did not converge",
                       "reason_kind": "scf"}

    out = compute_with_runner(failed, {}, "log")(
        template(), ["Cu"] * 3, [[0, 0, 0]] * 3)
    check("a failed run reports the reason",
          out.get("error") == "SCF did not converge")

    def no_state(task, cfg, logger, **kw):
        return True, {"energy_ev": -1.0}

    out = compute_with_runner(no_state, {}, "log")(
        template(), ["Cu"] * 3, [[0, 0, 0]] * 3)
    check("a run without a state is an error", "no state" in out.get("error", ""))

    print("--- a stuck SCF is cancelled ---")
    class Log:
        def __init__(self):
            self.lines = []

        def info(self, message, *args, **kwargs):
            self.lines.append(str(message))

        def warning(self, message, *args, **kwargs):
            self.lines.append(str(message))

    seen = {}

    def plateau(task, cfg, logger, cancel=None, **kw):
        for i in range(60):
            logger.info(f"  | {i:4d}   1.87e-06    -191.96459021    -1.23e-09")
            if cancel is not None and cancel.is_set():
                seen["steps"] = i
                return False, {"error": True, "message": "cancelled"}
        seen["steps"] = 60
        return False, {"error": True, "message": "not converged"}

    out = compute_with_runner(plateau, {}, Log(), stall_steps=5)(
        template(), ["Cu"] * 3, [[0, 0, 0]] * 3)
    check("a plateau cancels the run early",
          out.get("error") == "cancelled" and seen.get("steps", 99) < 20,
          (out, seen))

    def stuck_conv(task, cfg, logger, cancel=None, **kw):
        for i in range(40):
            logger.info(f"  | {i:4d}   {9.0e-4 + i * 1e-6:.3e}    "
                        f"-191.9689{i:03d}    -2.9e-06")
            if cancel is not None and cancel.is_set():
                seen["conv_steps"] = i
                return False, {"error": True, "message": "cancelled"}
        seen["conv_steps"] = 40
        return False, {"error": True, "message": "not converged"}

    out = compute_with_runner(stuck_conv, {"eps_scf": 1e-6}, Log())(
        template(), ["Cu"] * 3, [[0, 0, 0]] * 3)
    check("a conv that stops improving cancels the run",
          out.get("error") == "cancelled"
          and seen.get("conv_steps", 99) < 25, (out, seen))
    check("a stalled SCF is reported as scf, not a system error",
          out.get("reason_kind") == "scf", out)

    def slow_descent(task, cfg, logger, cancel=None, **kw):
        # Cu3, 2026-12-14: OT SD phase - conv grows while energy falls fast.
        energy = -143.9642
        for i in range(1, 41):
            conv = 5.60e-4 + i * 8.0e-6
            energy -= 7.0e-5
            logger.info(f"  | {i:4d}   {conv:.3e}    {energy:.8f}    -7.00e-05")
            if cancel is not None and cancel.is_set():
                seen["descent_stop"] = i
                return False, {"error": True, "message": "cancelled"}
        seen["descent_stop"] = 41
        return False, {"error": True, "message": "not converged"}

    out = compute_with_runner(slow_descent, {"eps_scf": 1e-6}, Log())(
        template(), ["Cu"] * 3, [[0, 0, 0]] * 3)
    # Owner rule 2026-12-24: a convergence measure that grows for 5 steps IN
    # A ROW is cancelled even while the energy still descends (the old
    # 2026-12-14 rule let the residual grow for 40 steps to the deadline).
    check("a conv rising 5 steps in a row cancels even with energy descent",
          out.get("error") == "cancelled" and out.get("reason_kind") == "scf"
          and seen.get("descent_stop", 99) <= 6, (out, seen))

    print("--- convergence projection after five steps ---")
    seen = {}

    def fast_enough(task, cfg, logger, cancel=None, **kw):
        for i in range(1, 11):
            conv = 1.0e-2 * (0.3 ** (i - 1))
            energy = -100.0 - i * 1.0e-3
            logger.info(f"  | {i:4d}   {conv:.3e}    {energy:.8f}    -1.00e-03   10.0")
            if cancel is not None and cancel.is_set():
                seen["fit_stop"] = i
                return False, {"error": True, "message": "cancelled"}
        seen["fit_stop"] = 11
        return True, {"wfn_path": "/tmp/t.wfn", "energy_ev": -2.5, "scf_steps": 10}

    out = compute_with_runner(
        fast_enough, {"eps_scf": 1e-6, "template_deadline_sec": 2700}, Log())(
        template(), ["Cu"] * 3, [[0, 0, 0]] * 3)
    check("a run that fits the deadline is not cancelled early",
          out.get("state_path") == "/tmp/t.wfn" and seen.get("fit_stop") == 11,
          (out, seen))
    lg = Log()
    compute_with_runner(
        fast_enough, {"eps_scf": 1e-6, "template_deadline_sec": 2700}, lg)(
        template(), ["Cu"] * 3, [[0, 0, 0]] * 3)
    proj = [m for m in lg.lines if "SCF projection after" in m]
    check("the projection line carries elapsed, left and eta for the panel",
          bool(proj) and "elapsed " in proj[-1] and " s, left " in proj[-1]
          and " s, eta " in proj[-1], proj[-1:])

    def too_slow(task, cfg, logger, cancel=None, **kw):
        for i in range(1, 11):
            conv = 1.0e-2 * (0.95 ** (i - 1))
            energy = -100.0 - i * 1.0e-5
            logger.info(f"  | {i:4d}   {conv:.3e}    {energy:.8f}    -1.00e-05   50.0")
            if cancel is not None and cancel.is_set():
                seen["slow_stop"] = i
                seen["slow_reason"] = getattr(cancel, "reason", "")
                return False, {"error": True, "message": "cancelled"}
        seen["slow_stop"] = 99
        return True, {"wfn_path": "/tmp/t.wfn", "energy_ev": -2.5}

    out = compute_with_runner(
        too_slow, {"eps_scf": 1e-6, "template_deadline_sec": 2700}, Log())(
        template(), ["Cu"] * 3, [[0, 0, 0]] * 3)
    check("a run projected past the deadline is cancelled after five steps",
          seen.get("slow_stop") == 5 and seen.get("slow_reason") == "estimate"
          and out.get("error") == "cancelled", (out, seen))

    seen = {}
    out = compute_with_runner(
        too_slow, {"eps_scf": 1e-6, "template_deadline_sec": 20000}, Log())(
        template(), ["Cu"] * 3, [[0, 0, 0]] * 3)
    check("the template_deadline_sec from the worker config is honoured",
          out.get("state_path") == "/tmp/t.wfn", (out, seen))

    def fit_then_slow(task, cfg, logger, cancel=None, **kw):
        for i in range(1, 21):
            if i <= 5:
                conv = 1.0e-2 * (0.2 ** (i - 1))
                dt = 10.0
            else:
                conv = 1.6e-5 * (0.99 ** (i - 5))
                dt = 50.0
            energy = -100.0 - i * 1.0e-4
            logger.info(f"  | {i:4d}   {conv:.3e}    {energy:.8f}    -1.00e-04   {dt:.1f}")
            if cancel is not None and cancel.is_set():
                seen["cadence_stop"] = i
                seen["cadence_reason"] = getattr(cancel, "reason", "")
                return False, {"error": True, "message": "cancelled"}
        seen["cadence_stop"] = 99
        return True, {"wfn_path": "/tmp/t.wfn", "energy_ev": -2.5}

    seen = {}
    out = compute_with_runner(
        fit_then_slow, {"eps_scf": 1e-6, "template_deadline_sec": 300}, Log())(
        template(), ["Cu"] * 3, [[0, 0, 0]] * 3)
    # Step 10 is 94% of the SCF itself (1.5e-5 -> 1e-5 is about one step) and
    # gets the final-stretch grace; the flat tail is then cancelled at step 15.
    check("the speed is recalculated every five steps, not on every step",
          seen.get("cadence_stop") == 15
          and seen.get("cadence_reason") == "estimate"
          and out.get("error") == "cancelled", (out, seen))

    seen = {}
    out = compute_with_runner(
        too_slow, {"eps_scf": 1e-6, "template_deadline_sec": 100}, Log(),
        deadline_sec=20000)(template(), ["Cu"] * 3, [[0, 0, 0]] * 3)
    check("an explicit deadline argument overrides the config",
          out.get("state_path") == "/tmp/t.wfn", (out, seen))

    import time as _time

    def slow(task, cfg, logger, cancel=None, **kw):
        for _ in range(100):
            if cancel is not None and cancel.is_set():
                return False, {"error": True, "message": "cancelled"}
            _time.sleep(0.01)
        return False, {"error": True, "message": "not converged"}

    out = compute_with_runner(slow, {}, Log(), deadline_sec=0.05)(
        template(), ["Cu"] * 3, [[0, 0, 0]] * 3)
    check("the deadline cancels a slow run", out.get("error") == "cancelled")

    test_verify_progress_logging()
    projection_guard_tests()
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
