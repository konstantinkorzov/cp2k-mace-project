"""Bounded work budgets for peer block recomputation.

The state lives in an object, limits are passed on every call: the master keeps
its environment-overridable constants and only delegates the accounting. This is
the pattern for the rest of the master state (no hidden globals inside modules).
"""

import threading
import time


class PeerBudget:
    """Per-node and per-peer sliding windows (one hour).

    An attempt is charged when it is issued: the cost is paid even if the
    recomputation does not match, otherwise a refusal would be cheaper than a
    success and the limit could be bypassed.

    A BRANCH (reorg) is one attempt for the peer but `blocks` recomputations for
    the node: the CPU is what the node budget protects, while the per-peer
    window protects the node from ONE peer walking away with the whole quota.
    Charging a branch per block used to make a legitimate reorg deeper than
    PEER_VERIFY_PER_PEER impossible within an hour (audit repro audit_budget.py).
    """

    def __init__(self, node_limit: int = 0, peer_limit: int = 0) -> None:
        self._lock = threading.Lock()
        self._hits: list[float] = []
        self._by_peer: dict[str, list[float]] = {}
        # The node policy the budget was created with (the entry point binds it
        # once: PEER_VERIFY_PER_HOUR / PEER_VERIFY_PER_PEER from env/config).
        self.node_limit = int(node_limit)
        self.peer_limit = int(peer_limit)

    def allow_block(self, peer: str = "", blocks: int = 1, *,
                    peer_units: int = 1) -> bool:
        """Budget for a block (or a whole branch) from `peer`.

        A branch costs `blocks` recomputations to the node and ONE attempt to
        the peer; the defaults of the object carry the node's limits.
        """
        return self.allow(peer, self.node_limit, self.peer_limit,
                          blocks=blocks, peer_units=peer_units)

    def allow(self, peer: str, node_limit: int, peer_limit: int,
              now: float | None = None, *, blocks: int = 1,
              peer_units: int = 1) -> bool:
        """Charge an attempt if both windows allow it.

        blocks - how many recomputations the attempt costs the NODE (a branch
        pays for every block it will verify; 0 = "no CPU paid yet", the peer is
        charged for a cheap structural attempt); peer_units - how many it costs
        the PER-PEER window (a branch is one decision by one peer).

                The attempt is charged when it is issued: a peer must not
                get cheaper refusals than successes.
                """
        now = time.time() if now is None else now
        key = str(peer or "")
        blocks = max(0, int(blocks))
        peer_units = max(0, int(peer_units))
        with self._lock:
            hits = [t for t in self._hits if now - t < 3600]
            per_peer = [t for t in self._by_peer.get(key, []) if now - t < 3600]
            if (len(hits) + blocks > int(node_limit)
                    or (key and len(per_peer) + peer_units > int(peer_limit))):
                self._hits[:] = hits
                self._by_peer[key] = per_peer
                return False
            hits.extend([now] * blocks)
            per_peer.extend([now] * peer_units)
            self._hits[:] = hits
            self._by_peer[key] = per_peer
            if len(self._by_peer) > 1024:
                for k, v in list(self._by_peer.items()):
                    if not v or now - max(v) >= 3600:
                        self._by_peer.pop(k, None)
            return True

    def reset(self) -> None:
        """Forget the windows (tests and diagnostics)."""
        with self._lock:
            self._hits.clear()
            self._by_peer.clear()


class BadPeers(dict):
    """Peers quarantined after a block that did not match receipt.

    A dict on purpose: the value is the moment the quarantine ends, so the master
    (and the tests) can read and filter it directly, and no timer thread is
    needed. Keys are normalised peer URLs.
    """

    def mark(self, peer: str, cooldown: float,
             now: float | None = None) -> None:
        """Quarantine a peer for cooldown seconds from now."""
        now = time.time() if now is None else now
        self[str(peer)] = now + float(cooldown)

    def bad(self, peer: str, now: float | None = None) -> bool:
        """Is the peer still quarantined?"""
        now = time.time() if now is None else now
        return self.get(str(peer), 0) > now

    def alive(self, peers: list, now: float | None = None) -> list:
        """The peers that are not quarantined (order is kept)."""
        now = time.time() if now is None else now
        return [p for p in peers if self.get(p, 0) <= now]


_APP_BAD_PEERS = BadPeers()


def app_bad_peers() -> BadPeers:
    """The single quarantine table of this master."""
    return _APP_BAD_PEERS


_APP_BUDGET = PeerBudget()


def app_budget(node_limit: int | None = None,
               peer_limit: int | None = None) -> PeerBudget:
    """The single peer-verification budget of this master.

    The first caller (the entry point) passes the node's limits; the tests and
    the routes get the same object with the same limits.
    """
    if node_limit is not None or peer_limit is not None:
        _APP_BUDGET.node_limit = int(node_limit or 0)
        _APP_BUDGET.peer_limit = int(peer_limit or 0)
    return _APP_BUDGET
