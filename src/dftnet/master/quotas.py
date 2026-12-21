"""Acceptance quotas: per worker, per IP and per node, plus the Sybil pool.

The state lives in an object; limits are passed on every call, so the master's
environment/config overrides keep working without hidden globals here.
"""

import threading
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Limits:
    verify_hour: int          # own tasks, per worker
    ready_hour: int           # foreign frames, per worker
    total_hour: int           # whole node, both paths
    per_ip_hour: int          # one address, both paths
    new_ready: int            # keys without history: ready path
    new_verify: int           # keys without history: own tasks
    new_total: int            # keys without history: whole node
    new_ip: int               # keys without history: one address


class QuotaState:
    """Sliding one-hour windows for acceptance attempts."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}
        self._ip_hits: dict[str, list[float]] = {}
        self._total: list[float] = []
        self._new_total: list[float] = []
        self._new_ip: dict[str, list[float]] = {}

    # Read-only aliases for diagnostics and tests: the very same objects,
    # so poking them pokes the live state (no hidden copy).
    @property
    def hits(self) -> dict[str, list[float]]:
        """Per-worker windows, keyed by "<kind>:<worker_id>"."""
        return self._hits

    @property
    def ip_hits(self) -> dict[str, list[float]]:
        """Per-IP windows (both paths together)."""
        return self._ip_hits

    @property
    def total(self) -> list[float]:
        """Whole-node window, both paths."""
        return self._total

    @property
    def new_total(self) -> list[float]:
        """Node window for keys without history (Sybil pool)."""
        return self._new_total

    @property
    def new_ip(self) -> dict[str, list[float]]:
        """Per-IP window for keys without history."""
        return self._new_ip

    def reset(self) -> None:
        """Forget every window (tests and diagnostics)."""
        with self._lock:
            self._hits.clear()
            self._ip_hits.clear()
            self._total.clear()
            self._new_total.clear()
            self._new_ip.clear()

    @staticmethod
    def _window(hits: list[float], now: float) -> list[float]:
        return [t for t in hits if now - t < 3600]

    def allow(self, worker_id: str, kind: str, *, trusted: bool, ip: str,
              limits: Limits, now: float | None = None) -> bool:
        """Is one acceptance attempt allowed now?

                An allowed attempt is charged at once; a refused one is not,
                so a peer cannot probe the windows for free.
                """
        per_hour = limits.ready_hour if kind == "ready" else limits.verify_hour
        if not trusted:
            per_hour = min(per_hour,
                           limits.new_ready if kind == "ready" else limits.new_verify)
        key = f"{kind}:{worker_id}"
        now = time.time() if now is None else now
        ip = str(ip or "")
        with self._lock:
            hits = self._window(self._hits.get(key, []), now)
            total = self._window(self._total, now)
            ip_hits = self._window(self._ip_hits.get(ip, []), now) if ip else []
            new_total = self._window(self._new_total, now)
            new_ip = self._window(self._new_ip.get(ip, []), now) if ip else []
            over = (len(hits) >= per_hour
                    or len(total) >= limits.total_hour
                    or (bool(ip) and len(ip_hits) >= limits.per_ip_hour))
            if not trusted:
                over = over or (len(new_total) >= limits.new_total
                                or (bool(ip) and len(new_ip) >= limits.new_ip))
            if over:
                # clean the windows, but do NOT record an attempt
                self._remember(key, hits, ip, ip_hits, total, new_total, new_ip, now)
                return False
            hits.append(now)
            total.append(now)
            if ip:
                ip_hits.append(now)
            if not trusted:
                new_total.append(now)
                if ip:
                    new_ip.append(now)
            self._remember(key, hits, ip, ip_hits, total, new_total, new_ip, now)
            return True

    def refund(self, worker_id: str, kind: str, *, trusted: bool, ip: str,
               since: float, until: float) -> bool:
        """Return the attempt charged in [since, until] (a system failure).

        `allow` charged the worker window, the IP window, the node total and
        (for a new key) the Sybil pools with the same timestamp; one entry in
        that interval is removed from each of them. Used when the master's
        own CP2K dies (OOM/SIGKILL, timeout): that is not a verdict on the
        block, so the worker must not lose its hourly token for it. Returns
        True when the worker's token was found and returned.
        """
        key = f"{kind}:{worker_id}"
        ip = str(ip or "")
        with self._lock:
            def _drop(entries: list[float]) -> bool:
                for i, t in enumerate(entries):
                    if since <= t <= until:
                        entries.pop(i)
                        return True
                return False

            hits = self._hits.get(key, [])
            if not _drop(hits):
                return False
            total = self._total
            _drop(total)
            ip_hits = self._ip_hits.get(ip, []) if ip else []
            if ip_hits:
                _drop(ip_hits)
            new_total = self._new_total
            new_ip = self._new_ip.get(ip, []) if ip else []
            if not trusted:
                _drop(new_total)
                if new_ip:
                    _drop(new_ip)
            self._remember(key, hits, ip, ip_hits, total, new_total, new_ip,
                           time.time())
            return True

    def _remember(self, key: str, hits: list[float], ip: str,
                  ip_hits: list[float], total: list[float],
                  new_total: list[float], new_ip: list[float],
                  now: float) -> None:
        """Save the windows without letting dicts grow with worker/IP count."""
        if hits:
            self._hits[key] = hits
        else:
            self._hits.pop(key, None)
        self._total[:] = total
        if ip:
            if ip_hits:
                self._ip_hits[ip] = ip_hits
            else:
                self._ip_hits.pop(ip, None)
        self._new_total[:] = new_total
        if ip:
            if new_ip:
                self._new_ip[ip] = new_ip
            else:
                self._new_ip.pop(ip, None)
        for k, v in list(self._hits.items()):
            if not v or now - max(v) >= 3600:
                self._hits.pop(k, None)
        for k, v in list(self._ip_hits.items()):
            if not v or now - max(v) >= 3600:
                self._ip_hits.pop(k, None)
        for k, v in list(self._new_ip.items()):
            if not v or now - max(v) >= 3600:
                self._new_ip.pop(k, None)
        # Hard cap: an attacker must not grow the dictionaries without bound.
        if len(self._hits) > 4096:
            for k, _v in sorted(self._hits.items(),
                                key=lambda kv: max(kv[1]) if kv[1] else 0)[:1024]:
                self._hits.pop(k, None)
        if len(self._ip_hits) > 4096:
            for k, _v in sorted(self._ip_hits.items(),
                                key=lambda kv: max(kv[1]) if kv[1] else 0)[:1024]:
                self._ip_hits.pop(k, None)


_APP_QUOTA = QuotaState()


def app_quota() -> QuotaState:
    """The single acceptance-quota bookkeeping of this master."""
    return _APP_QUOTA


def allow_for(quota: QuotaState, worker_id: str, kind: str, *,
              registered_workers: dict, history, limits: Limits,
              now: float | None = None) -> bool:
    """One acceptance attempt for a worker, with the wiring resolved here.

    The master used to keep this step (worker -> address + history) in the entry
    point; the rule itself is still `QuotaState.allow`. The registry, the Sybil
    history predicate and the live limits arrive as arguments.

    Args:
        quota: the live quota bookkeeping (`app_quota()`).
        worker_id: who is asking; the address comes from the registry, not the request.
        kind: "normal" (own task) or "ready" (a frame brought to another master).
        registered_workers: worker_id -> record with "ip".
        history: callable `worker_id -> bool` - has this key accepted work before.
        limits: the hourly windows for both paths and the Sybil pools.
        now: clock override for tests; defaults to the wall clock.
    """
    wid = str(worker_id)
    ip = str((registered_workers.get(wid) or {}).get("ip") or "")
    return quota.allow(wid, kind, trusted=bool(history(wid)), ip=ip,
                       limits=limits, now=now)


def refund_for(quota: QuotaState, worker_id: str, kind: str, *,
               registered_workers: dict, history, since: float,
               until: float) -> bool:
    """Undo one charged acceptance attempt (`QuotaState.refund` wired).

    The address and the Sybil history predicate are resolved the same way
    `allow_for` resolves them, so the refund touches exactly the windows the
    charge did: worker, IP, node total and, for a new key, the Sybil pools.
    """
    wid = str(worker_id)
    ip = str((registered_workers.get(wid) or {}).get("ip") or "")
    return quota.refund(wid, kind, trusted=bool(history(wid)), ip=ip,
                        since=since, until=until)


def reason_text(limits: Limits, trf, lang: str | None = None) -> str:
    """The operator-facing reason for a refused acceptance, from live limits."""
    return trf(
        "acceptance quota exhausted: {verify}/hour per worker "
        "(own tasks), {ready}/hour (foreign frames), {total}/hour per "
        "node, {ip}/hour per IP; for new keys - up to {new_ready}/hour "
        "and {new_total}/hour per node",
        verify=limits.verify_hour, ready=limits.ready_hour,
        total=limits.total_hour, ip=limits.per_ip_hour,
        new_ready=limits.new_ready, new_total=limits.new_total, lang=lang)


class Bound:
    """The live quota bookkeeping bound to this node (the entry point's wiring).

    One object instead of two one-line adapters in the entry point: the
    registry, the Sybil history predicate, the limits and the translator are
    the node's, the rules stay in `QuotaState.allow` / `reason_text`.
    """

    def __init__(self, quota: QuotaState, registered_workers: dict, history,
                 limits, trf) -> None:
        self.quota = quota
        self.registered_workers = registered_workers
        self.history = history
        self.limits = limits
        self.trf = trf

    def ok(self, worker_id: str, kind: str = "normal") -> bool:
        """Acceptance quota: worker (by path kind), IP and the whole node."""
        return allow_for(self.quota, worker_id, kind,
                         registered_workers=self.registered_workers,
                         history=self.history, limits=self.limits())

    def refund(self, worker_id: str, kind: str, since: float,
               until: float) -> bool:
        """Return the acceptance token charged for a local system failure."""
        return refund_for(self.quota, worker_id, kind,
                          registered_workers=self.registered_workers,
                          history=self.history, since=since, until=until)

    def reason_text(self, lang: str | None = None) -> str:
        """The text shown when `ok` refused the attempt."""
        return reason_text(self.limits(), self.trf, lang)
