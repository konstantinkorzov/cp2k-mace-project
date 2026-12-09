#!/usr/bin/env python3
"""Mempool pull: a master asks its peers for the transactions it lacks.

`tx_gossip` is push and needs the receiver to be reachable; this is the other
direction, and it is what a master behind NAT lives on. Covered here:
  * no peers - no request, no submission;
  * only the missing ids are fetched, and each body goes through `submit`;
  * a body under a foreign id, a 404 and an oversized body are never submitted;
  * a rejected tx is not asked for again until its TTL, `busy` is retried at once;
  * one cycle pulls at most `limit` bodies; a listing of junk ids is ignored;
  * MASTER_TX_PULL=0 disables the module; kick is throttled;
  * the ping loop calls the hook, and GET /tx/by-id serves one body.

"No network": the "peer" is a loopback HTTP server in this process.
Run: python3 test/test_tx_pull.py
"""

import json
import os
import sys
import tempfile
import threading
import time
import types
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from fastapi import HTTPException  # noqa: E402

from dftnet.master import peerloop, tx_pull  # noqa: E402
from dftnet.master.http import chain_routes  # noqa: E402
from dftnet.protocol.hashing import txid_of  # noqa: E402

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


# --------------------------------------------------------------- the "peer"
class Peer(ThreadingHTTPServer):
    """A master's mempool as seen over HTTP: ids, bodies, hit counters."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), PeerHandler)
        self.ids = []
        self.bodies = {}
        self.listings = 0
        self.fetched = []
        self.lock = threading.Lock()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"


class PeerHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        srv = self.server
        path = urllib.parse.urlparse(self.path).path
        if path == "/tx/mempool":
            with srv.lock:
                srv.listings += 1
                ids = list(srv.ids)
            self._json(200, {"count": len(ids), "txids": ids})
            return
        if path.startswith("/tx/by-id/"):
            txid = path.rsplit("/", 1)[-1]
            with srv.lock:
                srv.fetched.append(txid)
                body = srv.bodies.get(txid)
            if body is None:
                self._json(404, {"detail": "unknown transaction"})
            else:
                self._json(200, {"txid": txid, "tx": body})
            return
        self._json(404, {})

    def _json(self, status, body):
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_a):
        pass


def start_peer():
    peer = Peer()
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    return peer


def make_tx(tag="a", value=1):
    """A transfer body whose txid is real: the pull recomputes it."""
    tx = {"version": 8, "type": "transfer", "forkid": "00" * 32,
          "inputs": [], "outputs": [{"address": "dft1" + tag * 58,
                                     "value": value}]}
    tx["txid"] = txid_of(tx)
    return tx


class Pool:
    """The local mempool object the puller sees (`txs` + `lock`)."""

    def __init__(self, txs=None):
        self.txs = dict(txs or {})
        self.lock = threading.RLock()


def puller(peers, pool, submit, **kw):
    return tx_pull.Puller(cfg={"peers": list(peers)}, mempool=pool,
                          submit=submit, **kw)


def accepting(bucket, status="accepted"):
    """A submit callback that counts the bodies and answers like the route."""
    def submit(tx):
        bucket.append(tx)
        return {"status": status}
    return submit


def main():
    print("--- 1. no peers: nothing is asked, nothing is submitted ---")
    submitted = []
    p = puller([], Pool(), accepting(submitted))
    out = p.pull()
    check("no peer means no work", out["peers"] == 0 and out["fetched"] == 0,
          out)
    check("submit was not called", submitted == [])

    print("--- 2. only the missing ids are fetched, one body each ---")
    peer = start_peer()
    try:
        have, want = make_tx("a"), make_tx("b")
        with peer.lock:
            peer.ids = [have["txid"], want["txid"], "not-a-txid"]
            peer.bodies = {want["txid"]: want}
        pool = Pool({have["txid"]: have})
        submitted = []
        out = puller([peer.url], pool, accepting(submitted)).pull()
        check("the known tx is not fetched",
              peer.fetched == [want["txid"]], peer.fetched)
        check("the junk id is ignored", "not-a-txid" not in peer.fetched)
        check("the missing body is submitted", submitted == [want], submitted)
        check("the cycle counts an acceptance", out["accepted"] == 1
              and out["fetched"] == 1, out)
        check("a second cycle fetches nothing", peer.fetched == [want["txid"]])
        check("a duplicate URL is not a second peer",
              puller([peer.url, peer.url + "/"], Pool(), accepting([]))
              .pull()["peers"] == 1)

        print("--- 3. a lying peer: a foreign body is never submitted ---")
        evil, other = make_tx("c"), make_tx("d")
        with peer.lock:
            peer.ids = [evil["txid"]]
            peer.bodies = {evil["txid"]: other}
        submitted = []
        out = puller([peer.url], Pool(), accepting(submitted)).pull()
        check("the body under another id is dropped", submitted == [],
              submitted)
        check("it counts as refused, not accepted", out["refused"] == 1, out)

        print("--- 4. a 404 body is remembered, not hammered ---")
        with peer.lock:
            peer.ids = ["ab" * 32]
            peer.bodies = {}
        before = len(peer.fetched)
        p = puller([peer.url], Pool(), accepting(submitted))
        p.pull()
        check("the missing body costs one request",
              len(peer.fetched) == before + 1, peer.fetched)
        p.pull()
        check("the next cycle does not ask again",
              len(peer.fetched) == before + 1, peer.fetched)

        print("--- 5. an oversized body is refused before submit ---")
        big = make_tx("e")
        with peer.lock:
            peer.ids = [big["txid"]]
            peer.bodies = {big["txid"]: big}
        submitted = []
        old_body = tx_pull.MAX_BODY
        tx_pull.MAX_BODY = 8
        try:
            puller([peer.url], Pool(), accepting(submitted)).pull()
        finally:
            tx_pull.MAX_BODY = old_body
        check("a body above the cap is not submitted", submitted == [],
              submitted)

        print("--- 6. a rejected tx waits its TTL, busy is retried ---")
        tx = make_tx("f")
        with peer.lock:
            peer.ids = [tx["txid"]]
            peer.bodies = {tx["txid"]: tx}
        answers = [{"status": "rejected", "reason": "mempool is full"}]
        seen = []

        def reject(tx_body):
            seen.append(tx_body["txid"])
            return answers[0]

        p = puller([peer.url], Pool(), reject)
        p.pull(now=1000.0)
        p.pull(now=1001.0)
        check("a refused tx is fetched once", seen == [tx["txid"]], seen)
        p.pull(now=1000.0 + tx_pull.REFUSED_TTL + 1)
        check("after the TTL it is fetched again", len(seen) == 2, seen)

        answers[0] = {"status": "busy"}
        seen.clear()
        p = puller([peer.url], Pool(), reject)
        p.pull(now=1000.0)
        p.pull(now=1001.0)
        check("busy is not a refusal: the next cycle asks again",
              len(seen) == 2, seen)
    finally:
        peer.shutdown()
        peer.server_close()

    print("--- 7. bounds: one cycle pulls at most `limit` bodies ---")
    peer = start_peer()
    try:
        txs = [make_tx(chr(ord("a") + i)) for i in range(5)]
        with peer.lock:
            peer.ids = [t["txid"] for t in txs]
            peer.bodies = {t["txid"]: t for t in txs}
        submitted = []
        out = puller([peer.url], Pool(), accepting(submitted)).pull(limit=2)
        check("the limit caps the bodies", out["fetched"] == 2, out)
        check("exactly two were submitted", len(submitted) == 2, submitted)
        out = puller([peer.url], Pool(), accepting(submitted)).pull(limit=0)
        check("limit 0 does no work", out["fetched"] == 0, out)
    finally:
        peer.shutdown()
        peer.server_close()

    print("--- 8. the switch, the throttle and the ping hook ---")
    old = tx_pull.ENABLED
    tx_pull.ENABLED = False
    try:
        check("MASTER_TX_PULL=0 disables pull",
              puller([], Pool(), lambda t: {}).pull()["ok"] is False)
    finally:
        tx_pull.ENABLED = old
    peer = start_peer()
    try:
        p = puller([peer.url], Pool(), lambda t: {"status": "accepted"})
        check("the first kick starts a cycle", p.kick() is True)
        check("a second kick right away is throttled", p.kick() is False)
        p.reset()
        check("reset clears the throttle", p.kick() is True)
        time.sleep(0.2)
    finally:
        peer.shutdown()
        peer.server_close()

    calls = []
    with tempfile.TemporaryDirectory() as root:
        loop = peerloop.PeerLoop(
            {"results_root": root, "element": "Cu",
             "peers": ["http://127.0.0.1:1"]},
            client=lambda: HeightOnly(), secure=None,
            sync_one=lambda p: {"accepted": 0},
            bad_peer=lambda p, w: None, persist_peers=lambda u: None,
            liveness=Live(), bad_peers=NotBad(), local_height=lambda: 1,
            pull_tx=lambda: calls.append(1))
        out = loop.ping_peers()
        check("a ping reaches the peer", out["alive"] == 1, out)
        check("the ping asks for the mempool", calls == [1], calls)

    print("--- 9. GET /tx/by-id: one body, 404, 400, 429 ---")
    tx = make_tx("g")
    ctx = types.SimpleNamespace(
        mempool=types.SimpleNamespace(txs={tx["txid"]: tx}),
        mempool_lock=threading.Lock(),
        read_per_min=lambda: 120,
        trf=lambda text, **kw: text.format(**kw),
        ip_rate_ok=lambda *a: True,
        client_ip=lambda request: "127.0.0.1")
    old_ctx = chain_routes._CTX
    chain_routes._CTX = ctx
    try:
        out = chain_routes.tx_by_id(tx["txid"])
        check("a pooled tx is served by id", out["tx"] == tx, out)
        try:
            chain_routes.tx_by_id("ab" * 32)
        except HTTPException as e:
            check("an unknown id is 404", e.status_code == 404, e.status_code)
        try:
            chain_routes.tx_by_id("nope")
        except HTTPException as e:
            check("a malformed id is 400", e.status_code == 400, e.status_code)
        ctx.ip_rate_ok = lambda *a: False
        try:
            chain_routes.tx_by_id(tx["txid"], request=object())
        except HTTPException as e:
            check("the read budget is charged", e.status_code == 429,
                  e.status_code)
    finally:
        chain_routes._CTX = old_ctx

    print(f"\nRESULT: {TOTAL - FAILED}/{TOTAL} PASS")
    return 0 if FAILED == 0 else 1


class Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.content = json.dumps(body).encode("utf-8")

    def json(self):
        return self._body


class HeightOnly:
    """A client that answers /chain/height and nothing else."""

    def get(self, url, params=None, timeout=None, **_kw):
        if url.endswith("/chain/height"):
            return Resp(200, {"element": "Cu", "height": 1})
        return Resp(404, {})

    def post(self, url, json=None, params=None, data=None, timeout=None,
             **_kw):
        return Resp(404, {})


class Live:
    def __init__(self):
        self.ok = {}

    def mark_ok(self, url):
        self.ok[str(url)] = time.time()

    def mark_fail(self, url):
        pass

    def is_alive(self, url, now=None, *_a):
        return str(url) in self.ok

    def last_ok(self, url):
        return self.ok.get(str(url), 0.0)

    def alive(self, peers, now=None, *_a):
        return [p for p in peers if str(p) in self.ok]


class NotBad:
    def bad(self, peer, now=None):
        return False

    def mark(self, peer, why):
        pass


if __name__ == "__main__":
    sys.exit(main())
