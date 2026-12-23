#!/usr/bin/env python3
"""Template relevance: master /template-status + worker background poll.

The worker used to finish a long CP2K run even after the chain moved on (the
template base left the 10-block window, the floor rose or the size quota
filled) and the master refused the result at acceptance. Now the master
answers a cheap read-only /template-status and the worker asks every known
master every two SCF steps in a background thread; CP2K is cancelled only when
every reachable master says "stale" and none says "relevant".

Offline: no CP2K, no real HTTP (routes are called directly, transports faked).

Run: python3 test/test_template_relevance.py
"""

import asyncio
import json
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from fastapi import HTTPException  # noqa: E402

from dftnet.core import reasons as rc  # noqa: E402
from dftnet.master import templates as mt  # noqa: E402
from dftnet.master.http import template_routes  # noqa: E402
from dftnet.master.template_service import TemplateService  # noqa: E402
from dftnet.protocol import (  # noqa: E402
    consensus,  # noqa: E402
    crypto,
    pq,
)
from dftnet.worker import relevance  # noqa: E402
from dftnet.worker.template_compute import compute_with_runner  # noqa: E402

TOTAL = 0
FAILED = 0
BASE = "ab" * 32
OTHER = "cd" * 32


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


WORKER = payable(0x22)


def make_service(rules=None):
    holder = {"rules": dict(rules or {
        "counts": {}, "floor_n": 2, "formula_size": 1,
        "allowed_bases": {BASE}, "known": [], "head_id": BASE,
        "composition": {"Cu": 1}, "dim": 3, "block_seq": 2,
        "syncing": False, "tail_verified": True})}

    svc = TemplateService(
        cfg={"element": "Cu"}, queue=mt.ResultQueue(),
        rules=lambda: holder["rules"],
        verifier=lambda one: {"valid": True},
        assemble=lambda item: "/tmp/block", charge=0,
        multiplicity_fn=lambda n: 1)
    svc.cfg = {"element": "Cu", "composition": {"Cu": 1}}
    return svc, holder


class FakeRequest:
    def __init__(self, raw: bytes) -> None:
        self.raw = raw

    async def body(self) -> bytes:
        return self.raw


class FakeService:
    def __init__(self) -> None:
        self.answer = {"status": "ok", "relevant": True, "code": 0,
                       "reason": "", "head": BASE, "height": 7}
        self.calls = []
        self.raises = None

    def template_relevance(self, template_hash, base_id, n_atoms,
                           *, local=False):
        self.calls.append((template_hash, base_id, n_atoms))
        if self.raises is not None:
            raise self.raises
        return self.answer


def wire(enabled, service, seen, auth=None):
    template_routes.use(template_routes.TemplateContext(
        service=service, enabled=enabled,
        auth_worker=auth or (lambda w, s: seen.update({"worker": w,
                                                       "session": s})),
        rate_limit=lambda kind, key, sec: seen.update(
            {"rate": (kind, key, sec)}),
        rate_sec=1.0,
        http_error=lambda code, detail: HTTPException(status_code=code,
                                                      detail=detail),
        tr=lambda s: s))


def call_status(raw: bytes, **kw):
    try:
        return asyncio.run(template_routes.template_status(
            FakeRequest(raw), **kw)), None
    except HTTPException as e:
        return None, e


def service_tests():
    print("--- master: /template-status relevance rules ---")
    svc, holder = make_service()
    out = svc.issue(WORKER, roll=0, worker_id="w1")
    check("a template is issued for the relevance tests",
          out.get("status") == "ok", out)
    template = out["template"]
    th, base, n = template["template_hash"], template["base_id"], template["n_atoms"]

    answer = svc.template_relevance(th, base, n)
    check("a fresh template is relevant",
          answer.get("status") == "ok" and answer.get("relevant") is True
          and answer.get("height") == 1 and answer.get("code") == rc.OK, answer)

    holder["rules"]["allowed_bases"] = {OTHER}
    holder["rules"]["head_id"] = OTHER
    holder["rules"]["block_seq"] = 20
    answer = svc.template_relevance(th, base, n)
    check("a base outside the 10-block window is stale (TEMPLATE_BASE)",
          answer.get("relevant") is False and answer.get("code") == rc.TEMPLATE_BASE
          and "base" in answer.get("reason", "") and answer.get("height") == 19,
          answer)

    holder["rules"]["allowed_bases"] = {BASE}
    holder["rules"]["head_id"] = BASE
    holder["rules"]["block_seq"] = 2
    holder["rules"]["floor_n"] = int(n) + 1
    answer = svc.template_relevance(th, base, n)
    check("a size below the raised floor is stale (QUOTA)",
          answer.get("relevant") is False and answer.get("code") == rc.QUOTA
          and "below the floor" in answer.get("reason", ""), answer)

    holder["rules"]["floor_n"] = 2
    holder["rules"]["counts"] = {int(n): 10 ** 6}
    answer = svc.template_relevance(th, base, n)
    check("a closed size quota is stale (QUOTA)",
          answer.get("relevant") is False and answer.get("code") == rc.QUOTA
          and "closed" in answer.get("reason", ""), answer)

    holder["rules"]["counts"] = {}
    holder["rules"]["syncing"] = True
    answer = svc.template_relevance(th, base, n)
    check("a syncing master answers busy, not stale",
          answer.get("status") == "busy", answer)
    holder["rules"]["syncing"] = False
    holder["rules"]["tail_verified"] = False
    answer = svc.template_relevance(th, base, n)
    check("a tail-verifying master answers busy, not stale",
          answer.get("status") == "busy", answer)
    # After a reorg the base can leave the window while the new tail is still
    # being verified: the worker must hear stale, not busy (live 2026-12-22).
    holder["rules"]["allowed_bases"] = {OTHER}
    holder["rules"]["head_id"] = OTHER
    holder["rules"]["block_seq"] = 20
    answer = svc.template_relevance(th, base, n)
    check("a stale base is stale even while the tail is being verified",
          answer.get("status") == "ok" and answer.get("relevant") is False
          and answer.get("code") == rc.TEMPLATE_BASE, answer)
    holder["rules"]["allowed_bases"] = {BASE}
    holder["rules"]["head_id"] = BASE
    holder["rules"]["block_seq"] = 2
    holder["rules"]["tail_verified"] = True

    fp = svc._issued[th].get("fingerprint")
    holder["rules"]["known"] = [fp]
    answer = svc.template_relevance(th, base, n)
    check("a structure already on the chain is stale (TEMPLATE_DUPLICATE)",
          answer.get("relevant") is False
          and answer.get("code") == rc.TEMPLATE_DUPLICATE, answer)
    holder["rules"]["known"] = []

    answer = svc.template_relevance("ff" * 32, base, n)
    check("a template unknown to this master is still judged by base/floor/quota",
          answer.get("relevant") is True, answer)

    holder["rules"]["allowed_bases"] = {OTHER}
    answer = svc.template_relevance("ff" * 32, base, n)
    check("an unknown template with a stale base is stale",
          answer.get("relevant") is False
          and answer.get("code") == rc.TEMPLATE_BASE, answer)

    # The route's validation accepts every value the service tests used.
    check("quota helper: size_slots is finite",
          consensus.size_slots(int(n), 1) >= 1)


def route_tests():
    print("--- master: /template-status route contract ---")
    service = FakeService()
    seen = {}
    raw = json.dumps({"template_hash": "ab" * 32, "base_id": BASE,
                      "n_atoms": 4}).encode("utf-8")

    wire(False, service, seen)
    _, err = call_status(raw, worker_id="w1", session="s1")
    check("disabled master answers 404 before auth",
          err is not None and err.status_code == 404 and not service.calls,
          err)

    wire(True, service, seen)
    answer, err = call_status(raw, worker_id="w1", session="s1")
    check("a valid probe answers 200 with the relevance fields",
          err is None and answer.get("status") == "ok"
          and answer.get("relevant") is True
          and answer.get("head") == BASE and answer.get("height") == 7,
          (answer, err))
    check("session identity is passed to auth",
          seen.get("worker") == "w1" and seen.get("session") == "s1", seen)
    check("the rate limiter is keyed by the worker (template-status)",
          seen.get("rate") == ("template-status", "w1", 1.0), seen)
    check("the service sees the exact template identity",
          service.calls == [("ab" * 32, BASE, 4)], service.calls)

    service.answer = {"status": "ok", "relevant": False,
                      "code": rc.TEMPLATE_BASE, "reason": "stale base",
                      "head": OTHER, "height": 9}
    answer, err = call_status(raw, worker_id="w1")
    check("a stale verdict is 200 with relevant=False and the code",
          err is None and answer.get("relevant") is False
          and answer.get("code") == rc.TEMPLATE_BASE
          and answer.get("reason") == "stale base", (answer, err))

    service.answer = {"status": "busy", "reason": "syncing"}
    _, err = call_status(raw, worker_id="w1")
    check("a busy master answers 503 (the worker keeps working)",
          err is not None and err.status_code == 503, err)
    service.answer = {"status": "ok", "relevant": True}

    for label, body in (
            ("missing base_id", {"template_hash": "ab" * 32, "n_atoms": 4}),
            ("empty template_hash", {"template_hash": "", "base_id": BASE,
                                     "n_atoms": 4}),
            ("n_atoms as a string", {"template_hash": "ab" * 32,
                                     "base_id": BASE, "n_atoms": "4"}),
            ("n_atoms as a bool", {"template_hash": "ab" * 32,
                                   "base_id": BASE, "n_atoms": True}),
            ("n_atoms out of range", {"template_hash": "ab" * 32,
                                      "base_id": BASE, "n_atoms": 0}),
            ("huge n_atoms", {"template_hash": "ab" * 32,
                              "base_id": BASE, "n_atoms": 10 ** 9})):
        raw_bad = json.dumps(body).encode("utf-8")
        _, err = call_status(raw_bad, worker_id="w1")
        check(f"malformed body is 400: {label}",
              err is not None and err.status_code == 400
              and isinstance(err.detail, dict)
              and err.detail.get("code") == rc.TEMPLATE_SHAPE, err)
    _, err = call_status(b"not json", worker_id="w1")
    check("non-JSON body is 400", err is not None and err.status_code == 400,
          err)
    _, err = call_status(b"[]", worker_id="w1")
    check("non-object body is 400", err is not None and err.status_code == 400,
          err)

    service.calls.clear()
    service.raises = RuntimeError("boom")
    _, err = call_status(raw, worker_id="w1")
    check("a crashing service is 503, not 500",
          err is not None and err.status_code == 503, err)
    service.raises = None
    service.answer = {"status": "ok", "relevant": True}

    # The body guard knows the route and its small body limit.
    from dftnet.master.http import body_limit, guards
    check("the body guard covers /template-status",
          guards.needs_body_guard("/template-status") is True)
    check("/template-status has its own 64 KiB body limit",
          guards.body_limit_bytes("/template-status")
          == body_limit.TEMPLATE_STATUS_BODY_MAX_BYTES
          and body_limit.TEMPLATE_STATUS_BODY_MAX_BYTES < body_limit.TEMPLATE_BODY_MAX_BYTES)


def worker_aggregate_tests():
    print("--- worker: answers from several masters ---")
    out = relevance.aggregate_answers([
        {"status": "ok", "relevant": True},
        {"status": "ok", "relevant": False, "reason": "stale",
         "code": rc.TEMPLATE_BASE},
    ])
    check("one relevant master keeps the work alive",
          out.get("status") == "relevant" and out.get("relevant") == 1
          and out.get("stale") == 1, out)

    out = relevance.aggregate_answers([
        {"status": "ok", "relevant": False, "reason": "stale base",
         "code": rc.TEMPLATE_BASE},
        {"status": "unreachable", "reason": "timeout"},
        {"status": "busy", "reason": "syncing"},
        {"status": "auth", "reason": "401"},
    ])
    check("all reachable masters stale + unreachable/busy -> stale",
          out.get("status") == "stale" and out.get("stale") == 1
          and out.get("checked") == 4 and out.get("reason") == "stale base"
          and out.get("reason_code") == rc.TEMPLATE_BASE, out)

    out = relevance.aggregate_answers([
        {"status": "busy"}, {"status": "unreachable"}, {"status": "rejected"}])
    check("no verdict -> unknown (the run continues)",
          out.get("status") == "unknown", out)
    out = relevance.aggregate_answers([])
    check("no masters -> unknown", out.get("status") == "unknown", out)
    out = relevance.aggregate_answers(None)
    check("no answers -> unknown", out.get("status") == "unknown", out)

    called = []

    def ask(url, tpl):
        called.append(url)
        if "dead" in url:
            raise OSError("connection refused")
        if "other" in url:
            return {"status": "ok", "relevant": True}
        return {"status": "ok", "relevant": False, "reason": "stale",
                "code": rc.TEMPLATE_BASE}

    tpl = {"template_hash": "ab" * 32, "base_id": BASE, "n_atoms": 4}
    out = relevance.ask_masters(tpl, ["http://m1:8000/", "http://dead:8000",
                                      "http://other:8000"], ask)
    check("every master is asked, a dead one abstains, a relevant one wins",
          out.get("status") == "relevant" and out.get("checked") == 3
          and sorted(called) == ["http://dead:8000", "http://m1:8000",
                                 "http://other:8000"]
          and all(a.get("master") for a in out.get("answers", [])), out)
    out = relevance.ask_masters(tpl, [], ask)
    check("an empty master list is unknown without calls",
          out.get("status") == "unknown" and out.get("answers") == [], out)


class Log:
    def __init__(self):
        self.infos = []
        self.warnings = []

    def info(self, message, *args, **kwargs):
        self.infos.append(str(message))

    def warning(self, message, *args, **kwargs):
        self.warnings.append(str(message))


def worker_monitor_tests():
    print("--- worker: poll every two SCF steps in the background ---")
    tpl = {"template_hash": "ab" * 32, "base_id": BASE, "n_atoms": 4}
    cancel = threading.Event()
    log = Log()
    calls = []

    def stale(template):
        calls.append(template)
        return {"status": "stale", "stale": 2, "relevant": 0, "checked": 2,
                "reason": "stale base", "reason_code": rc.TEMPLATE_BASE}

    monitor = relevance.RelevanceMonitor(tpl, stale, log, cancel,
                                         every_steps=2)
    monitor.step()
    time.sleep(0.05)
    check("one SCF step does not poll yet", not calls and not cancel.is_set(),
          calls)
    monitor.step()
    check("the second SCF step starts the poll and cancels the run",
          cancel.wait(2.0) and cancel.is_set() and len(calls) == 1,
          (calls, cancel.is_set()))
    check("the cancel reason is template_stale",
          getattr(cancel, "reason", "") == "template_stale",
          getattr(cancel, "reason", ""))
    check("the stale verdict is logged with the reason",
          any("stale on all reachable masters" in w and "stale base" in w
              for w in log.warnings), log.warnings)

    # A relevant answer never cancels; the info line appears once.
    cancel = threading.Event()
    log = Log()
    monitor = relevance.RelevanceMonitor(
        tpl, lambda t: {"status": "relevant", "stale": 0, "relevant": 2,
                        "checked": 2}, log, cancel)
    for _ in range(8):
        monitor.step()
    time.sleep(0.15)
    check("a relevant verdict never cancels the run",
          not cancel.is_set() and monitor.checks >= 2, monitor.checks)
    check("the still-relevant notice is logged once",
          sum("still relevant" in i for i in log.infos) == 1, log.infos)
    monitor.stop()

    # One poll in flight at most, and stop() prevents a late cancel.
    entered = threading.Event()
    gate = threading.Event()
    counter = {"calls": 0}

    def blocking(template):
        counter["calls"] += 1
        entered.set()
        gate.wait(2.0)
        return {"status": "stale", "stale": 1, "relevant": 0, "checked": 1,
                "reason": "stale"}

    cancel = threading.Event()
    monitor = relevance.RelevanceMonitor(tpl, blocking, Log(), cancel,
                                         every_steps=1)
    for _ in range(5):
        monitor.step()
    check("a poll in flight blocks another one", entered.wait(1.0)
          and counter["calls"] == 1, counter)
    monitor.stop()
    gate.set()
    time.sleep(0.1)
    check("stop() lets the late answer finish without cancelling",
          not cancel.is_set(), getattr(cancel, "reason", ""))

    # An exception inside the poll must not kill the monitor silently.
    cancel = threading.Event()
    log = Log()

    def broken(template):
        raise RuntimeError("network bug")

    monitor = relevance.RelevanceMonitor(tpl, broken, log, cancel,
                                         every_steps=1)
    monitor.step()
    time.sleep(0.1)
    check("a crashing poll is logged and does not cancel",
          not cancel.is_set()
          and any("relevance check failed" in w for w in log.warnings),
          log.warnings)


def compute_integration_test():
    print("--- worker: compute_with_runner cancels a stale run ---")
    log = Log()
    calls = {"relevance": 0, "steps": 0}

    def stale(template):
        calls["relevance"] += 1
        return {"status": "stale", "stale": 1, "relevant": 0, "checked": 1,
                "reason": "base left the window",
                "reason_code": rc.TEMPLATE_BASE}

    def fake_run_task(task, cfg, logger, verbose=None, cancel=None):
        logger.info("    |    1   1.00e-02    -10.00000000   1.0")
        calls["steps"] += 1
        logger.info("    |    2   5.00e-03    -10.05000000   1.0")
        calls["steps"] += 1
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if cancel is not None and cancel.is_set():
                break
            time.sleep(0.01)
        if cancel is not None and cancel.is_set():
            return False, {"error": True, "cancelled": True,
                           "cancel_reason": getattr(cancel, "reason", ""),
                           "message": "cancelled: test"}
        return False, {"error": True, "message": "not cancelled"}

    template = {"template_hash": "ab" * 32, "base_id": BASE, "n_atoms": 4,
                "cp2k_params": {"eps_scf": 1e-6}}
    compute = compute_with_runner(fake_run_task, lambda: {}, log,
                                  deadline_sec=30, relevance=stale)
    made = compute(template, ["Cu"] * 4, [[0.0, 0.0, 0.0]] * 4)
    check("the two SCF steps triggered exactly one background probe",
          calls["relevance"] == 1 and calls["steps"] == 2, calls)
    check("the stale run is reported as an error without a state",
          "state_path" not in made and made.get("error"), made)
    check("the cancellation names the stale template",
          any("stale on all reachable masters" in w
              and "base left the window" in w for w in log.warnings),
          log.warnings)

    # Without the relevance callback no probe happens and steps stay cheap.
    calls["relevance"] = 0
    compute_plain = compute_with_runner(
        lambda task, cfg, logger, verbose=None, cancel=None: (
            False, {"error": True, "message": "plain"}), lambda: {}, Log(),
        deadline_sec=30)
    made_plain = compute_plain(template, ["Cu"] * 4, [[0.0, 0.0, 0.0]] * 4)
    check("no relevance callback keeps the old path",
          calls["relevance"] == 0 and "state_path" not in made_plain,
          made_plain)


def main():
    service_tests()
    route_tests()
    worker_aggregate_tests()
    worker_monitor_tests()
    compute_integration_test()
    print(f"\n{TOTAL - FAILED}/{TOTAL} passed")
    if FAILED:
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
