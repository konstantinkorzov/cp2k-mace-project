"""Addresses that contacted this node, kept only as candidates for gossip.

A node that is behind NAT (or simply was not added by hand) has no way to tell
another master "here I am": its requests carry its real TCP address, and the
listening port travels in ``X-Master-Port``. This module *remembers* that pair
and nothing else.

It is not a trust decision:

* no network request is made here - the request handler only writes an entry
  (a worker or a stranger must not turn the master into an SSRF client);
* the entry is checked in the gossip cycle with ``netpolicy`` and a signed
  ``/secure/hello`` before it becomes a peer (``peerloop.learn_seen``);
* the book is bounded (entries, tries, TTL) so a flood of fake contacts cannot
  grow it or make the node scan an arbitrary host/port forever.

The address comes from the TCP peer, so a stranger can only report its own
address - the same thing it could put into ``peers.json`` by hand.
"""

from __future__ import annotations

import re
import threading
import time

# Entries kept at once. A real network has a handful of masters; the rest are
# candidates that did not answer and are dropped by TTL or by tries.
MAX_SEEN = 64
# A candidate is probed at most this many times, with RETRY_SEC between tries.
MAX_TRIES = 3
RETRY_SEC = 300.0
# Forget a candidate that nobody confirmed within this window.
SEEN_TTL = 6 * 3600.0
# Wake the gossip loop on a new contact, but not more often than this.
WAKE_MIN_SEC = 10.0

_HOST_RE = re.compile(r"^[A-Za-z0-9._:-]{1,253}$")

_LOCK = threading.Lock()
_BOOK: dict[tuple[str, int], dict] = {}
_WAKE = threading.Event()


def host_ok(host: object) -> bool:
    """Is the text a plausible host (no scheme, no spaces, no path)?"""
    if not isinstance(host, str):
        return False
    text = host.strip()
    return bool(text) and bool(_HOST_RE.match(text)) and "/" not in text


def url_of(host: str, port: int) -> str:
    """``http://host:port``; IPv6 literals are bracketed."""
    text = str(host).strip()
    if ":" in text and not text.startswith("["):
        text = f"[{text}]"
    return f"http://{text}:{int(port)}"


def note(host: object, port: object, now: float | None = None) -> bool:
    """Remember (host, port) of a caller. Returns True when it is new.

    Never raises: the caller is a request handler that must not fail on a
    malformed header. A repeated contact refreshes the timestamp, so a node
    that keeps polling is not probed more often than a new one.
    """
    if not host_ok(host):
        return False
    if isinstance(port, bool):
        number = 0
    elif isinstance(port, int):
        number = port
    elif isinstance(port, str) and port.strip().isdigit():
        number = int(port.strip())
    else:
        number = 0
    if not 1 <= number <= 65535:
        return False
    key = (str(host).strip().lower(), number)
    when = time.time() if now is None else float(now)
    with _LOCK:
        old = _BOOK.get(key)
        if old is not None:
            old["last_seen"] = when
            return False
        if len(_BOOK) >= MAX_SEEN:
            _prune(now=when)
        if len(_BOOK) >= MAX_SEEN:
            # Still full: drop the oldest entry, not the new one - a stranger
            # must not be able to pin the book with dead addresses.
            oldest = min(_BOOK, key=lambda k: _BOOK[k].get("last_seen", 0.0))
            _BOOK.pop(oldest, None)
        _BOOK[key] = {"first_seen": when, "last_seen": when,
                      "tries": 0, "last_try": 0.0}
    _WAKE.set()
    return True


def drain(limit: int = 3, now: float | None = None) -> list[tuple[str, int]]:
    """Candidates to probe now: at most `limit`, tries and TTL respected.

    The tries counter is bumped here, before the ping: an address that times
    out must not be retried on every cycle. Expired entries are dropped.
    """
    when = time.time() if now is None else float(now)
    out: list[tuple[str, int]] = []
    with _LOCK:
        _prune(now=when)
        for key, rec in list(_BOOK.items()):
            if len(out) >= max(0, int(limit)):
                break
            if rec["tries"] >= MAX_TRIES:
                continue
            if when - float(rec.get("last_try") or 0.0) < RETRY_SEC:
                continue
            rec["tries"] = int(rec["tries"]) + 1
            rec["last_try"] = when
            out.append(key)
    return out


def _prune(now: float) -> None:
    """Drop entries that are too old or whose tries are exhausted."""
    for key, rec in list(_BOOK.items()):
        too_old = now - float(rec.get("last_seen") or 0.0) > SEEN_TTL
        if too_old:
            _BOOK.pop(key, None)


def take_wake() -> bool:
    """Was there a new contact since the last check? Clears the flag."""
    fired = _WAKE.is_set()
    _WAKE.clear()
    return fired


def wake() -> threading.Event:
    """The event the gossip loop waits on (set by a new contact)."""
    return _WAKE


def size() -> int:
    """How many candidates are remembered right now (tests, diagnostics)."""
    with _LOCK:
        return len(_BOOK)


def reset() -> None:
    """Forget every candidate (tests; also used when the master restarts)."""
    with _LOCK:
        _BOOK.clear()
    _WAKE.clear()
