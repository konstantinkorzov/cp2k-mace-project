#!/usr/bin/env python3
"""A node must not become its own peer.

A peer may gossip our own address back - as a public IP, a LAN name or a
loopback URL, with or without a trailing slash, on another port. A node cannot
enumerate its own names, so the check is the node's TRANSPORT KEY from the
signed `/secure/hello`: the same key means the same node, whatever the address
looks like. Covered here:
  * the identity book (set/forget);
  * `peer_http.is_master` refuses our own hello and accepts a foreign one;
  * the master's `PeerLoop.drop_self_peers` removes it from peers.json;
  * the worker's `masters.drop_self` and the gossip filter do the same.

No network. Run: python3 test/test_self_address.py
"""

import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master import peer_http, peerloop  # noqa: E402
from dftnet.transport import secure, selfinfo  # noqa: E402
from dftnet.worker import masters as worker_masters  # noqa: E402

TOTAL = 0
FAILED = 0

OWN = b"o" * 32
OTHER = b"t" * 32
SELF_URL = "http://127.0.0.1:8001"
PEER_URL = "http://127.0.0.1:8002"
NEW_URL = "http://127.0.0.1:8003"
ALIAS_URL = "http://91.201.54.219:8000"
THIRD = b"u" * 32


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
        self._body = body

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


class Client:
    """Answers hello by URL; everything else is the fake master's business."""

    def __init__(self, self_url=SELF_URL, extra=None):
        self.self_url = self_url
        self.extra = extra or {}

    def get(self, url, params=None, timeout=None, **_kw):
        if url.endswith("/secure/hello"):
            return Resp(secure.hello_payload(OWN if url.startswith(self.self_url)
                                            else OTHER))
        for prefix, body in self.extra.items():
            if url.startswith(prefix):
                return body if callable(body) else Resp(body)
        return Resp({}, 404)


class Log:
    def __init__(self):
        self.lines = []

    def info(self, msg):
        self.lines.append(str(msg))

    def warning(self, msg):
        self.lines.append(str(msg))

    def debug(self, msg):
        self.lines.append(str(msg))


class Live:
    def mark_ok(self, url):
        pass

    def mark_fail(self, url):
        pass

    def is_alive(self, url, now=None, *_a):
        return True

    def last_ok(self, url):
        return 0.0

    def alive(self, peers, now=None, *_a):
        return list(peers)


class NotBad:
    def bad(self, peer, now=None):
        return False

    def mark(self, peer, why):
        pass


def main():
    print("--- 1. the identity book ---")
    selfinfo.set_identity(None)
    check("nothing known at first", selfinfo.identity() is None)
    selfinfo.set_identity("AB" * 32)
    check("a key is normalised to lower case", selfinfo.identity() == "ab" * 32)
    selfinfo.set_identity("")
    check("an empty value forgets it", selfinfo.identity() is None)

    print("--- 2. the master refuses its own hello ---")
    selfinfo.set_identity(secure.transport_public(OWN).hex())
    client = Client()
    check("is_self sees our own key",
          peer_http.is_self(SELF_URL, client=client, secure=secure) is True)
    check("a foreign key is not us",
          peer_http.is_self(PEER_URL, client=client, secure=secure) is False)
    check("is_master refuses ourselves",
          peer_http.is_master(SELF_URL, client=client, secure=secure) is False)
    check("and accepts a foreign master",
          peer_http.is_master(PEER_URL, client=client, secure=secure) is True)
    broken = Client()
    broken.get = lambda url, **kw: Resp({"x": "00" * 32, "ed": "00" * 32,
                                         "sig": "00" * 64})
    check("a broken hello is not a master",
          peer_http.is_master(PEER_URL, client=broken, secure=secure) is False)

    print("--- 3. the master drops itself from peers.json ---")
    persisted = []
    loop = peerloop.PeerLoop(
        {"element": "Cu", "peers": [SELF_URL, PEER_URL]},
        client=lambda: Client(), secure=secure,
        sync_one=lambda p: {"accepted": 0}, bad_peer=lambda p, w: None,
        persist_peers=lambda urls: persisted.append(list(urls)),
        liveness=Live(), bad_peers=NotBad(), local_height=lambda: 1)
    dropped = loop.drop_self_peers()
    check("our address is the one dropped", dropped == [SELF_URL], dropped)
    check("the peer list keeps the foreign master",
          loop.cfg["peers"] == [PEER_URL], loop.cfg["peers"])
    check("peers.json is rewritten", persisted == [[PEER_URL]], persisted)
    check("a second sweep changes nothing", loop.drop_self_peers() == [])

    print("--- 4. the worker drops itself too ---")
    wclient = Client()
    lst = [SELF_URL, PEER_URL]
    dropped = worker_masters.drop_self(lst, Log(), wclient)
    check("the worker's own address is dropped", dropped == [SELF_URL], dropped)
    check("and the list keeps the rest", lst == [PEER_URL], lst)

    print("--- 5. gossip with our own address is ignored ---")
    worker_masters._SELF_CHECKED = False
    answers = {
        PEER_URL: {"masters": [SELF_URL + "/", NEW_URL]},
    }

    def get(url, params=None, timeout=None, **_kw):
        if url.endswith("/secure/hello"):
            who = OWN if url.startswith(SELF_URL) else (
                THIRD if url.startswith(NEW_URL) else OTHER)
            return Resp(secure.hello_payload(who))
        for base, body in answers.items():
            if url.startswith(base + "/get_masters"):
                return Resp(body)
        if url.endswith("/chain/height"):
            return Resp({"element": "Cu", "height": 5})
        return Resp({}, 404)

    class Http:
        def get(self, url, params=None, timeout=None, **_kw):
            return get(url, params, timeout)

    lst = [PEER_URL]
    log = Log()
    added = worker_masters.refresh_masters(lst, log, Http())
    check("the gossip learned only the foreign master",
          added == [NEW_URL], added)
    check("our own address is not in the list",
          SELF_URL not in lst, lst)
    check("the log says why", any("own address" in m for m in log.lines),
          log.lines[-3:])

    print("--- 6. two URLs of the same master are one master ---")
    from dftnet.worker import masters as wm

    class AliasHttp:
        def get(self, url, params=None, timeout=None, **_kw):
            if url.endswith("/secure/hello"):
                if url.startswith(ALIAS_URL) or url.startswith(PEER_URL):
                    return Resp(secure.hello_payload(OTHER))
                if url.startswith(NEW_URL):
                    return Resp(secure.hello_payload(THIRD))
                return Resp(secure.hello_payload(OWN))
            return Resp({}, 404)

    log2 = Log()
    lst = [ALIAS_URL, PEER_URL, NEW_URL]
    dropped = wm.dedupe_masters(lst, log2, AliasHttp())
    check("an external alias of the local master is dropped, loopback kept",
          dropped == [ALIAS_URL] and lst == [PEER_URL, NEW_URL], (dropped, lst))
    check("the dedupe is logged", any("duplicate master" in m
                                      for m in log2.lines), log2.lines)

    lst2 = [PEER_URL, NEW_URL, ALIAS_URL]
    dropped2 = wm.dedupe_masters(lst2, Log(), AliasHttp())
    check("a later alias of a kept master is dropped too",
          dropped2 == [ALIAS_URL] and lst2 == [PEER_URL, NEW_URL],
          (dropped2, lst2))

    print("--- 7. hello checks are fetched concurrently ---")

    class SlowAliasHttp:
        def __init__(self):
            self.lock = threading.Lock()
            self.active = 0
            self.max_active = 0

        def get(self, url, params=None, timeout=None, **_kw):
            if url.endswith("/secure/hello"):
                with self.lock:
                    self.active += 1
                    self.max_active = max(self.max_active, self.active)
                time.sleep(0.15)
                with self.lock:
                    self.active -= 1
                return Resp(secure.hello_payload(OTHER))
            return Resp({}, 404)

    slow = SlowAliasHttp()
    urls = [f"http://10.0.0.{i}:8000" for i in range(1, 7)]
    t0 = time.monotonic()
    dropped3 = wm.dedupe_masters(list(urls), Log(), slow)
    elapsed = time.monotonic() - t0
    check("hello checks run concurrently, not one 5 s timeout at a time",
          slow.max_active >= 2 and len(dropped3) == 5 and elapsed < 0.8,
          (slow.max_active, len(dropped3), round(elapsed, 3)))

    print(f"\nRESULT: {TOTAL - FAILED}/{TOTAL} PASS")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
