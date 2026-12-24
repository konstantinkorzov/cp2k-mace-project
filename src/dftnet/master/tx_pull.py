"""The pull half of mempool sync: ask the peers what they hold.

`tx_gossip` is push: the node that ACCEPTS a new transaction posts it to its
peers. That covers a mesh of equally reachable masters and nothing else. A
master behind NAT is reached by nobody, so a push never arrives there and it
never learns a transaction its clients sent to the public node; the same for a
transaction the private node accepted and the public one did not.

Pull closes the other direction: on every ping cycle the node reads the txids a
peer's mempool holds (`GET /tx/mempool`), subtracts its own pool and fetches the
missing bodies one by one (`GET /tx/by-id/{txid}`). Each body is recomputed to
its id and re-validated by the normal acceptance path (version, forkid,
signatures, UTXO, fee, limits) exactly like a client submission, so pull trusts
the peer with delivery and nothing more; that path also announces the new tx
with `tx_gossip`, so a pulled transaction is pushed on to the remaining peers.
Push and pull together make the mempools converge in both directions.

Bounds: at most MAX_PEERS peers and MAX_FETCH bodies per cycle, one request per
body with a short timeout and a size cap, one cycle at a time, and an id this
node refused is not asked for again for REFUSED_TTL. `MASTER_TX_PULL=0`
disables it; `MASTER_TX_PULL_INTERVAL` sets the period (default 20 s).
"""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Any, Callable

from ..core import log
from ..protocol.hashing import txid_of
from . import peer_http

ENABLED = os.environ.get("MASTER_TX_PULL", "1").strip().lower() not in (
    "0", "false", "no", "off")
TIMEOUT_SEC = 5.0               # one peer request
MAX_PEERS = 8                   # peers asked in one cycle
MAX_IDS = 5000                  # ids read from one peer
MAX_FETCH = 64                  # bodies pulled in one cycle (signature work)
MAX_BODY = 512 * 1024           # one transaction on the wire
MAX_LISTING = 2 * 1024 * 1024   # a listing of ids, not of bodies
LOG_MAX = 5                     # refusals logged per cycle
KICK_MIN_GAP = 5.0              # a ping must not start a thread per ping
REFUSED_MAX = 2000              # remembered refusals (bounded memory)

TXID = re.compile(r"[0-9a-f]{64}")


def _number(name: str, default: float) -> float:
    """A positive number from the environment, or the default."""
    try:
        value = float(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


INTERVAL = _number("MASTER_TX_PULL_INTERVAL", 20.0)
REFUSED_TTL = _number("MASTER_TX_PULL_REFUSED_TTL", 600.0)


def _client(client: Callable[[], Any] | None) -> Any:
    """The signed client object; it is a callable because it is built lazily."""
    return client() if client is not None else None


def _peers(cfg: dict) -> list[str]:
    """Configured peers: normalised, deduplicated, capped, not quarantined."""
    try:
        from .peer_budget import app_bad_peers
        bad = app_bad_peers()
    except Exception:  # noqa: BLE001 - a pull without the book is still safe
        bad = None
    out: list[str] = []
    for raw in (cfg or {}).get("peers") or []:
        peer = str(raw).strip().rstrip("/")
        if bad is not None and bad.bad(peer):
            continue
        if peer and peer not in out:
            out.append(peer)
        if len(out) >= MAX_PEERS:
            break
    return out


def peer_txids(peer: str, *, client: Callable[[], Any] | None = None,
               timeout: float = TIMEOUT_SEC) -> list[str] | None:
    """The txids a peer's mempool holds, or None when it did not answer.

    Ids only: `/tx/mempool` hands bodies to loopback alone, and one request
    must not copy a whole pool. A non-200 answer is not an error - an older
    master may not serve the listing at all.
    """
    try:
        r = peer_http.get(f"{peer}/tx/mempool", timeout=timeout,
                          client=_client(client))
        if r.status_code != 200:
            log.event(f"[Pull] {peer}: mempool listing -> {r.status_code}",
                      event="tx.pull_listing", level="debug", peer=peer)
            return None
        if len(r.content) > MAX_LISTING:
            log.event(f"[Pull] {peer}: mempool listing is too large",
                      event="tx.pull_listing", level="warn", peer=peer)
            return None
        raw = (r.json() or {}).get("txids")
    except Exception as e:  # noqa: BLE001 - a pull is best effort
        log.event(f"[Pull] {peer}: mempool listing failed: {e}",
                  event="tx.pull_listing", level="debug", peer=peer)
        return None
    if not isinstance(raw, list):
        return None
    out: list[str] = []
    for item in raw[:MAX_IDS]:
        txid = str(item or "")
        if TXID.fullmatch(txid) and txid not in out:
            out.append(txid)
    return out


def fetch_tx(peer: str, txid: str, *, client: Callable[[], Any] | None = None,
             timeout: float = TIMEOUT_SEC) -> dict | None:
    """One transaction body by id, or None when it is missing or wrong.

    The id is recomputed from the body: a peer cannot pass a foreign
    transaction under an id we asked for.
    """
    try:
        r = peer_http.get(f"{peer}/tx/by-id/{txid}", timeout=timeout,
                          client=_client(client))
        if r.status_code != 200:
            return None
        size = len(r.content)
        if size > MAX_BODY:
            log.event(f"[Pull] {peer}: tx {txid[:12]}... body is too large "
                      f"({size} B)", event="tx.pull_body", level="warn",
                      peer=peer, size=size)
            return None
        body = r.json() or {}
    except Exception as e:  # noqa: BLE001 - an unreachable peer is not a fault
        log.event(f"[Pull] {peer}: tx {txid[:12]}... failed: {e}",
                  event="tx.pull_body", level="debug", peer=peer)
        return None
    tx = body.get("tx") if isinstance(body, dict) else None
    if not isinstance(tx, dict):
        return None
    try:
        body_id = txid_of(tx)
    except Exception as e:  # noqa: BLE001 - a malformed body is not ours
        log.event(f"[Pull] {peer}: tx {txid[:12]}... is not a transaction: {e}",
                  event="tx.pull_body", level="debug", peer=peer)
        return None
    if body_id != txid:
        log.event(f"[Pull] {peer}: a body under tx {txid[:12]}... has id "
                  f"{body_id[:12]}...", event="tx.pull_body", level="warn",
                  peer=peer)
        return None
    return tx


class Puller:
    """One node's pull loop: peer ids -> missing bodies -> acceptance.

    The object holds the single-flight mark and the refusal book, so the ping
    hook and the periodic loop never run two cycles at once. Everything else
    (the peers, the mempool, the acceptance callback, the client) is passed in,
    which is also what the tests use in place of a live master.
    """

    def __init__(self, *, cfg: dict, mempool: Any,
                 submit: Callable[[dict], Any],
                 client: Callable[[], Any] | None = None) -> None:
        self.cfg = cfg
        self.mempool = mempool
        self.submit = submit
        self.client = client
        self.lock = threading.Lock()
        self.refused: dict[str, float] = {}
        self._last_kick = 0.0

    # ---------------- one cycle ----------------
    def pull(self, limit: int | None = None,
             now: float | None = None) -> dict:
        """One cycle over the peers; counters for tests and the panel.

        Never raises: an unreachable or lying peer is skipped, and `submit` is
        called only with a body whose recomputed id matches the announced one.
        `limit` bounds the bodies pulled (tests); `now` pins the clock.
        """
        if not ENABLED:
            return {"ok": False, "reason": "disabled", "accepted": 0}
        budget = MAX_FETCH if limit is None else max(0, int(limit))
        if not self.lock.acquire(blocking=False):
            return {"ok": True, "skipped": True, "accepted": 0}
        try:
            peers = _peers(self.cfg)
            with self.mempool.lock:
                known = set(self.mempool.txs)
            if not peers:
                return {"ok": True, "peers": 0, "fetched": 0, "accepted": 0,
                        "refused": 0, "busy": 0, "known": len(known)}
            clock = time.time() if now is None else now
            fetched = accepted = refused = busy = 0
            logged = 0
            for peer in peers:
                if fetched >= budget:
                    break
                ids = peer_txids(peer, client=self.client)
                if not ids:
                    continue
                for txid in ids:
                    if fetched >= budget:
                        break
                    if txid in known or self._refused(txid, clock):
                        continue
                    body = fetch_tx(peer, txid, client=self.client)
                    fetched += 1
                    if body is None:
                        refused += 1
                        self._refuse(txid, clock)
                        continue
                    out = self._submit(body, peer, txid)
                    status = str(out.get("status") or "")
                    if status == "accepted":
                        accepted += 1
                        known.add(txid)
                    elif status == "busy":
                        # The node is syncing; the tx stays in the peer's pool
                        # and the next cycle asks for it again.
                        busy += 1
                    else:
                        refused += 1
                        self._refuse(txid, clock)
                        if logged < LOG_MAX:
                            logged += 1
                            log.event(f"[Pull] {peer}: tx {txid[:12]}... "
                                      f"refused: {out.get('reason') or status}",
                                      event="tx.pull_refused", level="info",
                                      peer=peer, txid=txid[:12])
            if accepted:
                log.event(f"[Pull] mempool: {accepted} new of {fetched} from "
                          f"{len(peers)} peer(s)", event="tx.pull", level="info",
                          accepted=accepted, fetched=fetched, peers=len(peers))
            return {"ok": True, "peers": len(peers), "fetched": fetched,
                    "accepted": accepted, "refused": refused, "busy": busy,
                    "known": len(known)}
        finally:
            self.lock.release()

    def kick(self, min_gap: float = KICK_MIN_GAP) -> bool:
        """Start a cycle in the background; False while one just ran.

        The ping loop calls this: a ping must not wait for the network, and a
        burst of pings must not start a burst of threads.
        """
        if not ENABLED:
            return False
        now = time.time()
        if now - self._last_kick < min_gap:
            return False
        self._last_kick = now
        threading.Thread(target=self._cycle_once, daemon=True,
                         name="tx-pull").start()
        return True

    def loop(self, interval: float = INTERVAL) -> None:
        """Background: pull every `interval` seconds, forever."""
        while True:
            time.sleep(max(1.0, float(interval)))
            self._cycle_once()

    def reset(self) -> None:
        """Forget the refusal book and the kick throttle (tests)."""
        with self.lock:
            self.refused.clear()
        self._last_kick = 0.0

    # ---------------- internals ----------------
    def _cycle_once(self) -> None:
        """A cycle for a background thread: an error is logged, not raised."""
        try:
            self.pull()
        except Exception as e:  # noqa: BLE001 - a loop must survive a cycle
            log.event(f"[Pull] cycle failed: {e}", event="tx.pull_error",
                      level="warn")

    def _submit(self, body: dict, peer: str, txid: str) -> dict:
        """Hand one pulled body to the acceptance path; errors are logged."""
        try:
            out = self.submit(body)
        except Exception as e:  # noqa: BLE001 - the route owns its refusals
            log.event(f"[Pull] {peer}: tx {txid[:12]}... submit failed: {e}",
                      event="tx.pull_submit", level="warn", peer=peer)
            return {"status": "error"}
        return out if isinstance(out, dict) else {}

    def _refused(self, txid: str, now: float) -> bool:
        """Was this id refused recently? Expired entries are dropped."""
        deadline = self.refused.get(txid)
        if deadline is None:
            return False
        if deadline <= now:
            self.refused.pop(txid, None)
            return False
        return True

    def _refuse(self, txid: str, now: float) -> None:
        """Remember a refusal so the next cycles do not ask for it again."""
        self.refused[txid] = now + REFUSED_TTL
        while len(self.refused) > REFUSED_MAX:
            self.refused.pop(next(iter(self.refused)))
