#!/usr/bin/env python3
"""The /submit-template-result route: gating, auth and status mapping.

The handler is called directly (the image has no httpx for TestClient); the
service is faked, so this covers the thin HTTP layer only.

Run: python3 test/test_v301_route.py
"""

import asyncio
import json
import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from fastapi import HTTPException  # noqa: E402

from dftnet.master.http import template_routes  # noqa: E402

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


class FakeRequest:
    """The one thing the route uses: the raw body and the headers."""

    def __init__(self, raw: bytes, headers: dict | None = None) -> None:
        self.raw = raw
        self.headers = headers or {}

    async def body(self) -> bytes:
        return self.raw


class FakeService:
    """Records calls; answers with whatever the test set."""

    def __init__(self) -> None:
        self.answer = {"status": "queued", "template_hash": "ab" * 32,
                       "assembly": []}
        self.calls = []

    def accept(self, body, worker_id, *, local=False):
        self.calls.append((body, worker_id))
        self.local = local
        return self.answer

    def issue(self, worker_address, roll=None, worker_id=None, *, local=False,
              only_element=None):
        self.calls.append(({"worker_address": worker_address,
                            "worker_id": worker_id,
                            "only_element": only_element}, None))
        return self.answer


def wire(enabled: bool, service: FakeService, seen: dict, auth=None,
         absorb=None, is_loopback=None, local_token=None):
    template_routes.use(template_routes.TemplateContext(
        service=service, enabled=enabled,
        auth_worker=auth or (lambda w, s: seen.update({"worker": w,
                                                       "session": s})),
        rate_limit=lambda kind, key, sec: seen.update({"rate": (kind, key, sec)}),
        rate_sec=1.0,
        http_error=lambda code, detail: HTTPException(status_code=code,
                                                      detail=detail),
        tr=lambda s: s, absorb_masters=absorb, is_loopback=is_loopback,
        local_token=local_token))


def call(raw: bytes, **kw):
    """Run the handler; returns (answer, HTTPException)."""
    try:
        return asyncio.run(template_routes.submit_template_result(
            FakeRequest(raw), **kw)), None
    except HTTPException as e:
        return None, e


def main():
    service = FakeService()
    seen: dict = {}
    body = json.dumps({"template": {"template_hash": "ab" * 32},
                       "geometry": [[0, 0, 0]], "species": ["Cu"],
                       "state_sha256": "cd" * 32,
                       "worker_id": "spoofed"}).encode("utf-8")

    wire(False, service, seen)
    _, err = call(body, worker_id="w1")
    check("a disabled master answers 404", err is not None
          and err.status_code == 404 and not service.calls, err)

    wire(True, service, seen)
    answer, err = call(body, worker_id="w1", session="s1")
    check("a queued result answers 200", err is None
          and answer.get("status") == "queued", err)
    check("the session identity is what the service sees",
          service.calls and service.calls[0][1] == "w1"
          and seen.get("worker") == "w1" and seen.get("session") == "s1")
    check("the rate limiter is keyed by the worker",
          seen.get("rate") == ("template", "w1", 1.0))
    check("a non-loopback result is not local", service.local is False)

    print("--- a loopback request with the local token is passed as local ---")
    TOK = "ab" * 32
    local_req = FakeRequest(body, headers={"x-local-token": TOK})
    local_req.local = True
    wire(True, service, seen, is_loopback=lambda req: bool(
        getattr(req, "local", False)), local_token=TOK)
    asyncio.run(template_routes.submit_template_result(
        local_req, worker_id="w1", session="s1"))
    check("a loopback result with the token is accepted as local",
          service.local is True, service.local)

    print("--- loopback alone is not trusted (proxy/token hardening) ---")
    wire(True, service, seen, is_loopback=lambda req: True,
         local_token=TOK)
    for label, headers in (("no token", {}),
                           ("an empty token", {"x-local-token": ""}),
                           ("a wrong token", {"x-local-token": "cd" * 32})):
        asyncio.run(template_routes.submit_template_result(
            FakeRequest(body, headers=headers),
            worker_id="w1", session="s1"))
        check(f"loopback with {label} is not local",
              service.local is False, service.local)
    wire(True, service, seen, is_loopback=lambda req: True, local_token="")
    asyncio.run(template_routes.submit_template_result(
        FakeRequest(body, headers={"x-local-token": TOK}),
        worker_id="w1", session="s1"))
    check("a missing master token trusts nobody",
          service.local is False, service.local)
    wire(True, service, seen)

    absorbed = []
    wire(True, service, seen,
         absorb=lambda urls, wid: absorbed.append((urls, wid)))
    gossip_body = json.dumps({"template": {"template_hash": "ab" * 32},
                              "geometry": [[0, 0, 0]], "species": ["Cu"],
                              "state_sha256": "cd" * 32,
                              "masters": ["http://m2:8000"]}).encode("utf-8")
    answer, err = call(gossip_body, worker_id="w9", session="s1")
    check("the route hands the worker's masters to the gossip book",
          err is None and absorbed == [(["http://m2:8000"], "w9")],
          (err, absorbed))
    wire(True, service, seen)

    service.answer = {"status": "duplicate", "code": 4034}
    answer, err = call(body, worker_id="w1")
    check("a duplicate answers 200 with the code",
          err is None and answer.get("code") == 4034)

    service.answer = {"status": "rejected", "reason": "no", "code": 4029,
                      "problems": ["a", "b"]}
    _, err = call(body, worker_id="w1")
    check("a rejection answers 400 with the code",
          err is not None and err.status_code == 400
          and err.detail.get("code") == 4029, err)

    service.answer = {"status": "busy", "reason": "all slots"}
    _, err = call(body, worker_id="w1")
    check("a busy verifier answers 503",
          err is not None and err.status_code == 503, err)

    service.answer = {"status": "queued"}
    _, err = call(b"{not json", worker_id="w1")
    check("a body that is not JSON answers 400",
          err is not None and err.status_code == 400, err)

    service.answer = {"status": "ok", "template": {"template_hash": "cd" * 32},
                      "cfg": {"element": "Cu"}}
    try:
        answer = asyncio.run(template_routes.get_template(
            FakeRequest(json.dumps({"worker_address": "dft1q"}).encode()),
            worker_id="w1"))
        got = answer.get("template", {}).get("template_hash")
    except HTTPException:
        got = None
    check("the template offer answers with a template",
          got == "cd" * 32)
    check("the offer carries cfg", answer.get("cfg", {}).get("element") == "Cu")

    print("--- /get-template: the optional worker element filter ---")
    service.calls.clear()
    asyncio.run(template_routes.get_template(
        FakeRequest(json.dumps({"worker_address": "dft1q",
                                "only_element": "Cu"}).encode()),
        worker_id="w1"))
    check("only_element is passed to the service",
          bool(service.calls)
          and service.calls[0][0].get("only_element") == "Cu",
          service.calls)
    service.calls.clear()
    asyncio.run(template_routes.get_template(
        FakeRequest(json.dumps({"worker_address": "dft1q"}).encode()),
        worker_id="w1"))
    check("an old worker without only_element sends no filter",
          bool(service.calls)
          and service.calls[0][0].get("only_element") is None,
          service.calls)
    for bad in ({"only_element": 5}, {"only_element": "Cu; drop"}):
        try:
            asyncio.run(template_routes.get_template(
                FakeRequest(json.dumps(dict({"worker_address": "dft1q"},
                                            **bad)).encode()),
                worker_id="w1"))
            bad_code = None
        except HTTPException as exc:
            bad_code = exc.status_code
        check(f"a malformed only_element {bad!r} answers 400",
              bad_code == 400, bad_code)

    service.answer = {"status": "busy", "reason": "verifying another result"}
    try:
        asyncio.run(template_routes.get_template(
            FakeRequest(json.dumps({"worker_address": "dft1q"}).encode()),
            worker_id="w1"))
        busy_code = None
    except HTTPException as exc:
        busy_code = exc.status_code
    check("a busy service answers 503, not 400", busy_code == 503, busy_code)

    def refuse(w, s):
        raise HTTPException(status_code=403, detail="invalid session")

    wire(True, service, seen, auth=refuse)
    service.calls.clear()
    _, err = call(body, worker_id="w1", session="old")
    check("a refused session answers 401 with an auth status",
          err is not None and err.status_code == 401
          and isinstance(err.detail, dict)
          and err.detail.get("status") == "auth" and not service.calls, err)

    print("--- the acceptance runs off the event loop ---")
    threads = []

    def accept_thread(body_bytes, worker_id, **kw):
        threads.append(threading.current_thread())
        return {"status": "queued"}

    service.accept = accept_thread
    wire(True, service, seen)
    asyncio.run(template_routes.submit_template_result(
        FakeRequest(body), worker_id="w1", session="s1"))
    check("the master's acceptance does not run on the event loop thread",
          bool(threads) and threads[0] is not threading.main_thread(), threads)

    print("--- request bodies are capped while streaming ---")
    from dftnet.master.http import guards
    from dftnet.master.http.body_limit import BodyTooLarge, read_body_limited
    check("template routes are in the body guard",
          guards.needs_body_guard("/submit-template-result")
          and guards.needs_body_guard("/get-template"))
    check("the template body limit is 4 MiB",
          guards.body_limit_bytes("/submit-template-result")
          == template_routes.MAX_BODY_BYTES
          and guards.body_limit_bytes("/get-template")
          == template_routes.MAX_BODY_BYTES)

    class StreamReq:
        headers = {}
        _body = None

        def __init__(self, chunks):
            self.chunks = chunks
            self.consumed = 0

        def stream(self):
            async def gen():
                for chunk in self.chunks:
                    self.consumed += len(chunk)
                    yield chunk
            return gen()

        async def body(self):
            raise AssertionError("stream must be used")

    limit = 1024
    req = StreamReq([b"x" * 512, b"y" * 512, b"z" * 512])
    try:
        asyncio.run(read_body_limited(req, limit, 5.0))
        too_big = False
    except BodyTooLarge:
        too_big = True
    check("read_body_limited stops at the first chunk past the limit",
          too_big and req.consumed <= limit + 512, req.consumed)

    # A huge streaming body is refused by the route without buffering it all.
    service.accept = lambda body, worker_id: {"status": "queued"}
    wire(True, service, seen)
    chunks = [b"x" * (512 * 1024) for _ in range(16)]
    req = StreamReq(chunks)
    err = None
    try:
        asyncio.run(template_routes.submit_template_result(
            req, worker_id="w1", session="s1"))
    except HTTPException as exc:
        err = exc
    check("an oversized result body is rejected while streaming",
          err is not None and err.status_code == 413
          and req.consumed <= template_routes.MAX_BODY_BYTES + 512 * 1024,
          (err, req.consumed))

    print("--- /get-template: an issue crash is a 503, not HTTP 500 ---")
    service2 = FakeService()
    seen2: dict = {}

    def crashing_issue(worker_address, roll=None, worker_id=None, **kw):
        raise RuntimeError("could not draw compact cluster n=5, dim=2")

    service2.issue = crashing_issue
    wire(True, service2, seen2)
    try:
        asyncio.run(template_routes.get_template(FakeRequest(b"{}"),
                                                 worker_id="w1",
                                                 session="s1"))
        err = None
    except HTTPException as exc:
        err = exc
    except Exception as exc:  # noqa: BLE001 - an unhandled error would be 500
        err = exc
    check("an issue crash is a coded 503, not HTTP 500",
          isinstance(err, HTTPException) and err.status_code == 503, err)

    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
