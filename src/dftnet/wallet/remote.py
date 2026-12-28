#!/usr/bin/env python3
"""Reading the masters for the panel: chain identity, mempool, liveness.

One address exists in every chain, so these helpers filter by element AND
forkid: unconfirmed transfers (and locked outputs) of another chain must not
leak into the selected wallet.
"""

import json
import math
import os
import time

from .. import chain
from ..core import durable
from ..core import log as applog
from . import transport as wallet_transport
from .scan import OutputRef

# A remote master hands mempool BODIES to loopback only (`full=1` is a memory
# amplifier), so a wallet on another host reads the public id list and fetches
# the bodies it lacks through /tx/by-id. Fetched bodies are cached on disk: the
# panel polls the wallet every 5 s, and one request per pending tx per poll
# would eat the master's read budget.
BODY_FETCH_MAX = 64
BODY_FETCH_WORKERS = 8       # parallel /tx/by-id requests
BODY_FETCH_TOTAL_SEC = 6.0   # total budget for one wallet view
CACHE_TTL_SEC = 3600
CACHE_MAX = 256


def _master_chain(url: str, root: str | None = None) -> dict | None:
    """Element and chain identity of the master, or None if it did not answer."""
    try:
        r = wallet_transport.get(url + "/chain/height", timeout=3, root=root)
        if r.status_code != 200:
            return None
        data = r.json() or {}
        return {"element": data.get("element"),
                "forkid": data.get("forkid")}
    except Exception:  # noqa: BLE001
        return None


def _fetch_body(url: str, txid: str, root: str | None = None) -> dict:
    """One mempool body by id (public endpoint); {} when it is not there."""
    try:
        r = wallet_transport.get(f"{url}/tx/by-id/{txid}", timeout=3, root=root)
        if r.status_code != 200:
            return {}
        tx = (r.json() or {}).get("tx")
        return tx if isinstance(tx, dict) else {}
    except Exception:  # noqa: BLE001 - one body must not lose the whole view
        return {}


def _load_cache(path: str | None) -> dict:
    """Cached bodies {txid: {"tx", "at"}} from a previous call (old ones drop)."""
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}
    items = raw.get("txs") if isinstance(raw, dict) else None
    if not isinstance(items, dict):
        return {}
    now = time.time()
    out = {}
    for tid, rec in items.items():
        if not isinstance(rec, dict) or not isinstance(rec.get("tx"), dict):
            continue
        try:
            at = float(rec.get("at") or 0)
        except (TypeError, ValueError, OverflowError) as e:
            # A damaged timestamp must not take the whole wallet view down.
            applog.event(f"mempool cache record dropped: {e}",
                         event="wallet.cache_bad", level="debug")
            continue
        if math.isfinite(at) and now - at <= CACHE_TTL_SEC:
            out[str(tid)] = {"tx": rec["tx"], "at": at}
    return out


def _save_cache(path: str | None, cache: dict) -> None:
    """Write the cache atomically; a failure is a debug line, not an error."""
    if not path:
        return
    newest = sorted(cache.items(),
                    key=lambda kv: float(kv[1].get("at") or 0),
                    reverse=True)[:CACHE_MAX]
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "txs": dict(newest)}, f, ensure_ascii=False)
        durable.atomic_replace(tmp, path)
    except OSError as e:
        applog.event(f"wallet mempool cache was not written: {e}",
                     event="wallet.cache_write", level="debug", path=path)


def _remote_bodies(url: str, txids, cache: dict,
                   budget: int, deadline: float | None = None,
                   root: str | None = None
                   ) -> tuple[list[dict], int]:
    """Bodies of a remote mempool: cached ones, then new ones by id in parallel.

    Returns (bodies, how many were attempted). `budget` caps one wallet view so
    a large pool cannot turn one panel poll into hundreds of requests; a slow
    master is bounded by BODY_FETCH_TOTAL_SEC (the panel command deadline is
    20 s, so 64 sequential 3 s timeouts would break it again).
    """
    from concurrent.futures import ThreadPoolExecutor, wait

    out: list[dict] = []
    missing: list[str] = []
    limit = max(0, int(budget))
    for tid in [str(t) for t in (txids or [])]:
        hit = cache.get(tid)
        if hit is not None:
            out.append(hit["tx"])
            continue
        if len(missing) >= limit or tid in missing:
            continue
        missing.append(tid)
    if not missing:
        return out, 0
    if deadline is None:
        deadline = time.monotonic() + BODY_FETCH_TOTAL_SEC
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return out, len(missing)
    pool = ThreadPoolExecutor(
        max_workers=max(1, min(BODY_FETCH_WORKERS, len(missing))))
    try:
        futures = {pool.submit(_fetch_body, url, tid, root): tid
                   for tid in missing}
        done, pending = wait(futures, timeout=remaining)
        for fut in done:
            tid = futures[fut]
            try:
                tx = fut.result()
            except Exception:  # noqa: BLE001 - one body must not lose the view
                tx = {}
            if tx:
                cache[tid] = {"tx": tx, "at": time.time()}
                out.append(tx)
        for fut in pending:
            fut.cancel()
    finally:
        pool.shutdown(wait=False)
    return out, len(missing)


def _mempool(masters: list[str] | None, element: str | None = None,
             forkid: str | None = None, cache_path: str | None = None,
             root: str | None = None) -> dict:
    """
    Merged mempool of masters of ONE chain: txid -> tx.

    One address lives in every chain (Cu, Fe, Al2O3), so without the element
    filter unconfirmed transfers from the iron chain would land in the copper
    wallet - as if copper could be spent as iron. Since v18 the element name is
    not enough: two chains of Cu have their own genesis and their own UTXO, so a
    master of another forkid is skipped as well (audit 6e0b05f, M-01).
    """
    from concurrent.futures import ThreadPoolExecutor

    urls = [str(u).rstrip("/") for u in (masters or []) if str(u).strip()]
    if not urls:
        return {}
    cache = _load_cache(cache_path)
    # Phase 1: liveness/identity of every master in parallel. A dead master
    # costs one 3 s timeout, not one per master and not an extra mempool
    # timeout after it (the wallet panel has a 20 s command deadline).
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(urls)))) as ex:
        identities = list(ex.map(lambda u: _master_chain(u, root), urls))
    live: list[str] = []
    for url, remote in zip(urls, identities):
        # An unanswered /chain/height does not prove the mempool endpoint is
        # dead (old masters and test peers may omit it): keep the URL and let
        # the short mempool request decide. A foreign element/forkid is skipped.
        if remote is not None and (element is not None or forkid is not None):
            if element is not None and remote.get("element") not in (None, element):
                continue
            remote_id = remote.get("forkid")
            if forkid is not None and remote_id and remote_id != forkid:
                continue
        live.append(url)

    def _one(url: str):
        try:
            # full=1 gives the bodies in one reply to a LOOPBACK client (the
            # panel next to the master). A remote master answers with txids
            # only, and that is enough: the bodies are fetched by id below, so
            # the wallet does not need a master on ITS host.
            r = wallet_transport.get(url + "/tx/mempool?full=1", timeout=3,
                                     root=root)
            if r.status_code != 200:
                return [], []
            data = r.json()
            if not isinstance(data, dict):
                return [], []
            bodies = data.get("txs")
            if isinstance(bodies, list):
                return bodies, []
            txids = data.get("txids")
            if not isinstance(txids, list):
                return [], []
            return [], [t for t in txids if isinstance(t, str) and t]
        except Exception:  # noqa: BLE001
            return [], []

    if live:
        with ThreadPoolExecutor(max_workers=max(1, min(8, len(live)))) as ex:
            fetched = list(ex.map(_one, live))
    else:
        fetched = []
    out = {}
    budget = BODY_FETCH_MAX
    deadline = time.monotonic() + BODY_FETCH_TOTAL_SEC
    for url, (bodies, txids) in zip(live, fetched):
        if not bodies and txids:
            bodies, used = _remote_bodies(url, txids, cache, budget,
                                          deadline=deadline, root=root)
            budget -= used
        for tx in bodies:
            clean = _clean_mempool_tx(tx)
            if clean is not None:
                tid, body = clean
                out[tid] = body
    _save_cache(cache_path, cache)
    return out


def _clean_mempool_tx(tx) -> tuple[str, dict] | None:
    """Validate one hostile/foreign mempool body before it reaches the UI."""
    if not isinstance(tx, dict):
        return None
    inputs = tx.get("inputs")
    outputs = tx.get("outputs")
    if not isinstance(inputs, list) or not isinstance(outputs, list):
        return None
    if not all(isinstance(i, dict) for i in inputs):
        return None
    if not all(isinstance(o, dict) for o in outputs):
        return None
    tid = tx.get("txid")
    if not isinstance(tid, str) or not tid:
        try:
            tid = chain.txid_of(tx)
        except Exception as e:  # noqa: BLE001 - malformed body has no identity
            applog.event(f"mempool body has no txid: {e}",
                         event="wallet.mempool_bad", level="debug")
            return None
    if not isinstance(tid, str) or not tid:
        return None
    return tid, tx


def _mempool_rows(txs: dict, index: dict[tuple[str, int], OutputRef],
                  addresses: set[str]) -> list[dict]:
    """Unconfirmed transactions touching wallet addresses."""
    rows = []
    for tid, tx in txs.items():
        try:
            if not isinstance(tid, str) or not isinstance(tx, dict):
                continue
            outputs = tx.get("outputs")
            inputs = tx.get("inputs")
            if not isinstance(outputs, list) or not isinstance(inputs, list):
                continue
            received = sum(int(o.get("value") or 0)
                           for o in outputs
                           if isinstance(o, dict)
                           and chain.output_owners(o) & addresses)
            sent = 0.0
            total_in = 0.0
            for i in inputs:
                if not isinstance(i, dict) or i.get("coinbase"):
                    continue
                itid = i.get("txid")
                if not isinstance(itid, str):
                    continue
                key = (itid, int(i.get("vout", -1)))
                ref = index.get(key)
                if ref is not None and ref.value:
                    total_in += ref.value
                if ref is not None and ref.value and (ref.owners & addresses):
                    sent += ref.value
            if not received and not sent:
                continue
            total_out = sum(int(o.get("value") or 0) for o in outputs
                            if isinstance(o, dict))
            rows.append({
                "block": None, "type": tx.get("type"), "txid": tid,
                "received": int(received), "sent": int(sent),
                "fee": int(max(0, total_in - total_out)),
                "confirmations": 0, "mempool": True,
            })
        except (TypeError, ValueError, AttributeError, OverflowError) as e:
            # One malformed mempool row must not break the whole wallet view.
            applog.event(f"mempool row skipped: {e}",
                         event="wallet.mempool_row", level="debug", txid=tid)
            continue
    rows.sort(key=lambda r: str(r["txid"]))
    return rows


def _masters_info(masters: list[str] | None,
                  element: str | None = None,
                  root: str | None = None) -> list[dict]:
    """Live masters of the selected chain (masters of other elements ignored)."""
    from concurrent.futures import ThreadPoolExecutor

    urls = [str(u).rstrip("/") for u in (masters or []) if str(u).strip()]
    if not urls:
        return []

    def _one(url: str) -> dict:
        try:
            r = wallet_transport.get(url + "/chain/height", timeout=3,
                                     root=root)
            h = r.json() if r.status_code == 200 else None
            if element is not None and h and h.get("element") not in (None, element):
                return {"skip": True}
            return {"url": url, "ok": bool(h),
                    "height": (h or {}).get("height")}
        except Exception:  # noqa: BLE001
            return {"url": url, "ok": False, "height": None}

    with ThreadPoolExecutor(max_workers=max(1, min(8, len(urls)))) as ex:
        rows = list(ex.map(_one, urls))
    return [row for row in rows if not row.get("skip")]




def locked_utxos(masters: list[str] | None,
                 element: str | None = None,
                 element_dir: str | None = None,
                 cache_path: str | None = None,
                 root: str | None = None) -> set[tuple[str, int]]:
    """Outputs already spent in mempools: they must not be spent again."""
    locked: set[tuple[str, int]] = set()
    identity = chain.forkid(element_dir) if element_dir else None
    for tx in _mempool(masters, element, identity, cache_path, root).values():
        try:
            inputs = tx.get("inputs") if isinstance(tx, dict) else None
            if not isinstance(inputs, list):
                continue
            for i in inputs:
                if not isinstance(i, dict) or i.get("coinbase"):
                    continue
                itid = i.get("txid")
                if not isinstance(itid, str):
                    continue
                locked.add((itid, int(i.get("vout", -1))))
        except (TypeError, ValueError, AttributeError, OverflowError) as e:
            applog.event(f"mempool lock skipped: {e}",
                         event="wallet.lock_skip", level="debug")
            continue
    return locked


