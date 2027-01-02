"""Which masters are alive, and how the worker learns about new ones.

Extracted from runner.py: plain HTTP pings and gossip. The worker has no
port, so it learns about other masters only by asking the ones it knows.
No CP2K and no task state live here.
"""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable
from urllib.parse import urlsplit

import requests

from ..core import log, netpolicy, quarantine
from ..transport import secure, selfinfo

PEER_REFRESH_SEC = 60    # how often to ping masters and refresh the list


class BackgroundRefresh:
    """Call `refresh()` every `every_sec` in a daemon thread.

    A CP2K template run blocks the worker's main loop for minutes; without
    this thread the worker never learns about masters found by gossip (or
    registrations on them) until the run is over. `close()` stops and joins
    the thread so no refresh or list reconfiguration races the submission
    that follows the run.
    """

    def __init__(self, refresh: Callable[[], None], every_sec: float,
                 logger) -> None:
        self._refresh = refresh
        self._every = max(0.05, float(every_sec))
        self._logger = logger
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="masters-refresh")
        self.runs = 0

    def start(self) -> "BackgroundRefresh":
        """Start the daemon thread (returns self)."""
        self._thread.start()
        return self

    def _loop(self) -> None:
        while not self._stop.wait(self._every):
            try:
                self._refresh()
                self.runs += 1
            except Exception as e:  # noqa: BLE001 - CP2K must keep running
                self._logger.warning(
                    f"Masters refresh during the run failed: "
                    f"{type(e).__name__}: {e}")

    def close(self) -> None:
        """Stop the thread and wait for an in-flight refresh to finish."""
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join()
MAX_MASTERS = 32         # how many master addresses the worker keeps
# Below this number of live masters the worker asks them for more
# (get_masters): the worker is a client without a port, it cannot learn
MIN_ALIVE_MASTERS = int(os.environ.get("WORKER_MIN_ALIVE_MASTERS") or 3)
MASTER_ALIVE_SEC = int(os.environ.get("WORKER_MASTER_ALIVE_SEC") or 180)
# After this many failed pings a master is quarantined. The quarantine grows
# exponentially (300, 600, 1200, 3600, 5200, 10400 s) and after the last
# round the address is removed from the master list completely. A success at
# any trial clears the counter (mirrors the master's peer quarantine).
MASTER_QUARANTINE_FAILS = int(
    os.environ.get("WORKER_MASTER_QUARANTINE_FAILS") or 3)
MASTER_QUARANTINE_SCHEDULE = quarantine.NO_RESPONSE_BACKOFF
# A master that answers and refuses THIS worker by policy (HTTP 403
# "Private worker policy") is not dead and is not a signature bug:
# wait this long before trying again, log once per transition.
POLICY_REFUSAL_SEC = max(60, int(
    os.environ.get("WORKER_POLICY_REFUSAL_SEC") or 3600))
# Kept for callers/tests that only need the first delay.
MASTER_QUARANTINE_SEC = MASTER_QUARANTINE_SCHEDULE[0]
GOSSIP_PER_MASTER = 8    # how many addresses to ask one master for


_MASTER_STATE: dict[str, dict] = {}
# Addresses removed after the last quarantine round: gossip must not bring
# them straight back into the list during this run.
_REMOVED: set[str] = set()
# The first refresh drops our own address from the list once; gossip additions
# are checked one by one.
_SELF_CHECKED = False


def _state(url: str) -> dict:
    """Per-master liveness/quarantine record (created on demand)."""
    st = _MASTER_STATE.setdefault(
        str(url), {"last_ok": 0.0, "fails": 0, "level": 0, "down_until": 0.0})
    st.setdefault("fails", 0)
    st.setdefault("level", 0)
    st.setdefault("down_until", 0.0)
    return st


def is_quarantined(url: str, now: float | None = None) -> bool:
    """Is this master in its post-failure quarantine window?"""
    now = time.time() if now is None else now
    st = _MASTER_STATE.get(str(url)) or {}
    return float(st.get("down_until") or 0.0) > now


def usable_masters(masters: list[str], now: float | None = None) -> list[str]:
    """The masters not currently quarantined (order is kept).

    An address removed after the last quarantine round is never usable again
    in this process, even if a stale copy of the list still holds it.
    """
    now = time.time() if now is None else now
    return [u for u in (masters or [])
            if not is_quarantined(u, now) and str(u) not in _REMOVED]


def note_success(url: str, logger=None, now: float | None = None) -> bool:
    """A contact with the master succeeded: clear fails, level and cooldown.

    Used by the ping refresh AND by a successful registration on the master,
    so any working path clears the ladder. Returns True when it was quarantined.
    """
    st = _state(url)
    was_level = int(st.get("level") or 0)
    st["last_ok"] = time.time() if now is None else now
    st["fails"] = 0
    st["level"] = 0
    st["down_until"] = 0.0
    _REMOVED.discard(str(url))
    if was_level and logger is not None:
        logger.info(
            f"Master {url} answers again after quarantine (level {was_level})")
    return bool(was_level)


def note_failure(url: str, logger=None, reason: str = "",
                 now: float | None = None) -> dict:
    """One failed contact (a ping or a registration): move up the ladder.

    The delay grows 300 -> 600 -> 1200 -> 3600 -> 5200 -> 10400 s and after
    the last round the address is removed from the list. Returns
    ``{"fails", "level", "wait", "quarantined", "removed", "changed"}``;
    ``changed`` is True only on a transition (entered a round, escalated or
    removed) - the caller stays quiet on the first failures below the
    threshold instead of printing an exception per cycle.
    """
    now = time.time() if now is None else now
    st = _state(url)
    st["fails"] = int(st.get("fails") or 0) + 1
    level = int(st.get("level") or 0)
    if level > 0:
        level += 1              # a failed trial after a quarantine
    elif st["fails"] >= MASTER_QUARANTINE_FAILS:
        level = 1
    out = {"fails": st["fails"], "level": level, "wait": None,
           "quarantined": False, "removed": False, "changed": False}
    if not level:
        return out
    wait = quarantine.backoff_for_level(level, MASTER_QUARANTINE_SCHEDULE)
    if wait is None:
        _MASTER_STATE.pop(url, None)
        _REMOVED.add(str(url))
        out.update(level=level, removed=True, changed=True)
        if logger is not None:
            logger.warning(
                f"Master {url} is removed from the server list after "
                f"{len(MASTER_QUARANTINE_SCHEDULE)} quarantine round(s)")
        return out
    st["level"] = level
    st["down_until"] = now + int(wait)
    out.update(level=level, wait=int(wait), quarantined=True, changed=True)
    if logger is not None:
        why = f" ({reason})" if reason else ""
        logger.warning(
            f"Master {url} is quarantined for {wait} s after "
            f"{st['fails']} failed attempt(s){why} "
            f"(level {level}/{len(MASTER_QUARANTINE_SCHEDULE)})")
    return out


def note_policy_refusal(url: str, logger=None,
                        reason: str = "worker policy refused",
                        now: float | None = None) -> dict:
    """The master answered but refuses this worker by policy (HTTP 403).

    Not a dead address: back off for POLICY_REFUSAL_SEC (1 h) and log
    once per transition. Unlike the no-response ladder this does not
    remove the address: the operator may open the policy, and a later
    registration success clears the cooldown.
    """
    now = time.time() if now is None else now
    st = _state(url)
    was = float(st.get("down_until") or 0.0) > now
    st["fails"] = int(st.get("fails") or 0) + 1
    st["level"] = max(1, int(st.get("level") or 0))
    st["down_until"] = now + POLICY_REFUSAL_SEC
    changed = not was
    if changed and logger is not None:
        logger.warning(
            f"Master {url}: {reason} - registration skipped for "
            f"{POLICY_REFUSAL_SEC} s")
    return {"fails": st["fails"], "level": st["level"],
            "wait": POLICY_REFUSAL_SEC, "quarantined": True,
            "removed": False, "changed": changed}


def _master_is_alive(url: str, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    if is_quarantined(url, now):
        return False
    st = _MASTER_STATE.get(str(url)) or {}
    last = float(st.get("last_ok") or 0.0)
    return bool(last) and (now - last) <= MASTER_ALIVE_SEC


def alive_masters(masters: list[str], limit: int = GOSSIP_PER_MASTER) -> list[str]:
    """Live masters (fresh first) - for the gossip field in a submission."""
    now = time.time()
    alive = [u for u in masters if _master_is_alive(u, now)]
    alive.sort(key=lambda u: -float(
        (_MASTER_STATE.get(u) or {}).get("last_ok") or 0.0))
    return alive[:limit]


def is_loopback_url(url: str) -> bool:
    """Is this the master on THIS machine? (127.0.0.1, localhost, [::1])"""
    try:
        host = (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1", "0.0.0.0")


def default_priority(masters: list[str]) -> str | None:
    """Which master is asked first when the worker was not given a pin.

    The worker usually runs next to a master, so the default is the one on this
    machine; an explicit `--priority-master` (the panel's paperclip) overrides it,
    and without a local master there is no preference at all.
    """
    return next((u for u in masters if is_loopback_url(u)), None)


def _hello_key(url: str, http) -> str | None:
    """Signed transport key of a master URL (None when it does not answer)."""
    if not netpolicy.fetch_allowed(url):
        return None
    try:
        r = http.get(url.rstrip("/") + "/secure/hello", timeout=5,
                     allow_redirects=False)
        payload = r.json() if r.status_code == 200 else {}
    except Exception as e:  # noqa: BLE001 - a dead address has no identity
        log.event(f"[Worker] hello of {url}: {e}", event="worker.hello_failed",
                  level="debug", peer=url)
        return None
    if not isinstance(payload, dict) or secure.verify_hello(payload) is not None:
        return None
    key = str(payload.get("x") or "").lower()
    return key or None


def _hello_keys(urls: list[str], http) -> list[str | None]:
    """Signed transport keys of several URLs, fetched concurrently."""
    if not urls:
        return []
    with ThreadPoolExecutor(max_workers=max(1, min(16, len(urls)))) as pool:
        return list(pool.map(lambda u: _hello_key(u, http), urls))


def _is_self(url: str, http) -> bool:
    """Does this address answer with OUR transport key?"""
    own = selfinfo.identity()
    if not own:
        return False
    key = _hello_key(url, http)
    return bool(key and key == own)


def dedupe_masters(masters: list[str], logger, http=None) -> list[str]:
    """Drop HTTP aliases of the SAME master (same signed transport key).

    A master reachable as http://127.0.0.1:8000 locally and as
    http://public-ip:8000 from the network is ONE process. Keeping both made
    the worker register twice, upload each state twice and hit the per-worker
    10 s state rate limit (429) on the alias while the first upload already
    succeeded. The first occurrence wins; a loopback alias replaces an earlier
    non-loopback one (local RPC is preferred on the same host).
    """
    http = requests if http is None else http
    urls = list(masters)
    if len(urls) < 2:
        return []
    # A quarantined (dead) master is not probed with /secure/hello: the whole
    # point of the ladder is to stop contacting it until its trial. Only the
    # non-quarantined addresses are compared by their signed key.
    now = time.time()
    probe = [u for u in urls
             if not is_quarantined(u, now) and str(u) not in _REMOVED]
    # Query the signed hello of every URL concurrently: a dead address costs
    # its 5 s timeout in parallel, not one after another (up to 32 * 5 s in
    # the old sequential loop; audit 2026-12-21, A-5).
    keys_by_url = dict(zip(probe, _hello_keys(probe, http))) if probe else {}
    kept: list[str] = []
    keys: dict[str, int] = {}
    dropped: list[str] = []
    for url in urls:
        key = keys_by_url.get(url)
        if key and key in keys:
            idx = keys[key]
            old = kept[idx]
            if not is_loopback_url(old) and is_loopback_url(url):
                kept[idx] = url
                dropped.append(old)
                logger.warning(f"Dropped duplicate master {old} "
                               f"(same node as {url})")
            else:
                dropped.append(url)
                logger.warning(f"Dropped duplicate master {url} "
                               f"(same node as {old})")
            continue
        if key:
            keys[key] = len(kept)
        kept.append(url)
    masters[:] = kept
    return dropped


def drop_self(masters: list[str], logger, http=None) -> list[str]:
    """Remove our own address from the master list (by identity, not spelling)."""
    http = requests if http is None else http
    own = selfinfo.identity()
    urls = list(masters)
    if not own or not urls:
        return []
    keys = _hello_keys(urls, http)
    dropped = [u for u, key in zip(urls, keys) if key and key == own]
    if dropped:
        masters[:] = [u for u in masters if u not in dropped]
        logger.warning("Dropped my own address from the master list: "
                       + ", ".join(dropped))
    return dropped


def refresh_masters(masters: list[str], logger, http=None) -> list[str]:
    """Pings masters, lifts live ones to the top and gets new ones via
    get_masters when too few are alive.

    The worker does not listen on a port: it can learn about other masters only
    by asking those it already knows.
    """
    global _SELF_CHECKED

    http = requests if http is None else http
    if not _SELF_CHECKED:
        # One sweep: the panel or MASTER_PEERS may have handed us our own name.
        _SELF_CHECKED = True
        drop_self(masters, logger, http)
    dedupe_masters(masters, logger, http)
    now = time.time()
    # Quarantined masters are not pinged at all: the cooldown is the time to
    # leave them alone. When it expires the next refresh gives a fresh trial.
    to_ping = []
    for url in masters:
        st = _state(url)
        if float(st.get("down_until") or 0.0) > now:
            continue
        if st.get("down_until"):
            # The cooldown is over: one trial ping. The level is kept, so a
            # failure escalates to the next (longer) quarantine round.
            st["down_until"] = 0.0
        to_ping.append(url)

    def ping(url):
        if not netpolicy.fetch_allowed(url):
            return url, False
        try:
            r = http.get(url.rstrip("/") + "/chain/height", timeout=5,
                         allow_redirects=False)
            ok = r.status_code == 200
        except Exception:  # noqa: BLE001
            ok = False
        return url, ok

    alive = []
    to_remove: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(to_ping)))) as ex:
        for url, ok in ex.map(ping, to_ping):
            if ok:
                note_success(url, logger, now)
                alive.append(url)
            else:
                res = note_failure(url, logger, reason="no answer", now=now)
                if res["removed"]:
                    to_remove.append(url)
    for url in to_remove:
        masters[:] = [m for m in masters if m != url]
    alive.sort(key=lambda u: -float(
        (_MASTER_STATE.get(u) or {}).get("last_ok") or 0.0))
    dead = [u for u in masters if u not in alive]
    ordered = alive + dead
    if ordered != masters:
        masters[:] = ordered
    added: list[str] = []
    if len(alive) < MIN_ALIVE_MASTERS:
        sources = alive or [u for u in masters
                            if not is_quarantined(u, now)
                            and u not in _REMOVED][:2]
        candidates: list[str] = []
        for src in sources:
            urls = []
            if not netpolicy.fetch_allowed(src):
                continue
            try:
                r = http.get(src.rstrip("/") + "/get_masters", timeout=5,
                             params={"limit": GOSSIP_PER_MASTER},
                             allow_redirects=False)
                if r.status_code == 200:
                    urls = list((r.json() or {}).get("masters") or [])
                else:
                    r = http.get(src.rstrip("/") + "/peers", timeout=5,
                                 allow_redirects=False)
                    urls = list((r.json() or {}).get("peers") or [])
            except Exception:  # noqa: BLE001
                continue
            for raw in urls:
                u = str(raw).strip().rstrip("/")
                if (not u or u in masters or u in added or u in candidates
                        or u in _REMOVED
                        or len(masters) + len(added) + len(candidates)
                        >= MAX_MASTERS):
                    continue
                if not netpolicy.fetch_allowed(u):
                    logger.warning(f"Rejected master address from gossip: {u!r}")
                    continue
                candidates.append(u)
        # Check all gossip candidates against our own key concurrently: a
        # sequential hello per candidate blocked one refresh for up to ~80 s
        # (audit 2026-12-21, A-3).
        if candidates:
            own = selfinfo.identity()
            keys = _hello_keys(candidates, http)
            for u, key in zip(candidates, keys):
                if own and key and key == own:
                    logger.info(f"Ignored gossip with my own address: {u}")
                    continue
                added.append(u)
    if added:
        masters.extend(added)
        dropped_dup = dedupe_masters(masters, logger, http)
        if dropped_dup:
            added = [u for u in added if u not in dropped_dup]
        if added:
            logger.info(f"Learned new masters: {', '.join(added)}")
    # Per-cycle "Masters did not answer" is not logged: a dead address is
    # reported once per quarantine level (or removal) above, not every cycle.
    return added


def discover_peers(masters: list[str], logger, http=None) -> list[str]:
    """
    Address exchange with masters (as in p2p): ask every known master for its
    peer list and add unknown addresses - to be able to switch when the main
    master is busy or unreachable.
    """
    http = requests if http is None else http
    added: list[str] = []
    for url in list(masters):
        if not netpolicy.fetch_allowed(url):
            logger.warning(f"Rejected master address from gossip: {url!r}")
            continue
        try:
            r = http.get(url.rstrip("/") + "/peers", timeout=5,
                         allow_redirects=False)
            if r.status_code != 200:
                # old master: the peer list was only in the admin API
                r = http.get(url.rstrip("/") + "/admin/peers", timeout=5,
                             allow_redirects=False)
            if r.status_code != 200:
                continue
            for peer in (r.json().get("peers") or []):
                u = str(peer).strip().rstrip("/")
                if (not u or u in masters or u in _REMOVED
                        or len(masters) >= MAX_MASTERS):
                    continue
                # The address came from a foreign node and the request is made by us:
                # non-http(s) schemes and link-local/metadata are rejected (audit 8, M4).
                if not netpolicy.fetch_allowed(u):
                    logger.warning(f"Rejected master address from gossip: {u!r}")
                    continue
                masters.append(u)
                added.append(u)
        except Exception:  # noqa: BLE001
            continue
    if added:
        logger.info(f"Learned new master addresses: {', '.join(added)}")
    return added


def _masters_list(base_url: str, extra: list[str] | None) -> list[str]:
    """Master list: WORKER_MASTERS + --master, otherwise the main one."""
    raw = []
    env = os.environ.get("WORKER_MASTERS", "")
    raw += [x.strip() for x in env.split(",") if x.strip()]
    raw += [x.strip() for x in (extra or []) if x.strip()]
    raw = [u.rstrip("/") for u in raw if u]
    if not raw:
        raw = [base_url.rstrip("/")]
    out = []
    for u in raw:
        if u not in out:
            out.append(u)
    return out
