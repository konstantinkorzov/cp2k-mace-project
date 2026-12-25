#!/usr/bin/env python3
"""The template runner: transport binding, master order, backoff, sessions.

No network, no CP2K: posts and compute are fakes.

Run: python3 test/test_v301_runner.py
"""

import functools
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.protocol import crypto, pq  # noqa: E402
from dftnet.protocol import template as tpl  # noqa: E402
from dftnet.worker import masters as worker_masters  # noqa: E402
from dftnet.worker import template_http as wire  # noqa: E402
from dftnet.worker.template_runner import (  # noqa: E402
    BACKOFF_MAX_SEC,
    BACKOFF_MIN_SEC,
    TemplateRunner,
)

TOTAL = 0
FAILED = 0
BASE = "ab" * 32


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


def template(nonce: int = 111) -> dict:
    return tpl.make_template(system="Cu", composition={"Cu": 1}, dim=3,
                             n_atoms=3, nonce=nonce, base_id=BASE,
                             worker_address=WORKER)


class Post:
    def __init__(self, answers=None):
        self.answers = answers or {}
        self.calls = []

    def __call__(self, path, body):
        self.calls.append((path, body))
        return self.answers.get(path, {"status": "unreachable"})


STATE_PATH = "/tmp/stand.wfn"


def compute(tpl_one, species, points):
    """A fake CP2K run that leaves a real state file for the upload."""
    with open(STATE_PATH, "wb") as f:
        f.write(b"stand-state")
    return {"state_path": STATE_PATH, "energy_ev": -1.0,
            "forces_ev_ang": [[0.0, 0.0, 0.0]] * len(species)}


def uploads(*posts):
    """One legacy-JSON uploader per fake transport (tests only)."""
    return [functools.partial(wire.upload_state, p, "w1") for p in posts]


def main():
    print("--- transport binding ---")
    dead = Post()
    live = Post({"/get-template": {"status": "ok", "template": template(),
                                    "cfg": {"element": "Cu"}},
                 "/submit-state": {"status": "ok", "sha256": "cd" * 32},
                 "/submit-template-result": {"status": "queued"}})
    runner = TemplateRunner(worker_address=WORKER, worker_id="w1",
                            posts=[dead, live], compute=compute,
                            upload_state=uploads(dead, live),
                            masters=["http://dead:8000", "http://live:8000"])
    out = runner.cycle()
    check("a result comes back queued", out.get("status") == "queued", out)
    check("work is asked from the first live master",
          any(p == "/get-template" for p, _ in dead.calls + live.calls))
    check("the runner remembers the master that offered the task",
          out.get("master") == "http://live:8000"
          and runner.task_master == "http://live:8000",
          (out.get("master"), runner.task_master))
    check("the physics of the offer is remembered",
          runner.cfg.get("element") == "Cu", runner.cfg)
    check("the state is uploaded to the master that offered the work",
          any(p == "/submit-state" for p, _ in live.calls), live.calls)
    check("a master that cannot take the state gets no verdict asked",
          not any(p == "/submit-template-result" for p, _ in dead.calls),
          dead.calls)
    check("the result goes to the master that offered the work",
          any(p == "/submit-template-result" for p, _ in live.calls))

    print("--- sessions ---")
    seen = {"ensure": 0}

    def ensure():
        seen["ensure"] += 1

    alone = Post()
    runner = TemplateRunner(worker_address=WORKER, worker_id="w1",
                            posts=[alone], compute=compute, ensure=ensure,
                            upload_state=uploads(alone))
    runner.run(cycles=3, sleep=lambda s: None)
    check("the runner prepares sessions before every cycle",
          seen["ensure"] == 3, seen)

    forgot = []
    auth = Post({"/get-template": {"status": "auth", "reason": "session gone"}})
    runner = TemplateRunner(worker_address=WORKER, worker_id="w1",
                            posts=[auth], compute=compute,
                            masters=["http://m1:8000"],
                            on_auth=forgot.append, upload_state=uploads(auth))
    out = runner.cycle()
    check("an auth answer asks for a re-registration of that master",
          out.get("status") == "auth"
          and forgot == ["http://m1:8000"], (out, forgot))

    print("--- worker gossip ---")
    worker_masters._MASTER_STATE.clear()
    worker_masters._MASTER_STATE["http://m1:8000"] = {
        "last_ok": time.time(), "fails": 0}
    gossip_live = Post({"/get-template": {"status": "ok",
                                          "template": template(222),
                                          "cfg": {"element": "Cu"}},
                        "/submit-state": {"status": "ok",
                                          "sha256": "cd" * 32},
                        "/submit-template-result": {"status": "queued"}})
    runner = TemplateRunner(worker_address=WORKER, worker_id="w1",
                            posts=[gossip_live], masters=["http://m1:8000"],
                            compute=compute, upload_state=uploads(gossip_live))
    out = runner.cycle()
    subs = [b for p, b in gossip_live.calls if p == "/submit-template-result"]
    check("the result carries the live masters for gossip",
          out.get("status") == "queued" and subs
          and subs[0].get("masters") == ["http://m1:8000"], (out, subs))
    worker_masters._MASTER_STATE.clear()

    print("--- periodic master refresh ---")
    refreshed = []

    def refresh():
        refreshed.append(time.time())

    alone = Post()
    runner = TemplateRunner(worker_address=WORKER, worker_id="w1",
                            posts=[alone], compute=compute,
                            upload_state=uploads(alone), refresh=refresh)
    runner.run(cycles=2, sleep=lambda s: None)
    check("the refresh hook runs once within the peer interval",
          len(refreshed) == 1, refreshed)

    dead2 = Post()
    live2 = Post({"/get-template": {"status": "ok", "template": template(223),
                                    "cfg": {"element": "Cu"}},
                  "/submit-state": {"status": "ok", "sha256": "cd" * 32},
                  "/submit-template-result": {"status": "queued"}})
    names = ["http://a:8000"]
    runner = TemplateRunner(worker_address=WORKER, worker_id="w1",
                            posts=[dead2], masters=names, compute=compute,
                            upload_state=uploads(dead2))
    names.append("http://b:8000")
    runner.reconfigure(masters=names, posts=[dead2, live2],
                       upload_state=uploads(dead2, live2))
    out = runner.cycle()
    check("reconfigure adopts a discovered master",
          runner.client.masters == names and len(runner.posts) == 2
          and any(p == "/get-template" for p, _ in live2.calls), out)
    runner.reconfigure(masters=[], posts=[], upload_state=[])
    out = runner.cycle()
    check("an empty master list (all quarantined) is quiet",
          runner.client.masters == [] and out.get("status") == "unreachable",
          out)

    print("--- backoff ---")
    sleeps = []
    p1, p2 = Post(), Post()
    runner = TemplateRunner(worker_address=WORKER, worker_id="w1",
                            posts=[p1, p2], compute=compute,
                            upload_state=uploads(p1, p2))
    answers = runner.run(cycles=3, sleep=sleeps.append)
    check("every answer is unreachable",
          all(a.get("status") == "unreachable" for a in answers))
    check("the delay doubles from the minimum",
          sleeps == [BACKOFF_MIN_SEC, BACKOFF_MIN_SEC * 2,
                     BACKOFF_MIN_SEC * 4], sleeps)
    check("the delay is capped", BACKOFF_MAX_SEC >= BACKOFF_MIN_SEC * 4)

    print("--- a kept result backs off instead of spinning ---")
    # Live 2026-12-21: a non-final refusal (floor/quota) kept the paid result,
    # its answer status was "rejected" (not "busy"), and the old loop reset
    # the delay to 5 s and hammered the masters' 6 s/10 s upload windows.
    kept_post = Post({"/get-template": {"status": "ok",
                                        "template": template(333),
                                        "cfg": {"element": "Cu"}},
                      "/submit-state": {"status": "ok",
                                        "sha256": "cd" * 32},
                      "/submit-template-result": {
                          "status": "rejected", "code": 1009,
                          "reason": "n=3 is below the floor"}})
    kept_sleeps = []
    kept_runner = TemplateRunner(worker_address=WORKER, worker_id="w1",
                                 posts=[kept_post], compute=compute,
                                 upload_state=uploads(kept_post))
    kept_answers = kept_runner.run(cycles=3, sleep=kept_sleeps.append)
    check("a kept non-final refusal is marked kept",
          all(a.get("kept") and a.get("status") == "rejected"
              for a in kept_answers), kept_answers)
    check("a kept result backs off from the minimum instead of spinning",
          kept_sleeps == [BACKOFF_MIN_SEC, BACKOFF_MIN_SEC * 2,
                          BACKOFF_MIN_SEC * 4], kept_sleeps)

    hinted = Post({"/get-template": {"status": "busy",
                                     "reason": "verifying",
                                     "retry_after": 30}})
    hint_sleeps = []
    hint_runner = TemplateRunner(worker_address=WORKER, worker_id="w1",
                                 posts=[hinted], compute=compute,
                                 upload_state=uploads(hinted))
    hint_runner.run(cycles=1, sleep=hint_sleeps.append)
    check("a master's Retry-After hint is waited out",
          hint_sleeps == [30.0], hint_sleeps)

    sleeps = []
    runner = TemplateRunner(worker_address=WORKER, worker_id="w1",
                            posts=[live], compute=compute,
                            upload_state=uploads(live))
    runner.run(cycles=2, sleep=sleeps.append)
    check("a taken result does not back off", sleeps == [], sleeps)

    try:
        TemplateRunner(worker_address=WORKER, worker_id="w1", posts=[],
                       compute=compute)
        refused = False
    except ValueError:
        refused = True
    check("no masters is refused", refused)

    try:
        TemplateRunner(worker_address=WORKER, worker_id="w1", posts=[live],
                       compute=compute)
        missing = False
    except ValueError:
        missing = True
    check("a runner without upload_state is refused", missing)

    print("--- a crashing cycle does not stop the loop ---")
    sleeps3 = []
    runner3 = TemplateRunner(worker_address=WORKER, worker_id="w1",
                             posts=[live], compute=compute,
                             upload_state=uploads(live))
    calls3 = {"n": 0}

    def boom():
        calls3["n"] += 1
        raise RuntimeError("could not draw compact cluster n=5, dim=2")

    runner3.cycle = boom
    answers = runner3.run(cycles=2, sleep=sleeps3.append)
    check("a crashing cycle becomes an error answer and the loop continues",
          len(answers) == 2
          and all(a.get("status") == "error" for a in answers)
          and calls3["n"] == 2 and len(sleeps3) == 2,
          (answers, sleeps3))

    print("--- the element filter travels in /get-template ---")
    fpost = Post({"/get-template": {"status": "ok", "template": template(),
                                    "cfg": {"element": "Cu"}}})
    filt_runner = TemplateRunner(worker_address=WORKER, worker_id="w1",
                                 posts=[fpost], compute=compute,
                                 upload_state=uploads(fpost),
                                 element_filter="Au")
    out = filt_runner.cycle()
    body = fpost.calls[0][1] if fpost.calls else {}
    check("the runner sends only_element to the master",
          body.get("only_element") == "Au"
          and body.get("worker_address") == WORKER, body)
    check("a wrong-element offer is filtered before CP2K",
          out.get("status") == "filtered", out)
    plain = Post({"/get-template": {"status": "ok", "template": template(),
                                    "cfg": {"element": "Cu"}}})
    plain_runner = TemplateRunner(worker_address=WORKER, worker_id="w1",
                                  posts=[plain], compute=compute,
                                  upload_state=uploads(plain))
    plain_runner.cycle()
    check("without a filter the request is the old one",
          bool(plain.calls) and "only_element" not in plain.calls[0][1],
          plain.calls)

    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
