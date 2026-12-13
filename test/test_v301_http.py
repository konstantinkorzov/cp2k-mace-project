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

    print("--- HTTP answers ---")
    check("a 200 object is the answer",
          th.answer_from_http(200, '{"status": "ok", "template": {}}')
          == {"status": "ok", "template": {}})
    check("a 503 is busy", th.answer_from_http(503, '{}')["status"] == "busy")
    check("a 400 detail dict is a rejection",
          th.answer_from_http(
              400, '{"detail": {"status": "rejected", "code": 4029}}')
          == {"status": "rejected", "code": 4029})
    check("a 400 detail sentence is a rejection",
          th.answer_from_http(400, '{"detail": "no"}')["status"] == "rejected")
    check("a non-JSON error is a rejection",
          th.answer_from_http(500, "boom")["status"] == "rejected")
    check("plain garbage on 200 is still a rejection",
          th.answer_from_http(200, "not json")["status"] == "rejected")

    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
