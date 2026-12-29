#!/usr/bin/env python3
"""Cancel a running CP2K block verification when the block is already verified.

A trusted master can announce that a block it holds is CP2K-verified while this
node is still running its own CP2K on the same block (the claim arrives on the
ping cycle: sync.refresh_trusted_claims asks the trusted master for the block's
claim and marks the block verified here). Continuing would waste minutes of CPU
and a verification slot on a result that is already accepted.

A verification of a block runs inside `scope(block_id)`: the scope registers a
threading.Event in a process-wide registry and exposes it through a thread-local
for the low-level CP2K run (the master verification wrapper reads the current
event and passes it to run_cp2k_with_live_log as `cancel`, which kills the CP2K
child). `cancel(block_id)` sets every event registered for that exact block id:
a claim for another block at the same height (a branch) has another id and
changes nothing.
"""

import contextlib
import threading

_LOCK = threading.RLock()
_ACTIVE: dict[str, set] = {}
_LOCAL = threading.local()


def current():
    """The cancel Event of the block verified in this thread, or None."""
    return getattr(_LOCAL, "event", None)


def is_cancelled() -> bool:
    """Is the verification of the current thread already cancelled?"""
    event = current()
    return bool(event is not None and event.is_set())


@contextlib.contextmanager
def scope(block_id):
    """Register one running verification of `block_id` for cancellation."""
    bid = str(block_id or "").strip().lower()
    event = threading.Event()
    if bid:
        with _LOCK:
            _ACTIVE.setdefault(bid, set()).add(event)
    previous = getattr(_LOCAL, "event", None)
    _LOCAL.event = event
    try:
        yield event
    finally:
        _LOCAL.event = previous
        if bid:
            with _LOCK:
                events = _ACTIVE.get(bid)
                if events is not None:
                    events.discard(event)
                    if not events:
                        _ACTIVE.pop(bid, None)


def cancel(block_id) -> int:
    """Signal every running verification of this exact block (0 when none)."""
    bid = str(block_id or "").strip().lower()
    if not bid:
        return 0
    with _LOCK:
        events = list(_ACTIVE.get(bid) or ())
    for event in events:
        event.set()
    return len(events)


def active() -> list[str]:
    """Block ids with a running verification (diagnostics and tests)."""
    with _LOCK:
        return sorted(_ACTIVE.keys())
