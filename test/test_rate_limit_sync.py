#!/usr/bin/env python3
"""HTTP 429 from a peer is a temporary limit, not a missing block or a lie.

A fresh node catching up from height 1 downloads blocks faster than the peer's
per-IP read budget (chain_read_per_min) allows. The peer answers 429; the old
path turned that into "block not downloaded (HTTP or size)", quarantined the
only honest peer and let a stale branch be pushed in while it was excluded.

These tests pin:
  * peer_http.fetch_block raises PeerRateLimited on 429 (with Retry-After),
    while a 404 is still None (missing);
  * sync_from_peer keeps the accepted prefix, reports rate_limited and does not
    quarantine the peer, both for a 429 on /chain/height, on a block and during
    the fork-ancestor search;
  * catch_up_chain and PeerLoop.sync_all_peers treat rate_limited as soft work
    (no bad_peers.mark, no bad_peer callback), while a real error still does.

No network, no CP2K. Run: python3 test/test_rate_limit_sync.py
"""

import os
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master import peer_http, peerloop, sync  # noqa: E402

TOTAL = 0
FAILED = 0
PEER = "http://peer.test:8000"
FORKID = "f" * 64
ZERO = "0" * 64


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


class FakeResponse:
    """Minimal requests.Response for peer_http and peer_http.get."""

    def __init__(self, status_code=200, body=b"", headers=None, payload=None):
        self.status_code = status_code
        self._body = body
        self.headers = dict(headers or {})
        self._payload = payload or {}
        self.content = body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload

    def iter_content(self, _size):
        yield self._body


class FakeBadPeers:
    def __init__(self):
        self.marks = []

    def mark(self, peer, sec):
        self.marks.append((peer, sec))

    def bad(self, peer, *args):
        return False


class FakeBadPeerCallback:
    def __init__(self):
        self.calls = []

    def __call__(self, peer, why):
        self.calls.append((peer, why))


def height_payload(height):
    return {"element": "Cu", "height": int(height), "head_sha256": "a" * 64,
            "forkid": FORKID}


def run_sync(fetch, *, height=5, local_start=0, accept_block=None,
             reorg_from_peer=None, bad_peers=None, bad_peer=None):
    """One sync_from_peer call over stubs; local head advances on accept."""
    head = {"seq": int(local_start)}
    accepted = []
    bad_peers = bad_peers if bad_peers is not None else FakeBadPeers()
    bad_peer = bad_peer if bad_peer is not None else FakeBadPeerCallback()

    def accept(_peer, seq, _head, _data):
        accepted.append(seq)
        head["seq"] = int(seq)
        return True, []

    res = sync.sync_from_peer(
        PEER, cfg={"element": "Cu", "output_dir": tempfile.gettempdir(),
                   "genesis_id": FORKID},
        client=lambda: None, fetch_block=fetch,
        accept_block=accept_block or accept,
        verify_budget_error=RuntimeError,
        local_head=lambda: (head["seq"], ZERO if not head["seq"] else "b" * 64),
        bad_peer=bad_peer, prune_mempool=lambda reason: None,
        sync_stage=lambda reason: None,
        reorg_from_peer=reorg_from_peer
        or (lambda *a, **k: {"accepted": 0, "errors": []}),
        fork_limits=(1, 1024, 1.0), tr=lambda s: s,
        bad_cooldown=300, bad_peers=bad_peers)
    return res, head, accepted, bad_peers, bad_peer


def main():
    print("--- 1. peer_http.fetch_block: 429 is its own answer ---")
    saved_get = peer_http.requests.get
    saved_allowed = peer_http.netpolicy.fetch_allowed
    try:
        peer_http.netpolicy.fetch_allowed = lambda _url: True
        seen = {}

        def get_429(url, **kw):
            seen["url"] = url
            return FakeResponse(429, headers={"Retry-After": "2"})

        peer_http.requests.get = get_429
        raised = None
        try:
            peer_http.fetch_block(PEER, 7, limit_bytes=1 << 20)
        except peer_http.PeerRateLimited as e:
            raised = e
        check("a 429 raises PeerRateLimited", raised is not None, raised)
        check("the wait from Retry-After is kept",
              raised is not None and raised.retry_after == 2.0
              and raised.peer == PEER, getattr(raised, "retry_after", None))
        check("the request was /chain/block/7",
              seen.get("url") == f"{PEER}/chain/block/7", seen)

        peer_http.requests.get = lambda url, **kw: FakeResponse(429)
        raised = None
        try:
            peer_http.fetch_block(PEER, 8, limit_bytes=1 << 20)
        except peer_http.PeerRateLimited as e:
            raised = e
        check("a 429 without Retry-After gets the default backoff",
              raised is not None
              and raised.retry_after == peer_http.RATE_LIMIT_BACKOFF_SEC,
              getattr(raised, "retry_after", None))

        peer_http.requests.get = lambda url, **kw: FakeResponse(404)
        check("a 404 is still a missing block (None)",
              peer_http.fetch_block(PEER, 9, limit_bytes=1 << 20) is None)

        peer_http.requests.get = lambda url, **kw: FakeResponse(
            200, body=b"block-bytes")
        check("a 200 still returns the block bytes",
              peer_http.fetch_block(PEER, 10, limit_bytes=1 << 20)
              == b"block-bytes")
    finally:
        peer_http.requests.get = saved_get
        peer_http.netpolicy.fetch_allowed = saved_allowed

    print("--- 2. sync_from_peer: 429 on a block keeps the accepted prefix ---")
    saved_get, saved_forkid = peer_http.get, sync.chain_handle.forkid
    saved_fetch = peer_http.fetch_block
    try:
        sync.chain_handle.forkid = lambda _element_dir: FORKID
        peer_http.get = lambda url, **kw: FakeResponse(
            200, payload=height_payload(5))

        def fetch(peer, seq):
            if int(seq) >= 3:
                raise peer_http.PeerRateLimited(peer, 1.5)
            return f"blk-{seq}".encode()

        res, head, accepted, bad_peers, bad_peer = run_sync(
            fetch, bad_peers=FakeBadPeers(), bad_peer=FakeBadPeerCallback())
        check("the blocks before the 429 are accepted", accepted == [1, 2],
              accepted)
        check("the local head moved to the accepted prefix", head["seq"] == 2,
              head)
        check("the answer is marked rate_limited",
              res.get("rate_limited") is True, res)
        check("the accepted count is kept", res.get("accepted") == 2, res)
        check("the retry wait is reported",
              res.get("retry_after") == 1.5, res)
        check("the peer is not marked bad in bad_peers",
              bad_peers.marks == [], bad_peers.marks)
        check("the bad_peer callback is not called",
              bad_peer.calls == [], bad_peer.calls)
        check("the error names the 429 and the block",
              any("429" in str(e) and "block 3" in str(e)
                  for e in res.get("errors", [])), res.get("errors"))

        print("--- 3. sync_from_peer: a 429 on /chain/height is soft too ---")
        peer_http.get = lambda url, **kw: FakeResponse(429)
        bad_peers, bad_peer = FakeBadPeers(), FakeBadPeerCallback()
        res, _head, _accepted, bad_peers, bad_peer = run_sync(
            lambda *a: b"x", bad_peers=bad_peers, bad_peer=bad_peer)
        check("a 429 on height is rate_limited",
              res.get("rate_limited") is True and res.get("accepted") == 0, res)
        check("the height 429 does not quarantine",
              bad_peers.marks == [] and bad_peer.calls == [],
              (bad_peers.marks, bad_peer.calls))
        check("the height 429 wait is reported",
              res.get("retry_after") == peer_http.RATE_LIMIT_BACKOFF_SEC, res)

        print("--- 4. sync_from_peer: rate limit in the ancestor search is soft ---")
        peer_http.get = lambda url, **kw: FakeResponse(
            200, payload=height_payload(2))

        def fetch_fork(peer, seq):
            if int(seq) == 2:
                return b"blk-2"
            raise peer_http.PeerRateLimited(peer, 1.0)

        def accept_conflict(_peer, _seq, _head, _data):
            return False, ["block 2: prev_id does not match the previous block"]

        bad_peers, bad_peer = FakeBadPeers(), FakeBadPeerCallback()
        res, _head, _accepted, bad_peers, bad_peer = run_sync(
            fetch_fork, height=2, local_start=1,
            accept_block=accept_conflict, bad_peers=bad_peers,
            bad_peer=bad_peer)
        check("a rate limit during fork handling is rate_limited",
              res.get("rate_limited") is True, res)
        check("the fork rate limit does not quarantine",
              bad_peers.marks == [] and bad_peer.calls == [],
              (bad_peers.marks, bad_peer.calls))
    finally:
        peer_http.get = saved_get
        peer_http.fetch_block = saved_fetch
        sync.chain_handle.forkid = saved_forkid

    print("--- 5. catch_up_chain: rate_limited does not quarantine ---")
    busy = threading.Event()
    calls = []

    def sync_soft(peer):
        calls.append(peer)
        return {"ok": False, "accepted": 0, "errors": ["block 3: HTTP 429"],
                "rate_limited": True}

    bad_peers = FakeBadPeers()
    out = sync.catch_up_chain(
        busy=busy, local_head=lambda: (2, ZERO),
        peer_heights=lambda: [(PEER, 5)], sync_from_peer=sync_soft,
        bad_cooldown=300, max_rounds=4, bad_peers=bad_peers)
    check("catch-up stops on the rate limit, no error loop",
          calls == [PEER] and out.get("rounds") == 1, (calls, out))
    check("catch-up does not mark the peer bad",
          bad_peers.marks == [], bad_peers.marks)
    check("catch-up leaves busy cleared", not busy.is_set())

    bad_peers = FakeBadPeers()
    calls.clear()
    out = sync.catch_up_chain(
        busy=busy, local_head=lambda: (2, ZERO),
        peer_heights=lambda: [] if bad_peers.marks else [(PEER, 5)],
        sync_from_peer=lambda p: (calls.append(p) or
                                  {"ok": False, "accepted": 0,
                                   "errors": ["bad block"]}),
        bad_cooldown=300, max_rounds=2, bad_peers=bad_peers)
    check("a real error still quarantines the peer",
          len(bad_peers.marks) == 1 and out.get("rounds") == 1,
          (bad_peers.marks, out))

    print("--- 6. PeerLoop.sync_all_peers: rate_limited is not quarantined ---")
    bad_peer = FakeBadPeerCallback()
    bad_peers = FakeBadPeers()
    loop = peerloop.PeerLoop(
        {"peers": [PEER], "element": "Cu", "results_root": tempfile.gettempdir()},
        client=lambda: None, secure=None,
        sync_one=lambda peer: {"ok": False, "accepted": 0,
                               "errors": ["block 3: HTTP 429"],
                               "rate_limited": True},
        bad_peer=bad_peer, persist_peers=lambda peers: None,
        bad_peers=bad_peers)
    out = loop.sync_all_peers()
    check("the rate-limited peer is not quarantined",
          bad_peer.calls == [] and bad_peers.marks == [],
          (bad_peer.calls, bad_peers.marks))
    check("the result is reported as rate_limited",
          out and out[0].get("rate_limited") is True, out)

    bad_peer = FakeBadPeerCallback()
    bad_peers = FakeBadPeers()
    loop = peerloop.PeerLoop(
        {"peers": [PEER], "element": "Cu", "results_root": tempfile.gettempdir()},
        client=lambda: None, secure=None,
        sync_one=lambda peer: {"ok": False, "accepted": 0,
                               "errors": ["block 3: bad signature"]},
        bad_peer=bad_peer, persist_peers=lambda peers: None,
        bad_peers=bad_peers)
    loop.sync_all_peers()
    check("a real sync error still reaches bad_peer",
          len(bad_peer.calls) == 1, bad_peer.calls)

    print(f"\nTOTAL={TOTAL} FAILED={FAILED}")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
