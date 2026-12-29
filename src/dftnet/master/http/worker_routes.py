"""Worker registration: the proof-of-key handshake.

A worker_id without a signature is a free right to DFT runs at the master's
expense, so registration needs a nonce from /register-challenge signed with the
key of the address. The reply shapes and the refusal codes are unchanged; the
policy (nonce TTL, signature prefix, limits) stays in main and arrives through
WorkerContext.
"""

from typing import Any

from fastapi import HTTPException, Request

from .app import WorkerRegistration, app


class WorkerContext:
    """What the registration routes need; wired once at start-up."""

    def __init__(self, *, issue_nonce, nonce_ttl, sign_prefix,
                 verify_registration, register_worker, client_ip,
                 tr, trf) -> None:
        self.issue_nonce = issue_nonce
        self.nonce_ttl = nonce_ttl
        self.sign_prefix = sign_prefix
        self.verify_registration = verify_registration
        self.register_worker = register_worker
        self.client_ip = client_ip
        self.tr = tr
        self.trf = trf


_CTX: Any = None


def use(ctx: WorkerContext) -> None:
    """Bind the routes to the master (called from main at import)."""
    global _CTX
    _CTX = ctx


@app.get("/register-challenge")
@app.post("/register-challenge")
def register_challenge():
    """One-time nonce for registration.

    Two methods: an unencrypted client (loopback) asks with GET, while
    an encrypted one sends a POST envelope - inside the envelope the method is also POST,
    and the route used to answer 405, so encrypted registration did not
    work at all.
    """
    return {"nonce": _CTX.issue_nonce(), "ttl": _CTX.nonce_ttl,
            "sign_prefix": _CTX.sign_prefix.decode("ascii")}


@app.post("/register-worker")
def register_worker(reg: WorkerRegistration, request: Request = None):  # type: ignore[assignment]
    """
    Registration only with proof of key: a nonce from /register-challenge,
    signed by the private key of the address pubkey_hash.

    Without a signature registration is free: a script fills thousands of workers
    (master memory), takes tasks and never computes them. Hence 403.
    """
    if not (reg.nonce and reg.signature and reg.public_key and reg.pubkey_hash):
        raise HTTPException(
            status_code=403,
            detail=_CTX.tr("registration requires a nonce signature: GET "
                      "/register-challenge -> sign 'cp2k-mace-register:'+nonce "
                      "-> POST here"))
    # Only an explicit False means the pool-style claim (a worker that names
    # an address without holding its keys). A missing field is the legacy
    # proven mode: old clients send no such field at all.
    proven = getattr(reg, "payout_proven", True) is not False
    reason = _CTX.verify_registration(reg.nonce, reg.public_key,
                                  reg.pubkey_hash, reg.signature,
                                  reg.pq_public_key, proven=proven)
    if reason:
        raise HTTPException(status_code=403,
                            detail=_CTX.trf("registration not confirmed: {reason}",
                                       reason=reason))
    # The node key comes from the authenticated envelope, not from the body: a
    # second worker on the same wallet gets its own slot, a restart reconnects.
    scope = getattr(request, "scope", None) or {}
    node_id = str(scope.get("secure_from") or "").strip().lower() or None
    return _CTX.register_worker(reg.name, reg.pubkey_hash, reg.public_key,
                            verified=True, node_id=node_id,
                            payout_proven=proven,
                            protocol=reg.protocol, version=reg.version,
                            ip=_CTX.client_ip(request) if request is not None else None)


@app.get("/register-worker")
def register_worker_get():
    """The legacy v1 path (worker_id without a key) is closed."""
    raise HTTPException(
        status_code=410,
        detail=_CTX.tr("GET /register-worker no longer issues a worker_id: use "
                  "POST with a nonce signature (GET /register-challenge)"))
