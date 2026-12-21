#!/usr/bin/env python3
"""Integration: the wallet view with an unconfirmed transfer.

The panel asks `webwallet.py info` for balances and unconfirmed rows. That
path used to crash inside `_mempool_rows` ("unhashable type: list") as soon as
a transaction sat in the mempool: the output index stored owners as a list,
while the mempool view intersected them with a set of wallet addresses.

No offline test covered `collect()` with a non-empty mempool, which is exactly
what the panel does every 5 seconds. This script builds a one-block chain, a
wallet and a pending transfer, and then asks the wallet the same question the
panel does.
"""

import os
import shutil
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), os.path.join(ROOT, "test")]

import _v301_chain as v301  # noqa: E402
from _maturity import relax  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.wallet import (
    remote,  # noqa: E402
    scan,  # noqa: E402
    web,  # noqa: E402
)
from dftnet.wallet import store as wallet_store  # noqa: E402

PASSWORD = "wallet-mempool-12"
FAILS = []


def check(name, ok, note=""):
    print(("[OK ] " if ok else "[FAIL] ") + name + (f" {note}" if note else ""))
    if not ok:
        FAILS.append(name)
    return bool(ok)


class _Resp:
    """A tiny requests.Response for the fake master."""

    def __init__(self, code, body):
        self.status_code = code
        self._body = body

    def json(self):
        return self._body


def test_remote_mempool():
    """A remote master hands ids only; bodies are fetched by id and cached.

    `full=1` is loopback-only (a whole pool is a memory amplifier), so a wallet
    on another host - or one whose local master is down - reads the public id
    list and fetches exactly the bodies it lacks. The fetched body is cached on
    disk: the panel polls the wallet every 5 s, and re-fetching every pending
    tx each time would eat the master's read budget.
    """
    print("\n--- a remote master: ids public, bodies by id ---")
    tx = {"txid": "a" * 64, "type": "transfer", "inputs": [], "outputs": []}
    calls = {"list": 0, "body": 0}

    def fake_get(url, timeout=None):
        if url.endswith("/tx/mempool?full=1"):
            calls["list"] += 1
            return _Resp(200, {"count": 1, "txids": [tx["txid"]]})
        if "/tx/by-id/" in url:
            calls["body"] += 1
            return _Resp(200, {"txid": tx["txid"], "tx": tx})
        return _Resp(404, {})

    saved = remote.requests.get
    remote.requests.get = fake_get
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cache = os.path.join(tmp, "wallet", "mempool.json")
            got = remote._mempool(["http://remote:8000"], "Cu", None, cache)
            check("the remote body is fetched by id", tx["txid"] in got,
                  sorted(got))
            check("the body was requested once", calls["body"] == 1, calls)
            again = remote._mempool(["http://remote:8000"], "Cu", None, cache)
            check("the next poll takes it from the disk cache",
                  calls["body"] == 1 and tx["txid"] in again, calls)
            check("the public id list is asked every poll",
                  calls["list"] == 2, calls)
    finally:
        remote.requests.get = saved


def test_remote_bodies_parallel():
    """Many by-id bodies are fetched in parallel, within a small time budget."""
    print("\n--- remote mempool bodies: parallel by-id fetch ---")
    lock = threading.Lock()
    state = {"active": 0, "max_active": 0, "calls": 0}
    txids = [f"{i:064x}" for i in range(16)]

    def fake_get(url, timeout=None):
        if "/tx/by-id/" in url:
            with lock:
                state["calls"] += 1
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
            time.sleep(0.1)
            with lock:
                state["active"] -= 1
            tid = url.rsplit("/", 1)[-1]
            return _Resp(200, {"txid": tid,
                               "tx": {"txid": tid, "type": "transfer",
                                      "inputs": [], "outputs": []}})
        return _Resp(404, {})

    saved = remote.requests.get
    remote.requests.get = fake_get
    try:
        t0 = time.monotonic()
        cache = {}
        out, used = remote._remote_bodies("http://remote:8000", txids,
                                          cache, len(txids))
        elapsed = time.monotonic() - t0
        check("by-id bodies are fetched concurrently",
              len(out) == len(txids) and used == len(txids)
              and state["max_active"] >= 2,
              (len(out), used, state["max_active"]))
        check("parallel fetch stays below sequential time",
              elapsed < 0.8, round(elapsed, 3))
    finally:
        remote.requests.get = saved


def test_hostile_mempool():
    """A hostile/broken master mempool answer must not crash the wallet view."""
    print("\n--- hostile mempool responses are ignored ---")
    saved = remote.requests.get
    try:
        def fake_get(url, timeout=None, **_kw):
            if url.endswith("/tx/mempool?full=1"):
                return _Resp(200, {"txs": "not-a-list", "txids": {"x": 1}})
            return _Resp(404, {})

        remote.requests.get = fake_get
        got = remote._mempool(["http://evil:8000"], "Cu", None)
        check("non-dict/non-list mempool payload is ignored", got == {}, got)

        def fake_bad_tx(url, timeout=None, **_kw):
            if url.endswith("/tx/mempool?full=1"):
                return _Resp(200, {"txs": [
                    None,
                    {"txid": ["not", "hashable"], "inputs": "bad",
                     "outputs": {"x": 1}},
                    {"txid": {"a": 1}, "inputs": [None], "outputs": [None]},
                ]})
            return _Resp(404, {})

        remote.requests.get = fake_bad_tx
        got2 = remote._mempool(["http://evil:8000"], "Cu", None)
        check("malformed mempool transactions are dropped", got2 == {}, got2)
    finally:
        remote.requests.get = saved
    bad = {"t": {"inputs": "bad", "outputs": [None]}}
    try:
        rows = remote._mempool_rows(bad, {}, set())
        rows_ok = rows == []
    except Exception as e:  # noqa: BLE001
        rows_ok, rows = False, repr(e)
    check("_mempool_rows tolerates malformed rows", rows_ok, rows)


def main():
    relax()
    tmp = tempfile.mkdtemp(prefix="wallet_mempool_")
    try:
        root = os.path.join(tmp, "results")
        os.makedirs(root, exist_ok=True)

        conn = wallet_store.open_db(os.path.join(root, "keys.db"))
        wallet = wallet_store.create_wallet(conn, "w1", PASSWORD)
        addr = wallet.latest_key()["address"]

        # Block 1: a coinbase paying the wallet, enough for the scan and for a
        # later spend.
        element_dir = os.path.join(root, "Cu")
        v301.write_genesis(element_dir, name="Cu")
        v301.append_block(element_dir, worker=addr, assembler=addr, n=2,
                          dim=3, nonce=1, energy=-1.0)
        block_path = chain.list_blocks(element_dir)[-1]["path"]
        cb = chain.read_block(block_path)[2][0]

        index, warnings = scan._outputs_index(element_dir)
        ref = index.get((chain.txid_of(cb), 0))
        check("the output index holds a typed OutputRef",
              isinstance(ref, scan.OutputRef)
              and ref.owners == frozenset({addr}), (ref, warnings[:2]))

        # The pending transfer: spends the coinbase, pays the same wallet.
        tx = chain.make_transfer(
            [{"txid": chain.txid_of(cb), "vout": 0}],
            [{"value": 1_000, "address": addr}],
            forkid=chain.forkid(element_dir))
        tx["txid"] = chain.txid_of(tx)

        real_mempool = web._mempool
        web._mempool = lambda *a, **k: {tx["txid"]: tx}
        try:
            result = web.collect(root, "w1", PASSWORD, 5,
                                 masters=[], element="Cu")
        finally:
            web._mempool = real_mempool

        check("the wallet info loads with a pending transfer",
              result.get("ok") is True, result.get("error"))
        rows = [t for t in (result.get("wallet") or {}).get("transactions", [])
                if t.get("mempool")]
        check("the pending transfer is listed", len(rows) == 1, rows)
        check("the spent input is counted as sent",
              bool(rows) and rows[0].get("sent") == chain.REWARD_VALUE,
              rows[:1])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    test_remote_mempool()
    test_remote_bodies_parallel()
    test_hostile_mempool()

    print()
    print("=" * 60)
    print(f"TOTAL: {'PASS' if not FAILS else 'FAIL ' + ', '.join(FAILS)}")
    print("=" * 60)
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
