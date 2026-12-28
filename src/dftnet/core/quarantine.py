#!/usr/bin/env python3
"""Exponential quarantine for servers that do not answer.

A dead peer used to be retried at a fixed interval (or after a fixed 300 s
quarantine), so every cycle paid a connect timeout and wrote the same line to
the log. The backoff grows now: 5 min, 10 min, 20 min, 1 h, 2.9 h, 6 h, 12 h,
26.4 h - the whole window is two days. The address is removed after it has
been unreachable for REMOVE_AFTER_SEC (48 h); a success at any trial clears
the counter.
"""

# The delays (seconds) after each failed trial. The first quarantine starts
# after the detector's failure threshold (3 failed pings in the worker,
# PEER_DEAD_AFTER in the master) or after a sync timeout for a dead peer.
# The sum of the waits is ~48.9 h, so the default ladder reaches the two-day
# removal threshold of the master instead of deleting an address after hours.
NO_RESPONSE_BACKOFF = (300, 600, 1200, 3600, 10400, 21600, 43200, 95000)

# An address that did not answer for this long is removed from every setting
# and hidden in the panel. The master tracks the first failure across restarts
# (results/peer_downtime.json); the panel uses last_seen of its address book.
REMOVE_AFTER_SEC = 2 * 24 * 3600

# Substrings of an error text that mean "the server did not answer": a
# timeout, a refused port, a reset or a DNS failure. A host behind NAT that
# refuses or drops the connection is quarantined exactly like a silent one.
# One list for the master peer loop and the worker master list.
NO_RESPONSE_MARKERS = (
    "timed out", "timeout", "connection refused", "connection failed",
    "connection reset", "name resolution failed", "unreachable",
    "no route", "max retries", "failed to establish", "connecttimeout",
    "readtimeout", "newconnectionerror")


def is_no_response(text) -> bool:
    """Does this error text mean the server did not answer at all?"""
    low = str(text or "").lower()
    return any(marker in low for marker in NO_RESPONSE_MARKERS)


def short_reason(error) -> str:
    """A short label of a failed contact (a matched marker, else the text)."""
    text = str(error or "")
    low = text.lower()
    for marker in NO_RESPONSE_MARKERS:
        if marker in low:
            return marker
    return text[:160]


def backoff_for_level(level: int, schedule=None) -> int | None:
    """Delay for the 1-based quarantine level; None means remove the peer."""
    seq = NO_RESPONSE_BACKOFF if schedule is None else tuple(schedule)
    try:
        level = int(level)
    except (TypeError, ValueError):
        level = 1
    if level < 1 or level > len(seq):
        return None
    return int(seq[level - 1])
