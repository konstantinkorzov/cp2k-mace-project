#!/usr/bin/env python3
"""The paperclip: the worker asks the pinned master FIRST.

The panel passes `--priority-master`; the worker then asks that master for work
first and the others only when it has no task. A pinned master is a preference,
not a filter: a worker must not idle because its favourite node is out of work
or unreachable.

No network. Run: python3 test/test_worker_priority.py
"""

import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master.http import admin_routes  # noqa: E402
from dftnet.worker import client  # noqa: E402
from dftnet.worker import masters as worker_masters  # noqa: E402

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


class Resp:
    def __init__(self, body):
        self.status_code = 200
        self._body = body

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


class Http:
    """A master answers `status`; every call is recorded in order."""

    def __init__(self, tasks):
        self.calls = []
        self.tasks = tasks

    def get(self, url, params=None, timeout=None):
        base = url[:-len("/get-task")] if url.endswith("/get-task") else url
        self.calls.append(base)
        if base in self.tasks:
            return Resp({"status": "ok", "task": self.tasks[base]})
        return Resp({"status": "empty"})


class Log:
    def __init__(self):
        self.lines = []

    def info(self, msg):
        self.lines.append(str(msg))

    def warning(self, msg):
        self.lines.append(str(msg))


def fetch(masters, tasks, *, priority=None, start_index=0):
    http = Http(tasks)
    saved = (client._http, client._session_for)
    client._http = lambda: http
    client._session_for = lambda url, *a, **kw: {"worker_id": f"w-{url}",
                                                 "session": "s"}
    try:
        out = client._fetch_task(list(masters), "w", "addr", "pk", None, {},
                                 threading.Lock(), Log(), start_index,
                                 priority=priority)
    finally:
        client._http, client._session_for = saved
    return out, http.calls


def main():
    print("--- 1. the pinned master is asked first ---")
    (url, _rec, task, _st), calls = fetch([A, B], {B: {"struct_id": "t1"}},
                                          priority=B)
    check("the first request goes to the priority", calls[0] == B, calls)
    check("and it stops there when a task came", calls == [B], calls)
    check("the task is the pinned master's", url == B and task == {"struct_id": "t1"},
          (url, task))

    print("--- 2. no task there - the others are asked ---")
    (url, _rec, task, _st), calls = fetch([A, B], {A: {"struct_id": "t2"}},
                                          priority=B)
    check("the priority is still first", calls[0] == B, calls)
    check("then the other master", calls[1] == A, calls)
    check("the task came from the other", url == A, url)

    print("--- 3. a dead or busy priority costs one look ---")
    (url, _rec, task, _st), calls = fetch([A, B], {A: {"struct_id": "t3"}},
                                          priority=C)
    check("a priority outside the list is ignored", calls[0] in (A, B), calls)
    check("the work still comes", url == A, url)

    print("--- 4. without a pin the circle is unchanged ---")
    (_u, _r, _t, _s), calls = fetch([A, B, C], {A: {"struct_id": "t4"}},
                                    start_index=1)
    check("the circle starts where it was told", calls == [B, C, A], calls)

    print("--- 5. the pin plus the circle ---")
    (_u, _r, _t, _s), calls = fetch([A, B, C], {A: {"struct_id": "t5"}},
                                    priority=B, start_index=1)
    check("the priority is first", calls[0] == B, calls)
    check("then the circle of the rest", calls[1:] == [C, A], calls)

    print("--- 5b. the default pin is the master on THIS machine ---")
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

    print("--- 5c. the default is asked first, like a pin ---")
    local = "http://127.0.0.1:8000"
    pin = worker_masters.default_priority([A, local])
    (_u, _r, _t, _s), calls = fetch([A, local], {local: {"struct_id": "t6"}},
                                    priority=pin)
    check("the local master is asked first", calls[0] == local, calls)

    print("--- 6. the reward address of a master (the card) ---")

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
