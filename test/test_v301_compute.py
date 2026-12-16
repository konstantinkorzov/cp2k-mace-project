#!/usr/bin/env python3
"""Template compute over the worker's run_task (no CP2K: the runner is faked).

Run: python3 test/test_v301_compute.py
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.protocol import crypto, pq  # noqa: E402
from dftnet.protocol import template as tpl  # noqa: E402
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


def payable(seed_byte: int) -> str:
    seed = bytes([seed_byte]) * 32
    return crypto.address_v2_from_keys(
        crypto.public_key_from_seed(seed),
        pq.public_from_seed(pq.seed_from_ed25519(seed)))


def template() -> dict:
    return tpl.make_template(system="Cu", composition={"Cu": 1}, dim=3,
                             n_atoms=3, nonce=5, base_id="ab" * 32,
                             worker_address=payable(0x22))


def main():
    print("--- the template compute adapter ---")
    seen = {}

    def run_task(task, cfg, logger, **kw):
        seen.update(task=task, cfg=cfg)
        return True, {"wfn_path": "/tmp/t.wfn", "energy_ev": -2.5,
                      "e_isolated_atom": None, "scf_steps": 31}

    compute = compute_with_runner(run_task, {"element": "Cu"}, "log")
    out = compute(template(), ["Cu", "Cu", "Cu"], [[0, 0, 0]] * 3)
    check("a converged run gives the state and the energy",
          out.get("state_path") == "/tmp/t.wfn"
          and out.get("energy_ev") == -2.5, out)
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
        def info(self, message, *args, **kwargs):
            pass

        def warning(self, message, *args, **kwargs):
            pass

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
            logger.info(f"  | {i:4d}   {9.0e-5 + i * 1e-7:.3e}    "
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
    check("steady energy descent is not cancelled while conv wobbles",
          out.get("error") == "not converged"
          and seen.get("descent_stop") == 41, (out, seen))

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
    check("the speed is recalculated every five steps, not on every step",
          seen.get("cadence_stop") == 10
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

    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
