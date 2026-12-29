"""The periodic part of the peer work: liveness, address gossip, catch-up.

The entry point keeps only the wiring: who the peers are (the config), how to
talk to them (the encrypted client), how to sync ONE peer
(`sync.sync_from_peer`) and how to quarantine a bad one. Everything that runs in
the background - pings, address exchange, the single catch-up thread - lives
here, so a test exercises the same code the master runs and `main.py` keeps no
one-line adapters.

Money and blocks are not touched here: a candidate or a new address is only an
address, and nothing is written to the chain by this module.
"""

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from ..core import durable, log, netpolicy, quarantine
from ..transport import seen, selfinfo
from . import gossip, peer_http
from . import peers as peer_liveness
from .peer_budget import app_bad_peers

MAX_PEERS = 64                 # how many peer addresses the master keeps
MAX_GOSSIP_ADD = 8             # how many new ones are accepted per gossip cycle
# Candidates are limited too: otherwise a peer hands out 1000 URLs and each
# gets an outgoing HTTP check (blind SSRF + minutes of busy) - audit 12, M-03.
MAX_GOSSIP_CANDIDATES = 8
# How many addresses that CONTACTED us are checked per gossip cycle. The rest
# wait: a stranger must not turn one cycle into a port scan.
MAX_SEEN_PROBES = 3
# A wake-up from a new contact runs gossip earlier, but not more often than
# this: otherwise a request flood turns into a probe flood.
GOSSIP_MIN_INTERVAL = 10.0
PEER_GOSSIP_INTERVAL = 120     # how often to exchange addresses with peers
# Peer liveness: ping once a minute; alive if it answered in the last 3 minutes.
# Dead ones sink down the list, recent responders rise.
PEER_PING_INTERVAL = int(os.environ.get("MASTER_PEER_PING_INTERVAL") or 60)
PEER_ALIVE_SEC = int(os.environ.get("MASTER_PEER_ALIVE_SEC") or 180)
PEER_DEAD_AFTER = int(os.environ.get("MASTER_PEER_DEAD_AFTER") or 3)
PEER_MIN_ALIVE = int(os.environ.get("MASTER_PEER_MIN_ALIVE") or 3)
# A dead peer is quarantined with the growing backoff; it is removed only
# after PEER_DOWN_REMOVE_SEC (two days) of continuous silence. One answer
# clears both the counter and the downtime timer.
PEER_QUARANTINE_SCHEDULE = quarantine.NO_RESPONSE_BACKOFF
PEER_DOWN_REMOVE_SEC = quarantine.REMOVE_AFTER_SEC
DOWN_FILE = "peer_downtime.json"
# Shared with the worker master list: the same error texts count as "no answer".
_NO_RESPONSE_MARKERS = quarantine.NO_RESPONSE_MARKERS
# How many master addresses are accepted from a worker submission and how often
# (a cap is needed: otherwise a result submission becomes an SSRF probe channel).
WORKER_GOSSIP_MAX = 8
WORKER_GOSSIP_PER_HOUR = 60
# /chain/announce without auth: every request used to start its own sync thread,
# and 300 requests per second gave 301 threads with sockets to a black hole.
ANNOUNCE_MIN_INTERVAL = 3.0
PEER_HEIGHTS_TIMEOUT = 2.0     # peer height poll: short and parallel


class PeerLoop:
    """Liveness, gossip and the single catch-up thread for one master.

    The callbacks are the node's: `sync_one(peer) -> dict` is the entry point's
    wiring for `sync.sync_from_peer`, `bad_peer(peer, why)` quarantines a peer
    that lied, and `persist_peers(list)` writes peers.json for the panel and the
    CLI. Defaults of the object keep the process-wide liveness and bad-peer
    books, so the master and the tests see one history.
    """

    def __init__(self, cfg: dict, *, client: Callable[[], Any],
                 secure: Any, sync_one: Callable[[str], dict],
                 bad_peer: Callable[[str, str], None],
                 persist_peers: Callable[[list[str]], None],
                 liveness: Any = None, bad_peers: Any = None,
                 local_height: Callable[[], int] | None = None,
                 wake_push: Callable[[], None] | None = None,
                 pull_tx: Callable[[], None] | None = None,
                 trusted_claims: Callable[[], None] | None = None,
                 forget_peer: Callable[[str], None] | None = None,
                 downtime_file: str | None = None) -> None:
        self.cfg = cfg
        self.client = client
        self.secure = secure
        self.sync_one = sync_one
        self.bad_peer = bad_peer
        self.persist_peers = persist_peers
        self.liveness = liveness if liveness is not None else peer_liveness.app_peers()
        self.bad_peers = bad_peers if bad_peers is not None else app_bad_peers()
        # The ping is also a height probe: local_height() tells whether a peer
        # is behind (push) or ahead (pull). Both callbacks are optional so a
        # liveness-only test can build the loop without a chain.
        self.local_height = local_height
        self.wake_push = wake_push
        # Mempool pull (dftnet.master.tx_pull): ping -> "what do you hold that
        # we do not?" Optional, so a liveness-only test needs no mempool.
        self.pull_tx = pull_tx
        # Trusted-master CP2K claims for blocks we already hold: the claim is
        # only served with the block bytes, so a block accepted from another
        # peer never showed it. Optional, like the other background hooks.
        self.trusted_claims = trusted_claims
        # Called after a peer is dropped for two days of silence: removes the
        # address from the other saved lists (config overlay, trust, candidates).
        self.forget_peer = forget_peer
        self._downtime_path = downtime_file
        if self._downtime_path is None and self.cfg.get("results_root"):
            self._downtime_path = os.path.join(
                str(self.cfg["results_root"]), DOWN_FILE)
        # Our own address may arrive from gossip in any form; the identity of
        # the peer (its signed hello) settles it. One sweep, then it is gone.
        self._self_checked = False
        # Last heights seen by ping_peers: get-task uses them to avoid handing
        # out work for a head that is about to be replaced by a sync block.
        self._peer_heights: dict[str, int | None] = {}
        # norm URL -> {"version", "protocol", "seen"} from the last ping.
        self._peer_versions: dict[str, dict] = {}
        self._last_local_height: int | None = None
        self._gossip_lock = threading.Lock()
        self._worker_gossip_hits: list[float] = []
        self._announce_lock = threading.Lock()
        self._announce_last = 0.0
        self.sync_active = threading.Event()
        # Dead-peer quarantine: normalized peer -> quarantine level, and a
        # tombstone set so gossip cannot re-add a removed address at once.
        self._dead_levels: dict[str, int] = {}
        self._dead_fails: dict[str, int] = {}
        self._removed_peers: set[str] = set()

    # ---------------- liveness ----------------
    def _levels(self) -> dict[str, int]:
        levels = getattr(self, "_dead_levels", None)
        if levels is None:
            levels = {}
            self._dead_levels = levels
        return levels

    def _fails_map(self) -> dict[str, int]:
        fails = getattr(self, "_dead_fails", None)
        if fails is None:
            fails = {}
            self._dead_fails = fails
        return fails

    def _removed(self) -> set[str]:
        removed = getattr(self, "_removed_peers", None)
        if removed is None:
            removed = set()
            self._removed_peers = removed
        return removed

    @staticmethod
    def _is_no_response(message) -> bool:
        return quarantine.is_no_response(message)

    def _down(self) -> dict[str, float]:
        """First failure time per peer (persisted across restarts)."""
        down = getattr(self, "_down_since", None)
        if down is None:
            down = {}
            path = getattr(self, "_downtime_path", None)
            if path:
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                    if isinstance(raw, dict):
                        for key, value in raw.items():
                            try:
                                down[peer_liveness.normalize(str(key))] = float(value)
                            except (TypeError, ValueError):
                                continue
                except (OSError, ValueError):
                    pass
            self._down_since = down
        return down

    def _save_down(self) -> None:
        path = getattr(self, "_downtime_path", None)
        if not path:
            return
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._down(), f, ensure_ascii=False, indent=2)
            durable.atomic_replace(tmp, path)
        except OSError:
            pass

    def _note_down(self, norm: str, now: float) -> float:
        """Remember when a peer was first seen failing; return that time."""
        down = self._down()
        first = down.get(norm)
        if first is None:
            first = float(now)
            down[norm] = first
            self._save_down()
        return float(first)

    def _clear_down(self, norm: str) -> None:
        down = self._down()
        if down.pop(norm, None) is not None:
            self._save_down()

    def quarantine_no_response(self, peer: str, why: str = "",
                               now: float | None = None) -> bool:
        """Quarantine a peer that did not answer; True when it is removed.

        The address is kept for two days: the backoff grows and is capped at
        the last step until PEER_DOWN_REMOVE_SEC has passed since the first
        failure (persisted in results/peer_downtime.json across restarts).
        Only then is it removed from cfg['peers'], peers.json and the other
        saved address lists through forget_peer.
        """
        now = time.time() if now is None else now
        norm = peer_liveness.normalize(str(peer))
        levels = self._levels()
        first = self._note_down(norm, now)
        elapsed = float(now) - float(first)
        level = int(levels.get(norm, 0)) + 1
        from urllib.parse import urlsplit as _urlsplit
        try:
            _h = (_urlsplit(norm).hostname or "").lower()
        except ValueError:
            _h = ""
        _loopback = (_h == "localhost" or _h in ("::1", "0.0.0.0")
                     or _h.startswith("127.") or _h.startswith("::ffff:127."))
        if elapsed >= float(PEER_DOWN_REMOVE_SEC) and not _loopback:
            levels.pop(norm, None)
            self._fails_map().pop(norm, None)
            self._removed().add(norm)
            self._clear_down(norm)
            peers = list(self.cfg.get("peers") or [])
            kept = [p for p in peers
                    if peer_liveness.normalize(str(p)) != norm]
            if kept != peers:
                self.cfg["peers"] = kept
                persist = getattr(self, "persist_peers", None)
                if callable(persist):
                    try:
                        persist(kept)
                    except Exception as e:  # noqa: BLE001
                        log.event(f"[Peer] ! peers.json after removal: {e}",
                                  event="peer.persist_failed", level="warn")
            forget = getattr(self, "forget_peer", None)
            if callable(forget):
                try:
                    forget(norm)
                except Exception as e:  # noqa: BLE001
                    log.event(f"[Peer] {norm}: settings cleanup: {e}",
                              event="peer.cleanup_failed", level="warn")
            try:
                self.bad_peers.pop(norm, None)
            except (AttributeError, TypeError) as e:
                log.event(f"[Peer] {norm}: bad-peer cleanup: {e}",
                          event="peer.quarantine_cleanup", level="debug")
            log.event(
                f"[Peer] {norm}: did not answer ({str(why or 'no answer')[:120]}) "
                f"for {int(elapsed // 3600)} h - removed from the peer list and settings",
                event="peer.removed", level="warn", peer=norm)
            return True
        wait = quarantine.backoff_for_level(level, PEER_QUARANTINE_SCHEDULE)
        if wait is None:
            # The ladder ran out before the two days: stay quarantined in its
            # last step, but not past the removal moment.
            last = int(PEER_QUARANTINE_SCHEDULE[-1]) if PEER_QUARANTINE_SCHEDULE else 10400
            remaining = max(60, int(PEER_DOWN_REMOVE_SEC - elapsed))
            wait = min(last, remaining)
            level = max(1, len(PEER_QUARANTINE_SCHEDULE))
        levels[norm] = level
        try:
            self.bad_peers.mark(norm, wait)
        except TypeError:
            self.bad_peers.mark(norm, float(wait))
        log.event(
            f"[Peer] {norm}: did not answer ({str(why or 'no answer')[:120]}) "
            f"- quarantine {wait} s (level {level}/{len(PEER_QUARANTINE_SCHEDULE)}"
            f", down {int(elapsed // 3600)} h)",
            event="peer.quarantined", level="warn", peer=norm)
        return False

    def mark_ok(self, url: str) -> None:
        """A peer answered: remember the time and move it up the list."""
        norm = peer_liveness.normalize(str(url))
        self.liveness.mark_ok(norm)
        self._fails_map().pop(norm, None)
        self._removed().discard(norm)
        self._clear_down(norm)
        if self._levels().pop(norm, None):
            log.event(f"[Peer] {norm}: answers again - quarantine cleared",
                      event="peer.recovered", level="info", peer=norm)

    def mark_fail(self, url: str) -> None:
        """A peer did not answer (it is not quarantined: pings are cheap)."""
        self.liveness.mark_fail(peer_liveness.normalize(str(url)))

    def is_alive(self, url: str, now: float | None = None) -> bool:
        """Did this peer answer within PEER_ALIVE_SEC? (answered, not "is honest")."""
        now = time.time() if now is None else now
        return self.liveness.is_alive(peer_liveness.normalize(str(url)), now,
                                      PEER_ALIVE_SEC, PEER_DEAD_AFTER)

    def alive_peers(self, now: float | None = None) -> list[str]:
        """Configured peers that answered recently, in the list order."""
        now = time.time() if now is None else now
        return self.liveness.alive(self.cfg.get("peers") or [], now,
                                   PEER_ALIVE_SEC, PEER_DEAD_AFTER)

    def order_peers(self) -> None:
        """Live first (freshest first), dead last; and into peers.json."""
        now = time.time()
        peers = list(self.cfg.get("peers") or [])
        if not peers:
            return

        def _rank(url):
            alive = self.is_alive(url, now)
            return (0 if alive else 1,
                    -self.liveness.last_ok(peer_liveness.normalize(url)))

        ordered = sorted(peers, key=_rank)
        if ordered != peers:
            self.cfg["peers"] = ordered
            try:
                self.persist_peers(ordered)
            except Exception:  # noqa: BLE001
                pass

    def _local_height(self) -> int | None:
        if self.local_height is None:
            return None
        try:
            return int(self.local_height())
        except Exception:  # noqa: BLE001
            return None

    def is_behind(self) -> bool:
        """Does the last ping show a peer with more blocks than we have?"""
        local = self._local_height()
        if local is None:
            return False
        return any(h is not None and int(h) > local
                   for h in self._peer_heights.values())

    def last_peer_heights(self) -> dict[str, int | None]:
        """Heights from the last ping (a copy; monitoring does no I/O)."""
        return dict(self._peer_heights)

    def last_peer_versions(self) -> dict[str, dict]:
        """Software versions the peers reported in their last ping answers."""
        return {k: dict(v) for k, v in self._peer_versions.items()}

    def drop_self_peers(self) -> list[str]:
        """Remove peers that answer as THIS node (our own address from gossip).

        An address is only a name: a peer may hand ours back as a public IP, a
        LAN name or a loopback URL, with or without a trailing slash. The signed
        `/secure/hello` carries the transport key, which is unique to the node -
        one probe per configured peer settles it whatever the spelling is.
        """
        peers = list(self.cfg.get("peers") or [])
        if not peers:
            return []
        # The identity is learnt from the transport client, so build it first:
        # without it there is nothing to compare against and the sweep is a no-op.
        client = self.client()
        if selfinfo.identity() is None:
            return []

        def _one(url):
            return url, peer_http.is_self(url, client=client,
                                          secure=self.secure)

        with ThreadPoolExecutor(max_workers=max(1, min(8, len(peers)))) as ex:
            dropped = [u for u, mine in ex.map(_one, peers) if mine]
        if not dropped:
            return []
        self.cfg["peers"] = [u for u in peers if u not in dropped]
        try:
            self.persist_peers(self.cfg["peers"])
        except Exception as e:  # noqa: BLE001 - peers.json is a cache
            log.event(f"[Peer] ! peers.json after dropping self: {e}",
                      event="peer.persist_failed", level="warn")
        log.event(f"[Peer] dropped my own address(es) from the peer list: "
                  f"{', '.join(dropped)}", event="peer.self_address_dropped",
                  level="info", count=len(dropped))
        return dropped

    def ping_peers(self) -> dict:
        """Pings known masters in parallel, reorders them and compares heights.

        The ping response IS the peer's chain height. A peer behind is woken for
        push; a peer ahead starts the regular pull catch-up. This is what makes
        a newly found block reach a server without waiting for another wake.
        A ping is also the moment to ask what the peer holds in its mempool: a
        master behind NAT never receives a tx push, so pull is its only way to
        learn the transaction (see dftnet.master.tx_pull).
        """
        if not self._self_checked:
            self._self_checked = True
            self.drop_self_peers()
        now = time.time()
        peers = [p for p in (self.cfg.get("peers") or [])
                 if not self.bad_peers.bad(peer_liveness.normalize(p), now)]
        if not peers:
            return {"alive": 0, "total": 0, "local_height": self._local_height()}
        local = self._local_height()

        def _one(peer):
            try:
                # Send our height too: it costs nothing and the other side can
                # use it just as we use the height in the response.
                params = {"element": self.cfg["element"]}
                if local is not None:
                    params["height"] = local
                r = peer_http.get(f"{peer}/chain/height", timeout=5,
                                  params=params, client=self.client())
                if r.status_code == 200:
                    info = r.json() or {}
                    if info.get("element") == self.cfg["element"]:
                        try:
                            height = int(info.get("height", 0))
                        except (TypeError, ValueError):
                            height = None
                        return peer, True, height, info
            except Exception:  # noqa: BLE001
                pass
            return peer, False, None, None

        ok = ahead = behind = 0
        heights: dict[str, int | None] = {}
        with ThreadPoolExecutor(max_workers=min(8, len(peers))) as ex:
            for peer, alive, height, info in ex.map(_one, peers):
                if alive:
                    self.mark_ok(peer)
                    ok += 1
                    norm = peer_liveness.normalize(peer)
                    heights[norm] = height
                    if isinstance(info, dict):
                        seen_version = str(info.get("version") or "")
                        seen_protocol = str(info.get("protocol") or "")
                        prev = self._peer_versions.get(norm) or {}
                        if seen_version or seen_protocol:
                            if (seen_version
                                    and seen_version != prev.get("version")
                                    ) or (seen_protocol
                                          and seen_protocol
                                          != prev.get("protocol")):
                                log.event(
                                    f"[Peer] {peer}: software "
                                    f"{seen_version or '?'} "
                                    f"(protocol {seen_protocol or '?'})",
                                    event="peer.version", level="info",
                                    peer=peer, version=seen_version,
                                    protocol=seen_protocol)
                            self._peer_versions[norm] = {
                                "version": seen_version,
                                "protocol": seen_protocol,
                                "seen": now,
                            }
                    if local is not None and height is not None:
                        if height > local:
                            ahead += 1
                        elif height < local:
                            behind += 1
                else:
                    self.mark_fail(peer)
                    norm = peer_liveness.normalize(peer)
                    self._note_down(norm, now)
                    fails = self._fails_map().get(norm, 0) + 1
                    self._fails_map()[norm] = fails
                    level = int(self._levels().get(norm, 0))
                    if level > 0 or fails >= PEER_DEAD_AFTER:
                        self.quarantine_no_response(peer, "no answer", now)
        self._peer_heights = heights
        self._last_local_height = local
        self.order_peers()
        if ok and self.pull_tx is not None:
            # In the background: the ping loop must not wait for a peer's
            # mempool listing or a body download.
            try:
                self.pull_tx()
            except Exception as e:  # noqa: BLE001
                log.event(f"[Peer] tx pull: {e}", event="peer.pull_error",
                          level="warn")
        if ok and self.trusted_claims is not None:
            # In the background too: header checks must not delay the ping.
            try:
                self.trusted_claims()
            except Exception as e:  # noqa: BLE001
                log.event(f"[Peer] trusted claims: {e}",
                          event="trusted.claims_error", level="warn")
        if ahead:
            # A peer is ahead: the existing single-flight catch-up pulls it.
            self.start_sync("peer-height")
        if behind and self.wake_push is not None:
            # We are ahead: push the missing blocks now, not on the next block.
            try:
                self.wake_push()
            except Exception as e:  # noqa: BLE001
                log.event(f"[Peer] push wake: {e}", event="peer.push_wake",
                          level="warn")
        return {"alive": ok, "total": len(peers), "local_height": local,
                "ahead": ahead, "behind": behind}

    def ping_loop(self, interval: int = PEER_PING_INTERVAL) -> None:
        """Background: ping the peers and keep the liveness history fresh."""
        while True:
            try:
                res = self.ping_peers()
                h = res.get("local_height")
                log.event(
                    f"[Peer] ping: alive {res['alive']}/{res['total']}, "
                    f"height {h if h is not None else '-'}, "
                    f"ahead {res.get('ahead', 0)}, behind {res.get('behind', 0)}",
                    event="peer.ping", level="info")
            except Exception as e:  # noqa: BLE001
                log.event(f"[Peer] ping error: {e}", event="peer.ping_error",
                          level="warn")
            # First ping immediately (a master that starts behind must know it
            # before handing out a long task), then once per interval.
            time.sleep(interval)

    # ---------------- gossip ----------------
    def absorb_worker_masters(self, urls, worker_id: str) -> None:
        """A worker submission may bring master addresses (a worker is a client).

        They are not checked here: a request to a foreign address is an SSRF
        probe, and doing it on every /submit-result is not acceptable. We keep
        them as candidates, and the gossip loop checks them with a signed
        /secure/hello no more than once per cycle.
        """
        if not urls or not isinstance(urls, (list, tuple)):
            return
        now = time.time()
        with self._gossip_lock:
            self._worker_gossip_hits[:] = [t for t in self._worker_gossip_hits
                                           if now - t < 3600]
            if len(self._worker_gossip_hits) >= WORKER_GOSSIP_PER_HOUR:
                return
        known = {peer_liveness.normalize(p) for p in (self.cfg.get("peers") or [])}
        add: list[str] = []
        for raw in list(urls)[:WORKER_GOSSIP_MAX]:
            if not isinstance(raw, str):
                continue
            url = peer_liveness.normalize(raw)
            if not url or url in known or url in add or url in self._removed():
                continue
            if not netpolicy.url_allowed(url):
                continue
            add.append(url)
        if not add:
            return
        self.persist_candidates(add)
        with self._gossip_lock:
            self._worker_gossip_hits.extend([now] * len(add))
        log.event(f"[Peer] worker {worker_id}: master candidates {', '.join(add)}",
                  event="worker.candidates", level="info")

    def learn_seen(self, limit: int = MAX_SEEN_PROBES) -> list[str]:
        """Ping the masters that contacted us and add the live ones.

        A caller's TCP address is real, but its source port is ephemeral: the
        listening port comes in `X-Master-Port` and is only a hint. Nothing is
        dialled when the request arrives - this runs in the gossip cycle, after
        `netpolicy` and a signed `/secure/hello`, the same gate a worker-provided
        candidate passes. A stranger can only offer its own address.
        """
        if self.secure is None:
            return []                  # cannot verify a signed hello without it
        mine = selfinfo.port()
        known = {peer_liveness.normalize(p)
                 for p in (self.cfg.get("peers") or [])}
        added: list[str] = []
        for host, port in seen.drain(limit):
            if (mine is not None and int(port) == mine
                    and host in ("127.0.0.1", "::1", "localhost")):
                continue               # our own loopback address
            url = seen.url_of(host, port)
            if url in known or not netpolicy.url_allowed(url):
                continue
            if peer_liveness.normalize(url) in self._removed():
                continue
            if self.bad_peers.bad(peer_liveness.normalize(url)):
                continue
            if len(known) + len(added) >= MAX_PEERS:
                break
            if not peer_http.is_master(url, client=self.client(),
                                       secure=self.secure):
                continue
            # It is a master with a valid node signature; the element decides
            # whether it is our network (another element is a good master, just
            # not our chain).
            try:
                r = peer_http.get(f"{url}/chain/height", timeout=3,
                                  params={"element": self.cfg["element"]},
                                  client=self.client())
                info = (r.json() or {}) if r.status_code == 200 else {}
            except Exception as e:  # noqa: BLE001 - a probe, not a verdict
                # A candidate that answered the signed hello but not the height
                # is not added (and is retried at most MAX_TRIES times).
                log.event(f"[Peer] {url}: height probe failed: {e}",
                          event="peer.learned_probe_failed", level="info")
                continue
            if str(info.get("element") or "") != str(self.cfg.get("element")):
                continue
            added.append(url)
            known.add(url)
            self.mark_ok(url)
        if added:
            peers = list(self.cfg.get("peers") or [])
            peers.extend(u for u in added if u not in peers)
            self.cfg["peers"] = peers[:MAX_PEERS]
            self.persist_peers(self.cfg["peers"])
            log.event(f"[Peer] learned masters that contacted us: "
                      f"{', '.join(added)}",
                      event="peer.learned_contact", level="info")
        return added

    def promote_candidates(self, limit: int = MAX_GOSSIP_CANDIDATES) -> list[str]:
        """Checks candidates (from workers/previous gossip) and adds the live ones."""
        urls = gossip.load(self.cfg["results_root"])
        known = {peer_liveness.normalize(p) for p in (self.cfg.get("peers") or [])}
        added: list[str] = []
        remaining: list[str] = []
        for url in urls:
            normalized = peer_liveness.normalize(url)
            if not normalized or normalized in known:
                continue
            if len(added) >= limit or len(known) + len(added) >= MAX_PEERS:
                remaining.append(url)
                continue
            if not netpolicy.url_allowed(normalized):
                continue
            if peer_http.is_master(normalized, client=self.client(),
                                   secure=self.secure):
                added.append(normalized)
                known.add(normalized)
                self.mark_ok(normalized)
            # not confirmed - forget it: if it is alive, it will be sent again
        gossip.save(self.cfg["results_root"], remaining)
        return added

    def ask_get_masters(self, sources: list[str]) -> list[str]:
        """get_masters from masters; /peers is a fallback for older versions."""
        out: list[str] = []
        for peer in sources:
            urls = []
            try:
                r = peer_http.get(f"{peer}/get_masters", timeout=5,
                                  params={"element": self.cfg["element"],
                                          "limit": MAX_GOSSIP_ADD},
                                  client=self.client())
                body = (r.json() or {}) if r.status_code == 200 else {}
                if "masters" in body:
                    urls = list(body.get("masters") or [])
                else:
                    # an old master without get_masters - ask /peers
                    r = peer_http.get(f"{peer}/peers", timeout=5,
                                      client=self.client())
                    urls = list((r.json() or {}).get("peers") or [])
            except Exception:  # noqa: BLE001
                continue
            for raw in urls[:MAX_PEERS * 2]:
                normalized = peer_liveness.normalize(str(raw))
                if not normalized or normalized in out:
                    continue
                if not netpolicy.url_allowed(normalized):
                    continue
                out.append(normalized)
                if len(out) >= MAX_GOSSIP_CANDIDATES * 2:
                    return out
        return out

    def persist_candidates(self, urls: list[str]) -> None:
        """Candidates (addresses not confirmed as masters), accumulated and capped.

        The list comes from strangers, so the cap lives in `gossip`: merged,
        deduplicated, at most MAX_CANDIDATES addresses of a sane length.
        """
        gossip.persist(self.cfg["results_root"], urls)

    def gossip_peers(self) -> list[str]:
        """Address exchange: candidates + get_masters when too few are alive.

        An address comes from a foreign node, so there are two checks:
        netpolicy and a signed /secure/hello (it really is our master, not an
        arbitrary internal service). Unconfirmed ones are discarded.
        """
        now = time.time()
        # First the masters that contacted US (their address is real, the port
        # is their hint); they are verified exactly like a candidate below.
        added = self.learn_seen()
        known = [p.rstrip("/") for p in (self.cfg.get("peers") or [])
                 if not self.bad_peers.bad(peer_liveness.normalize(p), now)
                 and peer_liveness.normalize(p) not in self._removed()]
        if len(added) < MAX_GOSSIP_ADD:
            for url in self.promote_candidates(
                    limit=MAX_GOSSIP_ADD - len(added)):
                if url not in added and peer_liveness.normalize(url) not in self._removed():
                    added.append(url)
        candidates: list[str] = []
        alive = [p for p in known if self.is_alive(p, now)]
        if len(alive) < PEER_MIN_ALIVE:
            # Few alive - broadcast a request for the list to the known peers.
            sources = alive or known[:MAX_GOSSIP_CANDIDATES]
            for url in self.ask_get_masters(sources):
                if (len(added) >= MAX_GOSSIP_ADD
                        or len(known) + len(added) >= MAX_PEERS):
                    break
                if url in known or url in added or url in candidates:
                    continue
                if peer_http.is_master(url, client=self.client(),
                                       secure=self.secure):
                    added.append(url)
                    self.mark_ok(url)
                elif len(candidates) < MAX_GOSSIP_CANDIDATES:
                    # Not confirmed by signature - keep as a candidate, not
                    # active: it may be a master that is currently unreachable.
                    candidates.append(url)
        fresh = [u for u in added
                 if u not in (self.cfg.get("peers") or [])
                 and peer_liveness.normalize(u) not in self._removed()]
        if fresh:
            self.cfg["peers"] = list(self.cfg.get("peers") or []) + fresh
            self.persist_peers(self.cfg["peers"])
            log.event(f"[Peer] learned new master addresses: {', '.join(fresh)}",
                      event="peer.learned", level="info")
        if candidates:
            self.persist_candidates(candidates)
        self.order_peers()
        return added

    def gossip_loop(self, interval: int = PEER_GOSSIP_INTERVAL) -> None:
        """Background: address exchange + catch-up, even if an announce was lost.

        A new contact wakes the loop early (a master that just reached us should
        appear in the panel and the peer list without waiting two minutes), but
        no more often than GOSSIP_MIN_INTERVAL: a request flood must not become
        a probe flood.
        """
        last = 0.0
        while True:
            seen.wake().wait(interval)
            seen.take_wake()
            now = time.time()
            if now - last < GOSSIP_MIN_INTERVAL:
                time.sleep(GOSSIP_MIN_INTERVAL - (now - last))
            last = time.time()
            try:
                self.gossip_peers()
                if self.cfg.get("peers"):
                    self.start_sync("gossip")
            except Exception as e:  # noqa: BLE001
                log.event(f"[Peer] gossip error: {e}", event="peer.gossip_error",
                          level="warn")

    # ---------------- catch-up ----------------
    def sync_all_peers(self) -> list[dict]:
        """Sync with all peers, with a negative cache.

        A dead address in peers.json used to be polled every cycle: 9 timeouts
        of 10 s and 9 log lines - 17 MB/day on an idle node (audit-14, M-01).
        """
        out = []
        now = time.time()
        for peer in list(self.cfg.get("peers") or []):
            if self.bad_peers.bad(peer, now):
                continue
            if peer_liveness.normalize(peer) in self._removed():
                continue
            try:
                res = self.sync_one(peer)
            except Exception as e:  # noqa: BLE001 - one peer must not stop the round
                res = {"ok": False, "accepted": 0,
                       "errors": [f"sync: {peer_http.short_error(e)}"]}
            if not isinstance(res, dict):
                res = {"ok": False, "accepted": 0,
                       "errors": ["sync: the peer pass returned no verdict"]}
            out.append({"peer": peer, **res})
            if res["accepted"]:
                log.event(f"[Peer] {peer}: accepted blocks {res['accepted']}",
                          event="peer.sync_result", level="info")
                continue
            # A peer that is merely level, behind, or on a lighter branch is not
            # faulty: only a refusal with errors is a reason to quarantine.
            if res.get("ok") and not res.get("errors"):
                continue
            if res.get("ignored") or res.get("not_heavier") or res.get("stale"):
                continue
            if res.get("blob_missing"):
                log.event(f"[Peer] {peer}: state blob not served - "
                          f"not quarantined, retry later",
                          event="sync.blob_missing", level="warn", peer=peer)
                continue
            if res.get("rate_limited"):
                log.event(f"[Peer] {peer}: rate limited by the peer - "
                          f"not quarantined, retry later",
                          event="sync.rate_limited", level="info", peer=peer)
                continue
            # A peer that does not answer gets the exponential quarantine
            # (and removal after the last round); any other failure is the
            # old block-level quarantine.
            err = "; ".join(str(e) for e in (res.get("errors") or ["no blocks"]))
            if self._is_no_response(err):
                self.quarantine_no_response(peer, err, now)
            else:
                self.bad_peer(peer, f"sync: {err}")
        return out

    def peer_heights(self) -> list[tuple[str, int]]:
        """Heights of healthy peers: in parallel and with a short timeout.

        A sequential poll of 60 peers with a 10 s timeout kept BUSY for ten
        minutes (audit-11, F-04).
        """
        now = time.time()
        peers = [p for p in (self.cfg.get("peers") or [])
                 if not self.bad_peers.bad(p, now)]
        if not peers:
            return []

        def _one(peer):
            try:
                r = peer_http.get(f"{peer}/chain/height",
                                  timeout=PEER_HEIGHTS_TIMEOUT,
                                  params={"element": self.cfg["element"]},
                                  client=self.client())
                r.raise_for_status()
                info = r.json()
            except Exception:  # noqa: BLE001
                return None
            if not isinstance(info, dict):
                return None
            if info.get("element") != self.cfg["element"]:
                return None
            height = info.get("height", 0)
            if type(height) is not int or height < 0:
                return None
            return peer, height

        with ThreadPoolExecutor(max_workers=min(8, len(peers))) as ex:
            results = list(ex.map(_one, peers))
        return [r for r in results if r is not None]

    def announce_to_peers(self, height: int) -> None:
        """Tell the peers our height; a lost announcement is not an error."""
        now = time.time()
        for peer in list(self.cfg.get("peers") or []):
            norm = peer_liveness.normalize(peer)
            if self.bad_peers.bad(norm, now) or norm in self._removed():
                continue
            try:
                peer_http.post(f"{norm}/chain/announce",
                               json_body={"height": height,
                                          "element": self.cfg["element"]},
                               timeout=5, client=self.client())
            except Exception:  # noqa: BLE001
                pass

    def reset_worker_gossip(self) -> None:
        """Forget the per-hour window of addresses taken from workers (tests)."""
        with self._gossip_lock:
            self._worker_gossip_hits.clear()

    def reset_announce(self, now: float = 0.0) -> None:
        """Forget the cooldown (tests and a manual kick)."""
        with self._announce_lock:
            self._announce_last = now

    def start_sync(self, reason: str) -> bool:
        """Starts `sync_all_peers` in a single thread (single-flight + cooldown)."""
        now = time.time()
        with self._announce_lock:
            if self.sync_active.is_set() or \
                    now - self._announce_last < ANNOUNCE_MIN_INTERVAL:
                return False
            self._announce_last = now
            self.sync_active.set()

        def _run():
            try:
                self.sync_all_peers()
            except Exception as e:  # noqa: BLE001 - keep the loop alive
                log.event(f"[Peer] sync pass failed: {type(e).__name__}: {e}",
                          event="peer.sync_error", level="error")
            finally:
                self.sync_active.clear()

        threading.Thread(target=_run, daemon=True, name=f"sync:{reason}").start()
        return True


_APP_LOOP: "PeerLoop | None" = None


def app_loop(**wiring) -> "PeerLoop":
    """The single peer loop of this master (the entry point wires it once)."""
    global _APP_LOOP
    if _APP_LOOP is None:
        _APP_LOOP = PeerLoop(**wiring)
    return _APP_LOOP


def collect_peers(cfg: dict, args: Any, env: Any = None) -> list[str]:
    """The peer list of this run: config.json + --peer + MASTER_PEERS.

    Normalised, deduplicated, without our own address, and netpolicy-checked:
    a substituted peers.json must not point the node at a metadata or service
    address (audit 19, L-05).
    """
    raw = list(cfg.get("peers") or [])
    raw += list(getattr(args, "peer", None) or [])
    raw += [p.strip() for p in (env or {}).get("MASTER_PEERS", "").split(",")
            if p.strip()]
    port = getattr(args, "port", 8000)
    self_urls = {f"http://127.0.0.1:{port}", f"http://localhost:{port}",
                 f"http://0.0.0.0:{port}"}
    # The bind address is our own name too (MASTER_BIND=192.168.1.5:8000).
    bind = str((env or {}).get("MASTER_BIND") or "").strip()
    if bind and bind not in ("0.0.0.0", "::"):
        self_urls.add(f"http://{bind}:{port}")
    out: list[str] = []
    for p in raw:
        p = peer_liveness.normalize(p)
        if not p or p in out or p in self_urls:
            continue
        if not netpolicy.url_allowed(p):
            log.event(f"[Master] ! peer {p} is forbidden by netpolicy - skipping",
                      event="peer.forbidden", level="warn")
            continue
        out.append(p)
    return out
