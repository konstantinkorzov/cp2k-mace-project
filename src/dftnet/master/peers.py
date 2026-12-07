"""Peer liveness: who answered recently and who has to be considered dead.

The thresholds (alive window, failures before dead) are node policy and are
passed on every call; this module only keeps the observations.
"""

import threading
import time


class PeerLiveness:
    """address -> {"last_ok", "fails"}; the live object the master and tests read."""

    def __init__(self) -> None:
        self.state: dict[str, dict] = {}
        self.lock = threading.Lock()

    def clear(self) -> None:
        """Forget every observation (tests and diagnostics)."""
        with self.lock:
            self.state.clear()

    def _record(self, url: str) -> dict:
        return self.state.setdefault(str(url), {"last_ok": 0.0, "fails": 0})

    def mark_ok(self, url: str) -> None:
        """The peer answered: fresh timestamp, failure count reset."""
        with self.lock:
            rec = self._record(url)
            rec["last_ok"] = time.time()
            rec["fails"] = 0

    def mark_fail(self, url: str) -> None:
        """The peer did not answer: one more failure against it."""
        with self.lock:
            rec = self._record(url)
            rec["fails"] = int(rec.get("fails") or 0) + 1

    def last_ok(self, url: str) -> float:
        """When the peer last answered (0 - never)."""
        with self.lock:
            return float((self.state.get(str(url)) or {}).get("last_ok") or 0.0)

    def fails(self, url: str) -> int:
        """How many answers in a row it failed to give."""
        with self.lock:
            return int((self.state.get(str(url)) or {}).get("fails") or 0)

    def is_alive(self, url: str, now: float, alive_sec: float,
                 dead_after: int) -> bool:
        """Recent answer and not too many failures in a row."""
        last = self.last_ok(url)
        if self.fails(url) >= int(dead_after):
            return False
        return bool(last) and (now - last) <= alive_sec

    def alive(self, urls, now: float, alive_sec: float,
              dead_after: int) -> list:
        """The addresses that are alive right now, order kept."""
        return [p for p in urls if self.is_alive(p, now, alive_sec, dead_after)]


_APP_PEERS = PeerLiveness()


def app_peers() -> PeerLiveness:
    """The single liveness table of this master."""
    return _APP_PEERS


def normalize(url: object) -> str:
    """One form of a peer address: scheme, no spaces, no trailing slash.

    The operator types the address the way it is written on paper - host:port
    ("192.168.1.10:8000") - not a full URL: http:// is added when the scheme is
    missing. An explicit scheme is kept (https peers stay https), only its case
    is normalised. IPv6 literals keep their brackets ("[::1]:8000"); a bare
    "::1" gets them.
    """
    s = str(url or "").strip()
    if not s:
        return ""
    if "://" not in s:
        if s.count(":") > 1 and not s.startswith("["):
            s = "[" + s + "]"
        s = "http://" + s
    scheme, sep, rest = s.partition("://")
    return scheme.lower() + sep + rest.rstrip("/")
