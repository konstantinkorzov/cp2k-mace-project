"""Process-wide coordination flags of a master node.

They are not consensus and not chain state: the busy event pauses new work
while the node builds or catches up (a block write, a reorg, a sync). It is a
singleton, like the other ``app_*`` objects, so the entry point and the tests
see the same flag.
"""

import threading

_BUSY = threading.Event()


def app_busy() -> threading.Event:
    """The one "master is busy" event: no new work is accepted while set."""
    return _BUSY
