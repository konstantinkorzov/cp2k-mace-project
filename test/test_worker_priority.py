#!/usr/bin/env python3
"""The paperclip: the template worker asks the pinned master FIRST.

The panel passes `--master` in priority order; the template client walks the
list in order and skips a master that is busy or unreachable. A pinned master
is a preference, not a filter: a worker must not idle because its favourite
node is out of work or unreachable.

No network. Run: python3 test/test_worker_priority.py
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master.http import admin_routes  # noqa: E402
from dftnet.worker import masters as worker_masters  # noqa: E402
from dftnet.worker.template_client import TemplateClient  # noqa: E402

TOTAL = 0
FAILED = 0

A = "http://a:8000"
B = "http://b:8000"
C = "http://c:8000"


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def ask(order, answers):
    """Run the client's master walk; returns (answer, masters asked)."""
    asked = []

    def make(url):
        def fetch(_address):
            asked.append(url)
            return answers.get(url, {"status": "unreachable"})
        return fetch

    client = TemplateClient(
        worker_address="dft1qtest", fetch=[make(u) for u in order],
        compute=lambda *a: {}, upload_state=[], submit=[],
        masters=order)
    out = client._ask(client.fetch, client.worker_address)
    return out, asked


def main():
    print("--- 1. the first master in the list is asked first ---")
    out, calls = ask([B, A], {B: {"status": "ok", "template": {"t": 1}},
                              A: {"status": "ok", "template": {"t": 2}}})
    check("the first request goes to the preferred master", calls == [B], calls)
    check("and it stops there when a template came", out.get("status") == "ok")

    print("--- 2. busy/unreachable - the others are asked ---")
    out, calls = ask([B, A], {B: {"status": "busy"}, A: {"status": "ok"}})
    check("the preferred master is still first", calls[0] == B, calls)
    check("then the other master", calls[1] == A, calls)
    check("the template came from the other", out.get("status") == "ok", out)

    out, calls = ask([A, B, C], {A: {"status": "unreachable"},
                                 B: {"status": "busy"},
                                 C: {"status": "ok"}})
    check("a dead or busy master costs one look", calls == [A, B, C], calls)

    print("--- 3. a final refusal stops the walk ---")
    out, calls = ask([A, B], {A: {"status": "rejected", "code": 4029},
                              B: {"status": "ok"}})
    check("a rejected template is not hidden by another master",
          out.get("status") == "rejected" and calls == [A], calls)

    print("--- 4. the default pin is the master on THIS machine ---")
    check("127.0.0.1 is local",
          worker_masters.is_loopback_url("http://127.0.0.1:8000") is True)
    check("localhost is local",
          worker_masters.is_loopback_url("http://localhost:8000/") is True)
    check("an IPv6 loopback is local",
          worker_masters.is_loopback_url("http://[::1]:8000") is True)
    check("a remote master is not local",
          worker_masters.is_loopback_url("http://94.141.101.51:8000") is False)
    check("the default picks the local one",
          worker_masters.default_priority([A, "http://127.0.0.1:8000"])
          == "http://127.0.0.1:8000")
    check("no local master means no default",
          worker_masters.default_priority([A, B]) is None)

    print("--- 5. the reward address of a master (the card) ---")

    class Wallet:
        def latest_key(self):
            return {"address": "dft1qf07kl36v5kngrlqt7wdx0uemj93zyseygandtuvvqwuv3s0qmv3x8jv0v8"}

    check("the configured address wins",
          admin_routes._reward_address_of({"reward_address": "dft1abc"})
          == "dft1abc")
    check("a legacy wallet answers with its latest key",
          admin_routes._reward_address_of({"wallet": Wallet()}).startswith("dft1"))
    check("nothing configured is None",
          admin_routes._reward_address_of({}) is None)

    print(f"\nRESULT: {TOTAL - FAILED}/{TOTAL} PASS")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
