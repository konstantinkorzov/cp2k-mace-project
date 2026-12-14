"""State upload: the streamed path a worker's result comes back by.

/submit-state streams a state file to disk with quotas charged before the first
byte. The template result itself arrives on /submit-template-result; this route
only stores the state the master later verifies. It needs the session/auth/quota
plumbing that arrives through SubmitContext.
"""

import time
from typing import Any

from fastapi import HTTPException, Request

from dftnet import chain as chain_mod
from dftnet.core import log
from dftnet.master import states as state_files
from dftnet.protocol import consensus

from .app import app


class SubmitContext:
    """What the state upload route needs; wired once at start-up."""

    def __init__(self, *, cfg, state, struct_id_re, auth_worker, rate_limit,
                 consume_ticket, is_loopback, client_ip, state_rate_sec,
                 state_limits, quota_left, quota_ok, quota_refund,
                 incoming_sweep, incoming_trim, read_timeout, tr, trf) -> None:
        self.cfg = cfg
        self.state = state
        self.struct_id_re = struct_id_re
        self.auth_worker = auth_worker
        self.rate_limit = rate_limit
        self.consume_ticket = consume_ticket
        self.is_loopback = is_loopback
        self.client_ip = client_ip
        self.state_rate_sec = state_rate_sec
        self.state_limits = state_limits
        self.quota_left = quota_left
        self.quota_ok = quota_ok
        self.quota_refund = quota_refund
        self.incoming_sweep = incoming_sweep
        self.incoming_trim = incoming_trim
        self.read_timeout = read_timeout
        self.tr = tr
        self.trf = trf


_CTX: Any = None


def use(ctx: SubmitContext) -> None:
    """Bind the route to the master (called from main at import)."""
    global _CTX
    _CTX = ctx


def state_size_n(cfg: dict) -> int:
    """The atom count the upload size limit is derived from.

    v30.1 offers templates of up to three sizes above the chain floor; a state
    can belong to any of them, so the limit uses the largest candidate of this
    height (the quota windows still bound one worker, IP and node).
    """
    out_dir = cfg["output_dir"]
    height = chain_mod.next_seq(out_dir) - 1
    step = max(1, int(cfg.get("formula_size") or 1))
    floor_n = chain_mod.floor_n_at(out_dir, height, step)
    return min(int(consensus.V17_MAX_ATOMS), int(floor_n) + 2 * step)


@app.post("/submit-state")
async def submit_state(request: Request, worker_id: str | None = None,
                       session: str | None = None, struct_id: str = "",
                       ticket: str | None = None):
    """
    State file acceptance as a stream (application/octet-stream).

    wfn used to travel as base64 inside JSON: a 0.6 GB state became
    0.8 GB of text parsed entirely into memory by both the worker and the master.
    Here the body is written to disk in chunks, hashed on the fly and limited by
    the state budget for the current cluster size.

    Answer: {"status": "ok", "sha256": ..., "size": ...}. Then the worker sends
    state_sha256 in its template result.
    """
    # Main path: a one-time ticket issued over the encrypted channel
    # (POST /state-ticket checks the session and issues a 120 s ticket).
    # The ticket is one-time and already proves the right to speak for worker_id,
    # so the session is not required here - the worker does not send it.
    if ticket:
        resolved = _CTX.consume_ticket(ticket)
        if not resolved:
            raise HTTPException(status_code=403,
                                detail=_CTX.tr("ticket is invalid or expired"))
        worker_id = resolved
        rec = _CTX.state.registered_workers.get(worker_id)
        if not rec:
            raise HTTPException(status_code=400,
                                detail=_CTX.tr("unknown worker"))
        rec["last_seen"] = time.time()
    else:
        # Without a ticket - only from this machine (panel, old client). Otherwise
        # a session captured on the LAN would allow state upload.
        if not _CTX.is_loopback(request):
            raise HTTPException(
                status_code=403,
                detail=_CTX.tr("state upload without a ticket is allowed only from "
                          "loopback; a worker must get a ticket at "
                          "POST /state-ticket"))
        _CTX.auth_worker(worker_id, session)
    if not isinstance(struct_id, str) or not _CTX.struct_id_re.match(struct_id):
        raise HTTPException(status_code=400,
                            detail=_CTX.tr("invalid struct_id"))

    _CTX.rate_limit("state", str(worker_id), _CTX.state_rate_sec)
    # The state limit grows as n^2: for a composite system (formula_size = 5)
    # the atom count must include the formula unit, otherwise an honest wfn is
    # refused (audit 19, F-03).
    n = state_size_n(_CTX.cfg)
    client_ip = _CTX.client_ip(request)
    # The quota remainder limits the stream BEFORE writing: otherwise a chunked upload
    # without Content-Length wrote up to 15 GiB to disk and refused afterwards
    # (audit 15, M-02). Quota windows are computed from the state size of the current
    # system, not from fixed 2 GiB (audit 20, H-02).
    base_limits = _CTX.state_limits(n)
    left = _CTX.quota_left(str(worker_id), client_ip, n_atoms=n)
    if left <= 0:
        raise HTTPException(status_code=429,
                            detail=_CTX.tr("state upload quota exhausted"))
    limit = min(consensus.max_state_bytes(n), left)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413,
                            detail=_CTX.trf("state file is larger than {limit} bytes "
                                       "(state limit or quota remainder, n={n})",
                                       limit=limit, n=n))
    # Reserve the maximum under the lock: otherwise N parallel chunked uploads
    # get the same remainder and together write N x limit (audit 16, L-02).
    if not _CTX.quota_ok(str(worker_id), limit, ip=client_ip, n_atoms=n):
        raise HTTPException(status_code=429,
                            detail=_CTX.tr("state upload quota exhausted"))
    reserved = limit

    try:
        sha, total = await state_files.stream_to_incoming(
            request.stream(), state_files.incoming_dir(_CTX.cfg["output_dir"]),
            limit=limit, chunk_timeout=_CTX.read_timeout,
            total_timeout=state_files.STATE_UPLOAD_TOTAL_TIMEOUT)
    except state_files.UploadTimeout:
        # A client that stops sending used to hold a .part file, a connection,
        # a reserved quota and a worker task forever (audit 2026-12-03, A-03).
        _CTX.quota_refund(str(worker_id), reserved, client_ip)
        raise HTTPException(status_code=408,
                            detail=_CTX.tr("state upload timeout"))
    except state_files.UploadTooLarge:
        _CTX.quota_refund(str(worker_id), reserved, client_ip)
        raise HTTPException(status_code=413,
                            detail=_CTX.trf("state file is larger than {limit} bytes "
                                       "(n={n})", limit=limit, n=n))
    except state_files.UploadEmpty:
        _CTX.quota_refund(str(worker_id), reserved, client_ip)
        raise HTTPException(status_code=400, detail=_CTX.tr("empty body"))
    except Exception as e:  # noqa: BLE001
        _CTX.quota_refund(str(worker_id), reserved, client_ip)
        raise HTTPException(status_code=500, detail=str(e))

    _CTX.incoming_sweep()
    # Exactly total was charged: return the unused reserve.
    if int(total) < reserved:
        _CTX.quota_refund(str(worker_id), reserved - int(total), client_ip)
    removed = _CTX.incoming_trim(max_bytes=base_limits[3])
    if removed:
        log.event(f"[Master] incoming: removed {removed} old uploads (directory limit)",
                  event="state.uploads_trimmed", count=removed)
    log.event(f"[Master] state from {worker_id}: {struct_id}, {total} bytes, "
              f"sha {sha[:12]}...",
              event="state.received", worker=worker_id, task=struct_id,
              bytes=int(total))
    return {"status": "ok", "sha256": sha, "size": total}
