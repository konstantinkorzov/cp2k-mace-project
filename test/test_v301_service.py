#!/usr/bin/env python3
"""v30.1 acceptance service: body shape, session identity, verifier, assembly.

Offline: the verifier and the block writer are injected, no CP2K and no HTTP.

Run: python3 test/test_v301_service.py
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.core import reasons as rc  # noqa: E402
from dftnet.master import template_wiring as wiring  # noqa: E402
from dftnet.master import templates as mt  # noqa: E402
from dftnet.master import verification as ver  # noqa: E402
from dftnet.master import workers as mworkers  # noqa: E402
from dftnet.master.template_service import TemplateService  # noqa: E402
from dftnet.protocol import crypto, pq  # noqa: E402
from dftnet.protocol import fingerprint as fp
from dftnet.protocol import geometry as draw  # noqa: E402
from dftnet.protocol import template as tpl  # noqa: E402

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


def make(n_atoms: int = 4, nonce: int = 91) -> dict:
    return tpl.make_template(system="Cu", composition={"Cu": 1}, dim=3,
                             n_atoms=n_atoms, nonce=nonce, base_id=BASE,
                             worker_address=WORKER)


def body_for(template: dict, sha: str = None) -> dict:
    species, points = draw.expected_template_geometry(template)
    return {"template": template, "geometry": points.tolist(),
            "species": species, "state_sha256": sha or "ab" * 32,
            "energy_ev": -1.0}


def service(*, verify, assemble, rules=None, queue=None):
    holder = {"rules": rules or {"counts": {}, "floor_n": 2,
                                 "formula_size": 1,
                                 "allowed_bases": {BASE}, "known": [],
                                 "head_id": BASE,
                                 "composition": {"Cu": 1}, "dim": 3},
              "verified": [], "assembled": []}

    def rules_fn():
        return holder["rules"]

    def verify_fn(one):
        holder["verified"].append(one)
        return verify(one)

    def assemble_fn(item):
        holder["assembled"].append(item)
        return assemble(item)

    svc = TemplateService(cfg={"element": "Cu"}, queue=queue or mt.ResultQueue(),
                          rules=rules_fn, verifier=verify_fn,
                          assemble=assemble_fn, charge=0,
                          multiplicity_fn=lambda n: 1)
    return svc, holder


def lock_tests():
    """A running CP2K must not hold the lock that offers and submits need."""
    print("--- the service lock ---")
    started = threading.Event()

    def slow(one):
        started.set()
        time.sleep(1.2)
        return {"valid": True}

    svc, _h = service(verify=slow, assemble=lambda item: "block-1")
    body = body_for(make())
    th = threading.Thread(target=lambda: svc.accept(body, "w"), daemon=True)
    th.start()
    started.wait(2)
    t0 = time.perf_counter()
    offer = svc.issue(WORKER)
    waited = time.perf_counter() - t0
    t1 = time.perf_counter()
    again = svc.accept(body, "w")
    waited2 = time.perf_counter() - t1
    th.join()
    check("a running CP2K does not block /get-template",
          offer.get("status") in ("ok", "rejected") and waited < 0.2,
          (offer, waited))
    check("the same result while it verifies answers 'busy' at once",
          again.get("status") == "busy" and waited2 < 0.2,
          (again, waited2))
    check("the service is free again after the run",
          svc.issue(WORKER).get("status") in ("ok", "rejected"))


def pending_tests():
    """A failed verdict must release the pending slot, not block a retry."""
    print("--- a pending acceptance is released ---")
    calls = {"n": 0}

    def flaky(one):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"valid": False, "reason": "no", "code": rc.NOT_CONVERGED}
        return {"valid": True}

    svc, _h = service(verify=flaky, assemble=lambda item: "block-1")
    body = body_for(make(nonce=93))
    first = svc.accept(body, "w")
    second = svc.accept(body, "w")
    check("a failed verdict is not queued",
          first.get("status") == "rejected", first)
    check("the pending entry is released after a failure",
          second.get("status") == "queued", second)


def offer_limit_tests():
    """One worker cannot reserve every open size; its old offers are replaced."""
    print("--- live offers are bounded per worker ---")
    svc, _h = service(verify=lambda one: {"valid": True},
                      assemble=lambda item: "block-1")
    outcomes = [svc.issue(WORKER, worker_id="attacker")
                for _ in range(TemplateService.MAX_OFFERS_PER_WORKER + 40)]
    active = svc.stats()["active"]
    check("one worker's live offers are capped",
          0 < active <= TemplateService.MAX_OFFERS_PER_WORKER
          and any(o.get("status") == "ok" for o in outcomes),
          (active, [o.get("status") for o in outcomes[-3:]]))
    honest = svc.issue(WORKER, worker_id="honest")
    check("another worker still gets a template",
          honest.get("status") == "ok", honest)

    svc, _h = service(verify=lambda one: {"valid": False, "reason": "no",
                                          "code": rc.NOT_CONVERGED},
                      assemble=lambda item: "block-x")
    offered = svc.issue(WORKER, worker_id="w1")["template"]
    check("an offer reserves its slot", svc.reservations() != {})
    out = svc.accept(body_for(offered), "w1")
    check("a proven rejection frees the offer's slot",
          out.get("status") == "rejected" and svc.reservations() == {}, out)


def main():
    tmp = tempfile.mkdtemp(prefix="v301_service_")
    try:
        run(tmp)
        issue_tests()
        offer_limit_tests()
        template_history_wire_tests()
        history_backfill_tests()
        verifier_mode_tests()
        lock_tests()
        pending_tests()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


def run(tmp):
    print("--- the acceptance service ---")
    t = make()
    svc, h = service(verify=lambda one: {"valid": True},
                     assemble=lambda item: "block-1")
    out = svc.accept(body_for(t), "worker-1")
    check("a valid result is queued and assembled",
          out.get("status") == "queued"
          and out.get("assembly", [{}])[0].get("status") == "written", out)
    check("the worker id comes from the session",
          h["verified"][0]["worker_id"] == "worker-1")
    spoof = dict(body_for(make(nonce=92)), worker_id="someone-else")
    svc, h = service(verify=lambda one: {"valid": False, "reason": "no",
                                         "code": rc.NOT_CONVERGED},
                     assemble=lambda item: "block-x")
    out = svc.accept(spoof, "worker-2")
    check("the body cannot name another worker",
          h["verified"][0]["worker_id"] == "worker-2")
    check("a refused CP2K verdict is not queued",
          out.get("status") == "rejected"
          and rc.has_code(out["problems"], rc.NOT_CONVERGED))

    svc, h = service(verify=lambda one: {"valid": True},
                     assemble=lambda item: "block-1")
    bad = body_for(make())
    bad["state_sha256"] = "nope"
    out = svc.accept(bad, "w")
    check("a bad state hash is refused before anything else",
          out.get("status") == "rejected" and not h["verified"]
          and not h["assembled"])

    svc, h = service(verify=lambda one: {"valid": True},
                     assemble=lambda item: "block-1",
                     rules={"counts": {}, "floor_n": 2, "formula_size": 1,
                            "allowed_bases": {"cd" * 32}, "known": []})
    out = svc.accept(body_for(make()), "w")
    check("a stale base never reaches the verifier",
          out.get("status") == "rejected" and not h["verified"])

    svc, h = service(verify=lambda one: {"valid": True},
                     assemble=lambda item: "block-1")
    first_block = body_for(make(nonce=94))
    first_block["e_isolated_atom"] = {"Cu": -1500.0}
    svc.accept(first_block, "w")
    check("the isolated-atom map reaches the verifier",
          h["verified"][0].get("e_isolated_atom") == {"Cu": -1500.0})

    svc, h = service(verify=lambda one: {"valid": True},
                     assemble=lambda item: None)
    out = svc.accept(body_for(make()), "w")
    failed = [r for r in out.get("assembly") or [] if r["status"] == "failed"]
    check("a failed assembly leaves the result queued for the next pump",
          out.get("status") == "queued" and len(failed) == 1, out)

    svc, h = service(verify=lambda one: {"valid": True},
                     assemble=lambda item: "block-1")
    replay = body_for(make(nonce=93))
    first = svc.accept(replay, "w")
    # The block is on the chain now: the prefix carries its fingerprint.
    h["rules"]["known"] = [fp.fingerprint_of(
        replay["geometry"], replay["species"], 0, 1)]
    second = svc.accept(replay, "w")
    replay_refused = (second.get("status") == "duplicate"
                      or rc.has_code(second.get("problems") or [], rc.TEMPLATE_DUPLICATE))
    check("a replay is a duplicate and does not pay a second SCF",
          first.get("status") == "queued" and replay_refused
          and len(h["verified"]) == 1, second)


def issue_tests():
    print("--- issuing a template ---")
    svc, h = service(verify=lambda one: {"valid": True},
                     assemble=lambda item: "block-1")
    bad = svc.issue("not-an-address")
    check("an unpayable address gets no template",
          bad.get("status") == "rejected" and bad.get("code") == rc.TEMPLATE_PAYOUT)
    out = svc.issue(WORKER, roll=0)
    template = out.get("template") or {}
    check("a template is offered", out.get("status") == "ok"
          and tpl.template_shape_problems(template) == [], out)
    check("the template orders work against the head",
          template.get("base_id") == BASE)
    check("the payout is the address the worker named",
          template.get("worker_address") == WORKER)
    n = int(template.get("n_atoms") or 0)
    check("the offered size holds a reserved slot",
          svc.reservations().get(n) == 1, svc.reservations())
    check("the offer carries the physics for the worker",
          out.get("cfg", {}).get("element") == "Cu"
          and "eps_scf" in out.get("cfg", {}), out.get("cfg"))
    check("the offer carries the unit conversions",
          out.get("cfg", {}).get("hartree_to_ev") is not None
          and out.get("cfg", {}).get("hartree_bohr_to_ev_ang") is not None)
    body = body_for(template)
    out = svc.accept(body, "w")
    check("an accepted result frees its slot",
          out.get("status") == "queued" and svc.reservations() == {})
    second = svc.issue(WORKER, roll=51)
    check("the next offer is a different draw",
          second.get("status") == "ok"
          and second["template"]["template_hash"] != template["template_hash"])

    svc, h = service(verify=lambda one: {"valid": True},
                     assemble=lambda item: "block-1",
                     rules={"counts": {2: 10, 3: 28, 4: 52}, "floor_n": 2,
                            "formula_size": 1, "allowed_bases": {BASE},
                            "known": [], "head_id": BASE,
                            "composition": {"Cu": 1}, "dim": 3})
    check("a closed frontier offers nothing",
          svc.issue(WORKER).get("code") == rc.QUOTA)

    print("--- syncing and last-30-blocks gates ---")
    svc, h = service(verify=lambda one: {"valid": True},
                     assemble=lambda item: "block-1")
    h["rules"]["syncing"] = True
    out = svc.issue(WORKER)
    check("a syncing master issues no template",
          out.get("status") == "busy" and "syncing" in str(out.get("reason")),
          out)
    h["rules"]["syncing"] = False
    h["rules"]["tail_verified"] = False
    out = svc.issue(WORKER)
    check("one verified head is not enough while the last 30 are not verified",
          out.get("status") == "busy"
          and "last 30" in str(out.get("reason")), out)
    h["rules"]["tail_verified"] = True
    out = svc.issue(WORKER)
    check("a verified tail window issues templates again",
          out.get("status") == "ok", out)

    # A result kept from an earlier cycle must be written before new work.
    svc, h = service(verify=lambda one: {"valid": True},
                     assemble=lambda item: None)
    kept = svc.issue(WORKER, roll=0)["template"]
    first = svc.accept(body_for(kept), "w")
    check("the result stays queued while the writer fails",
          first.get("status") == "queued" and len(svc.queue) == 1)
    h["assembled"].clear()

    def late(item):
        h["assembled"].append(item)
        return "block-late"

    svc.assemble = late
    out = svc.issue(WORKER, roll=50)
    check("a kept result is written before the next offer",
          out.get("status") == "ok" and len(h["assembled"]) == 1
          and len(svc.queue) == 0, out)


def history_backfill_tests():
    print("--- accepted-work history is rebuilt from the chain ---")
    tmp = tempfile.mkdtemp(prefix="history_backfill_")
    try:
        class _State:
            registered_workers = {"wA": {"pubkey_hash": "wA"}}

        class _Chain:
            def list_blocks(self, _out):
                return [{"path": "/b1"}, {"path": "/b2"}, {"path": "/b3"}]

            def read_header(self, path):
                if path in ("/b1", "/b2"):
                    return {"worker_address": "wA"}
                if path == "/b3":
                    return {"worker_address": "wB"}
                raise OSError("bad")

            def is_address(self, addr):
                return addr in ("wA", "wB")

        history = mworkers.History(cfg={"results_root": tmp}, state=_State())
        n = history.backfill_from_chain(_Chain(), "/out")
        check("history is rebuilt from accepted template blocks",
              n == 2 and history.has_history("wA") and history.has_history("wB"),
              (n, history.has_history("wA"), history.has_history("wB")))
        data = json.load(open(os.path.join(tmp, "workers_history.json")))
        check("the backfill counts the real number of blocks",
              data.get("wA", {}).get("accepted") == 2
              and data.get("wB", {}).get("accepted") == 1, data)
        check("backfill is idempotent",
              history.backfill_from_chain(_Chain(), "/out") == 2
              and json.load(open(os.path.join(tmp, "workers_history.json")))
              == data)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def template_history_wire_tests():
    print("--- accepted template results feed worker history ---")

    seen = []

    class BA:
        @staticmethod
        def write_template_block(**kw):
            return "block-x"

    class Q:
        def ok(self, *a, **k):
            return True

        def reason_text(self, *a, **k):
            return "quota"

    class Blobs:
        def mark_used(self, _x):
            pass

    svc = wiring.install(
        {"element": "Cu", "output_dir": "/tmp"}, object(), object(), Q(),
        None, Blobs(), lambda *a, **k: ([], 0), lambda *a, **k: None,
        lambda s: s, lambda s, **k: s, lambda *a, **k: None,
        lambda *a, **k: True, (1024, 0.02), BA,
        note_accepted=seen.append)
    item = {"template": {"n_atoms": 3, "composition": {"Cu": 1}},
            "result": {"worker_id": "worker_1"}, "verdict": {}}
    path = svc.assemble(item)
    check("an accepted template result records the worker history",
          path == "block-x" and seen == ["worker_1"], (path, seen))
    BA.write_template_block = staticmethod(lambda **kw: None)
    path = svc.assemble(item)
    check("a refused template result does not record history",
          path is None and seen == ["worker_1"], (path, seen))


def verifier_mode_tests():
    print("--- the verifier is template-only ---")
    cfg = {"output_dir": "/nonexistent", "element": "Cu"}
    ctx = ver.VerificationContext(tr=lambda s: s, trf=lambda s, **kw: s,
                                  inline_max_bytes=16, tol_energy_ev=0.02)
    task = {"struct_id": "t", "n_atoms": 3}
    out = ver.verify_state_payload(cfg, task, {}, ctx=ctx)
    check("a result without geometry is refused before any stage check",
          out.get("reason") == "no geometry in the payload"
          and out.get("code") == rc.OK, out)


if __name__ == "__main__":
    sys.exit(main())
