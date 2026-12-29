#!/usr/bin/env python3
"""Peer exchange: a master learns the masters that contacted it.

The address of a caller is its real TCP address; the listening port arrives as
a hint (X-Master-Port) and is verified in the gossip cycle with a signed
/secure/hello. These tests pin the book (bounds, retry), the verification gate
(signature, element, quarantine, our own address) and the middleware hook.

No network. Run: python3 test/test_peer_exchange.py
"""

import asyncio
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master import gossip, peer_budget, peerloop  # noqa: E402
from dftnet.transport import secure, seen, selfinfo  # noqa: E402
from dftnet.transport.http import SecureASGIMiddleware  # noqa: E402

TOTAL = 0
FAILED = 0

SEED = b"s" * 32


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


class Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.content = b""

    def json(self):
        return self._body


class FakeClient:
    """One node: a valid hello, a chain height and an empty masters list."""

    def __init__(self, hello=None, element="Cu"):
        self.hello = hello if hello is not None else secure.hello_payload(SEED)
        self.element = element
        self.calls = []

    def get(self, url, params=None, timeout=None, **_kw):
        self.calls.append(url)
        if url.endswith("/secure/hello"):
            return Resp(200, self.hello)
        if url.endswith("/chain/height"):
            return Resp(200, {"element": self.element, "height": 1,
                              "peers": []})
        if url.endswith("/get_masters"):
            return Resp(200, {"masters": [], "element": self.element})
        return Resp(404, {})

    def post(self, url, params=None, json=None, data=None, timeout=None, **_kw):
        self.calls.append(url)
        return Resp(404, {})


class Live:
    """Liveness book: a peer that answered is alive (enough for order_peers)."""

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


class Bad:
    def __init__(self):
        self.bad_urls = set()

    def bad(self, peer, now=None):
        return str(peer) in self.bad_urls

    def mark(self, peer, why):
        pass


def make_loop(root, client, *, bad_peers=None, peers=None, secure_mod=secure):
    cfg = {"results_root": root, "element": "Cu",
           "peers": list(peers or [])}
    persisted = []

    def persist(urls):
        persisted.append(list(urls))

    loop = peerloop.PeerLoop(
        cfg, client=lambda: client, secure=secure_mod,
        sync_one=lambda p: {"accepted": 0},
        bad_peer=lambda p, w: None, persist_peers=persist,
        liveness=Live(), bad_peers=bad_peers if bad_peers is not None else Bad(),
        local_height=lambda: 1)
    return loop, persisted


def main():
    seen.reset()
    selfinfo.set_port(0)                    # "port unknown"

    print("--- 1. the candidate book ---")
    check("a bad host is refused", seen.note("http://x/", 8000) is False)
    check("a bad port is refused", seen.note("127.0.0.1", 0) is False)
    check("a valid contact is stored", seen.note("127.0.0.1", 18123) is True)
    check("a repeat is not a second entry",
          seen.note("127.0.0.1", 18123) is False and seen.size() == 1)
    first = seen.drain(1)
    check("drain returns the candidate and bumps tries",
          first == [("127.0.0.1", 18123)], first)
    check("a candidate is not retried immediately", seen.drain(1) == [])
    seen.reset()
    for i in range(seen.MAX_SEEN + 40):
        seen.note(f"10.0.{i // 250}.{i % 250 + 1}", 8000 + i)
    check("the book stays bounded", seen.size() <= seen.MAX_SEEN, seen.size())
    seen.reset()

    print("--- 1b. a master stores masters reported by a worker ---")
    with tempfile.TemporaryDirectory() as root:
        loop, _ = make_loop(root, FakeClient())
        loop.absorb_worker_masters(["http://127.0.0.1:18020",
                                    "http://127.0.0.1:18020/"], "w1")
        stored = gossip.load(root)
        check("worker-reported masters become candidates",
              stored == ["http://127.0.0.1:18020"], stored)
        loop.absorb_worker_masters(["javascript:alert(1)"], "w1")
        check("a forbidden address is not stored",
              gossip.load(root) == stored, gossip.load(root))

    print("--- 2. a contact wakes the gossip loop ---")
    seen.note("127.0.0.1", 18001)
    check("a new contact sets the wake event", seen.take_wake() is True)
    check("take_wake clears it", seen.take_wake() is False)

    print("--- 3. a verified master becomes a peer ---")
    with tempfile.TemporaryDirectory() as root:
        client = FakeClient()
        loop, persisted = make_loop(root, client)
        seen.reset()
        seen.note("127.0.0.1", 18002)
        added = loop.learn_seen()
        url = "http://127.0.0.1:18002"
        check("the live master is added", added == [url], added)
        check("it is in the peer list", url in loop.cfg["peers"])
        check("and persisted", persisted and url in persisted[-1])
        check("a second cycle does not duplicate it",
              loop.learn_seen() == [] and loop.cfg["peers"].count(url) == 1)

    print("--- 4. the gate: signature, element, quarantine, self ---")
    with tempfile.TemporaryDirectory() as root:
        broken = dict(secure.hello_payload(SEED))
        broken["sig"] = "00" * 64
        loop, _ = make_loop(root, FakeClient(hello=broken))
        seen.reset()
        seen.note("127.0.0.1", 18003)
        check("a block without a valid hello is not added",
              loop.learn_seen() == [])
    with tempfile.TemporaryDirectory() as root:
        loop, _ = make_loop(root, FakeClient(element="Fe"))
        seen.reset()
        seen.note("127.0.0.1", 18004)
        check("a master of another element is not added",
              loop.learn_seen() == [])
    with tempfile.TemporaryDirectory() as root:
        bad = Bad()
        bad.bad_urls.add("http://127.0.0.1:18005")
        loop, _ = make_loop(root, FakeClient(), bad_peers=bad)
        seen.reset()
        seen.note("127.0.0.1", 18005)
        check("a quarantined address is not added", loop.learn_seen() == [])
    with tempfile.TemporaryDirectory() as root:
        loop, _ = make_loop(root, FakeClient())
        selfinfo.set_port(18006)
        seen.reset()
        seen.note("127.0.0.1", 18006)
        check("our own loopback address is not added", loop.learn_seen() == [])
        selfinfo.set_port(0)
    with tempfile.TemporaryDirectory() as root:
        loop, _ = make_loop(root, FakeClient(), secure_mod=None)
        seen.reset()
        seen.note("127.0.0.1", 18007)
        check("nothing is added without a signed-hello check",
              loop.learn_seen() == [])

    print("--- 5. gossip merges both sources without duplicates ---")
    with tempfile.TemporaryDirectory() as root:
        loop, persisted = make_loop(root, FakeClient())
        seen.reset()
        seen.note("127.0.0.1", 18008)
        added = loop.gossip_peers()
        check("gossip returns the learned address",
              added == ["http://127.0.0.1:18008"], added)
        check("gossip persisted it once",
              loop.cfg["peers"].count("http://127.0.0.1:18008") == 1,
              loop.cfg["peers"])

    print("--- 6. the middleware records the advertised port ---")
    seen.reset()

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200,
                    "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    msgs = []

    async def send(msg):
        msgs.append(msg)

    middleware = SecureASGIMiddleware(inner, seed_provider=lambda: SEED,
                                      require=False)
    scope = {"type": "http", "method": "GET", "path": "/chain/height",
             "headers": [(b"x-master-port", b"18009")],
             "client": ("198.51.100.7", 5555), "query_string": b""}
    asyncio.run(middleware(scope, receive, send))
    check("the header became a candidate", seen.drain(1) == [("198.51.100.7",
                                                             18009)])
    seen.reset()
    check("a call without the header records nothing",
          (asyncio.run(middleware(dict(scope, headers=[]), receive, send))
           is None) and seen.size() == 0)

    print("--- 6b. dead peers: exponential quarantine and removal ---")
    with tempfile.TemporaryDirectory() as root:
        bad = peer_budget.BadPeers()
        loop, persisted = make_loop(
            root, FakeClient(), bad_peers=bad,
            peers=["http://good:8000", "http://dead:8000"])
        check("a refused connection counts as no answer",
              loop._is_no_response(
                  "_PinnedHTTPConnectionPool(host='213.189.219.243', port=8000): "
                  "Max retries exceeded with url: /secure/hello (Caused by "
                  "NewConnectionError(\"... Failed to establish a new "
                  "connection: [Errno 111] Connection refused\"))"))
        orig_get = peerloop.peer_http.get
        orig_sched = peerloop.PEER_QUARANTINE_SCHEDULE
        dead_calls = []

        class _H:
            status_code = 200
            version = "v32.0.99"

            def json(self):
                return {"element": "Cu", "height": 1,
                        "head_sha256": "ab" * 32,
                        "protocol": "v32", "version": _H.version}

        def fake_get(url, params=None, timeout=None, **kw):
            if "dead" in url:
                dead_calls.append(url)
                raise OSError("connection timed out")
            return _H()

        peerloop.peer_http.get = fake_get
        peerloop.PEER_QUARANTINE_SCHEDULE = (300, 600, 1200, 3600, 5200, 10400)
        try:
            for _ in range(3):
                loop.ping_peers()
            pv = loop.last_peer_versions().get("http://good:8000") or {}
            check("ping records the peer software version and protocol",
                  pv.get("version") == "v32.0.99"
                  and pv.get("protocol") == "v32", pv)
            _H.version = "v32.0.100"
            loop.ping_peers()
            pv2 = loop.last_peer_versions().get("http://good:8000") or {}
            check("a changed peer version replaces the recorded one",
                  pv2.get("version") == "v32.0.100", pv2)
            check("3 failed pings quarantine a dead peer for 300 s",
                  bad.bad("http://dead:8000")
                  and not bad.bad("http://good:8000")
                  and loop._levels().get("http://dead:8000") == 1,
                  (dict(bad), loop._levels()))
            dead_calls.clear()
            loop.ping_peers()
            check("a quarantined peer is not pinged",
                  dead_calls == [], dead_calls)
            schedule = (300, 600, 1200, 3600, 5200, 10400)
            for level, wait in enumerate(schedule[1:], start=2):
                bad["http://dead:8000"] = time.time() - 1
                loop.ping_peers()
                check(f"failed trial escalates to level {level}: {wait} s",
                      loop._levels().get("http://dead:8000") == level
                      and 0 < bad["http://dead:8000"] - time.time() <= wait,
                      (level, loop._levels(), dict(bad)))
            bad["http://dead:8000"] = time.time() - 1
            loop.ping_peers()
            check("the ladder end keeps the peer quarantined before two days",
                  "http://dead:8000" in loop.cfg["peers"]
                  and loop._levels().get("http://dead:8000") == 6
                  and 0 < bad["http://dead:8000"] - time.time() <= 10400,
                  (loop.cfg["peers"], loop._levels(), dict(bad)))
            check("the first failure time is persisted for a restart",
                  os.path.exists(os.path.join(root, "peer_downtime.json"))
                  and "http://dead:8000" in loop._down(), loop._down())
            forgotten = []
            loop.forget_peer = lambda u: forgotten.append(u)
            loop._down()["http://dead:8000"] = (
                time.time() - peerloop.PEER_DOWN_REMOVE_SEC - 1)
            bad["http://dead:8000"] = time.time() - 1
            loop.ping_peers()
            check("after two days of silence the peer is removed and persisted",
                  "http://dead:8000" not in loop.cfg["peers"]
                  and "http://good:8000" in loop.cfg["peers"]
                  and persisted and "http://dead:8000" not in persisted[-1]
                  and "http://dead:8000" not in bad
                  and forgotten == ["http://dead:8000"],
                  (loop.cfg["peers"], persisted[-1:] if persisted else [],
                   forgotten))
            check("the removed peer leaves the downtime book too",
                  "http://dead:8000" not in loop._down()
                  and "http://dead:8000" not in json.load(
                      open(os.path.join(root, "peer_downtime.json"))),
                  loop._down())
            check("a removed peer is not re-added by gossip",
                  "http://dead:8000" in loop._removed())
        finally:
            peerloop.peer_http.get = orig_get
            peerloop.PEER_QUARANTINE_SCHEDULE = orig_sched

    print("--- 7. url_of ---")
    check("a host:port becomes http://host:port",
          seen.url_of("10.0.0.7", 8000) == "http://10.0.0.7:8000")
    check("an IPv6 literal is bracketed",
          seen.url_of("::1", 8000) == "http://[::1]:8000")

    print(f"\nTOTAL: {TOTAL}/{TOTAL}")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
