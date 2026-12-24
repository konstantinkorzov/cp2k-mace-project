#!/usr/bin/env python3
"""Exponential quarantine for servers that do not answer.

A dead peer used to be retried at a fixed interval (or after a fixed 300 s
quarantine), so every cycle paid a connect timeout and wrote the same line to
the log. The backoff grows now: 300 s, 600 s, 1200 s, 3600 s, 5200 s,
10400 s, and after the last round the address is removed from the peer list.
A success at any trial clears the counter.
"""

# The delays (seconds) after each failed trial. The first quarantine starts
# after the detector's failure threshold (3 failed pings in the worker,
# PEER_DEAD_AFTER in the master) or after a sync timeout for a dead peer.
NO_RESPONSE_BACKOFF = (300, 600, 1200, 3600, 5200, 10400)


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
