"""Per-IP token buckets for the public routes, and the byte budget for chain reads.

/tx/submit, /chain/block, /chain/blob and /peers are unauthenticated, and each
call costs O(height) on disk: any host on the network could hammer them with a
script (audit 5, H3). A token bucket per (kind, IP) is cheap and fair to peers;
the byte bucket additionally stops amplification - a blob up to 2.4 GB per
request means 120 requests/min would move terabytes (audit 14, L-01).

The state is a module singleton behind one lock. `reset()` exists for tests and
diagnostics; the master wires the two functions into the route contexts.
"""

import threading
import time

IP_RATE_MAX_KEYS = 4096
CHAIN_BYTES_PER_MIN = 4 * 1024 ** 3
# A configured panel/exchanger key authenticated by the envelope gets its own
# buckets (`exchange:<pubkey>`) with a higher ceiling: it may catch up a whole
# chain over the sealed channel without being cut by the generic 120/min.
EXCHANGE_KEY_PREFIX = "exchange:"
EXCHANGE_RATE_MULTIPLIER = 10

_LOCK = threading.Lock()
_TOKENS: dict[tuple[str, str], tuple[float, float]] = {}
_BYTES: dict[tuple[str, str], tuple[float, float]] = {}


def reset() -> None:
    """Forget every bucket (tests and diagnostics)."""
    with _LOCK:
        _TOKENS.clear()
        _BYTES.clear()


def size() -> int:
    """How many (kind, IP) token buckets are kept (diagnostics and tests)."""
    with _LOCK:
        return len(_TOKENS)


def ip_ok(kind: str, ip: str, per_min: int, burst: int | None = None,
          dry_run: bool = False, now: float | None = None,
          cost: float = 1.0) -> bool:
    """Token bucket per (kind, IP). per_min <= 0 disables the limit.

    dry_run=True only checks without charging a token (the guards check before
    reading a body; the handler charges it). cost>1 charges several tokens for
    one call: a transaction with 512 inputs costs 512 signature verifications.

    Args:
        kind: route group ("tx", "blob", "height", "submit-body", ...).
        ip: client address as seen by the master.
        per_min: sustained requests per minute; the burst defaults to it.
        burst: bucket size.
        dry_run: check without spending a token.
        now: clock override for tests.
        cost: tokens spent by this call (default 1).
    """
    if int(per_min) <= 0:
        return True
    if str(ip).startswith(EXCHANGE_KEY_PREFIX):
        per_min = int(per_min) * EXCHANGE_RATE_MULTIPLIER
    cost = max(1.0, float(cost))
    burst = int(burst or per_min)
    rate = float(per_min) / 60.0
    now = time.time() if now is None else now
    with _LOCK:
        tokens, ts = _TOKENS.get((kind, ip), (float(burst), now))
        tokens = min(float(burst), tokens + (now - ts) * rate)
        if tokens < cost:
            _TOKENS[(kind, ip)] = (tokens, now)
            return False
        if dry_run:
            return True
        _TOKENS[(kind, ip)] = (tokens - cost, now)
        if len(_TOKENS) > IP_RATE_MAX_KEYS:
            # Clean old entries first; if everything is fresh (a flood from new
            # addresses, especially IPv6) evict the oldest records so the dict
            # does not grow without bound (audit 6, F6).
            for k, (_t, when) in list(_TOKENS.items()):
                if now - when > 600:
                    _TOKENS.pop(k, None)
            while len(_TOKENS) > IP_RATE_MAX_KEYS:
                _TOKENS.pop(next(iter(_TOKENS)), None)
        return True


def bytes_ok(kind: str, ip: str, size: int,
             per_min_bytes: int = CHAIN_BYTES_PER_MIN,
             now: float | None = None) -> bool:
    """Byte budget per (kind, IP) for /chain/blob and /chain/block.

    A large file is allowed only when the bucket is empty: 120 requests/min of
    a 2.4 GB blob is traffic amplification (audit 14, L-01).
    """
    size = int(size)
    if size <= 0 or per_min_bytes <= 0:
        return True
    if str(ip).startswith(EXCHANGE_KEY_PREFIX):
        per_min_bytes = int(per_min_bytes) * EXCHANGE_RATE_MULTIPLIER
    now = time.time() if now is None else now
    with _LOCK:
        used, ts = _BYTES.get((kind, ip), (0.0, now))
        used = max(0.0, used - (now - ts) * (per_min_bytes / 60.0))
        if used > 0 and used + size > per_min_bytes:
            _BYTES[(kind, ip)] = (used, now)
            return False
        _BYTES[(kind, ip)] = (used + size, now)
        return True


class Window:
    """At most one call per (kind, key) in `interval` seconds.

    Different from the token buckets above: this one is per worker/task pair
    (`kind`, `key`), protects the routes from a worker that retries in a loop,
    and keeps at most `max_entries` pairs (audit 11, F-10).
    """

    def __init__(self, max_entries: int = 10_000, ttl: float = 600.0) -> None:
        self.max_entries = int(max_entries)
        self.ttl = float(ttl)
        self._lock = threading.Lock()
        self._hits: dict[tuple[str, str], float] = {}

    @property
    def hits(self) -> dict[tuple[str, str], float]:
        """The live book (diagnostics and tests)."""
        return self._hits

    def reset(self) -> None:
        """Forget every pair (tests and manual diagnostics)."""
        with self._lock:
            self._hits.clear()

    def check(self, kind: str, key: str, interval: float) -> float:
        """Seconds to wait (0 when the call may go); charges the call."""
        now = time.time()
        with self._lock:
            prev = self._hits.get((kind, key))
            if prev is not None:
                wait = interval - (now - prev)
                if wait > 0:
                    return wait
            self._hits[(kind, key)] = now
            if len(self._hits) > self.max_entries:
                # Workers are forgotten while (kind, key) remain: clean old
                # entries, then evict the oldest (audit 11, F-10).
                for k, when in list(self._hits.items()):
                    if now - when > self.ttl:
                        self._hits.pop(k, None)
                while len(self._hits) > self.max_entries:
                    self._hits.pop(next(iter(self._hits)))
        return 0.0


_APP_WINDOW: "Window | None" = None


def app_window(**wiring) -> "Window":
    """The single per-worker rate window of this master."""
    global _APP_WINDOW
    if _APP_WINDOW is None:
        _APP_WINDOW = Window(**wiring)
    return _APP_WINDOW
