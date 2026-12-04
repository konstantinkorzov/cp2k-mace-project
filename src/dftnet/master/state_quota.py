"""Byte quotas for state uploads (/submit-state): worker, IP and node.

Limits are derived from the largest state size (consensus.max_state_bytes(n)),
with the operator's floors passed on every call. The state lives in an object.
"""

import threading
import time

from ..protocol import consensus

WINDOW_SEC = 3600


def limits(n_atoms: int | None, floors: tuple) -> tuple[int, int, int, int]:
    """(worker, IP, node, incoming) per hour from the floors and max_state_bytes(n)."""
    floor_w, floor_ip, floor_all, floor_incoming = (int(x) for x in floors)
    if n_atoms is None or int(n_atoms) <= 0:
        return (floor_w, floor_ip, floor_all, floor_incoming)
    one = consensus.max_state_bytes(int(n_atoms))
    return (max(floor_w, 2 * one),          # one submission + one retry
            max(floor_ip, 4 * one),         # two workers from one IP
            max(floor_all, 8 * one),        # several submissions per hour
            max(floor_incoming, 3 * one))   # fresh + acceptance


class StateQuota:
    """Three sliding one-hour byte windows."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, list[tuple[float, int]]] = {}
        self._ip_hits: dict[str, list[tuple[float, int]]] = {}
        self._total: list[tuple[float, int]] = []

    # The same objects, for diagnostics and tests.
    @property
    def hits(self) -> dict[str, list[tuple[float, int]]]:
        """Per-worker windows of (time, bytes) pairs."""
        return self._hits

    @property
    def ip_hits(self) -> dict[str, list[tuple[float, int]]]:
        """Per-IP windows of (time, bytes) pairs."""
        return self._ip_hits

    @property
    def total(self) -> list[tuple[float, int]]:
        """Whole-node window of (time, bytes) pairs."""
        return self._total

    def _windows(self, wid: str, ip: str, now: float):
        hits = [(t, n) for t, n in self._hits.get(wid, [])
                if now - t < WINDOW_SEC]
        ip_hits = [(t, n) for t, n in self._ip_hits.get(ip, [])
                   if now - t < WINDOW_SEC] if ip else []
        total = [(t, n) for t, n in self._total if now - t < WINDOW_SEC]
        return hits, ip_hits, total

    def left(self, worker_id: str, ip: str | None,
             quotas) -> int:
        """Bytes this worker may still upload (minimum of the windows).

                The remainder limits the stream before it is written, so a
                chunked upload without Content-Length cannot fill the disk.
                """
        quota_w, quota_ip, quota_all = (int(x) for x in quotas)
        wid = str(worker_id)
        ip = str(ip or "")
        now = time.time()
        with self._lock:
            hits, ip_hits, total = self._windows(wid, ip, now)
        left_w = quota_w - sum(n for _t, n in hits)
        left_ip = quota_ip - sum(n for _t, n in ip_hits) if ip else left_w
        left_all = quota_all - sum(n for _t, n in total)
        return max(0, int(min(left_w, left_ip, left_all)))

    def refund(self, worker_id: str, size: int, ip: str | None = None) -> None:
        """Return an unused reservation to the windows (negative hit)."""
        size = int(size)
        if size <= 0:
            return
        now = time.time()
        wid = str(worker_id)
        ip = str(ip or "")
        with self._lock:
            self._hits.setdefault(wid, []).append((now, -size))
            if ip:
                self._ip_hits.setdefault(ip, []).append((now, -size))
            self._total.append((now, -size))

    def ok(self, worker_id: str, size: int, ip: str | None,
           quotas, dry_run: bool = False) -> bool:
        """Reserve size bytes in all three windows.

                dry_run only checks the windows: nothing is charged.
                """
        quota_w, quota_ip, quota_all = (int(x) for x in quotas)
        now = time.time()
        size = int(size)
        wid = str(worker_id)
        ip = str(ip or "")
        with self._lock:
            hits, ip_hits, total = self._windows(wid, ip, now)
            over = (sum(n for _t, n in hits) + size > quota_w
                    or (bool(ip) and sum(n for _t, n in ip_hits) + size > quota_ip)
                    or sum(n for _t, n in total) + size > quota_all)
            if over:
                self._hits[wid] = hits
                if ip:
                    self._ip_hits[ip] = ip_hits
                self._total[:] = total
                return False
            if dry_run:
                return True
            hits.append((now, size))
            total.append((now, size))
            if ip:
                ip_hits.append((now, size))
            self._hits[wid] = hits
            if ip:
                self._ip_hits[ip] = ip_hits
            self._total[:] = total
            # Do not accumulate expired windows.
            for k, v in list(self._hits.items()):
                if not v or now - max(t for t, _n in v) >= WINDOW_SEC:
                    self._hits.pop(k, None)
            for k, v in list(self._ip_hits.items()):
                if not v or now - max(t for t, _n in v) >= WINDOW_SEC:
                    self._ip_hits.pop(k, None)
            return True


_APP_STATE_QUOTA = StateQuota()


def app_state_quota() -> StateQuota:
    """The single byte-quota bookkeeping of this master."""
    return _APP_STATE_QUOTA


def check(quota: StateQuota, worker_id: str, size: int, *, ip: str | None = None,
          floors: tuple, n_atoms: int | None = None, dry_run: bool = False) -> bool:
    """Does an upload of `size` bytes fit the three windows right now?

    Floors and `max_state_bytes(n)` become the hourly windows here, so the entry
    point and the tests ask the same question with the same arithmetic.
    """
    return quota.ok(worker_id, size, ip, limits(n_atoms, floors)[:3],
                    dry_run=dry_run)


def left(quota: StateQuota, worker_id: str, *, ip: str | None = None,
         floors: tuple, n_atoms: int | None = None) -> int:
    """How many bytes may still be uploaded (minimum of the three windows)."""
    return quota.left(worker_id, ip, limits(n_atoms, floors)[:3])


def refund(quota: StateQuota, worker_id: str, size: int, *,
           ip: str | None = None) -> None:
    """Return an unused reservation to the windows."""
    quota.refund(worker_id, size, ip)

class NodeQuota:
    """The live byte windows bound to this node (the entry point's wiring).

    The entry point used to keep three one-line adapters for exactly these
    calls. It now builds one object; `floors` stays a callable, so a limit that
    changed through the admin API takes effect on the next question.
    """

    def __init__(self, quota: StateQuota, floors) -> None:
        self.quota = quota
        self.floors = floors

    def limits(self, n_atoms: int | None = None) -> tuple[int, int, int, int]:
        """(worker, IP, node, incoming) floors raised by max_state_bytes(n)."""
        return limits(n_atoms, self.floors())

    def left(self, worker_id: str, ip: str | None = None,
             n_atoms: int | None = None) -> int:
        """How many bytes may still be uploaded (minimum of the three windows)."""
        return left(self.quota, worker_id, ip=ip, floors=self.floors(),
                    n_atoms=n_atoms)

    def refund(self, worker_id: str, size: int, ip: str | None = None) -> None:
        """Return an unused quota reservation."""
        refund(self.quota, worker_id, size, ip=ip)

    def ok(self, worker_id: str, size: int, ip: str | None = None,
           dry_run: bool = False, n_atoms: int | None = None) -> bool:
        """Three hourly windows: worker, IP and the whole node."""
        return check(self.quota, worker_id, size, ip=ip, floors=self.floors(),
                     n_atoms=n_atoms, dry_run=dry_run)
