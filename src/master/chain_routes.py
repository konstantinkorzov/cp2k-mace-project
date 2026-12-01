"""Public chain routes: height, block, blob, announce, mempool listing.

Read-only except /chain/announce, which only starts the single-flight sync thread
(it never writes the chain itself). The node policy - rate limits, the mempool
limits, the announce cooldown - stays in main and arrives through ChainContext.
"""

import os
import re

from fastapi import HTTPException, Request

from app import Announce, app
from dftnet.master import blobs as blobs_mod


class ChainContext:
    """What the chain routes need; wired once at start-up."""

    def __init__(self, *, cfg, chain, blobs, mempool, mempool_lock, client_ip,
                 is_loopback, ip_rate_ok, bytes_rate_ok, local_head,
                 read_per_min, start_sync, tr, trf) -> None:
        self.cfg = cfg
        self.chain = chain
        self.blobs = blobs
        self.mempool = mempool
        self.mempool_lock = mempool_lock
        self.client_ip = client_ip
        self.is_loopback = is_loopback
        self.ip_rate_ok = ip_rate_ok
        self.bytes_rate_ok = bytes_rate_ok
        self.local_head = local_head
        self.read_per_min = read_per_min
        self.start_sync = start_sync
        self.tr = tr
        self.trf = trf


_CTX: "ChainContext | None" = None


def use(ctx: ChainContext) -> None:
    """Bind the routes to the master (called from main at import)."""
    global _CTX
    _CTX = ctx


@app.get("/tx/mempool")
def tx_mempool(request: Request = None, full: int = 0):
    """Mempool: txids only by default (public), bodies - from loopback.

    Full bodies of all tx are a memory amplifier: with a mempool of hundreds of
    MB any client without a login received a copy (audit-11, F-07).
    """
    if request is not None and not _CTX.ip_rate_ok(
            "mempool", _CTX.client_ip(request), _CTX.read_per_min):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                       "per minute", n=_CTX.read_per_min))
    with _CTX.mempool_lock:
        txs = [dict(tx) for tx in _CTX.mempool.txs.values()]
    txs.sort(key=lambda t: t.get("txid") or "")
    out = {"count": len(txs), "txids": [t.get("txid") for t in txs]}
    # Locality is checked by the same _is_loopback_client as everywhere: otherwise
    # behind a same-host proxy full mempool bodies went to an external client
    # (audit-19, L-03).
    local = True if request is None else _CTX.is_loopback(request)
    if full and local:
        out["txs"] = txs
    return out


@app.get("/chain/height")
def chain_height(request: Request = None):
    # Without a limit 300 requests held the index (audit-19, H-02).
    if request is not None and not _CTX.ip_rate_ok(
            "height", _CTX.client_ip(request), _CTX.read_per_min):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                       "per minute", n=_CTX.read_per_min))
    h, sha = _CTX.local_head()
    return {"element": _CTX.cfg["element"], "height": h, "head_sha256": sha}


@app.get("/chain/block/{seq}")
def chain_block(seq: int, request: Request = None):
    if request is not None and not _CTX.ip_rate_ok(
            "chain", _CTX.client_ip(request), _CTX.read_per_min):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                       "per minute", n=_CTX.read_per_min))
    from fastapi.responses import FileResponse
    for b in _CTX.chain.list_blocks(_CTX.cfg["output_dir"]):
        if b["seq"] == seq:
            try:
                size = os.path.getsize(b["path"])
            except OSError:
                size = 0
            if request is not None and not _CTX.bytes_rate_ok(
                    "block", _CTX.client_ip(request), size):
                raise HTTPException(status_code=429,
                                    detail=_CTX.tr("too many chain bytes per minute"))
            return FileResponse(b["path"], media_type="application/zip", filename=b["name"])
    raise HTTPException(status_code=404, detail="block not found")


@app.get("/chain/blob/{sha}")
def chain_blob(sha: str, request: Request = None):
    if request is not None and not _CTX.ip_rate_ok(
            "blob", _CTX.client_ip(request), _CTX.read_per_min):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                       "per minute", n=_CTX.read_per_min))
    from fastapi.responses import FileResponse
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise HTTPException(status_code=400, detail="bad sha256")
    # Serve only what an accepted block references: otherwise the node turns
    # into a file sharing service for whatever was fetched via a redirect (H-01).
    with _CTX.blobs.lock:
        used = f"blobs/{sha}.wfn" in _CTX.blobs.used
    if not used:
        raise HTTPException(status_code=404, detail="blob not found")
    path = os.path.join(_CTX.chain.blobs_dir(_CTX.cfg["output_dir"]), f"{sha}.wfn")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="blob not found")
    if request is not None:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if not _CTX.bytes_rate_ok("blob", _CTX.client_ip(request), size):
            raise HTTPException(status_code=429,
                                detail=_CTX.tr("too many state bytes per minute"))
    return FileResponse(path, media_type="application/octet-stream")


@app.post("/chain/announce")
def chain_announce(a: Announce, request: Request = None):
    if request is not None and not _CTX.ip_rate_ok(
            "announce", _CTX.client_ip(request), _CTX.read_per_min):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many announcements: at most {n} "
                                       "per minute", n=_CTX.read_per_min))
    if a.element and a.element != _CTX.cfg["element"]:
        return {"ok": False, "reason": "element mismatch"}
    local, _ = _CTX.local_head()
    started = False
    if a.height > local:
        started = _CTX.start_sync("announce")
    return {"ok": True, "local": local, "sync_started": started}
