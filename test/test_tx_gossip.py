#!/usr/bin/env python3
"""Transaction gossip: a tx accepted by one master reaches its peers.

The mempool is node-local; this module posts a NEWLY accepted transfer to the
peers' /tx/submit. Covered here:
  * no peers - nothing is queued;
  * a real HTTP peer receives exactly one POST with {"tx": tx};
  * the same txid is announced once (no loop), a duplicate publish is ignored;
  * the fan-out is capped and duplicate peer URLs are collapsed;
  * a coinbase is never gossiped; MASTER_TX_GOSSIP=0 disables the module.

"No network": the "peer" is a loopback HTTP server in this process.
Run: python3 test/test_tx_gossip.py
"""

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master import tx_gossip  # noqa: E402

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


class Recorder(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.bodies = []
        self.lock = threading.Lock()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"

    def received(self):
        with self.lock:
            return list(self.bodies)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(body.decode("utf-8"))
        except ValueError:
            payload = {}
        with self.server.lock:
            self.server.bodies.append((self.path, payload))
        reply = json.dumps({"status": "accepted", "txid": "ok"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *_a):
        pass


def transfer(txid="ab" * 32):
    return {"version": 8, "type": "transfer", "txid": txid,
            "inputs": [], "outputs": []}


def start_peer():
    server = Recorder()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def wait_for(fn, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(0.02)
    return fn()


def main():
    tx_gossip.reset()

    print("--- 1. no peers: nothing to do ---")
    check("no peers means no queue", tx_gossip.publish({}, transfer()) is False)
    check("the queue stays empty", tx_gossip.flush(1) and tx_gossip.pending() == 0)

    print("--- 2. a real peer receives the signed transaction ---")
    peer = start_peer()
    try:
        cfg = {"peers": [peer.url, peer.url + "/"]}
        tx = transfer()
        check("a new transfer is queued", tx_gossip.publish(cfg, tx) is True)
        check("the queue drains", tx_gossip.flush(5))
        got = wait_for(lambda: len(peer.received()) >= 1)
        bodies = peer.received()
        check("the peer got the POST", got and len(bodies) == 1, bodies[:2])
        check("it went to /tx/submit", bodies and bodies[0][0] == "/tx/submit",
              bodies[:1])
        check("the body carries the tx",
              bodies and bodies[0][1].get("tx", {}).get("txid") == tx["txid"],
              bodies[:1])

        print("--- 3. dedup by txid: no gossip loop ---")
        check("a duplicate publish is ignored",
              tx_gossip.publish(cfg, tx) is False)
        time.sleep(0.2)
        check("the peer did not get a second POST", len(peer.received()) == 1,
              len(peer.received()))
        check("another txid is announced again",
              tx_gossip.publish(cfg, transfer("cd" * 32)) is True)
        check("and delivered", tx_gossip.flush(5)
              and wait_for(lambda: len(peer.received()) == 2),
              len(peer.received()))

        print("--- 4. a coinbase is never gossiped ---")
        before = len(peer.received())
        check("a coinbase is refused",
              tx_gossip.publish(cfg, {"type": "coinbase", "txid": "ef" * 32,
                                      "outputs": []}) is False)
        time.sleep(0.2)
        check("nothing was sent for it", len(peer.received()) == before)

        print("--- 5. fan-out cap and duplicate URLs ---")
        tx_gossip.reset()
        sent = []
        real_post = tx_gossip.peer_http.post

        def fake_post(url, **_kw):
            sent.append(url)
            class _R:
                status_code = 200
                def json(self):
                    return {"status": "accepted"}
            return _R()

        tx_gossip.peer_http.post = fake_post
        try:
            peers = [f"http://127.0.0.1:{9000 + i}" for i in range(20)]
            peers += peers[:5]          # duplicates must be collapsed
            check("publish with many peers is queued",
                  tx_gossip.publish({"peers": peers}, transfer("12" * 32)) is True)
            tx_gossip.flush(5)
            wait_for(lambda: len(sent) >= min(tx_gossip.FANOUT, len(peers)))
            check("at most FANOUT peers are contacted",
                  len(sent) <= tx_gossip.FANOUT, len(sent))
            check("duplicate URLs are sent once",
                  len(sent) == len(set(sent)), sent)
        finally:
            tx_gossip.peer_http.post = real_post

        print("--- 6. a receiver that is syncing is retried ---")
        tx_gossip.reset()
        calls = []
        real_post = tx_gossip.peer_http.post
        real_retry = tx_gossip.RETRY_SEC
        mode = {"status": "busy"}

        def flaky(url, **_kw):
            calls.append(url)

            class _R:
                status_code = 200

                def json(self):
                    return {"status": mode["status"]}
            return _R()

        tx_gossip.peer_http.post = flaky
        tx_gossip.RETRY_SEC = 0.05
        try:
            check("the tx is queued while the peer is busy",
                  tx_gossip.publish({"peers": [peer.url]},
                                    transfer("56" * 32)) is True)
            check("a busy peer is retried",
                  wait_for(lambda: len(calls) >= 3, 5), len(calls))
            mode["status"] = "accepted"
            check("the tx drains once the peer accepts",
                  tx_gossip.flush(10), tx_gossip.pending())
        finally:
            tx_gossip.peer_http.post = real_post
            tx_gossip.RETRY_SEC = real_retry

        print("--- 7. the kill switch ---")
        real_enabled = tx_gossip.ENABLED
        tx_gossip.ENABLED = False
        try:
            check("disabled gossip queues nothing",
                  tx_gossip.publish(cfg, transfer("34" * 32)) is False)
        finally:
            tx_gossip.ENABLED = real_enabled
    finally:
        peer.shutdown()
        tx_gossip.reset()

    print("--- 8. the saved pool is re-announced at start-up ---")
    peer = start_peer()
    try:
        tx_gossip.reset()
        cfg = {"peers": [peer.url]}
        pool = [transfer("cd" * 32), transfer("ef" * 32),
                {"type": "coinbase", "txid": "11" * 32}]
        sent = tx_gossip.publish_all(cfg, pool)
        check("the transfers are queued, the coinbase is not", sent == 2, sent)
        check("the queue drains", tx_gossip.flush(5))
        got = wait_for(lambda: len(peer.received()) >= 2)
        bodies = peer.received()
        check("the peer got both transfers", got and len(bodies) == 2,
              len(bodies))
        check("a second pass announces nothing new",
              tx_gossip.publish_all(cfg, pool) == 0)
        check("a zero limit announces nothing",
              tx_gossip.publish_all(cfg, pool, limit=0) == 0)
    finally:
        peer.shutdown()
        peer.server_close()
        tx_gossip.reset()

    print(f"\nTOTAL: {TOTAL}/{TOTAL}")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
