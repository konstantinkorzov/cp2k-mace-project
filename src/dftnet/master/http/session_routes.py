"""Session routes: the node hello, upload tickets and worker heartbeats.

All three are about the right to speak for a worker_id: the public key with its
self-signature (TOFU), a one-time ticket for a state upload, and the sign of life
that keeps a lease. Policy (rate limits, TTL, lease) stays in main and arrives
through SessionContext.
"""

from typing import Any

from fastapi import HTTPException, Request

from .app import app


class SessionContext:
    """What the session routes need; wired once at start-up."""

    def __init__(self, *, secure, hello_payload, ip_rate_ok, client_ip,
                 hello_per_min, auth_worker, rate_limit, issue_ticket,
                 ticket_ttl, state, lock, lease_sec, tr, trf) -> None:
        self.secure = secure
        self.hello_payload = hello_payload
        self.ip_rate_ok = ip_rate_ok
        self.client_ip = client_ip
        self.hello_per_min = hello_per_min
        self.auth_worker = auth_worker
        self.rate_limit = rate_limit
        self.issue_ticket = issue_ticket
        self.ticket_ttl = ticket_ttl
        self.state = state
        self.lock = lock
        self.lease_sec = lease_sec
        self.tr = tr
        self.trf = trf


_CTX: Any = None


def use(ctx: SessionContext) -> None:
    """Bind the routes to the master (called from main at import)."""
    global _CTX
    _CTX = ctx


@app.get("/secure/hello")
def secure_hello(request: Request = None):  # type: ignore[assignment]
    """Node public key + self-signature: the client remembers it (TOFU).

    The endpoint is public (the key is needed before acquaintance), but a signature is ~10 ms CPU:
    without a limit 100 rps occupy a core (audit 11, F-05).
    """
    if _CTX.secure is None:
        raise HTTPException(status_code=503,
                            detail=_CTX.tr("cryptography is not installed"))
    if request is not None and not _CTX.ip_rate_ok(
            "hello", _CTX.client_ip(request), _CTX.hello_per_min()):
        raise HTTPException(status_code=429,
                            detail=_CTX.trf("too many requests: at most {n} per "
                                       "minute from one IP", n=_CTX.hello_per_min()))
    try:
        return _CTX.hello_payload()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(e))


@app.post("/state-ticket")
def state_ticket(worker_id: str, session: str | None = None,
                 struct_id: str | None = None):
    """Ticket for one .wfn upload (the session is checked and never exposed again)."""
    _CTX.auth_worker(worker_id, session)
    # A ticket is a free resource: without a limit the dict grew as TTL x request
    # rate (audit 12, L-01).
    _CTX.rate_limit("ticket", str(worker_id), 6.0)
    return {"ticket": _CTX.issue_ticket(worker_id), "ttl": _CTX.ticket_ttl}


@app.get("/heartbeat")
def heartbeat(worker_id: str, session: str | None = None):
    """Worker sign of life (every 30 s, including during a CP2K run).

    Without a heartbeat the master considers the worker lost after _CTX.lease_sec
    and returns its task to the queue. The session is mandatory: a foreign heartbeat
    would extend the hold on someone else task.
    """
    with _CTX.lock:
        if worker_id not in _CTX.state.registered_workers:
            return {"status": "unknown",
                    "message": _CTX.tr("worker is not registered")}
        try:
            _CTX.auth_worker(worker_id, session)
        except HTTPException as e:  # noqa: PERF203
            return {"status": "unauthorized", "message": str(e.detail)}
        return {
            "status": "ok",
            "lease_sec": _CTX.lease_sec,
            "active": [sid for sid, info in _CTX.state.active_tasks.items()
                       if info["worker_id"] == worker_id],
        }
