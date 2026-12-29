"""Public chain routes: height, block, blob, announce, mempool listing.

Read-only except /chain/announce, which only starts the single-flight sync thread
(it never writes the chain itself). The node policy - rate limits, the mempool
limits, the announce cooldown - stays in main and arrives through ChainContext.
"""

import hashlib
import json
import os
import re
import threading
import time
from typing import Any

from fastapi import HTTPException, Request

from dftnet import chain as chain_mod
from dftnet.core import log
from dftnet.core import reasons as rc
from dftnet.core import version as build_version
from dftnet.master import tx_gossip
from dftnet.protocol import consensus

from .app import Announce, TxSubmit, app
from .body_limit import BodyTimeout, BodyTooLarge, read_body_limited

TXID_RE = re.compile(r"[0-9a-f]{64}")

# element_dir -> (count, last block name, set of state_paths). The chain of
# another element may be served read-only to a peer that syncs it; this cache
# keeps the blob-reference check from opening every block on every download.
_ELEMENT_BLOBS_CACHE: dict[str, tuple[int, str, set]] = {}
_BLOCK_SHA_CACHE: dict[tuple[str, int, int], str] = {}
_BLOCK_SHA_LOCK = threading.Lock()


def _request_allows_cp2k_flag(request) -> bool:
    """The CP2K flag is trustworthy only inside the encrypted envelope.

    A direct handler call (request=None in tests / internal code) is allowed;
    an HTTP request needs the middleware marker `secure_channel` so a plaintext
    answer never claims verification (a MITM could forge a plain header/JSON).
    """
    if request is None:
        return True
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict):
        return bool(scope.get("secure_channel"))
    return False


def _cp2k_verified(seq: int, block_id: str, request) -> bool:
    """Is this exact block CP2K-verified locally and may the flag be shown?"""
    if not _request_allows_cp2k_flag(request):
        return False
    bid = str(block_id or "")
    if not bid:
        return False
    status = (_CTX.cfg.get("dft_status")
              if isinstance(_CTX.cfg, dict) else None)
    return bool(status is not None and hasattr(status, "cp2k_verified")
                and status.cp2k_verified(int(seq), bid))


def _file_sha256(path: str) -> str:
    """SHA-256 of the block zip, cached by (path, mtime_ns, size)."""
    try:
        st = os.stat(path)
    except OSError:
        return ""
    key = (str(path), int(st.st_mtime_ns), int(st.st_size))
    with _BLOCK_SHA_LOCK:
        cached = _BLOCK_SHA_CACHE.get(key)
    if cached is not None:
        return cached
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return ""
    value = digest.hexdigest()
    with _BLOCK_SHA_LOCK:
        if len(_BLOCK_SHA_CACHE) > 4096:
            _BLOCK_SHA_CACHE.clear()
        _BLOCK_SHA_CACHE[key] = value
    return value


def _has_chain(element_dir: str) -> bool:
    """Does this directory hold at least one chain block file?"""
    try:
        bdir = chain_mod.blocks_dir(element_dir)
        return any(n.endswith(".zip") for n in os.listdir(bdir))
    except OSError:
        return False


def _resolve_chain(request, element: str | None = None):
    """(element, element_dir) a read request asks for.

    No element or the configured one keeps the current chain (fast path).
    Another element is served from results/<element> when that chain exists on
    disk: a master may have built several chains (Cu, Fe, ...) and can hand
    an old one to a peer syncing it without switching its own work.
    """
    cfg = _CTX.cfg
    cfg_element = str(cfg.get("element") or "")
    cfg_dir = str(cfg.get("output_dir") or "")
    want = str(element or "").strip()
    if not want and request is not None:
        try:
            want = str(request.headers.get("x-chain-element") or "").strip()
        except Exception as e:  # noqa: BLE001 - a broken probe is no element
            log.event(f"[Chain] ! element header probe failed: "
                      f"{type(e).__name__}: {e}",
                      event="chain.element_header_failed", level="warn")
            want = ""
    if not want or want == cfg_element:
        return cfg_element, cfg_dir
    if not chain_mod.SYSTEM_RE.match(want):
        raise HTTPException(status_code=400, detail="bad element")
    root = os.path.dirname(cfg_dir.rstrip("/" + os.sep)) or "."
    candidate = os.path.join(root, want)
    try:
        inside = (os.path.commonpath([os.path.abspath(candidate),
                                      os.path.abspath(root)])
                  == os.path.abspath(root))
    except ValueError:
        inside = False
    if not inside or not _has_chain(candidate):
        raise HTTPException(status_code=404,
                            detail=f"no chain for element {want}")
    return want, candidate


def _used_blobs_for(element_dir: str) -> set:
    """State paths referenced by the blocks of an arbitrary element chain."""
    try:
        blocks = chain_mod.list_blocks(element_dir)
    except Exception:  # noqa: BLE001 - an unreadable chain serves no blob
        return set()
    if not blocks:
        return set()
    count = len(blocks)
    last = str(blocks[-1].get("name") or "")
    cached = _ELEMENT_BLOBS_CACHE.get(element_dir)
    if cached and cached[0] == count and cached[1] == last:
        return cached[2]
    if (cached and count > cached[0]
            and str(blocks[cached[0] - 1].get("name") or "") == cached[1]):
        used = set(cached[2])
        start = cached[0]
    else:
        used = set()
        start = 0
    for b in blocks[start:]:
        try:
            header = chain_mod.read_header(b["path"])
        except Exception as e:  # noqa: BLE001 - skip an unreadable header
            log.event(f"[Chain] ! header of {b.get('name')} is unreadable: "
                      f"{type(e).__name__}: {e}",
                      event="chain.header_unreadable", level="warn")
            continue
        rel = header.get("state_path")
        if isinstance(rel, str) and rel:
            used.add(rel)
    _ELEMENT_BLOBS_CACHE[element_dir] = (count, last, used)
    return used


def _reject_json_constant(value):
    """Refuse NaN/Infinity: they are not JSON and must not reach consensus."""
    raise ValueError(f"non-finite JSON constant: {value}")


class ChainContext:
    """What the chain routes need; wired once at start-up.

    The limits (`read_per_min`, `tx_per_min`, `peers_per_min`, `mempool_max_*`)
    are callables: the admin API changes them at runtime, and a value captured at
    import would keep the old number until restart.
    """

    def __init__(self, *, cfg, chain, blobs, mempool, mempool_lock, client_ip,
                 is_loopback, ip_rate_ok, bytes_rate_ok, local_head,
                 read_per_min, start_sync, tr, trf, busy=None,
                 tx_shape_problem=None, tx_input_keys=None, save_mempool=None,
                 tx_per_min=0, mempool_max_tx=0, mempool_max_bytes=0,
                 peers_per_min=None, is_peer_alive=None,
                 last_ok=None, sig_rate_ok=None, sig_per_min=None,
                 forks=None, push_allowed=None, push_block=None,
                 block_max_bytes=None, push_headers=None,
                 push_candidate_block=None) -> None:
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
        self.busy = busy
        self.tx_shape_problem = tx_shape_problem
        self.tx_input_keys = tx_input_keys
        self.save_mempool = save_mempool
        self.tx_per_min = tx_per_min
        self.mempool_max_tx = mempool_max_tx
        self.mempool_max_bytes = mempool_max_bytes
        self.peers_per_min = peers_per_min
        self.is_peer_alive = is_peer_alive
        self.last_ok = last_ok
        # Signature checks are the CPU cost of /tx/submit: a per-IP token bucket
        # charged per INPUT, not per request (audit 2026-12-03, section 7.5).
        self.sig_rate_ok = sig_rate_ok
        self.sig_per_min = sig_per_min
        # Competing branches (headers only). Optional so the route module can be
        # exercised without a master store.
        self.forks = forks
        # Push sync: who may push, the receiver of one block+state, the wire cap
        # of a block. Optional so the route module runs without a master store.
        self.push_allowed = push_allowed
        self.push_block = push_block
        self.push_headers = push_headers
        self.push_candidate_block = push_candidate_block
        self.block_max_bytes = block_max_bytes


_CTX: Any = None


def use(ctx: ChainContext) -> None:
    """Bind the routes to the master (called from main at import)."""
    global _CTX
    _CTX = ctx


@app.get("/tx/mempool")
def tx_mempool(request: Request = None, full: int = 0):  # type: ignore[assignment]
    """Mempool: txids only by default (public), bodies - from loopback.

    Full bodies of all tx are a memory amplifier: with a mempool of hundreds of
    MB any client without a login received a copy (audit-11, F-07).
    """
    if request is not None and not _CTX.ip_rate_ok(
            "mempool", _CTX.client_ip(request), _CTX.read_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                       "per minute", n=_CTX.read_per_min()))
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


@app.get("/tx/by-id/{txid}")
def tx_by_id(txid: str, request: Request = None):  # type: ignore[assignment]
    """One mempool transaction by id: the pull half of mempool sync.

    `/tx/mempool` is public but hands bodies to loopback only (a whole pool is
    a memory amplifier). A peer that missed a push fetches exactly the bodies
    it lacks, one per request, under the read budget of its IP - and every
    body is re-validated by `/tx/submit` on the receiving side.
    """
    if not TXID_RE.fullmatch(str(txid or "")):
        raise HTTPException(status_code=400, detail="bad txid")
    if request is not None and not _CTX.ip_rate_ok(
            "txid", _CTX.client_ip(request), _CTX.read_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                       "per minute", n=_CTX.read_per_min()))
    with _CTX.mempool_lock:
        tx = _CTX.mempool.txs.get(str(txid))
        tx = dict(tx) if isinstance(tx, dict) else None
    if tx is None:
        raise HTTPException(status_code=404, detail="unknown transaction")
    return {"txid": str(txid), "tx": tx}


@app.get("/chain/height")
def chain_height(request: Request = None, element: str | None = None):  # type: ignore[assignment]
    # Without a limit 300 requests held the index (audit-19, H-02).
    if request is not None and not _CTX.ip_rate_ok(
            "height", _CTX.client_ip(request), _CTX.read_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                       "per minute", n=_CTX.read_per_min()))
    wanted, element_dir = _resolve_chain(request, element)
    if element_dir == str(_CTX.cfg.get("output_dir") or ""):
        h, sha = _CTX.local_head()
    else:
        h, sha = chain_mod.local_head(element_dir)
    # forkid: two chains of one element are different chains (v18). A wallet
    # merges the mempools of masters of ITS chain, so it needs the identity, not
    # only the element (audit 6e0b05f, M-01).
    return {"element": wanted, "height": h, "head_sha256": sha,
            "protocol": consensus.PROTOCOL_VERSION,
            # The software subversion of the responder (git tag of the
            # commit, e.g. v32.0.65): carried by every ping, not consensus.
            "version": build_version.software_version(),
            # From the chain, not from the config: a master that bootstrapped
            # from a peer serves the identity of THAT chain.
            "forkid": _CTX.chain.forkid(element_dir)}


@app.get("/chain/header/{seq}")
def chain_header(seq: int, request: Request = None,  # type: ignore[assignment]
                 element: str | None = None):
    """Header only: a peer ranks a branch without downloading the block."""
    if request is not None and not _CTX.ip_rate_ok(
            "header", _CTX.client_ip(request), _CTX.read_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                       "per minute", n=_CTX.read_per_min()))
    if seq < 1:
        raise HTTPException(status_code=400, detail="bad height")
    _want, element_dir = _resolve_chain(request, element)
    found = _CTX.chain.index.block_by_seq(element_dir, int(seq))
    if found is None:
        raise HTTPException(status_code=404, detail="block not found")
    try:
        header = _CTX.chain.read_header(found["path"])
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"unreadable header: {e}")
    bid = str(header.get("block_id") or "")
    return {"header": header, "block_id": bid,
            "cp2k_verified": _cp2k_verified(int(seq), bid, request)}


@app.get("/chain/block-meta/{seq}")
def chain_block_meta(seq: int, request: Request = None,  # type: ignore[assignment]
                     element: str | None = None):
    """Light metadata of one block: no zip download for a CP2K flag or hash."""
    if request is not None and not _CTX.ip_rate_ok(
            "header", _CTX.client_ip(request), _CTX.read_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                       "per minute", n=_CTX.read_per_min()))
    if seq < 1:
        raise HTTPException(status_code=400, detail="bad height")
    _want, element_dir = _resolve_chain(request, element)
    found = _CTX.chain.index.block_by_seq(element_dir, int(seq))
    if found is None:
        raise HTTPException(status_code=404, detail="block not found")
    try:
        header = _CTX.chain.read_header(found["path"])
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"unreadable header: {e}")
    bid = str(header.get("block_id") or "")
    try:
        size = int(os.path.getsize(found["path"]))
    except OSError:
        size = 0
    return {
        "seq": int(seq),
        "block_id": bid,
        "cp2k_verified": _cp2k_verified(int(seq), bid, request),
        "size": size,
        "sha256": _file_sha256(found["path"]),
    }


@app.get("/utxo/snapshot")
def utxo_snapshot(seq: int = 0, request: Request = None):  # type: ignore[assignment]
    """The whole unspent set of one height, with its commitment.

    Any master may serve it: the answer carries `utxo_root` and every leaf, so
    the receiver rebuilds the root and compares it with the header of block
    `seq` (GET /chain/header/<seq>). A wrong set is refused, not trusted.
    """
    if request is not None and not _CTX.ip_rate_ok(
            "utxo", _CTX.client_ip(request), _CTX.read_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                            "per minute", n=_CTX.read_per_min()))
    if seq < 0:
        raise HTTPException(status_code=400, detail="bad height")
    out = _CTX.chain.snapshot(_CTX.cfg["output_dir"], seq or None)
    if not out.get("ok"):
        reason = str(out.get("reason") or "cannot serve the snapshot")
        raise HTTPException(status_code=404 if "no block" in reason
                            or "empty" in reason else 409, detail=reason)
    if request is not None:
        # The answer is capped in BYTES, not only in requests per minute: a
        # 100k-entry set is tens of MB (audit 2026-12-08, H-2). The size is the
        # ACTUAL serialized document, not `count * 400`: a policy may be up to
        # 4 KiB, so the old estimate undercharged a response up to ~10x (audit
        # 2026-12-09, L-01).
        size = len(json.dumps(out, ensure_ascii=False).encode("utf-8"))
        if not _CTX.bytes_rate_ok("utxo", _CTX.client_ip(request), size):
            raise HTTPException(status_code=429,
                                detail=_CTX.tr("too many UTXO bytes per minute"))
    return out


@app.get("/utxo/proof")
def utxo_proof(key: str, seq: int = 0, request: Request = None):  # type: ignore[assignment]
    """Inclusion proof of one unspent output (`key=txid:vout`).

    The answer is the leaf, its position and the sibling path; the receiver
    checks it against `utxo_root` from the header of the same height.
    """
    if request is not None and not _CTX.ip_rate_ok(
            "utxo", _CTX.client_ip(request), _CTX.read_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                            "per minute", n=_CTX.read_per_min()))
    if seq < 0:
        raise HTTPException(status_code=400, detail="bad height")
    out = _CTX.chain.proof(_CTX.cfg["output_dir"], seq or None, key)
    if not out.get("ok"):
        raise HTTPException(status_code=404, detail=str(out.get("reason")
                                                        or "no proof"))
    if request is not None and not _CTX.bytes_rate_ok(
            "utxo", _CTX.client_ip(request), 8192):
        raise HTTPException(status_code=429,
                            detail=_CTX.tr("too many UTXO bytes per minute"))
    return out


@app.get("/chain/forks")
def chain_forks(request: Request = None,  # type: ignore[assignment]
                element: str | None = None):
    """Diagnostics: competing branches (headers only), heaviest first.

    A candidate is not chain data: it has not been recomputed and is never
    served as a block. The panel shows this under an advanced button.
    """
    if request is not None and not _CTX.ip_rate_ok(
            "forks", _CTX.client_ip(request), _CTX.read_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                       "per minute", n=_CTX.read_per_min()))
    _want, element_dir = _resolve_chain(request, element)
    height, head = chain_mod.local_head(element_dir)
    if _CTX.forks is None:
        return {"ok": True, "height": height, "head": head, "branches": []}
    return _CTX.forks.summary(element_dir, height, head)


@app.get("/chain/block/{seq}")
def chain_block(seq: int, request: Request = None,  # type: ignore[assignment]
                element: str | None = None):
    if request is not None and not _CTX.ip_rate_ok(
            "chain", _CTX.client_ip(request), _CTX.read_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                       "per minute", n=_CTX.read_per_min()))
    from fastapi.responses import FileResponse
    _want, element_dir = _resolve_chain(request, element)
    for b in _CTX.chain.list_blocks(element_dir):
        if b["seq"] == seq:
            try:
                size = os.path.getsize(b["path"])
            except OSError:
                size = 0
            if request is not None and not _CTX.bytes_rate_ok(
                    "block", _CTX.client_ip(request), size):
                raise HTTPException(status_code=429,
                                    detail=_CTX.tr("too many chain bytes per minute"))
            headers = {}
            bid = str(b.get("block_id") or "")
            if _cp2k_verified(int(seq), bid, request):
                headers["X-CP2K-Verified"] = bid
            return FileResponse(b["path"], media_type="application/zip",
                                filename=b["name"], headers=headers or None)
    raise HTTPException(status_code=404, detail="block not found")


@app.get("/chain/blob/{sha}")
def chain_blob(sha: str, request: Request = None,  # type: ignore[assignment]
               element: str | None = None):
    if request is not None and not _CTX.ip_rate_ok(
            "blob", _CTX.client_ip(request), _CTX.read_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                       "per minute", n=_CTX.read_per_min()))
    from fastapi.responses import FileResponse
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise HTTPException(status_code=400, detail="bad sha256")
    _want, element_dir = _resolve_chain(request, element)
    rel = f"blobs/{sha}.wfn"
    # Serve only what an accepted block references: otherwise the node turns
    # into a file sharing service for whatever was fetched via a redirect (H-01).
    if element_dir == str(_CTX.cfg.get("output_dir") or ""):
        with _CTX.blobs.lock:
            used = rel in _CTX.blobs.used
    else:
        used = rel in _used_blobs_for(element_dir)
    if not used:
        raise HTTPException(status_code=404, detail="blob not found")
    path = os.path.join(_CTX.chain.blobs_dir(element_dir), f"{sha}.wfn")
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


@app.post("/chain/push")
async def chain_push(seq: int = 0, height: int = 0, verified: str = "",
                     request: Request = None):  # type: ignore[assignment]
    """A peer pushes one block together with its state (see master.push).

    The receiver's answer is the sender's map: {"ok": true, "height": N} moves it
    on, a refusal says where the receiver actually is. The expensive part (CP2K
    recomputation) runs in a thread pool, never on the event loop.
    """
    if request is None or seq < 1:
        raise HTTPException(status_code=400, detail="bad sequence")
    client = _CTX.client_ip(request)
    if not _CTX.ip_rate_ok("push", client, _CTX.read_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many pushes: at most {n} "
                                       "per minute", n=_CTX.read_per_min()))
    local, _head = _CTX.local_head()
    if _CTX.push_allowed is not None and not _CTX.push_allowed(client, local):
        raise HTTPException(status_code=403,
                            detail="a push to an empty chain must come from a "
                                   "configured peer")
    if seq <= local:
        return {"ok": True, "height": local, "duplicate": True}
    if seq != local + 1:
        return {"ok": False, "height": local, "reason": "not the next block"}
    cap = int(_CTX.block_max_bytes() if _CTX.block_max_bytes
              else 8 * 1024 * 1024)
    try:
        body = await read_body_limited(request, cap, 60.0)
    except BodyTimeout:
        raise HTTPException(status_code=408, detail="push body read timeout")
    except BodyTooLarge:
        raise HTTPException(status_code=413, detail="push body too large")
    if not body:
        raise HTTPException(status_code=400, detail="empty push")
    if _CTX.push_block is None:
        raise HTTPException(status_code=503, detail="push is not configured")
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(_CTX.push_block, seq, body, client, height,
                                   verified)


@app.post("/chain/push/headers")
async def chain_push_headers(request: Request = None):  # type: ignore[assignment]
    """A pushing peer announces a competing branch (see master.push).

    A node behind NAT cannot be fetched from, so its branch headers arrive
    over the push channel. The receiver validates them and ranks the branch
    against its CP2K-verified work; only a branch worth a deep check is then
    staged block by block at /chain/push/block.
    """
    if request is None:
        raise HTTPException(status_code=400, detail="bad request")
    client = _CTX.client_ip(request)
    if not _CTX.ip_rate_ok("push", client, _CTX.read_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many pushes: at most {n} "
                                       "per minute", n=_CTX.read_per_min()))
    if _CTX.push_headers is None:
        raise HTTPException(status_code=503, detail="push is not configured")
    try:
        body = await read_body_limited(request, 1024 * 1024, 30.0)
    except BodyTimeout:
        raise HTTPException(status_code=408, detail="push body read timeout")
    except BodyTooLarge:
        raise HTTPException(status_code=413, detail="push body too large")
    if not body:
        raise HTTPException(status_code=400, detail="empty push")
    try:
        payload = json.loads(body, parse_constant=_reject_json_constant)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="push body is not JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="push body is not an object")
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(_CTX.push_headers, payload, client)


@app.post("/chain/push/block")
async def chain_push_candidate_block(seq: int = 0, tip: str = "",
                                     request: Request = None):  # type: ignore[assignment]
    """One block + state of a pushed competing branch (staging only)."""
    if request is None or seq < 1 or not re.fullmatch(r"[0-9a-f]{64}", str(tip or "")):
        raise HTTPException(status_code=400, detail="bad branch block")
    client = _CTX.client_ip(request)
    if not _CTX.ip_rate_ok("push", client, _CTX.read_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many pushes: at most {n} "
                                       "per minute", n=_CTX.read_per_min()))
    if _CTX.push_candidate_block is None:
        raise HTTPException(status_code=503, detail="push is not configured")
    cap = int(_CTX.block_max_bytes() if _CTX.block_max_bytes
              else 8 * 1024 * 1024)
    try:
        body = await read_body_limited(request, cap, 60.0)
    except BodyTimeout:
        raise HTTPException(status_code=408, detail="push body read timeout")
    except BodyTooLarge:
        raise HTTPException(status_code=413, detail="push body too large")
    if not body:
        raise HTTPException(status_code=400, detail="empty push")
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(
        _CTX.push_candidate_block, seq, tip, body, client)


@app.post("/chain/announce")
def chain_announce(a: Announce, request: Request = None):  # type: ignore[assignment]
    if request is not None and not _CTX.ip_rate_ok(
            "announce", _CTX.client_ip(request), _CTX.read_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many announcements: at most {n} "
                                       "per minute", n=_CTX.read_per_min()))
    if a.element and a.element != _CTX.cfg["element"]:
        return {"ok": False, "reason": "element mismatch"}
    local, _ = _CTX.local_head()
    started = False
    if a.height > local:
        started = _CTX.start_sync("announce")
    return {"ok": True, "local": local, "sync_started": started}


def tx_shape_problem(tx: dict, *, tr, trf) -> str | None:
    """Cheap check of the transaction SHAPE before reading the chain.

    validate_tx() needs the UTXO, and building it is the most expensive part of
    /tx/submit. Garbage (wrong type, no inputs, a string amount) is rejected
    here, before it reaches the disk.
    """
    if not isinstance(tx, dict):
        return tr("tx is not an object")
    shape = chain_mod.tx_shape_problems(tx)
    if shape:
        return "; ".join(shape[:2])
    if tx.get("type") != "transfer":
        return tr("transaction is not a transfer")
    inputs = tx.get("inputs")
    if not isinstance(inputs, list) or not inputs:
        return tr("no inputs")
    if len(inputs) > chain_mod.MAX_INPUTS_PER_TX:
        return trf("too many inputs ({n})", n=len(inputs))
    for i in inputs:
        if not isinstance(i, dict):
            return tr("input is not an object")
        tid = i.get("txid")
        if not isinstance(tid, str) or not TXID_RE.fullmatch(tid):
            return tr("input txid is not 64 hex")
        if type(i.get("vout")) is not int or i["vout"] < 0:
            return tr("input vout is not an integer >= 0")
    try:
        size = len(json.dumps(tx, separators=(",", ":")))
    except (TypeError, ValueError):
        return tr("tx does not serialize")
    if size > chain_mod.MAX_TX_BYTES:
        return trf("tx is larger than {max} bytes ({size})",
                   max=chain_mod.MAX_TX_BYTES, size=size)
    outputs = tx.get("outputs")
    if not isinstance(outputs, list) or not outputs:
        return tr("no outputs")
    if len(outputs) > chain_mod.MAX_OUTPUTS_PER_TX:
        return trf("too many outputs ({n})", n=len(outputs))
    for o in outputs:
        if not isinstance(o, dict):
            return tr("output is not an object")
        if type(o.get("value")) is not int:
            return tr("output value is not an integer")
        policy_problems = chain_mod.policy_problems(o.get("policy"))
        if policy_problems:
            return policy_problems[0]
    return None


@app.post("/tx/submit")
def tx_submit(req: TxSubmit, request: Request = None):  # type: ignore[assignment]
    if request is not None and not _CTX.ip_rate_ok(
            "tx", _CTX.client_ip(request), _CTX.tx_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many transactions: at most {n} "
                                       "per minute from one IP",
                                       n=_CTX.tx_per_min()))
    if _CTX.busy.is_set():
        return {"status": "busy", "reason": "master is syncing"}
    tx = dict(req.tx or {})
    shape = tx_shape_problem(tx, tr=_CTX.tr, trf=_CTX.trf)
    if shape:
        return {"status": "rejected", "reason": shape,
                "code": rc.codes_of(_CTX.chain.tx_shape_problems(tx))}
    # One request may carry 512 inputs, and every input costs a signature check:
    # the request rate alone is not a CPU limit (audit 2026-12-03, section 7.5).
    inputs = tx.get("inputs")
    n_inputs = len(inputs) if isinstance(inputs, list) else 0
    if (n_inputs and _CTX.sig_rate_ok is not None
            and request is not None
            and not _CTX.sig_rate_ok(_CTX.client_ip(request), n_inputs)):
        return {"status": "rejected", "code": [rc.QUOTA],
                "reason": _CTX.tr("too many signature checks from one IP")}
    # A replay of a known tx must not re-verify 512 signatures
    # (audit-17, M-1).
    known_tid = _CTX.chain.txid_of(tx)
    with _CTX.mempool_lock:
        if known_tid in _CTX.mempool.txs and _CTX.mempool.txs[known_tid] == tx:
            return {"status": "accepted", "txid": known_tid}
    # Consensus only: coinbase maturity is COINBASE_MATURITY, ordinary outputs
    # have no extra requirement. The wallet's own confirmations policy decides
    # what IT spends, but the master must relay any valid transaction.
    # A view, not a dict: /tx/submit needs outputs of this transaction only.
    utxo = _CTX.chain.utxo_view(_CTX.cfg["output_dir"])
    ok, problems = _CTX.chain.validate_tx(tx, _CTX.cfg["output_dir"],
                                         confirmations=0, utxo=utxo)
    if not ok:
        return {"status": "rejected", "reason": "; ".join(problems[:5]),
                "code": rc.codes_of(problems)}

    canonical = _CTX.chain.txid_of(tx)
    if tx.get("txid") and tx["txid"] != canonical:
        return {"status": "rejected",
                "reason": _CTX.tr("txid does not match the body")}
    tx["txid"] = canonical
    tid = canonical
    fee = _CTX.chain.tx_fee_safe(tx, utxo)
    fee = 0 if fee is None else fee
    keys = _CTX.tx_input_keys(tx)

    evicted = None
    with _CTX.mempool_lock:
        # 1) Conflict (same input): only a more expensive tx may replace it.
        clash = [t for t, other in _CTX.mempool.txs.items()
                 if other is not tx and (_CTX.tx_input_keys(other) & keys)]
        if clash:
            old_fee = 0
            for t in clash:
                f = _CTX.chain.tx_fee_safe(_CTX.mempool.txs[t], utxo)
                old_fee += max(0, f or 0)
            if fee <= old_fee:
                return {"status": "rejected",
                        "reason": _CTX.trf("replacement must be more expensive: "
                                      "conflicting fee {old}, yours {new}",
                                      old=old_fee, new=fee),
                        "code": rc.REPLACE_TOO_CHEAP}

        # 2) Size limit: evict the cheapest tx if the new one is more expensive.
        #    Conflicts go away by themselves - they are not counted or chosen.
        # Limits: by count AND by bytes. Evict the cheapest until the new one
        # fits; conflicting ones go away by themselves (audit-13, M-2).
        size = _CTX.chain.tx_wire_size(tx)
        evicted = None
        while tid not in _CTX.mempool.txs and (
                len(_CTX.mempool.txs) - len(clash) >= _CTX.mempool_max_tx()
                or _CTX.mempool.total_bytes() + size > _CTX.mempool_max_bytes()):
            cheapest_tid, cheapest_fee = None, None
            for t, other in _CTX.mempool.txs.items():
                if t in clash:
                    continue
                f = _CTX.chain.tx_fee_safe(other, utxo)
                f = -1 if f is None else f
                if cheapest_fee is None or f < cheapest_fee:
                    cheapest_tid, cheapest_fee = t, f
            if cheapest_tid is None or cheapest_fee is None or fee <= cheapest_fee:
                return {"status": "rejected",
                        "reason": _CTX.trf("mempool is full: minimum fee {cheapest}, "
                                      "yours {fee}",
                                      cheapest=cheapest_fee, fee=fee),
                        "code": rc.MEMPOOL_FULL}
            _CTX.mempool.drop(cheapest_tid)
            evicted = cheapest_tid

        for t in clash:
            _CTX.mempool.drop(t)
        _CTX.mempool.put(tid, tx)

    _CTX.save_mempool()
    # The mempool is node-local: announce a NEWLY accepted transfer to the
    # peers so the wallet's one submission reaches every master (the receiving
    # /tx/submit re-validates it). A known txid returned above and is never
    # re-announced, so a loop stops at the second hop.
    tx_gossip.publish(_CTX.cfg, tx)
    if clash:
        log.event(f"[Master] mempool: {len(clash)} conflicting tx replaced by a "
                  f"more expensive {tid[:12]}...",
                  event="tx.replaced", count=len(clash), txid=tid[:12])
    if evicted:
        log.event(f"[Master] mempool: cheap tx evicted {evicted[:12]}... "
                  f"(new fee {fee})",
                  event="tx.evicted", level="warn", count=len(evicted), fee=fee)
    log.event(f"[Master] tx {tid[:12]}... accepted into mempool (fee {fee})",
              event="tx.accepted", txid=tid[:12], fee=fee)
    return {"status": "accepted", "txid": tid}


@app.get("/work/height")
def work_height(element: str, request: Request = None):  # type: ignore[assignment]
    """
    Public status: "do you support the element, what is the chain height?".

    A worker is NOT registered here: a worker_id without a signature is a free
    right to DFT runs at the master's expense. Delivery of a ready result to
    another master: POST /register-worker (signed) -> /submit-result ready.
    """
    if request is not None and not _CTX.ip_rate_ok(
            "height", _CTX.client_ip(request), _CTX.read_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                       "per minute", n=_CTX.read_per_min()))
    if element != _CTX.cfg["element"]:
        raise HTTPException(status_code=404,
                            detail=_CTX.trf("element {element} is not supported",
                                       element=element))
    if _CTX.busy.is_set():
        return {"status": "busy", "reason": "master is syncing"}
    h, sha = _CTX.local_head()
    return {"status": "ok", "element": element, "height": h,
            "head_sha256": sha}


@app.get("/peers")
def peers_public(request: Request = None):  # type: ignore[assignment]
    """
    Public list of master addresses - what workers need for gossip.
    No secret: these are exactly the URLs the master reports to workers anyway.
    """
    if request is not None and not _CTX.ip_rate_ok(
            "peers", _CTX.client_ip(request), _CTX.peers_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                       "per minute", n=_CTX.peers_per_min()))
    height, _sha = _CTX.local_head()
    peers = [str(p) for p in (_CTX.cfg.get("peers") or []) if str(p).strip()]
    return {"element": _CTX.cfg["element"], "height": height, "peers": peers,
            "protocol": consensus.PROTOCOL_VERSION,
            "version": build_version.software_version()}


@app.get("/get_masters")
def get_masters(request: Request = None, element: str | None = None,  # type: ignore[assignment]
                limit: int = 8):
    """Live masters for workers and peers (gossip, Gnutella-like exchange).

    Only those that answered a ping no later than PEER_ALIVE_SEC are returned,
    freshest first. A worker is a client without a port, so it has nowhere else
    to learn about masters.
    """
    if request is not None and not _CTX.ip_rate_ok(
            "get_masters", _CTX.client_ip(request), _CTX.peers_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} "
                                       "per minute", n=_CTX.peers_per_min()))
    if element and element != _CTX.cfg["element"]:
        raise HTTPException(status_code=404,
                            detail=_CTX.trf("element {element} is not supported",
                                       element=element))
    now = time.time()
    alive = [p for p in (_CTX.cfg.get("peers") or [])
             if _CTX.is_peer_alive(p, now)]
    alive.sort(key=lambda p: -_CTX.last_ok(p))
    limit = max(1, min(int(limit or 8), 32))
    h, _sha = _CTX.local_head()
    return {"element": _CTX.cfg["element"], "height": h,
            "protocol": consensus.PROTOCOL_VERSION,
            "version": build_version.software_version(),
            "masters": alive[:limit]}
