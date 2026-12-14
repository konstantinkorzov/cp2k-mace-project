"""Master process state: worker registries, locks, dedup caches.

The master owns exactly one `AppState`. `main.py` aliases its containers - the
very same dict/set objects - so the routes and the workers see one registry:
there is no hidden copy.
"""

import threading
import time

# Ready dedup: how long an entry lives and how many entries we keep before
# pruning by age (a free key must not be able to grow the maps forever).
READY_PRUNE_AFTER_SEC = 7200
READY_SEEN_MAX = 20_000
READY_REJECTED_MAX = 2_000

class AppState:
    """Process-wide master state. Construct once, share everywhere."""

    def __init__(self) -> None:
        self.paused = False                # template issuance is paused

        # ---- worker registries ----
        # worker_id -> {name, pubkey_hash, public_key, registered_at, last_seen}
        self.registered_workers: dict = {}
        # (pubkey_hash|node_id) -> worker_id: one wallet may run several workers,
        # each process is told apart by its node key (see workers.identity_of).
        self.worker_by_identity: dict = {}

        # ---- locks ----
        # Worker registry and route state.
        self.task_queue_lock = threading.RLock()
        # Separate lock for CHAIN MUTATIONS: writing our block, accepting a peer
        # block, reorg. Lock order is always task_queue_lock -> chain_lock; a
        # reorg holds only chain_lock and never takes the registry lock, so
        # there is no wait cycle.
        self.chain_lock = threading.RLock()

        # ---- ready acceptance: dedup of (prev_id, nonce) ----
        self.ready_lock = threading.Lock()
        self.ready_seen: dict = {}         # key -> time accepted
        # key -> (time, why): a rejected frame must not be re-verified either
        self.ready_rejected: dict = {}

    # ---------------- ready dedup ----------------

    def reset_ready(self) -> None:
        """Drop all ready-dedup memory (tests, diagnostics)."""
        with self.ready_lock:
            self.ready_seen.clear()
            self.ready_rejected.clear()

    def ready_seen_check(self, key: str) -> bool:
        """Was this (prev_id, nonce) already accepted?"""
        now = time.time()
        with self.ready_lock:
            if len(self.ready_seen) > READY_SEEN_MAX:
                for k, t in list(self.ready_seen.items()):
                    if now - t > READY_PRUNE_AFTER_SEC:
                        self.ready_seen.pop(k, None)
            return key in self.ready_seen

    def ready_mark(self, key: str) -> None:
        """Remember an accepted (prev_id, nonce) - dedup, not quota."""
        with self.ready_lock:
            self.ready_seen[key] = time.time()

    def ready_unmark(self, key: str) -> None:
        """A failed acceptance must not look accepted on a retry."""
        with self.ready_lock:
            self.ready_seen.pop(key, None)

    def ready_rejection(self, key: str) -> str | None:
        """Why this (prev_id, nonce) was refused, if it was."""
        now = time.time()
        with self.ready_lock:
            if len(self.ready_rejected) > READY_REJECTED_MAX:
                for k, (ts, _why) in list(self.ready_rejected.items()):
                    if now - ts > READY_PRUNE_AFTER_SEC:
                        self.ready_rejected.pop(k, None)
            item = self.ready_rejected.get(key)
            return item[1] if item else None

    def ready_reject(self, key: str, reason: str) -> None:
        """Remember a proven refusal: a retry must not run CP2K again."""
        with self.ready_lock:
            self.ready_rejected[key] = (time.time(), str(reason)[:300])


# The process-wide instance: one master, one state. Tests and diagnostics reach
# it through app_state() instead of poking attributes of main.
_APP_STATE = AppState()


def app_state() -> AppState:
    """The single master state object (created on import of this module)."""
    return _APP_STATE
