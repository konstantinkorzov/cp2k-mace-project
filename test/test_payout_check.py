#!/usr/bin/env python3
"""The worker's payout check reads the CANONICAL output form.

A coinbase output in a block is `{value, policy}` (a `p2pkh` with an address, or
a nested `timelock`/`hashlock`/`or`). The check used to look only at the legacy
flat `{value, address}` field, so a paid reward looked unpaid: on 2026-12-09 a
worker warned "block 115 has no output to my address" while the block paid it
25 000 000 base units. This file pins the policy form, the legacy form, the
address of somebody else, and the diagnostics - and that a nested policy which
merely lists us is NOT counted as paid (audit 2026-12-14, B-1).

No network: the block zip is built in memory. Run: python3 test/test_payout_check.py
"""

import io
import json
import os
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.worker import client  # noqa: E402

TOTAL = 0
FAILED = 0

# the two addresses of the real block 115
MASTER = "dft1qf07kl36v5kngrlqt7wdx0uemj93zyseygandtuvvqwuv3s0qmv3x8jv0v8"
WORKER = "dft1qffcq5ryv3gxud0ut9ucr6jd8d3pla2cz6mumvaw03k2w89hll9hwz377pd"


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


class Resp:
    def __init__(self, body, status=200):
        self.status_code = status
        self.content = body


class Log:
    def __init__(self):
        self.lines = []

    def warning(self, msg):
        self.lines.append(str(msg))

    def info(self, msg):
        self.lines.append(str(msg))


def block_zip(outputs, tx_type="coinbase"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("header.json", json.dumps({"seq": 115}))
        z.writestr(f"tx-0000-{tx_type}.json",
                   json.dumps({"type": tx_type, "outputs": outputs}))
    return buf.getvalue()


def run(outputs, *, address=WORKER, tx_type="coinbase", status=200):
    saved = client.requests.get
    body = block_zip(outputs, tx_type=tx_type)
    client.requests.get = lambda url, timeout=None, **_kw: Resp(body, status)
    try:
        return client._check_reward_in_chain("http://127.0.0.1:8000", 115,
                                             address, Log())
    finally:
        client.requests.get = saved


def p2pkh(address, value):
    return {"value": value,
            "policy": {"type": "p2pkh", "address": address}}


def main():
    print("--- 1. the real block 115: the worker was paid ---")
    paid, seen = run([p2pkh(MASTER, 25_000_000),
                      p2pkh(WORKER, 25_000_000)])
    check("the worker's 25 000 000 are found", paid == 25_000_000, paid)
    check("both payees are reported", seen == sorted([MASTER, WORKER]), seen)

    print("--- 2. the legacy flat form still reads ---")
    paid, seen = run([{"value": 7, "address": WORKER}])
    check("a pre-policy output is counted", paid == 7, paid)
    check("and its address is seen", seen == [WORKER], seen)

    print("--- 3. somebody else's reward is not ours ---")
    paid, seen = run([p2pkh(MASTER, 50_000_000)])
    check("no coins are claimed", paid == 0, paid)
    check("the payee is listed for the warning", seen == [MASTER], seen)

    print("--- 4. a nested policy does not pay us alone (B-1) ---")
    nested = {"type": "or", "branches": [
        {"type": "hashlock", "hash": "ab" * 32, "inner": p2pkh(WORKER, 0)["policy"]},
        {"type": "timelock", "not_before": 100, "inner": p2pkh(WORKER, 0)["policy"]},
    ]}
    paid, seen = run([{"value": 11, "policy": nested}])
    check("an or/hashlock/timelock output is not spendable by us alone",
          paid == 0, paid)
    check("its address is still reported for the warning",
          WORKER in seen, seen)
    paid, seen = run([p2pkh(WORKER, 25_000_000),
                      {"value": 25_000_000, "policy": nested}])
    check("only the plain p2pkh part of a mixed coinbase counts",
          paid == 25_000_000, paid)

    print("--- 5. an m-of-n key id is not an address ---")
    paid, _ = run([{"value": 5, "policy": {
        "type": "m_of_n", "m": 1,
        "keys": ["ab" * 32], "pq_sha256": "cd" * 32}}])
    check("a dftk key id is not our payout", paid == 0, paid)

    print("--- 6. only the coinbase is read ---")
    check("a block without a coinbase is not verifiable",
          run([p2pkh(WORKER, 25_000_000)], tx_type="transfer") is None)

    print("--- 7. a block that is not served ---")
    check("an HTTP error is None, not a warning about the payout",
          run([p2pkh(WORKER, 1)], status=404) is None)

    print("--- 8. the warning itself: a tuple is not a number ---")
    note = client.reward_warning("http://m", "t1", 115, False, (0, [MASTER]))
    check("unpaid and the payees are known -> a warning naming them",
          note is not None and "no output" in note and MASTER in note, note)
    check("a paid block is silent",
          client.reward_warning("http://m", "t1", 115, True,
                                (25_000_000, [WORKER])) is None)
    check("an unreadable block + no confirmation -> a warning",
          "no payout confirmation" in (client.reward_warning(
              "http://m", "t1", 115, False, None) or ""))
    check("an unreadable block + the master confirmed -> silent",
          client.reward_warning("http://m", "t1", 115, True, None) is None)
    # Exactly what broke the worker loop on 2026-12-09: the primary path
    # compared (value, payees) with 0 and raised TypeError, hiding the warning.
    try:
        client.reward_warning("http://m", "t1", 115, False, (5, [WORKER]))
        check("a tuple from the payout check does not raise", True)
    except TypeError as e:
        check("a tuple from the payout check does not raise", False, e)

    print(f"\nRESULT: {TOTAL - FAILED}/{TOTAL} PASS")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
