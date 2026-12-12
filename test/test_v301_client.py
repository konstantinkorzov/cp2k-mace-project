#!/usr/bin/env python3
"""v30.1 worker client: template -> draw -> result -> outbox, offline.

compute/upload/submit are fakes; this covers the protocol and the promise that
a finished result is not recomputed when the master is busy or unreachable.

Run: python3 test/test_v301_client.py
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.protocol import crypto, pq  # noqa: E402
from dftnet.protocol import geometry_v301 as draw  # noqa: E402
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


def make(nonce: int = 101) -> dict:
    return tpl.make_template(system="Cu", composition={"Cu": 1}, dim=3,
                             n_atoms=4, nonce=nonce, base_id=BASE,
                             worker_address=WORKER)


class Harness:
    """Fakes and counters for one client run."""

    def __init__(self, template: dict, answer=None, state_sha="ab" * 32):
        self.template = template
        self.answer = answer or {"status": "queued"}
        self.state_sha = state_sha
        self.fetched = 0
        self.computed = []
        self.uploaded = []
        self.submitted = []

    def fetch(self, address):
        self.fetched += 1
        return {"status": "ok", "template": self.template}

    def compute(self, template, species, points):
        self.computed.append((template, species, points))
        return {"state_path": "/tmp/x.wfn", "energy_ev": -2.0,
                "forces_ev_ang": [[0.0, 0.0, 0.0]] * len(species)}

    def upload_state(self, path):
        self.uploaded.append(path)
        return self.state_sha

    def submit(self, record):
        self.submitted.append(record)
        answer = self.answer
        if callable(answer):
            answer = answer(record)
        return answer

    def client(self, outbox=None):
        return TemplateClient(worker_address=WORKER, fetch=self.fetch,
                              compute=self.compute, upload_state=self.upload_state,
                              submit=self.submit, outbox=outbox)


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
    print("--- the worker client ---")
    template = make()
    h = Harness(template)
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

    bad = dict(template, worker_address="nope")
    h = Harness(bad)
    out = h.client().run_once()
    check("a bad template is refused before CP2K",
          out.get("status") == "bad_template" and not h.computed)

    h = Harness(template, answer={"status": "busy", "reason": "syncing"})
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

    h = Harness(template)
    box = Outbox(os.path.join(tmp, "outbox2.json"))
    os.makedirs(os.path.dirname(box.path), exist_ok=True)
    client = h.client(box)
    h.answer = {"status": "unreachable"}
    client.run_once()
    check("an unreachable master keeps the result",
          len(box) == 1 and len(h.computed) == 1)
    again = Outbox(box.path)
    check("the outbox survives a restart", len(again) == 1)

    h.answer = {"status": "rejected", "reason": "stale base", "code": 4031}
    out = h.client().run_once()
    check("a refusal for good is not kept",
          out.get("status") == "rejected" and len(h.client().outbox) == 0)

    h = Harness(template, answer={"status": "duplicate", "code": 4034})
    out = h.client().run_once()
    check("a duplicate is settled, not retried",
          out.get("status") == "duplicate" and len(h.client().outbox) == 0)

    h = Harness(template, state_sha="short")
    out = h.client().run_once()
    check("a state that was not stored is a failed run",
          out.get("status") == "failed" and not h.submitted)

    print("--- the result follows its base to another master ---")
    calls = []

    def down(record):
        calls.append("down")
        return {"status": "unreachable"}

    h = Harness(template, answer={"status": "queued"})
    client = TemplateClient(worker_address=WORKER, fetch=h.fetch,
                            compute=h.compute, upload_state=h.upload_state,
                            submit=[down, h.submit])
    out = client.run_once()
    check("an unreachable master is skipped for the next",
          out.get("status") == "queued" and calls == ["down"]
          and len(client.outbox) == 0, (out, calls))

    h = Harness(template, answer={"status": "queued"})
    client = TemplateClient(worker_address=WORKER, fetch=h.fetch,
                            compute=h.compute, upload_state=h.upload_state,
                            submit=[lambda r: {"status": "busy"}, h.submit])
    out = client.run_once()
    check("a busy master is skipped too", out.get("status") == "queued")

    def raises(record):
        raise OSError("no route")

    h = Harness(template)
    client = TemplateClient(worker_address=WORKER, fetch=h.fetch,
                            compute=h.compute, upload_state=h.upload_state,
                            submit=[raises])
    out = client.run_once()
    check("a transport error keeps the result",
          out.get("status") == "unreachable" and len(client.outbox) == 1)

    h = Harness(template)
    client = TemplateClient(
        worker_address=WORKER,
        fetch=[lambda a: {"status": "busy"}, h.fetch],
        compute=h.compute, upload_state=h.upload_state, submit=h.submit)
    out = client.run_once()
    check("a busy master is skipped when asking for work",
          out.get("status") == "queued" and h.fetched == 1)


if __name__ == "__main__":
    sys.exit(main())
