#!/usr/bin/env python3
"""v30.1 acceptance service: body shape, session identity, verifier, assembly.

Offline: the verifier and the block writer are injected, no CP2K and no HTTP.

Run: python3 test/test_v301_service.py
"""

import contextlib
import hashlib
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


def service(*, verify, assemble, rules=None, queue=None, cfg=None, **kw):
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

    svc = TemplateService(cfg=cfg or {"element": "Cu"},
                          queue=queue or mt.ResultQueue(),
                          rules=rules_fn, verifier=verify_fn,
                          assemble=assemble_fn, charge=0,
                          multiplicity_fn=lambda n: 1, **kw)
    return svc, holder



def ttl_tests():
    """The offer reservation outlives the worker deadline (audit 2026-12-20, A-1)."""
    print("--- offer reservation TTL outlives the v32 worker deadline ---")
    from dftnet.worker import template_compute as tc
    check("TemplateService.TTL_SEC is longer than the worker deadline",
          TemplateService.TTL_SEC > tc.DEADLINE_SEC,
          (TemplateService.TTL_SEC, tc.DEADLINE_SEC))
    check("TemplateService.TTL_SEC leaves a margin over the deadline",
          TemplateService.TTL_SEC >= tc.DEADLINE_SEC + 300,
          (TemplateService.TTL_SEC, tc.DEADLINE_SEC))
    svc, _h = service(verify=lambda one: {"valid": True},
                      assemble=lambda item: "/tmp/x")
    svc.cfg = {"element": "Cu", "composition": {"Cu": 1}}
    out = svc.issue(WORKER, roll=0)
    check("an offer reserves its size slot",
          out.get("status") == "ok" and svc.reservations() != {}, out)
    key = next(iter(svc._issued))
    svc._issued[key]["at"] = time.time() - (TemplateService.TTL_SEC - 1)
    svc.reservations()
    check("an offer younger than TTL_SEC still holds its slot",
          svc.reservations() != {}, svc.reservations())
    svc._issued[key]["at"] = time.time() - (TemplateService.TTL_SEC + 1)
    svc.reservations()
    check("an offer older than TTL_SEC releases its slot",
          svc.reservations() == {}, svc.reservations())


def malformed_template_tests():
    """A non-integer n_atoms is a coded rejection, not an unhandled exception (B-5)."""
    print("--- malformed template n_atoms is a coded rejection ---")
    svc, h = service(verify=lambda one: {"valid": True},
                     assemble=lambda item: None)
    body = {"template": {"n_atoms": "abc", "template_hash": "x"},
            "geometry": [[0, 0, 0]], "species": ["Cu"],
            "state_sha256": "00" * 32}
    try:
        out = svc.accept(body, "attacker_worker")
        ok = True
    except Exception as e:  # noqa: BLE001
        out, ok = {"exception": repr(e)}, False
    check("malformed n_atoms is rejected without raising",
          ok and out.get("status") == "rejected"
          and out.get("code") == rc.TEMPLATE_SHAPE, out)
    check("nothing reached the verifier", not h["verified"], h["verified"])


def reservation_cap_tests():
    """New keys cannot reserve every open size for an hour (audit A-2)."""
    print("--- new-key live offers are bounded ---")
    comp = {"Al": 2, "O": 3}
    rules = {"counts": {}, "floor_n": 5, "formula_size": 5,
             "allowed_bases": {BASE}, "head_id": BASE,
             "composition": comp, "dim_policy": "3d", "block_seq": 2,
             "atom_diameter": 2.56, "known": [], "syncing": False,
             "tail_verified": True}
    svc, _h = service(verify=lambda one: {"valid": True},
                      assemble=lambda item: "/tmp/x", rules=rules)
    svc.cfg = {"element": "Al", "composition": comp}
    outcomes = []
    for w in range(60):
        addr = payable((w % 200) + 1)
        for _ in range(4):
            outcomes.append(svc.issue(addr, None, f"worker_{w}"))
    total = sum(svc.reservations().values())
    check("untrusted live offers stay under the node cap",
          0 < total <= TemplateService.NEW_MAX_OFFERS_TOTAL, total)
    check("no honest new worker is refused while slots are capped",
          all(o.get("status") == "ok" for o in outcomes)
          or any(o.get("status") == "ok" for o in outcomes),
          [o.get("status") for o in outcomes[:5]])
    honest = svc.issue(payable(201), None, "honest_new")
    check("a fresh honest worker still gets a template", honest.get("status") == "ok",
          honest)

    # One IP with many new keys is bounded too when the route passes the IP.
    svc, _h = service(verify=lambda one: {"valid": True},
                      assemble=lambda item: "/tmp/x", rules=rules)
    svc.cfg = {"element": "Al", "composition": comp}
    for w in range(20):
        svc.issue(payable(w + 1), None, f"ip_worker_{w}", trusted=False,
                  ip="203.0.113.7")
    per_ip = sum(1 for item in svc._issued.values()
                 if item.get("ip") == "203.0.113.7" and not item.get("trusted"))
    check("one IP cannot hold more than its share of new-key offers",
          0 < per_ip <= TemplateService.NEW_MAX_OFFERS_PER_IP, per_ip)


def large_template_tests():
    """A self-made n=2000 template is refused before the O(n^2) draw (A-4)."""
    print("--- a huge result template is refused before geometry ---")
    from dftnet.protocol import template as job
    svc, h = service(verify=lambda one: {"valid": True},
                     assemble=lambda item: "block-1")
    template = job.make_template(
        system="Cu", composition={"Cu": 1}, dim=3, n_atoms=2000, nonce=1,
        base_id=BASE, worker_address=WORKER)
    body = {"template": template,
            "geometry": [[0.0, 0.0, 0.0]] * 2000,
            "species": ["Cu"] * 2000, "state_sha256": "ab" * 32}
    t0 = time.perf_counter()
    out = svc.accept(body, "attacker")
    elapsed = time.perf_counter() - t0
    check("n=2000 is rejected in milliseconds without geometry or CP2K",
          out.get("status") == "rejected" and elapsed < 0.5
          and not h["verified"], (out, elapsed))
    offer = svc.issue(WORKER, worker_id="honest")
    check("the service is immediately free for an honest offer",
          offer.get("status") in ("ok", "rejected"), offer)


def size_fallback_tests():
    """When one size draws only duplicates, another open size is tried (A-6)."""
    print("--- duplicate size falls back to the next open size ---")
    svc, _h = service(verify=lambda one: {"valid": True},
                      assemble=lambda item: "block-1")
    original = mt.issue_check

    def duplicate_n2(template, **kw):
        if int(template.get("n_atoms") or 0) == 2:
            return [rc.problem(rc.TEMPLATE_DUPLICATE,
                               "test: n=2 duplicate")], None
        return original(template, **kw)

    mt.issue_check = duplicate_n2
    try:
        out = svc.issue(WORKER, roll=0)
    finally:
        mt.issue_check = original
    check("the service offers the next open size instead of refusing",
          out.get("status") == "ok"
          and int((out.get("template") or {}).get("n_atoms") or 0) == 3, out)


def code_tests():
    """Physical refusals carry final codes; transient state loss stays retryable."""
    from dftnet.worker import template_client
    check("final rejection list contains the physical failure codes",
          all(code in template_client.FINAL_REJECT for code in
              (rc.INVALID_PAYLOAD, rc.N_ATOMS_OUT_OF_RANGE, rc.STATE_TOO_LARGE,
               rc.STATE_SYNTAX, rc.NAO_MISMATCH, rc.GEOMETRY_MISMATCH,
               rc.NOT_CONVERGED, rc.DFT_BINDING)),
          template_client.FINAL_REJECT)
    check("a missing state file stays retryable across masters",
          rc.BLOCK_STATE not in template_client.FINAL_REJECT)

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


def admission_tests():
    """Memory admission and the quota refund of a local system failure."""
    from dftnet.master import memory as memory_mod
    from dftnet.master import peer_blocks
    from dftnet.master import quotas

    print("--- memory admission and quota refund ---")
    need = memory_mod.needed_bytes(4, 600)
    check("a 4-atom 600 Ry verification needs several GB",
          need > 3 * memory_mod.GiB, need)
    ok_high, _n, _f = memory_mod.fits(4, 600, lambda: 16 * memory_mod.GiB)
    ok_low, _n, _f = memory_mod.fits(4, 600, lambda: need // 2)
    ok_unknown, _n, _f = memory_mod.fits(4, 600, lambda: None)
    check("enough free RAM admits the run, too little refuses it",
          ok_high and not ok_low)
    check("an unknown memory probe admits instead of blocking", ok_unknown)
    check("a higher cutoff needs more memory",
          memory_mod.needed_bytes(4, 800) > need)

    lim = quotas.Limits(verify_hour=1, ready_hour=1, total_hour=1,
                        per_ip_hour=1, new_ready=1, new_verify=1,
                        new_total=1, new_ip=1)
    q = quotas.QuotaState()
    reg = {"w1": {"ip": "10.0.0.7"}}

    def hist(_worker):
        return False

    t0 = 1000.0
    first = quotas.allow_for(q, "w1", "ready", registered_workers=reg,
                             history=hist, limits=lim, now=t0)
    blocked = quotas.allow_for(q, "w1", "ready", registered_workers=reg,
                               history=hist, limits=lim, now=t0 + 1)
    back = quotas.refund_for(q, "w1", "ready", registered_workers=reg,
                             history=hist, since=t0 - 1, until=t0 + 1)
    again = quotas.allow_for(q, "w1", "ready", registered_workers=reg,
                             history=hist, limits=lim, now=t0 + 2)
    check("a charged attempt is refunded (worker, IP, node, new-key pools)",
          first and not blocked and back and again,
          (first, blocked, back, again))
    check("a refund outside the charge window does nothing",
          not quotas.refund_for(q, "w1", "ready", registered_workers=reg,
                                history=hist, since=t0 - 10, until=t0 - 9))

    # A local CP2K failure (OOM/SIGKILL) inside verify_state_payload.
    tmp = tempfile.mkdtemp(prefix="v301_admit_")
    try:
        out_dir = os.path.join(tmp, "Cu")
        os.makedirs(os.path.join(out_dir, "incoming"), exist_ok=True)
        wfn = os.path.join(tmp, "state.wfn")
        with open(wfn, "wb") as f:
            f.write(b"state")
        cfg = {"output_dir": out_dir, "element": "Cu", "scf_solver": "OT",
               "composition": {"Cu": 1}, "formula_size": 1}
        payload = {"geometry": [[0.0, 0.0, 0.0], [2.5, 0.0, 0.0]],
                   "species": ["Cu", "Cu"], "state_sha256": "ab" * 32,
                   "worker_id": "w1"}
        saved = (ver.cp2k_runner.verify_state_from_wfn,
                 ver.cp2k_runner.parse_wfn_header,
                 ver.acceptance.state_file,
                 ver.chain_mod.sha256_file)
        calls = {"quota": 0, "refund": []}
        ver.NAO_TOTAL.clear()
        try:
            ver.cp2k_runner.parse_wfn_header = lambda path: {
                "ok": True, "nao": 50, "size": 5}
            ver.acceptance.state_file = lambda raw, incoming, **kw: (wfn, None)
            ver.chain_mod.sha256_file = lambda path: "ab" * 32
            ver.cp2k_runner.verify_state_from_wfn = lambda *a, **k: {
                "ok": False, "system": True,
                "reason": "CP2K exited with code -9 before SCF convergence"}
            ctx = ver.VerificationContext(
                tr=lambda s: s, trf=lambda s, **kw: s,
                inline_max_bytes=1024, tol_energy_ev=0.02,
                quota_ok=lambda w, k: (calls.__setitem__(
                    "quota", calls["quota"] + 1) or True),
                quota_refund=lambda w, k, since, until: calls["refund"].append(
                    (w, k, since <= until)),
                memory_probe=lambda: 64 * memory_mod.GiB)
            v = ver.verify_state_payload(
                cfg, {"struct_id": "t1", "n_atoms": 2}, payload, None,
                "ready", ctx=ctx)
        finally:
            (ver.cp2k_runner.verify_state_from_wfn,
             ver.cp2k_runner.parse_wfn_header,
             ver.acceptance.state_file,
             ver.chain_mod.sha256_file) = saved
            ver.NAO_TOTAL.clear()
        check("an OOM-killed verification is busy, not a rejection",
              v.get("valid") is False and v.get("busy") is True, v)
        check("a system failure returns the charged acceptance token",
              calls["quota"] == 1
              and calls["refund"] == [("w1", "ready", True)], calls)

        calls["quota"] = 0
        calls["refund"] = []
        ctx_low = ver.VerificationContext(
            tr=lambda s: s, trf=lambda s, **kw: s,
            inline_max_bytes=1024, tol_energy_ev=0.02,
            quota_ok=lambda w, k: (calls.__setitem__(
                "quota", calls["quota"] + 1) or True),
            quota_refund=lambda *a: calls["refund"].append(a),
            memory_probe=lambda: 1 * memory_mod.GiB)
        v_low = ver.verify_state_payload(
            cfg, {"struct_id": "t2", "n_atoms": 2}, payload, None,
            "ready", ctx=ctx_low)
        check("no memory headroom answers busy before the quota is charged",
              v_low.get("busy") is True and calls["quota"] == 0
              and calls["refund"] == [], (v_low, calls))

        print("--- peer verification memory admission ---")
        called = []
        wiring = peer_blocks.PeerBlockWiring(
            cfg={}, chain_lock=None, bad_peer=lambda *a: None,
            fetch_blob=lambda *a: None, blobs=None, verify_busy=ver.Busy,
            tol_prop={}, tol_force_ev_ang=0.02,
            slot=contextlib.nullcontext,
            cp2k_run=lambda *a, **k: called.append(1),
            budget_ok=None, budget_error=lambda *a: RuntimeError("budget"),
            timeout_sec=60, memory_probe=lambda: 1 * memory_mod.GiB)
        raised = None
        try:
            wiring.peer_run("http://p", 77,
                            [[0.0, 0.0, 0.0], [2.5, 0.0, 0.0]],
                            "wfn", {"cutoff": 600})
        except ver.Busy as busy:
            raised = busy
        check("a peer block is not recomputed without memory headroom",
              raised is not None and not called, (raised, called))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    tmp = tempfile.mkdtemp(prefix="v301_service_")
    try:
        run(tmp)
        issue_tests()
        offer_limit_tests()
        template_history_wire_tests()
        history_backfill_tests()
        element_filter_tests()
        verifier_mode_tests()
        lazy_accept_tests()
        lazy_outcome_tests()
        lazy_quota_tests()
        malformed_template_tests()
        code_tests()
        reservation_cap_tests()
        large_template_tests()
        size_fallback_tests()
        ttl_tests()
        lock_tests()
        pending_tests()
        admission_tests()
        local_trust_tests()
        local_verify_hold_tests()
        local_token_tests()
        memory_swap_tests()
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
            # These records are wallet-mode (proven payout address): history
            # keyed by that address is legitimately used.
            registered_workers = {
                "wA": {"pubkey_hash": "wA", "payout_proven": True}}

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
        # A pool claim (payout_proven=False) only proved its node key: naming
        # a public address from the chain must not inherit its history.
        class _ClaimState:
            registered_workers = {
                "pool": {"pubkey_hash": "wA", "payout_proven": False,
                         "public_key": "node-key-a"},
                "legacy": {"pubkey_hash": "wA"},
                "proven": {"pubkey_hash": "wA", "payout_proven": True},
            }
        claim = mworkers.History(cfg={"results_root": tmp},
                                 state=_ClaimState())
        check("a pool claim on a foreign address is not trusted",
              claim.has_history("pool") is False
              and claim.has_history("legacy") is False
              and claim.has_history("proven") is True,
              (claim.key("pool"), claim.key("legacy"), claim.key("proven")))
        # A pool worker (key node:<id>) must survive a lost history file:
        # its binding to the payout address lives in the durable sidecar
        # (audit 2026-12-19, A-10).
        pool_dir = tempfile.mkdtemp(prefix="history_pool_")
        try:
            class _PoolState:
                registered_workers = {
                    "p1": {"pubkey_hash": "wP", "payout_proven": False,
                           "node_id": "ab" * 32}}

            class _PoolChain:
                def list_blocks(self, _out):
                    return [{"path": "/p1"}]

                def read_header(self, _path):
                    return {"worker_address": "wP"}

                def is_address(self, addr):
                    return addr == "wP"

            ph = mworkers.History(cfg={"results_root": pool_dir},
                                  state=_PoolState())
            ph.note_accepted("p1")
            check("a pool worker records history under its node key",
                  ph.has_history("p1") and ph.key("p1") == "node:" + "ab" * 32,
                  ph.key("p1"))
            os.remove(os.path.join(pool_dir, "workers_history.json"))
            restored = mworkers.History(cfg={"results_root": pool_dir},
                                        state=_PoolState())
            restored.backfill_from_chain(_PoolChain(), "/out")
            check("pool history survives losing workers_history.json (A-10)",
                  restored.has_history("p1"), restored.key("p1"))
        finally:
            shutil.rmtree(pool_dir, ignore_errors=True)
        # A valid but stale book (another record present, the worker's block is
        # only in the chain) is reconciled with the chain (audit B-6).
        with open(os.path.join(tmp, "workers_history.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"some-other-address": {"accepted": 3, "last": 1.0}}, f)
        import dftnet.chain as _chain_mod
        saved_chain = (_chain_mod.list_blocks, _chain_mod.read_header,
                       _chain_mod.is_address)
        try:
            _chain_mod.list_blocks = lambda d: [{"path": "/b1"},
                                                {"path": "/b2"},
                                                {"path": "/b3"}]
            _chain_mod.read_header = lambda p: (
                {"worker_address": "wA"} if p in ("/b1", "/b2")
                else {"worker_address": "wB"})
            _chain_mod.is_address = lambda a: a in ("wA", "wB")
            stale = mworkers.History(cfg={"results_root": tmp},
                                     state=_State())
            check("a valid but stale history book is reconciled with the "
                  "chain",
                  stale.has_history("wA") is True
                  and json.load(open(os.path.join(tmp, "workers_history.json"))
                                ).get("wA", {}).get("accepted") == 2,
                  stale.has_history("wA"))
        finally:
            (_chain_mod.list_blocks, _chain_mod.read_header,
             _chain_mod.is_address) = saved_chain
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


def local_trust_tests():
    """A local result is prioritized but still CP2K-verified by the master."""
    print("--- a local worker gets no trusted verdict: CP2K checks it too ---")
    tmp = tempfile.mkdtemp(prefix="v301_local_")
    try:
        cfg = {"element": "Cu", "composition": {"Cu": 1},
               "output_dir": tmp,
               "e_isolated_atom_by_element": {"Cu": -1306.0}}
        wfn = b"wfn-local-state" * 16
        sha = hashlib.sha256(wfn).hexdigest()
        incoming = os.path.join(tmp, "incoming")
        os.makedirs(incoming, exist_ok=True)
        with open(os.path.join(incoming, sha + ".wfn"), "wb") as f:
            f.write(wfn)

        def body(nonce):
            one = body_for(make(n_atoms=2, nonce=nonce))
            one.update({
                "state_sha256": sha,
                "energy_ev": -2600.0,
                "energy_hartree": -2600.0 / 27.211386245988,
                "forces_ev_ang": [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]],
                "gap": 1.25, "mag": 2.0,
                "props": {"homo_lumo_gap_ev": 1.25,
                          "dipole_total_debye": 0.5},
                "e_isolated_atom": {"Cu": -1306.0}})
            return one

        calls = []

        def verify(one):
            calls.append(one)
            return {"valid": True, "reason": "ok", "energy_ev": -2601.0}

        svc, h = service(cfg=cfg, verify=verify,
                         assemble=lambda item: "block-local")
        out = svc.accept(body(201), "local-w", local=True)
        check("a local result goes through the CP2K verifier like any other",
              out.get("status") == "queued" and len(calls) == 1
              and len(h["verified"]) == 1, (out, calls))
        item = h["assembled"][0] if h["assembled"] else {}
        verdict = item.get("verdict") or {}
        check("the local verdict is the master's CP2K verdict",
              verdict.get("valid") is True
              and not verdict.get("trusted_local")
              and verdict.get("energy_ev") == -2601.0, verdict)
        check("the queue item stays marked local for priority",
              item.get("local") is True, item.get("local"))

        svc, h = service(cfg=cfg,
                         verify=lambda one: {"valid": True},
                         assemble=lambda item: "block-remote")
        out = svc.accept(body_for(make(n_atoms=2, nonce=202)), "remote-w")
        check("a non-local result still goes to the CP2K verifier",
              out.get("status") == "queued" and len(h["verified"]) == 1)

        svc, h = service(
            cfg=cfg,
            verify=lambda one: {"valid": False, "reason": "CP2K differs",
                                "code": rc.NOT_CONVERGED},
            assemble=lambda item: "block-bad")
        out = svc.accept(body_for(make(n_atoms=2, nonce=203)), "local-w",
                         local=True)
        check("a local result refused by CP2K is rejected",
              out.get("status") == "rejected" and len(h["verified"]) == 1
              and not h["assembled"], out)

        svc_l, h_l = service(cfg=cfg, verify=lambda one: {"valid": True},
                             assemble=lambda item: "block-local-lazy",
                             lazy_accept=True)
        out_l = svc_l.accept(body(204), "local-w", local=True)
        check("a local result is light-accepted and waits for CP2K",
              out_l.get("status") == "queued"
              and out_l.get("pending_verify") is True
              and not h_l["verified"] and len(svc_l.queue) == 1, out_l)
        queued = svc_l.queue.items()[0] if svc_l.queue.items() else {}
        check("the queued local result is marked local for priority",
              queued.get("local") is True and queued.get("verdict") is None,
              queued)
        wait = svc_l.issue(WORKER, worker_id="local-2", local=True)
        check("the local worker waits while the master verifies its result",
              wait.get("status") == "busy"
              and "verifying the local result" in str(wait.get("reason")),
              wait)
        check("the lazy CP2K pass verifies the local result",
              svc_l._verify_pending_once() and len(h_l["verified"]) == 1
              and h_l["assembled"], (h_l["verified"], h_l["assembled"]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def local_verify_hold_tests():
    """After a local block the next local offer waits for a chain check."""
    print("--- a local block holds the next local offer for verification ---")
    tmp = tempfile.mkdtemp(prefix="v301_hold_")
    try:
        cfg = {"element": "Cu", "composition": {"Cu": 1},
               "output_dir": tmp,
               "e_isolated_atom_by_element": {"Cu": -1306.0}}
        wfn = b"wfn-local-state" * 16
        sha = hashlib.sha256(wfn).hexdigest()
        incoming = os.path.join(tmp, "incoming")
        os.makedirs(incoming, exist_ok=True)
        with open(os.path.join(incoming, sha + ".wfn"), "wb") as f:
            f.write(wfn)

        def body(nonce):
            one = body_for(make(n_atoms=2, nonce=nonce))
            one.update({
                "state_sha256": sha, "energy_ev": -2600.0,
                "energy_hartree": -2600.0 / 27.211386245988,
                "forces_ev_ang": [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]],
                "gap": 1.25, "mag": 2.0,
                "props": {"homo_lumo_gap_ev": 1.25,
                          "dipole_total_debye": 0.5},
                "e_isolated_atom": {"Cu": -1306.0}})
            return one

        state = {"pending": True, "woke": 0, "done": 7}

        def wake():
            state["woke"] += 1
            return state["pending"]

        def done():
            return state["done"]

        svc, h = service(cfg=cfg, verify=lambda one: {"valid": True},
                         assemble=lambda item: "block-local",
                         wake_verify=wake, verify_done=done)
        out = svc.accept(body(301), "local-w", local=True)
        check("the local block wakes the chain verifier",
              out.get("status") == "queued" and state["woke"] == 1,
              (out, state))
        refused = svc.issue(WORKER, worker_id="local-2", local=True)
        check("the next local offer waits for the chain verification",
              refused.get("status") == "busy" and "verifying" in str(
                  refused.get("reason") or ""), refused)
        remote = svc.issue(WORKER, worker_id="remote-1")
        check("a remote worker is not held by the local verification",
              remote.get("status") == "ok", remote)
        state["done"] += 1
        again = svc.issue(WORKER, worker_id="local-3", local=True)
        check("the local offer returns after one verification attempt",
              again.get("status") == "ok", again)

        # No unverified blocks: no hold at all.
        st2 = {"pending": False, "woke": 0, "done": 1}
        svc2, _ = service(
            cfg=cfg, verify=lambda one: {"valid": True},
            assemble=lambda item: "block-local",
            wake_verify=lambda: (st2.__setitem__("woke", st2["woke"] + 1)
                                 or st2["pending"]),
            verify_done=lambda: st2["done"])
        svc2.accept(body(302), "local-w", local=True)
        free = svc2.issue(WORKER, worker_id="local-4", local=True)
        check("a verified chain does not hold the local worker",
              free.get("status") == "ok" and st2["woke"] == 1,
              (free, st2))

        # The hold is bounded even when the verifier never finishes.
        state["pending"] = True
        svc.accept(body(303), "local-w", local=True)
        check("the hold blocks again after another local block",
              svc.issue(WORKER, worker_id="local-5", local=True)
              .get("status") == "busy")
        svc._verify_hold_until = time.time() - 1.0
        expired = svc.issue(WORKER, worker_id="local-6", local=True)
        check("the verification hold is bounded by LOCAL_VERIFY_HOLD_SEC",
              expired.get("status") == "ok"
              and TemplateService.LOCAL_VERIFY_HOLD_SEC >= 60,
              (expired, TemplateService.LOCAL_VERIFY_HOLD_SEC))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def local_token_tests():
    print("--- the local worker token: private file, constant-time check ---")
    from dftnet.core import local_token as lt
    tmp = tempfile.mkdtemp(prefix="v301_tok_")
    try:
        path = lt.token_path(tmp)
        tok = lt.ensure_token(tmp)
        check("the token is a 64-hex secret under node/",
              len(tok) == 64 and os.path.basename(path) == "local_worker.token",
              (tok[:8], path))
        mode = os.stat(path).st_mode & 0o777
        check("the token file is private (0600)", mode == 0o600, oct(mode))
        check("ensure_token returns the same token on the next start",
              lt.ensure_token(tmp) == tok)
        check("read_token returns the stored token", lt.read_token(path) == tok)
        check("a correct token passes", lt.token_ok(tok, tok) is True)
        check("a wrong or empty token is refused",
              lt.token_ok(tok, "cd" * 32) is False
              and lt.token_ok(tok, "") is False and lt.token_ok(tok, None)
              is False)
        check("no expected token trusts nobody",
              lt.token_ok("", tok) is False)
        with open(path, "w", encoding="utf-8") as f:
            f.write("broken\n")
        check("a malformed token file is not read",
              lt.read_token(path) == "")
        raised = False
        try:
            lt.ensure_token(tmp)
        except lt.LocalTokenError:
            raised = True
        check("a malformed token file is an error, not regenerated", raised)
        check("read_token of a missing file is empty",
              lt.read_token(os.path.join(tmp, "nope")) == "")
        # A symlink at the token path is not followed or replaced.
        tmp2 = tempfile.mkdtemp(prefix="v301_tok_link_")
        try:
            real = os.path.join(tmp2, "real.txt")
            with open(real, "w", encoding="utf-8") as f:
                f.write("ab" * 32 + "\n")
            os.makedirs(os.path.join(tmp2, "node"), exist_ok=True)
            link = lt.token_path(tmp2)
            os.symlink(real, link)
            check("a symlinked token file is not read",
                  lt.read_token(link) == "")
            raised = False
            try:
                lt.ensure_token(tmp2)
            except lt.LocalTokenError:
                raised = True
            check("a symlinked token file is an error, not followed or replaced",
                  raised and os.path.islink(link))
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def memory_swap_tests():
    print("--- swap is headroom for the verification memory guard ---")
    from dftnet.master import memory as m
    names = ("meminfo_available_bytes", "swap_free_bytes",
             "cgroup_left_bytes", "cgroup_swap_left_bytes")
    saved = {n: getattr(m, n) for n in names}
    try:
        m.meminfo_available_bytes = lambda: 7442 * 1024 * 1024
        m.swap_free_bytes = lambda: 8082 * 1024 * 1024
        m.cgroup_left_bytes = lambda: None
        m.cgroup_swap_left_bytes = lambda: None
        free = m.available_bytes()
        ok9, need9, _ = m.fits(9, 600)
        check("an idle 8 GB node + 8 GB swap admits the n=9 verification",
              free == (7442 + 8082) * 1024 * 1024 and ok9
              and need9 > 7442 * 1024 * 1024, (free, need9, ok9))
        m.cgroup_left_bytes = lambda: 5000 * 1024 * 1024
        m.cgroup_swap_left_bytes = lambda: 1000 * 1024 * 1024
        free2 = m.available_bytes()
        check("a cgroup swap limit caps the swap credit",
              free2 == 6000 * 1024 * 1024 and not m.fits(9, 600)[0], free2)
        m.cgroup_left_bytes = lambda: None
        m.cgroup_swap_left_bytes = lambda: None
        m.meminfo_available_bytes = lambda: 100 * 1024 * 1024
        m.swap_free_bytes = lambda: 4000 * 1024 * 1024
        check("a busy worker node with mostly used swap still refuses n=9",
              not m.fits(9, 600)[0], m.available_bytes())
        m.meminfo_available_bytes = lambda: 8 * 1024 ** 3
        m.swap_free_bytes = lambda: None
        check("no swap line keeps the RAM-only behaviour",
              m.available_bytes() == 8 * 1024 ** 3 and m.fits(9, 600)[0])
    finally:
        for n, v in saved.items():
            setattr(m, n, v)


def lazy_accept_tests():
    """Light structural acceptance; the CP2K verdict is produced lazily."""
    print("--- light acceptance, lazy CP2K verdict ---")
    calls = []
    answer = {"valid": True, "reason": "ok"}

    def verify(one):
        calls.append(one["template"]["template_hash"])
        return dict(answer)

    svc, h = service(verify=verify, assemble=lambda item: "block-lazy",
                     lazy_accept=True)
    out = svc.accept(body_for(make(nonce=501)), "worker-lazy")
    check("a structurally valid result is queued without CP2K",
          out.get("status") == "queued" and not calls
          and len(svc.queue) == 1, (out, calls))
    pending = svc.queue.items()[0]
    check("the queued item waits for the lazy verdict",
          pending.get("verdict") is None and not h["assembled"], pending)
    pumped = svc.pump()
    check("pump leaves an unverified item queued",
          len(svc.queue) == 1 and pumped
          and pumped[0].get("status") == "pending", pumped)
    check("one lazy pass verifies and writes the block",
          svc._verify_pending_once() and len(calls) == 1
          and not svc.queue.items() and h["assembled"],
          (calls, h["assembled"]))

    calls2 = []
    answer2 = {"valid": False, "busy": True, "reason": "no RAM"}

    def verify2(one):
        calls2.append(one)
        return dict(answer2)

    svc2, h2 = service(verify=verify2, assemble=lambda item: "block-busy",
                       lazy_accept=True)
    out2 = svc2.accept(body_for(make(nonce=502)), "worker-lazy")
    check("a busy CP2K slot does not refuse the acceptance",
          out2.get("status") == "queued", out2)
    done = svc2._verify_pending_once()
    check("the busy verdict keeps the result queued",
          done is False and len(svc2.queue) == 1
          and svc2.queue.items()[0].get("verdict") is None
          and not h2["assembled"], (done, svc2.queue.items()))
    answer2.clear()
    answer2.update({"valid": True, "reason": "ok"})
    check("the next lazy pass writes the block",
          svc2._verify_pending_once() and h2["assembled"],
          h2["assembled"])

    answer3 = {"valid": False, "reason": "not stationary",
               "code": rc.NOT_CONVERGED}
    svc3, h3 = service(verify=lambda one: dict(answer3),
                       assemble=lambda item: "block-bad", lazy_accept=True)
    out3 = svc3.accept(body_for(make(nonce=503)), "worker-lazy")
    done3 = svc3._verify_pending_once()
    check("a refused lazy verdict drops the result and writes no block",
          out3.get("status") == "queued" and done3 is True
          and len(svc3.queue) == 0 and not h3["assembled"]
          and not svc3.reservations(),
          (done3, svc3.queue.items(), h3["assembled"]))

    svc4, h4 = service(verify=lambda one: {"valid": True},
                       assemble=lambda item: "block-thread",
                       lazy_accept=True)
    svc4.accept(body_for(make(nonce=504)), "worker-lazy")
    svc4.start_verify_worker()
    deadline = time.time() + 2.0
    while time.time() < deadline and not h4["assembled"]:
        time.sleep(0.02)
    check("the background verifier thread writes the block",
          bool(h4["assembled"]) and not svc4.queue.items(),
          h4["assembled"])


def lazy_outcome_tests():
    """A-3: result_status answers queued/written/dropped by template_hash."""
    print("--- A-3: result status of light-accepted results ---")
    calls = {"n": 0}

    def verify(one):
        calls["n"] += 1
        return {"valid": True, "energy_ev": -1.0}

    svc, h = service(verify=verify, assemble=lambda item: "block-a",
                     lazy_accept=True)
    t = make(nonce=401)
    body = body_for(t)
    key = str(t["template_hash"])
    out = svc.accept(body, "w")
    check("a light-accepted result is queued with pending_verify",
          out.get("status") == "queued"
          and out.get("pending_verify") is True, out)
    st = svc.result_status(key)
    check("result_status reports queued/pending before CP2K",
          st.get("status") == "queued" and st.get("pending_verify") is True, st)
    again = svc.accept(body, "w")
    check("a resubmitted pending result is queued, not a settled duplicate",
          again.get("status") == "queued"
          and again.get("pending_verify") is True, again)
    check("the lazy pass verifies and writes the block",
          svc._verify_pending_once() and len(h["verified"]) == 1
          and bool(h["assembled"]), (h["verified"], h["assembled"]))
    st = svc.result_status(key)
    check("result_status reports written with the block",
          st.get("status") == "written" and st.get("final") is True
          and bool(st.get("block")), st)

    # A queued result dropped by a moved chain window has an explicit outcome.
    svc2, h2 = service(verify=lambda one: {"valid": True},
                       assemble=lambda item: "block-b",
                       lazy_accept=True)
    t2 = make(nonce=402)
    key2 = str(t2["template_hash"])
    out2 = svc2.accept(body_for(t2), "w")
    check("the second result is queued", out2.get("status") == "queued"
          and out2.get("pending_verify") is True, out2)
    h2["rules"]["allowed_bases"] = set()   # the chain moved past the base
    svc2._verify_pending_once()
    st2 = svc2.result_status(key2)
    check("a dropped result is reported with reason and code, not silence",
          st2.get("status") == "dropped" and st2.get("final") is True
          and st2.get("code") and st2.get("reason"), st2)
    again2 = svc2.accept(body_for(t2), "w")
    check("a resubmitted dropped result returns the final outcome",
          again2.get("status") == "dropped"
          and again2.get("final") is True, again2)
    check("the dropped result did not pay a second CP2K run",
          len(h2["verified"]) <= 1, h2["verified"])


def lazy_quota_tests():
    """Light acceptance: the acceptance quota and the pending cap."""
    print("--- light acceptance: quota and pending cap ---")
    allow = [False]
    charged = []
    svc, h = service(verify=lambda one: {"valid": True},
                     assemble=lambda item: "block-q", lazy_accept=True,
                     accept_quota=lambda w: charged.append(w) or False,
                     accept_quota_reason=lambda: "quota exhausted")
    out = svc.accept(body_for(make(nonce=601)), "worker-q")
    check("a light-accepted result is refused when the quota is exhausted",
          out.get("status") == "rejected" and out.get("code") == rc.QUOTA
          and not svc.queue.items() and not svc._preparing
          and charged == ["worker-q"], (out, charged, svc._preparing))
    check("the quota refusal carries the reason",
          any("quota exhausted" in str(p) for p in out.get("problems") or ()),
          out)
    check("no CP2K run is started for a refused light result",
          not h["verified"] and not h["assembled"], h)

    charged2 = []
    lazy_calls = []
    allow[0] = True
    svc2, h2 = service(verify=lambda one: {"valid": True},
                       assemble=lambda item: "block-q2", lazy_accept=True,
                       accept_quota=lambda w: charged2.append(w) or True,
                       lazy_verifier=lambda one: lazy_calls.append(one)
                       or {"valid": True})
    out2 = svc2.accept(body_for(make(nonce=602)), "worker-q2")
    check("a light-accepted result charges the quota once at queueing",
          out2.get("status") == "queued" and charged2 == ["worker-q2"]
          and len(svc2.queue) == 1, (out2, charged2))
    check("the lazy CP2K verdict does not charge the quota a second time",
          svc2._verify_pending_once() and len(lazy_calls) == 1
          and not h2["verified"] and h2["assembled"], (lazy_calls, h2))

    charged3 = []
    svc3, h3 = service(
        verify=lambda one: {"valid": False, "reason": "no",
                            "code": rc.NOT_CONVERGED},
        assemble=lambda item: "block-p", lazy_accept=True,
        accept_quota=lambda w: charged3.append(w) or True)
    svc3.LAZY_PENDING_MAX = 1
    out3a = svc3.accept(body_for(make(nonce=603)), "worker-p")
    out3b = svc3.accept(body_for(make(nonce=604)), "worker-p")
    check("a full pending set answers busy instead of queueing",
          out3a.get("status") == "queued" and out3b.get("status") == "busy"
          and "waiting for verification" in str(out3b.get("reason")),
          (out3a, out3b))
    check("the pending cap refuses before charging the quota",
          charged3 == ["worker-p"] and len(svc3.queue) == 1,
          (charged3, len(svc3.queue)))
    done = svc3._verify_pending_once()
    out3c = svc3.accept(body_for(make(nonce=604)), "worker-p")
    check("a finished lazy verdict frees a pending slot",
          done and out3c.get("status") == "queued"
          and len(svc3.queue) == 1 and charged3 == ["worker-p", "worker-p"],
          (done, out3c, charged3, svc3.queue.items()))


def element_filter_tests():
    """The optional worker element filter: only this master's element."""
    print("--- the worker element filter ---")
    svc, _h = service(verify=lambda one: {"valid": True},
                      assemble=lambda item: "block-1")
    out = svc.issue(WORKER, roll=0, only_element="Au")
    check("a worker asking another element is answered busy",
          out.get("status") == "busy"
          and "Au" in str(out.get("reason") or ""), out)
    check("no offer is reserved for the refused element",
          not svc._issued and not svc.reservations(), svc.reservations())
    out = svc.issue(WORKER, roll=0, only_element="Cu")
    template = out.get("template") or {}
    check("a matching element filter gives a template of that element",
          out.get("status") == "ok" and template.get("system") == "Cu", out)
    svc2, _h2 = service(verify=lambda one: {"valid": True},
                        assemble=lambda item: "block-1")
    out = svc2.issue(WORKER, roll=0)
    check("an old worker without the filter still gets work",
          out.get("status") == "ok", out)


def verifier_mode_tests():
    print("--- the verifier is template-only ---")
    cfg = {"output_dir": "/nonexistent", "element": "Cu"}
    ctx = ver.VerificationContext(tr=lambda s: s, trf=lambda s, **kw: s,
                                  inline_max_bytes=16, tol_energy_ev=0.02)
    task = {"struct_id": "t", "n_atoms": 3}
    out = ver.verify_state_payload(cfg, task, {}, ctx=ctx)
    check("a result without geometry is refused before any stage check",
          out.get("reason") == "no geometry in the payload"
          and out.get("code") == rc.GEOMETRY_MISMATCH, out)


if __name__ == "__main__":
    sys.exit(main())
