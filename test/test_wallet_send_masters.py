#!/usr/bin/env python3
"""Wallet send to all masters: parallel, bounded, accepted list survives.

The panel asks every configured master at once. A dead address in the
"send to all" list used to add a 30 s timeout per request, so the 90 s command
deadline killed webwallet after the first reachable masters had already accepted
the transaction - the UI showed "Command failed" while the tx was in the mempool.

No network, no wallet database, no CP2K. Run: python3 test/test_wallet_send_masters.py
"""

import os
import sys
import threading

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.wallet import web as wallet_web  # noqa: E402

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


class Resp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text or str(self._payload)

    def json(self):
        return self._payload


def main():
    print("--- 1. accepted masters are reported even when others are dead ---")
    # The wallet probes /secure/hello first; a legacy master answers 404 and
    # is read over plaintext (this test is about the POST fan-out).
    saved_get = requests.get
    requests.get = lambda url, timeout=None: Resp(404, {})
    saved = requests.post
    seen = []
    try:
        def fake_post(url, json=None, timeout=None):
            seen.append((url, timeout, json))
            if url == "http://good1:8000/tx/submit":
                return Resp(200, {"status": "accepted"})
            if url == "http://good2:8000/tx/submit":
                return Resp(200, {"status": "accepted"})
            if url == "http://bad:8000/tx/submit":
                return Resp(400, {"status": "rejected"}, text="no")
            if url == "http://busy:8000/tx/submit":
                return Resp(429, {"status": "busy"}, text="slow")
            raise ConnectionError("connection refused")

        requests.post = fake_post
        tx = {"txid": "aa" * 32}
        accepted, attempts = wallet_web._submit_to_masters(
            ["http://good1:8000/", "http://good2:8000", "http://busy:8000",
             "http://bad:8000", "http://dead:8000"], tx)
        check("the two accepting masters are listed",
              accepted == ["http://good1:8000", "http://good2:8000"], accepted)
        check("every master has an attempt", len(attempts) == 5, attempts)
        check("the order of masters is preserved",
              [a["url"] for a in attempts] == [
                  "http://good1:8000", "http://good2:8000",
                  "http://busy:8000", "http://bad:8000", "http://dead:8000"],
              attempts)
        check("the dead master is recorded as an error, not a refusal",
              any(a.get("url") == "http://dead:8000" and "error" in a
                  for a in attempts), attempts)
        check("a 429 is not counted as accepted",
              "http://busy:8000" not in accepted, accepted)
        check("a 400 rejection is recorded with its status",
              any(a.get("url") == "http://bad:8000"
                  and a.get("status") == 400 for a in attempts), attempts)
        check("every request got the shorter bounded timeout",
              all(0 < t <= 15.0 for _u, t, _j in seen),
              [(u, t) for u, t, _j in seen])

        print("--- 2. masters are contacted in parallel, not one by one ---")
        seen.clear()
        barrier = threading.Barrier(2, timeout=2.0)

        def slow_post(url, json=None, timeout=None):
            if url.startswith("http://slow"):
                barrier.wait()
                return Resp(200, {"status": "accepted"})
            return Resp(200, {"status": "accepted"})

        requests.post = slow_post
        accepted, attempts = wallet_web._submit_to_masters(
            ["http://slow1:8000", "http://slow2:8000"], tx)
        check("both slow masters were in flight at the same time",
              accepted == ["http://slow1:8000", "http://slow2:8000"]
              and len(attempts) == 2, (accepted, attempts))

        print("--- 3. no masters: nothing is sent ---")
        accepted, attempts = wallet_web._submit_to_masters([], tx)
        check("empty list gives empty results",
              accepted == [] and attempts == [], (accepted, attempts))
    finally:
        requests.post = saved
        requests.get = saved_get

    print(f"\nTOTAL={TOTAL} FAILED={FAILED}")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
