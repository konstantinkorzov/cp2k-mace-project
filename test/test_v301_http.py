#!/usr/bin/env python3
"""The template client's HTTP adapters (transport injected, no network).

Run: python3 test/test_v301_http.py
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.worker import template_http as th  # noqa: E402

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


class Post:
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, path, body):
        self.calls.append((path, body))
        answer = self.answers.get(path, {"status": "unreachable"})
        if isinstance(answer, Exception):
            raise answer
        return answer


def main():
    post = Post({"/get-template": {"status": "ok", "template": {"a": 1}}})
    out = th.fetch_template(post, "dft1qtest")
    check("fetch asks /get-template with the payout address",
          out.get("status") == "ok"
          and post.calls[0] == ("/get-template", {"worker_address": "dft1qtest"}))
    post = Post({"/get-template": {"status": "ok", "template": {"a": 1}}})
    th.fetch_template(post, "dft1qtest", only_element="Au")
    check("a worker element filter travels as only_element",
          post.calls[0] == ("/get-template",
                            {"worker_address": "dft1qtest",
                             "only_element": "Au"}), post.calls)

    post = Post({"/submit-template-result": {"status": "queued"}})
    record = {"template": {"template_hash": "ab" * 32},
              "geometry": [[0, 0, 0]], "species": ["Cu"],
              "state_sha256": "cd" * 32, "energy_ev": -1.0,
              "forces_ev_ang": [[0, 0, 0]], "e_isolated_atom": {"Cu": -1.0},
              "worker_id": "local-only", "verdict": {"valid": True}}
    out = th.submit_result(post, record)
    path, body = post.calls[0]
    check("submit asks /submit-template-result",
          out.get("status") == "queued" and path == "/submit-template-result")
    check("only protocol fields go on the wire",
          "worker_id" not in body and "verdict" not in body
          and set(body) == set(th.RESULT_FIELDS))

    post = Post({"/submit-template-result": {"status": "queued"}})
    out = th.submit_result(post, record, masters=lambda: ["http://m1:8000"])
    _, body = post.calls[0]
    check("submit carries the worker's live masters (gossip)",
          out.get("status") == "queued"
          and body.get("masters") == ["http://m1:8000"], body)
    post = Post({"/submit-template-result": {"status": "queued"}})
    th.submit_result(post, record, masters=[])
    check("an empty gossip list is sent when requested",
          post.calls[0][1].get("masters") == [], post.calls[0][1])

    post = Post({"/submit-template-result": OSError("no route")})
    out = th.submit_result(post, record)
    check("a transport error is an unreachable answer",
          out.get("status") == "unreachable")

    post = Post({"/submit-state": {"status": "ok", "sha256": "ef" * 32}})
    sha = th.upload_state(post, "w1", "/tmp/x.wfn")
    check("an uploaded state gives its hash", sha == "ef" * 32)
    check("the upload names the worker and the file",
          post.calls[0] == ("/submit-state",
                            {"worker_id": "w1", "path": "/tmp/x.wfn"}))

    post = Post({"/submit-state": {"status": "rejected"}})
    check("a refused upload gives an empty hash",
          th.upload_state(post, "w1", "/tmp/x.wfn") == "")

    print("--- the live transport is used when configured ---")
    from dftnet.worker import client as worker_client

    class EncResp:
        status_code = 200
        text = '{"status": "ok", "template": {"a": 1}}'

    class EncHttp:
        def __init__(self):
            self.calls = []

        def post(self, url, params=None, json=None, timeout=None):
            self.calls.append((url, params, json, timeout))
            return EncResp()

    enc = EncHttp()
    old_client = worker_client.CLIENT
    worker_client.CLIENT = enc
    try:
        live = th.http_post("http://m:8000/", timeout=7,
                            params={"worker_id": "w1", "session": "s1"})
        out = live("/get-template", {"worker_address": "dft1q"})
    finally:
        worker_client.CLIENT = old_client
    check("http_post sends through the encrypted client when configured",
          out.get("status") == "ok" and enc.calls
          and enc.calls[0] == ("http://m:8000/get-template",
                               {"worker_id": "w1", "session": "s1"},
                               {"worker_address": "dft1q"}, 7),
          enc.calls)

    enc2 = EncHttp()
    worker_client.CLIENT = enc2
    try:
        live = th.http_post("http://m:8000/", timeout=7,
                            params={"worker_id": "w1", "session": "s1"})
        live("/submit-template-result", {"template": {}})
        live("/get-template", {"worker_address": "dft1q"})
    finally:
        worker_client.CLIENT = old_client
    check("a result submission waits for the master verification",
          enc2.calls and enc2.calls[0][3] == th.SUBMIT_TIMEOUT_SEC
          and enc2.calls[0][3] > 60 and enc2.calls[1][3] == 7, enc2.calls)

    class HintResp:
        status_code = 429
        text = '{"detail": "slow down"}'
        headers = {"Retry-After": "12"}

    class HintHttp:
        def post(self, url, params=None, json=None, timeout=None):
            return HintResp()

    worker_client.CLIENT = HintHttp()
    try:
        live = th.http_post("http://m:8000/", timeout=7,
                            params={"worker_id": "w1", "session": "s1"})
        out = live("/get-template", {"worker_address": "dft1q"})
    finally:
        worker_client.CLIENT = old_client
    check("http_post passes the Retry-After header as retry_after",
          out.get("status") == "busy" and out.get("retry_after") == 12.0,
          out)

    print("--- the local token travels only to loopback masters ---")

    class TokHttp:
        def __init__(self):
            self.calls = []

        def post(self, url, params=None, json=None, timeout=None,
                 headers=None):
            self.calls.append({"url": url, "headers": headers})
            return EncResp()

    tok_http = TokHttp()
    worker_client.CLIENT = tok_http
    try:
        live = th.http_post("http://127.0.0.1:8000", timeout=7,
                            params={"worker_id": "w1", "session": "s1"},
                            local_token=lambda: "ab" * 32)
        live("/get-template", {"worker_address": "dft1q"})
        remote = th.http_post("http://m:8000/", timeout=7,
                              params={"worker_id": "w1", "session": "s1"},
                              local_token="ab" * 32)
        remote("/get-template", {"worker_address": "dft1q"})
        missing = th.http_post("http://127.0.0.1:8000", timeout=7,
                               params={"worker_id": "w1", "session": "s1"},
                               local_token=lambda: "")
        missing("/get-template", {"worker_address": "dft1q"})
    finally:
        worker_client.CLIENT = old_client
    check("a loopback request carries the local token header",
          tok_http.calls[0]["headers"] == {"X-Local-Token": "ab" * 32},
          tok_http.calls[0])
    check("the local token never goes to a remote master",
          tok_http.calls[1]["headers"] is None, tok_http.calls[1])
    check("a missing token adds no header",
          tok_http.calls[2]["headers"] is None, tok_http.calls[2])

    print("--- the encrypted client forwards extra headers ---")
    from dftnet.transport.client import SecureClient
    import tempfile
    with tempfile.TemporaryDirectory(prefix="v301_http_") as td:
        sc = SecureClient(b"k" * 32, os.path.join(td, "trust.json"))
        sc.peer_key = lambda base, timeout=None: b"\x11" * 32  # type: ignore
        raw_calls = []

        class RawResp:
            status_code = 503
            content = b"busy"
            headers = {}

        class RawHttp:
            def post(self, url, **kw):
                raw_calls.append((url, kw.get("headers")))
                return RawResp()

        sc._http = RawHttp()
        sc.post("http://127.0.0.1:8000/get-template",
                params={"worker_id": "w1"},
                json={"worker_address": "dft1q"},
                headers={"X-Local-Token": "ab" * 32})
    hdrs = raw_calls[0][1] if raw_calls else {}
    check("SecureClient sends X-Secure and the extra local token header",
          hdrs.get("X-Secure") == "1"
          and hdrs.get("X-Local-Token") == "ab" * 32, hdrs)

    print("--- HTTP answers ---")
    check("a 200 object is the answer",
          th.answer_from_http(200, '{"status": "ok", "template": {}}')
          == {"status": "ok", "template": {}})
    check("a 503 is busy", th.answer_from_http(503, '{}')["status"] == "busy")
    check("a 401 with an auth detail is an auth answer",
          th.answer_from_http(
              401, '{"detail": {"status": "auth", "code": 403}}')
          == {"status": "auth", "code": 403})
    check("a 403 is an auth answer, not a rejection",
          th.answer_from_http(403, '{"detail": "invalid session"}')["status"]
          == "auth")
    check("a 400 detail dict is a rejection",
          th.answer_from_http(
              400, '{"detail": {"status": "rejected", "code": 4029}}')
          == {"status": "rejected", "code": 4029})
    check("a 400 detail sentence is a rejection",
          th.answer_from_http(400, '{"detail": "no"}')["status"] == "rejected")
    check("a non-JSON error is a rejection",
          th.answer_from_http(500, "boom")["status"] == "rejected")
    check("a 200 that is not JSON is unreachable, not a rejection",
          th.answer_from_http(200, "not json")["status"] == "unreachable")
    check("a 429 is busy (temporary), not a rejection",
          th.answer_from_http(429, '{"detail": "slow down"}')["status"]
          == "busy")
    hinted = th.answer_from_http(429, '{"detail": "slow down"}',
                                 retry_after="11")
    check("a Retry-After header becomes the retry_after hint",
          hinted.get("status") == "busy"
          and hinted.get("retry_after") == 11.0, hinted)
    check("a non-numeric Retry-After is ignored",
          "retry_after" not in th.answer_from_http(
              429, '{}', retry_after="later"))

    print("--- the streamed state upload ---")
    from dftnet.worker import client as client_mod
    seen = {}
    original = client_mod._upload_state

    def fake(base, session, worker_id, struct_id, path, logger, timeout=1800):
        seen.update(base=base, session=session, worker=worker_id,
                    struct=struct_id, path=path)
        return "ef" * 32

    client_mod._upload_state = fake
    try:
        upload = th.state_uploader("http://m:8000/", "w1",
                                   lambda: "s2", logger="L")
        sha = upload("/tmp/x.wfn")
        check("the uploader returns the state hash", sha == "ef" * 32)
        check("it reuses the worker streamed upload",
              seen.get("base") == "http://m:8000"
              and seen.get("session") == "s2" and seen.get("worker") == "w1"
              and seen.get("path") == "/tmp/x.wfn")

        upload3 = th.state_uploader("http://m:8000", lambda: "w9",
                                    lambda: "s9", logger="L")
        upload3("/tmp/x.wfn")
        check("the uploader asks each master for its own worker id",
              seen.get("worker") == "w9" and seen.get("session") == "s9",
              seen)

        client_mod._upload_state = lambda *a, **k: None
        upload2 = th.state_uploader("http://m:8000", "w1", "s3", logger="L")
        check("a failed upload is an empty string", upload2("/tmp/x.wfn") == "")
    finally:
        client_mod._upload_state = original

    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
