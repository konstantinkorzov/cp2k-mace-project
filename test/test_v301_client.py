#!/usr/bin/env python3
"""v30.1 worker client: template -> draw -> result -> outbox, offline.

compute/upload/submit are fakes; this covers the protocol, the promise that a
finished result is not recomputed when a master is busy, unreachable or has
lost the session, the cross-master delivery (each master gets its own state
upload), the paced re-upload of a failed state and the kept upload cache
of a master that already has the state.

Run: python3 test/test_v301_client.py
"""

import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.core import log as core_log  # noqa: E402
from dftnet.protocol import crypto, pq  # noqa: E402
from dftnet.protocol import geometry as draw  # noqa: E402
from dftnet.protocol import template as tpl  # noqa: E402
from dftnet.worker.template_client import Outbox, TemplateClient  # noqa: E402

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
OTHER = payable(0x33)


def make(nonce: int = 101, address: str = WORKER) -> dict:
    return tpl.make_template(system="Cu", composition={"Cu": 1}, dim=3,
                             n_atoms=4, nonce=nonce, base_id=BASE,
                             worker_address=address)


class Harness:
    """Fakes and counters for one client run."""

    def __init__(self, template: dict, answer=None, state_sha="ab" * 32,
                 state_path="/tmp/x.wfn"):
        self.template = template
        self.answer = answer or {"status": "queued"}
        self.state_sha = state_sha
        self.state_path = state_path
        self.fetched = 0
        self.computed = []
        self.uploaded = []
        self.submitted = []

    def fetch(self, address):
        self.fetched += 1
        return {"status": "ok", "template": self.template}

    def compute(self, template, species, points):
        self.computed.append((template, species, points))
        return {"state_path": self.state_path, "energy_ev": -2.0,
                "energy_hartree": -0.0735,
                "forces_ev_ang": [[0.0, 0.0, 0.0]] * len(species),
                "gap": 1.5, "mag": 1.0,
                "props": {"homo_lumo_gap_ev": 1.5},
                "scf": {"converged": True, "steps": 10}}

    def upload_state(self, path):
        self.uploaded.append(path)
        return self.state_sha

    def submit(self, record):
        self.submitted.append(record)
        answer = self.answer
        if callable(answer):
            answer = answer(record)
        return answer

    def client(self, outbox=None, **kw):
        return TemplateClient(worker_address=WORKER, fetch=self.fetch,
                              compute=self.compute,
                              upload_state=self.upload_state,
                              submit=self.submit, outbox=outbox, **kw)


def main():
    tmp = tempfile.mkdtemp(prefix="v301_client_")
    try:
        run(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


def run(tmp):
    state = os.path.join(tmp, "state.wfn")
    with open(state, "wb") as f:
        f.write(b"v301-state" * 8)

    print("--- the worker client ---")
    template = make()
    h = Harness(template, state_path=state)
    out = h.client().run_once()
    check("a template becomes a submitted result", out.get("status") == "queued")
    check("the geometry is the draw of the template",
          h.submitted and h.submitted[0]["geometry"]
          == draw.expected_template_geometry(template)[1].tolist())
    check("the species are the draw's species",
          h.submitted[0]["species"]
          == draw.expected_template_geometry(template)[0])
    check("the state upload gives the result its hash",
          h.submitted[0]["state_sha256"] == "ab" * 32)
    check("the client asks for work by its payout address",
          h.fetched == 1)
    check("the record keeps the local state path",
          h.submitted[0].get("state_path") == state, h.submitted[0])
    check("the record keeps the full DFT data for a local master",
          h.submitted[0].get("gap") == 1.5
          and h.submitted[0].get("energy_hartree") == -0.0735
          and h.submitted[0].get("props") == {"homo_lumo_gap_ev": 1.5}
          and (h.submitted[0].get("scf") or {}).get("steps") == 10,
          h.submitted[0])

    bad = dict(template, worker_address="nope")
    h = Harness(bad, state_path=state)
    out = h.client().run_once()
    check("a bad template is refused before CP2K",
          out.get("status") == "bad_template" and not h.computed)

    foreign = make(address=OTHER)
    h = Harness(foreign, state_path=state)
    out = h.client().run_once()
    check("a template that pays another address is refused before CP2K",
          out.get("status") == "bad_template" and not h.computed, out)

    print("--- the operator element filter ---")
    h = Harness(template, state_path=state)
    out = h.client(element_filter="Au").run_once()
    check("an offer of another element is filtered out before CP2K",
          out.get("status") == "filtered" and not h.computed, out)
    h = Harness(template, state_path=state)
    out = h.client(element_filter="cu").run_once()
    check("the filter matches the element case-insensitively",
          out.get("status") == "queued" and len(h.computed) == 1, out)
    # An old master ignores only_element; the client asks the next master
    # instead of stopping on an offer it will not compute.
    au = tpl.make_template(system="Au", composition={"Au": 1}, dim=3,
                           n_atoms=4, nonce=202, base_id=BASE,
                           worker_address=WORKER)
    calls = []
    h = Harness(au, state_path=state)

    def fetch_cu(address):
        calls.append("Cu")
        return {"status": "ok", "template": template}

    def fetch_au(address):
        calls.append("Au")
        return {"status": "ok", "template": au}

    client = TemplateClient(worker_address=WORKER,
                            fetch=[fetch_cu, fetch_au],
                            compute=h.compute, upload_state=h.upload_state,
                            submit=h.submit, element_filter="Au")
    out = client.run_once()
    check("a filtered offer lets the client ask the next master",
          out.get("status") == "queued" and calls == ["Cu", "Au"]
          and h.submitted
          and h.submitted[0]["template"].get("system") == "Au", (out, calls))

    h = Harness(template, answer={"status": "busy", "reason": "syncing"},
                state_path=state)
    box = Outbox(os.path.join(tmp, "outbox.json"))
    client = h.client(box)
    out = client.run_once()
    check("a busy master keeps the finished result",
          out.get("status") == "busy" and len(box) == 1)
    h.answer = {"status": "queued"}
    out = client.run_once()
    check("the next cycle delivers it without a new CP2K run",
          out.get("status") == "queued" and len(h.computed) == 1
          and len(box) == 0 and h.fetched == 1, (out, len(h.computed)))
    check("the retry does not upload the same state twice",
          len(h.uploaded) == 1, h.uploaded)

    h = Harness(template, state_path=state)
    box = Outbox(os.path.join(tmp, "outbox2.json"))
    os.makedirs(os.path.dirname(box.path), exist_ok=True)
    client = h.client(box)
    h.answer = {"status": "unreachable"}
    client.run_once()
    check("an unreachable master keeps the result",
          len(box) == 1 and len(h.computed) == 1)
    again = Outbox(box.path)
    check("the outbox survives a restart", len(again) == 1)
    check("the restarted outbox still knows the local state",
          again.items()[0].get("state_path") == state)

    h = Harness(template, answer={"status": "rejected", "reason": "bad shape",
                                  "code": 4029}, state_path=state)
    out = h.client().run_once()
    check("a proved-invalid result is not kept",
          out.get("status") == "rejected" and len(h.client().outbox) == 0)

    h = Harness(template, answer={"status": "rejected", "code": 4031,
                                  "reason": "base is not an ancestor"},
                state_path=state)
    client = h.client()
    out = client.run_once()
    check("a base refused by every master is dropped at once",
          out.get("status") == "rejected" and out.get("code") == 4031
          and len(client.outbox) == 0, out)
    h.answer = {"status": "queued"}
    out = client.run_once()
    check("after dropping the stale result the worker asks for new work",
          out.get("status") == "queued" and h.fetched == 2
          and len(client.outbox) == 0, (out, h.fetched))

    # Stale base on ALL masters with several masters: drop in one pass and
    # do not re-upload the state to a master that already has it.
    h = Harness(template, answer={"status": "rejected", "code": 4031,
                                  "reason": "base is not an ancestor"},
                state_path=state)
    uploads_seen = []

    def up_a(path):
        uploads_seen.append("a")
        return "ab" * 32

    def up_b(path):
        uploads_seen.append("b")
        return "cd" * 32

    client = TemplateClient(
        worker_address=WORKER, fetch=h.fetch, compute=h.compute,
        upload_state=[up_a, up_b], submit=[h.submit, h.submit],
        masters=["http://a:8000", "http://b:8000"])
    out = client.run_once()
    check("all-stale multi-master result is dropped in one pass",
          out.get("status") == "rejected" and len(client.outbox) == 0
          and uploads_seen == ["a", "b"], (out, uploads_seen))

    # One stale master + one unreachable: keep the paid result, but do not
    # re-upload to the stale master next cycle (its state is still there).
    h = Harness(template, state_path=state)
    up_calls = []

    def up_local(path):
        up_calls.append("local")
        return "ab" * 32

    def up_remote(path):
        up_calls.append("remote")
        return "cd" * 32

    def stale(record):
        return {"status": "rejected", "code": 4031, "reason": "stale base"}

    def down2(record):
        raise OSError("no route")

    client = TemplateClient(
        worker_address=WORKER, fetch=h.fetch, compute=h.compute,
        upload_state=[up_local, up_remote], submit=[stale, down2],
        masters=["http://local:8000", "http://remote:8000"])
    out = client.run_once()
    first_uploads = list(up_calls)
    out2 = client.run_once()
    check("a mixed stale/unreachable result is kept without re-uploading "
          "to the stale master",
          len(client.outbox) == 1 and first_uploads == ["local", "remote"]
          and up_calls == ["local", "remote"], (out, out2, up_calls))

    h = Harness(template, answer={"status": "duplicate", "code": 4034},
                state_path=state)
    out = h.client().run_once()
    check("a duplicate is settled, not retried",
          out.get("status") == "duplicate" and len(h.client().outbox) == 0)

    h = Harness(template, answer={"status": "rejected", "code": 1009,
                                  "reason": "result: n=4 is below the floor 5"},
                state_path=state)
    client = h.client()
    out = client.run_once()
    check("a floor/quota refusal keeps the paid result for a retry",
          out.get("status") == "rejected" and len(client.outbox) == 1, out)
    for _ in range(client.BASE_RETRY_LIMIT - 1):
        out = client.run_once()
    check("a result refused by every master for ever is dropped after the limit",
          len(client.outbox) == 0 and out.get("code") == 1009, out)
    h.answer = {"status": "queued"}
    out = client.run_once()
    check("after the dropped refusal the worker asks for new work",
          out.get("status") == "queued" and h.fetched == 2
          and len(client.outbox) == 0, (out, h.fetched))

    h = Harness(template, state_sha="short", state_path=state)
    client = h.client()
    out = client.run_once()
    check("a state that was not stored keeps the result",
          out.get("status") == "unreachable" and not h.submitted
          and len(client.outbox) == 1)

    print("--- a failed state upload is paced, not hammered ---")
    h = Harness(template, answer={"status": "queued"}, state_path=state)
    tries = []

    def refuse_upload(path):
        tries.append(path)
        return ""

    client = TemplateClient(worker_address=WORKER, fetch=h.fetch,
                            compute=h.compute, upload_state=refuse_upload,
                            submit=h.submit)
    out1 = client.run_once()
    out2 = client.run_once()
    check("a failed upload is not retried inside the master's window",
          len(tries) == 1 and len(client.outbox) == 1
          and not h.submitted and out1.get("kept") and out2.get("kept"),
          (tries, out1, out2))
    client._upload_wait.clear()
    client.run_once()
    check("after the upload retry window the upload is tried again",
          len(tries) == 2, tries)

    h = Harness(template, answer={"status": "rejected", "code": 1009,
                                  "reason": "closed size"}, state_path=state)
    client = h.client()
    out1 = client.run_once()
    out2 = client.run_once()
    check("a non-final refusal keeps the uploaded state on the master",
          out1.get("kept") and out2.get("kept")
          and len(h.uploaded) == 1 and len(client.outbox) == 1,
          (out1, out2, h.uploaded))

    h = Harness(template, answer={"status": "rejected", "code": 4023,
                                  "reason": "no state file"},
                state_path=state)
    client = h.client()
    client.run_once()
    client.run_once()
    check("a master that lost the state gets a fresh upload",
          len(h.uploaded) == 2 and len(client.outbox) == 1, h.uploaded)

    h = Harness(template, answer={"status": "auth", "reason": "session gone"},
                state_path=state)
    client = TemplateClient(worker_address=WORKER, fetch=h.fetch,
                            compute=h.compute,
                            upload_state=h.upload_state, submit=h.submit,
                            masters=["http://m1:8000"])
    out = client.run_once()
    check("a lost session keeps the result and names the master",
          out.get("status") == "auth" and len(client.outbox) == 1
          and out.get("master") == "http://m1:8000", out)

    print("--- a lost local state is not recomputed ---")
    h = Harness(template, state_path=os.path.join(tmp, "gone.wfn"))
    client = h.client()
    out = client.run_once()
    check("a missing state drops the result instead of a second CP2K run",
          out.get("status") == "failed" and len(h.computed) == 1
          and not h.submitted and len(client.outbox) == 0, (out, h.computed))

    print("--- the result follows its base to another master ---")
    calls = []

    def down(record):
        calls.append("down")
        return {"status": "unreachable"}

    h = Harness(template, answer={"status": "queued"}, state_path=state)
    uploads = [lambda p: "ef" * 32, lambda p: "cd" * 32]
    client = TemplateClient(worker_address=WORKER, fetch=h.fetch,
                            compute=h.compute, upload_state=uploads,
                            submit=[down, h.submit],
                            masters=["http://m1:8000", "http://m2:8000"])
    out = client.run_once()
    check("an unreachable master is skipped for the next",
          out.get("status") == "queued" and calls == ["down"]
          and len(client.outbox) == 0, (out, calls))
    check("the second master got its own upload and its own hash",
          h.submitted and h.submitted[0]["state_sha256"] == "cd" * 32,
          h.submitted)

    h = Harness(template, answer={"status": "queued"}, state_path=state)
    calls_upload = []

    def no_upload(path):
        calls_upload.append("bad")
        return ""

    client = TemplateClient(worker_address=WORKER, fetch=h.fetch,
                            compute=h.compute,
                            upload_state=[no_upload, h.upload_state],
                            submit=[h.submit, h.submit])
    out = client.run_once()
    check("a master whose upload did not land is skipped",
          out.get("status") == "queued" and calls_upload == ["bad"]
          and len(h.submitted) == 1, (out, calls_upload, h.submitted))

    asked = []

    def lagging(record):
        asked.append("lagging")
        return {"status": "rejected", "code": 4031,
                "reason": "base is not an ancestor within 10 blocks"}

    h = Harness(template, answer={"status": "queued"}, state_path=state)
    client = TemplateClient(worker_address=WORKER, fetch=h.fetch,
                            compute=h.compute,
                            upload_state=h.upload_state,
                            submit=[lagging, h.submit],
                            masters=["http://a", "http://b"])
    out = client.run_once()
    check("a lagging master is skipped for the next",
          out.get("status") == "queued" and asked == ["lagging"]
          and len(client.outbox) == 0, (out, asked))

    h = Harness(template, answer={"status": "queued"}, state_path=state)
    client = TemplateClient(worker_address=WORKER, fetch=h.fetch,
                            compute=h.compute,
                            upload_state=h.upload_state,
                            submit=[lambda r: {"status": "busy"}, h.submit])
    out = client.run_once()
    check("a busy master is skipped too", out.get("status") == "queued")

    def raises(record):
        raise OSError("no route")

    h = Harness(template, state_path=state)
    client = TemplateClient(worker_address=WORKER, fetch=h.fetch,
                            compute=h.compute, upload_state=h.upload_state,
                            submit=[raises])
    out = client.run_once()
    check("a transport error keeps the result",
          out.get("status") == "unreachable" and len(client.outbox) == 1)

    h = Harness(template, state_path=state)
    client = TemplateClient(
        worker_address=WORKER,
        fetch=[lambda a: {"status": "busy"}, h.fetch],
        compute=h.compute, upload_state=h.upload_state, submit=h.submit,
        masters=["http://a", "http://b"])
    out = client.run_once()
    check("a busy master is skipped when asking for work",
          out.get("status") == "queued" and h.fetched == 1
          and client.last_master == "http://b",
          (out, client.last_master))

    print("--- a refused fetch is visible in the log ---")
    events = []
    original = core_log.event

    def capture(message, **fields):
        events.append((message, fields))

    core_log.event = capture
    try:
        h = Harness(template, state_path=state)
        h.fetch = lambda addr: {"status": "busy", "reason": "syncing"}
        out = h.client().run_once()
    finally:
        core_log.event = original
    check("no template is logged with its status and reason",
          out.get("status") == "busy"
          and any(f.get("event") == "template.fetch_refused"
                  for _m, f in events), events)

    print("--- a lost session is noticed from the heartbeat ---")
    from dftnet.worker import client as worker_client

    check("an unknown worker is a lost session",
          worker_client.session_lost(200, {"status": "unknown"}))
    check("an unauthorized session is a lost session",
          worker_client.session_lost(200, {"status": "unauthorized"}))
    check("a live session is not",
          not worker_client.session_lost(200, {"status": "ok"}))
    check("a 400/403 is a lost session too",
          worker_client.session_lost(400, None)
          and worker_client.session_lost(403, None))

    print("--- an old outbox record without a state file ---")
    box = Outbox(os.path.join(tmp, "legacy.json"))
    box.add({"template": template, "geometry": [[0, 0, 0]], "species": ["Cu"],
             "state_sha256": "ab" * 32})
    out = Harness(template, answer={"status": "queued"},
                  state_path=state).client(box).run_once()
    check("a legacy record is still delivered with its hash",
          out.get("status") == "queued" and len(box) == 0)

    print("--- an old result is enriched from its cached CP2K JSON ---")
    legacy_dir = os.path.join(tmp, "legacy_cache")
    os.makedirs(legacy_dir, exist_ok=True)
    legacy_wfn = os.path.join(legacy_dir, "p-RESTART.wfn")
    with open(legacy_wfn, "wb") as f:
        f.write(b"old-state" * 8)
    with open(os.path.join(legacy_dir, "p.json"), "w",
              encoding="utf-8") as f:
        json.dump({"energy_ev": -5.0, "energy_hartree": -0.1838,
                   "forces_ev_ang": [[0.0, 0.0, 0.1]] * 4,
                   "gap": 1.1, "mag": 0.0, "scf_steps": 12,
                   "force_max_ev_ang": 0.1,
                   "homo_lumo_gap_ev": 1.1}, f)
    box = Outbox(os.path.join(tmp, "legacy_cache.json"))
    box.add({"template": template, "geometry": [[0, 0, 0]],
             "species": ["Cu", "Cu", "Cu", "Cu"],
             "state_path": legacy_wfn, "energy_ev": -5.0})
    h = Harness(template, state_path=legacy_wfn)
    out = h.client(box).run_once()
    got = h.submitted[0] if h.submitted else {}
    check("the old outbox record gets its forces and props from the cache",
          out.get("status") == "queued"
          and got.get("forces_ev_ang") == [[0.0, 0.0, 0.1]] * 4
          and got.get("props") == {"force_max_ev_ang": 0.1,
                                   "homo_lumo_gap_ev": 1.1}
          and got.get("gap") == 1.1, got)

    print("--- an undrawable template from a foreign master is a verdict ---")
    bad = tpl.make_template(system="Fe2O3", composition={"Fe": 2, "O": 3},
                            dim=2, n_atoms=5, nonce=7, base_id=BASE,
                            worker_address=WORKER, geom_version=8)
    check("the undrawable template still passes the shape check",
          tpl.template_shape_problems(bad) == [],
          tpl.template_shape_problems(bad))
    hb = Harness(bad, state_path=state)
    out = hb.client().run_once()
    check("an undrawable template is bad_template, compute is not called",
          out.get("status") == "bad_template" and not hb.computed, out)
    probs = draw.template_geometry_problems(
        bad, [[0.0, 0.0, 0.0]] * 5, ["Fe", "Fe", "Fe", "Fe", "O"])
    check("template_geometry_problems returns a problem, not a RuntimeError",
          bool(probs), probs)

    print("--- A-3: a light-accepted queued result keeps the outbox ---")
    key = str(template.get("template_hash") or "")
    h = Harness(template, answer={"status": "queued", "pending_verify": True,
                                  "template_hash": key},
                state_path=state)
    status_now = {"answer": {"status": "queued", "template_hash": key,
                             "pending_verify": True}}
    asked = []

    def result_status(asked_key):
        asked.append(asked_key)
        return dict(status_now["answer"])

    client = h.client(result_status=result_status)
    out = client.run_once()
    check("queued+pending_verify keeps the outbox and does not recompute",
          out.get("status") == "queued" and out.get("kept") is True
          and len(client.outbox) == 1 and len(h.computed) == 1,
          (out, len(client.outbox), len(h.computed)))
    status_now["answer"] = {"status": "verifying", "template_hash": key}
    out = client.run_once()
    check("verifying keeps polling without re-uploading or recomputing",
          out.get("status") == "queued" and len(client.outbox) == 1
          and len(h.computed) == 1 and asked and asked[-1] == key,
          (out, asked, len(h.uploaded)))
    status_now["answer"] = {"status": "written", "template_hash": key,
                            "block": "block-x", "final": True}
    out = client.run_once()
    check("written settles only after the block exists",
          out.get("status") == "written" and len(client.outbox) == 0
          and len(h.computed) == 1, (out, len(client.outbox)))

    h2 = Harness(make(nonce=306), answer={"status": "queued",
                                          "pending_verify": True},
                 state_path=state)
    drop_now = {"answer": {"status": "queued", "pending_verify": True}}
    client2 = h2.client(result_status=lambda _k: dict(drop_now["answer"]))
    client2.run_once()
    check("a second pending result is still kept",
          len(client2.outbox) == 1 and len(h2.computed) == 1)
    drop_now["answer"] = {"status": "dropped", "code": 4031,
                          "reason": "base left the window", "final": True}
    out = client2.run_once()
    check("a final dropped status is reported and settles the outbox",
          out.get("status") == "dropped" and len(client2.outbox) == 0
          and len(h2.computed) == 1, (out, len(client2.outbox)))


if __name__ == "__main__":
    sys.exit(main())
