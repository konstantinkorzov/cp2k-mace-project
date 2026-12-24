"""Transaction gossip between masters.

A transaction is submitted by a client to ONE master (the wallet sends it to a
master, not to the network), and the mempool is node-local: block sync used to
be the only way a tx reached the other masters. This module posts a NEWLY
accepted transfer to the peers' `/tx/submit`, which validates it exactly like a
client submission (version, forkid, signatures, UTXO, fee, limits) - so a
malicious peer cannot inject anything through gossip that it could not submit
directly.

Loop safety: a node announces a txid at most once and only after IT accepted
the transaction as new. A -> B -> A stops at the second hop (A already has the
txid and `/tx/submit` returns early), and every node deduplicates by txid.

Bounds: one background worker, a bounded item list, a fan-out cap, a per-peer
timeout and the receiving route's per-IP rate limits. A peer that answers
"busy" (it is syncing a chain) or is unreachable is retried a few times with a
delay - a transaction must survive the receiver's catch-up, not only a moment.
`MASTER_TX_GOSSIP=0` disables it; `MASTER_TX_GOSSIP_FANOUT` changes the fan-out
(default 8).
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any

from ..core import log
from ..protocol.hashing import txid_of
from . import peer_http

ENABLED = os.environ.get("MASTER_TX_GOSSIP", "1").strip().lower() not in (
    "0", "false", "no", "off")
try:
    FANOUT = max(1, int(os.environ.get("MASTER_TX_GOSSIP_FANOUT") or 8))
except ValueError:
    FANOUT = 8
ITEM_MAX = 1000                 # queued announcements (one per tx, retries included)
TIMEOUT_SEC = 3.0               # one peer POST
RETRIES = 10                    # retries while a peer is busy/unreachable
RETRY_SEC = 60.0                # delay before a retry
# Announced txids remembered for dedup; a tx is announced once per node.
SEEN_MAX = 20000

_ITEMS: list[dict] = []
_COND = threading.Condition(threading.Lock())
_SEEN: dict[str, None] = {}
_IDLE = threading.Event()
_IDLE.set()
_WORKER: threading.Thread | None = None


def _announce_once(txid: str) -> bool:
    """True the first time this txid is announced (bounded memory)."""
    with _COND:
        if txid in _SEEN:
            return False
        _SEEN[txid] = None
        while len(_SEEN) > SEEN_MAX:
            _SEEN.pop(next(iter(_SEEN)))
        return True


def publish(cfg: dict, tx: Any) -> bool:
    """Queue a newly accepted transfer for the peers. Never raises.

    Only a transaction THIS node just accepted should be passed here: the route
    calls it after the mempool insert, not for a known txid and not for txs
    that came in a block.
    """
    if not ENABLED or not isinstance(tx, dict):
        return False
    if tx.get("type") != "transfer":
        return False
    try:
        txid = str(tx.get("txid") or txid_of(tx))
    except Exception:  # noqa: BLE001 - a malformed tx is not ours to announce
        return False
    peers = []
    try:
        from .peer_budget import app_bad_peers
        bad = app_bad_peers()
    except Exception:  # noqa: BLE001
        bad = None
    for peer in (cfg or {}).get("peers") or []:
        # Normalise for dedup and for the URL: `host:port/` and `host:port` are
        # the same peer, and `//tx/submit` must not appear.
        peer = str(peer).strip().rstrip("/")
        if bad is not None and bad.bad(peer):
            continue
        if peer and peer not in peers:
            peers.append(peer)
    peers = peers[:FANOUT]
    if not peers:
        return False
    if not _announce_once(txid):
        return False
    item = {"txid": txid, "tx": tx, "peers": peers, "attempts": 0,
            "not_before": 0.0}
    with _COND:
        if len(_ITEMS) >= ITEM_MAX:
            log.event(f"[Gossip] queue is full - tx {txid[:12]}... is not "
                      f"announced", event="tx.gossip_full", level="warn",
                      txid=txid[:12])
            return False
        _ITEMS.append(item)
        _IDLE.clear()
        _COND.notify()
    _start()
    return True


def publish_all(cfg: dict, txs: Any, limit: int = 200) -> int:
    """Announce the transfers that were already in the mempool (start-up).

    A restart loses the "newly accepted" moment: the pool is loaded from disk
    and push never fires for those txs again, so a peer that never got one
    would wait for a block. One bounded pass re-announces the pool; every
    receiver deduplicates by txid, so a peer that has them stays quiet.
    """
    if not ENABLED:
        return 0
    out = 0
    for tx in list(txs or [])[:max(0, int(limit))]:
        if pending() >= ITEM_MAX:
            log.event("[Gossip] queue is full - the rest of the mempool is not "
                      "announced at start-up", event="tx.gossip_full",
                      level="warn")
            break
        if publish(cfg, tx):
            out += 1
    return out


def _start() -> None:
    """One daemon worker per process; started on the first announcement."""
    global _WORKER
    with _COND:
        if _WORKER is not None and _WORKER.is_alive():
            return
        _WORKER = threading.Thread(target=_worker, daemon=True,
                                   name="tx-gossip")
        _WORKER.start()


def _worker() -> None:
    while True:
        with _COND:
            while not _ITEMS:
                _IDLE.set()
                _COND.wait()
            now = time.time()
            due = [it for it in _ITEMS if it["not_before"] <= now]
            if not due:
                # Sleep until the earliest retry, but wake on a new publish.
                nearest = min(it["not_before"] for it in _ITEMS)
                _COND.wait(timeout=max(0.05, nearest - now))
                continue
            item = due[0]
            _ITEMS.remove(item)
        retry = _send(item)
        with _COND:
            if retry and item["attempts"] < RETRIES:
                item["attempts"] += 1
                item["peers"] = retry
                item["not_before"] = time.time() + RETRY_SEC
                _ITEMS.append(item)
                log.event(f"[Gossip] tx {item['txid'][:12]}... will be retried "
                          f"at peers {len(retry)} (attempt {item['attempts']})",
                          event="tx.gossip_retry", level="info",
                          txid=item["txid"][:12], peers=len(retry))
            if not _ITEMS:
                _IDLE.set()


def _send(item: dict) -> list[str]:
    """Post one tx to its peers; return the peers worth a retry."""
    txid = str(item.get("txid") or "")
    retry: list[str] = []
    try:
        from .peer_budget import app_bad_peers
        bad = app_bad_peers()
    except Exception:  # noqa: BLE001
        bad = None
    for peer in item.get("peers") or []:
        if bad is not None and bad.bad(peer):
            continue                 # a quarantined (dead) peer is not poked
        url = f"{peer}/tx/submit"
        try:
            response = peer_http.post(url, json_body={"tx": item.get("tx")},
                                      timeout=TIMEOUT_SEC)
        except Exception as e:  # noqa: BLE001 - gossip is best effort
            log.event(f"[Gossip] tx {txid[:12]}... -> {peer}: {e}",
                      event="tx.gossip_failed", level="info", txid=txid[:12],
                      peer=peer)
            retry.append(peer)
            continue
        status = None
        try:
            status = (response.json() or {}).get("status")
        except (ValueError, AttributeError):
            status = None
        code = response.status_code
        if status == "accepted" or (code == 200 and status is None):
            log.event(f"[Gossip] tx {txid[:12]}... -> {peer}: accepted",
                      event="tx.gossip_sent", txid=txid[:12], peer=peer)
            continue
        # The receiver is syncing (busy) or throttling us: worth a retry.
        if status == "busy" or code in (429, 503):
            retry.append(peer)
            log.event(f"[Gossip] tx {txid[:12]}... -> {peer}: {status or code}",
                      event="tx.gossip_deferred", level="info",
                      txid=txid[:12], peer=peer)
            continue
        # A verdict ("rejected") is final: the peer validated and refused it.
        log.event(f"[Gossip] tx {txid[:12]}... -> {peer}: "
                  f"{status or code} - not retried",
                  event="tx.gossip_refused", level="info", txid=txid[:12],
                  peer=peer)
    return retry


def pending() -> int:
    """How many announcements (including delayed retries) are waiting."""
    with _COND:
        return len(_ITEMS)


def flush(timeout: float = 10.0) -> bool:
    """Wait until the queue is drained (tests, diagnostics)."""
    if not _IDLE.wait(timeout):
        return False
    return pending() == 0


def reset() -> None:
    """Forget the dedup book and the queue (tests)."""
    global _WORKER
    with _COND:
        _ITEMS.clear()
        _SEEN.clear()
        _IDLE.set()
        _COND.notify_all()
