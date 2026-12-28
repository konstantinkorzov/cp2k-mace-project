"""HTTP guards: body size, registration rate, admin access.

The three middlewares that run before any route. Limits and counters stay node
policy in main and arrive through GuardContext; the list of routes that need a
buffered body sits here, next to the guard that uses it.
"""

import hmac
import os
from typing import Any

from .app import app
from .body_limit import (
    TEMPLATE_BODY_MAX_BYTES,
    TEMPLATE_STATUS_BODY_MAX_BYTES,
    BodyTimeout,
    BodyTooLarge,
    read_body_limited,
)

ADMIN_LOOPBACK = ("127.0.0.1", "::1", "localhost")


def admin_token() -> str:
    """Token for the remote admin API, read per call (tests flip the env)."""
    return os.environ.get("MASTER_ADMIN_TOKEN", "").strip()


def admin_allowed(host: str, token: str | None = None) -> bool:
    """Admin API: locally always, externally only with MASTER_ADMIN_TOKEN."""
    if (host or "") in ADMIN_LOOPBACK:
        return True
    secret = admin_token()
    if not secret or not token:
        return False
    return hmac.compare_digest(str(token), secret)

BODY_GUARD_PATHS = ("/register-worker", "/state-ticket", "/submit-result",
                    "/submit-template-result", "/get-template",
                    "/template-status",
                    "/tx/submit", "/chain/announce", "/admin")

# Body limits per route: the guard uses these before any parsing. The inline
# frame has its own cap in the entry point; a large state is streamed through
# /submit-state instead of travelling inside JSON.
JSON_BODY_MAX_BYTES = 8 * 1024 * 1024        # regular JSON (config, tx)
TX_SUBMIT_MAX_BYTES = 1 * 1024 * 1024        # a valid tx <= MAX_TX_BYTES (512 KB)
SUBMIT_RESULT_MAX_BYTES = 12 * 1024 * 1024   # 8 MiB base64 + headroom


def body_limit_bytes(path: str | None = None) -> int:
    """Body limit for a route; everything else uses the JSON default."""
    tail = str(path or "").rstrip("/")
    if tail.endswith("/submit-result"):
        return SUBMIT_RESULT_MAX_BYTES
    if tail.endswith("/submit-template-result") or tail.endswith("/get-template"):
        return TEMPLATE_BODY_MAX_BYTES
    if tail.endswith("/template-status"):
        return TEMPLATE_STATUS_BODY_MAX_BYTES
    if tail.endswith("/tx/submit"):
        return TX_SUBMIT_MAX_BYTES
    return JSON_BODY_MAX_BYTES


def needs_body_guard(path: str) -> bool:
    """Routes whose body is really parsed; nothing else is buffered.

    An unknown path (404) and every GET read no body - previously 8 MB were
    buffered BEFORE any check, so memory was spent per request to any URL
    (audit 5, I4).
    """
    p = str(path or "").rstrip("/") or "/"
    return any(p == x or p.startswith(x + "/") or p.startswith(x)
               for x in BODY_GUARD_PATHS)



class GuardContext:
    """What the guards need; wired once at start-up.

    `tx_per_min` and `reg_limit` are callables: the admin API changes them at
    runtime, so a value captured at import would keep the old number until
    restart.
    """

    def __init__(self, *, client_ip, ip_rate_ok, body_limit, body_slots,
                 read_timeout, tx_per_min, reg_rate_ok, reg_limit, reg_window,
                 is_loopback, admin_allowed, tr, trf) -> None:
        self.client_ip = client_ip
        self.ip_rate_ok = ip_rate_ok
        self.body_limit = body_limit
        self.body_slots = body_slots
        self.read_timeout = read_timeout
        self.tx_per_min = tx_per_min
        self.reg_rate_ok = reg_rate_ok
        self.reg_limit = reg_limit
        self.reg_window = reg_window
        self.is_loopback = is_loopback
        self.admin_allowed = admin_allowed
        self.tr = tr
        self.trf = trf


_CTX: Any = None


def use(ctx: GuardContext) -> None:
    """Bind the guards to the master (called from main at import)."""
    global _CTX
    _CTX = ctx


@app.middleware("http")
async def _body_guard(request, call_next):
    # /submit-state accepts a binary wfn as a stream: buffering it in the request
    # body is exactly the mistake we are moving away from.
    try:
        path = request.url.path or ""
        if path.rstrip("/").endswith("/submit-state") or not needs_body_guard(path):
            return await call_next(request)
    except Exception:  # noqa: BLE001
        pass
    if request.method in ("POST", "PUT", "PATCH"):
        # Rate limit BEFORE reading and parsing the body: otherwise 8 MB of JSON
        # were parsed into memory before the handler bucket fired
        # (audit 11, F-03).
        from fastapi.responses import JSONResponse
        tail = (request.url.path or "").rstrip("/")
        limit = _CTX.body_limit(request.url.path)
        if tail.endswith("/submit-result") \
                or tail.endswith("/submit-template-result"):
            # Result bodies are bounded BEFORE reading: rate-limit per IP and
            # limit the number of concurrent bodies (audit 14, M-03).
            ip = _CTX.client_ip(request)
            if not _CTX.ip_rate_ok("submit-body", ip, _CTX.tx_per_min()):
                return JSONResponse({"detail": _CTX.tr("too many results")},
                                    status_code=429)
            if not _CTX.body_slots.acquire(blocking=False):
                return JSONResponse({"detail": _CTX.tr("too many bodies being processed")},
                                    status_code=503)
            try:
                request._body = await read_body_limited(
                    request, limit, _CTX.read_timeout)
            except BodyTimeout:
                return JSONResponse({"detail": _CTX.tr("body read timeout")},
                                    status_code=408)
            except BodyTooLarge:
                return JSONResponse(
                    {"detail": _CTX.tr("request body is larger than the limit")},
                    status_code=413)
            finally:
                _CTX.body_slots.release()
            return await call_next(request)
        if tail.endswith("/tx/submit"):
            ip = _CTX.client_ip(request)
            if not _CTX.ip_rate_ok("tx", ip, _CTX.tx_per_min(), dry_run=True):
                return JSONResponse(
                    {"detail": _CTX.trf("too many transactions: at most {n} per "
                                   "minute from one IP", n=_CTX.tx_per_min())},
                    status_code=429)
        try:
            request._body = await read_body_limited(
                request, limit, _CTX.read_timeout)
        except BodyTimeout:
            return JSONResponse({"detail": _CTX.tr("body read timeout")},
                                status_code=408)
        except BodyTooLarge:
            return JSONResponse({"detail": _CTX.trf("request body is larger than "
                                              "{limit} bytes", limit=limit)},
                                status_code=413)
    return await call_next(request)


@app.middleware("http")
async def _reg_guard(request, call_next):
    """
    The per-IP registration limit: registration entitles one to DFT runs paid by
    the master, so workers must not be recruited for free, by keys or by a script.
    The counter is per IP (keys are free), the window is _CTX.reg_window.
    """
    try:
        path = (request.url.path or "").rstrip("/") or "/"
        ip = request.client.host if getattr(request, "client", None) else "?"
    except Exception:  # noqa: BLE001
        return await call_next(request)
    if path in ("/register-worker", "/register-challenge") and not _CTX.reg_rate_ok(ip):
        from fastapi.responses import JSONResponse
        return JSONResponse(
            {"detail": _CTX.trf("too many registrations from {ip}: at most {n} "
                           "requests in {window} s",
                           ip=ip, n=_CTX.reg_limit(),
                           window=int(_CTX.reg_window))},
            status_code=429)
    return await call_next(request)


@app.middleware("http")
async def _admin_guard(request, call_next):
    if request.url.path.startswith("/admin"):
        host = (request.client.host if request.client else "") or ""
        if not _CTX.is_loopback(request):
            host = "external"       # behind a proxy loopback does not count as local
        # Header only: ?token= leaks into proxy logs, history and Referer
        # (audit 6, F9). master-cli already sends X-Admin-Token.
        token = request.headers.get("x-admin-token")
        if not _CTX.admin_allowed(host, token):
            from fastapi.responses import JSONResponse
            return JSONResponse(
                {"detail": _CTX.tr("admin API: MASTER_ADMIN_TOKEN is required "
                              "(X-Admin-Token header)")},
                status_code=401)
    return await call_next(request)


def client_ip(request) -> str:
    """The caller's address for the per-IP limits; "?" when unknown.

    Behind a proxy the address is the proxy's: the per-IP windows are then
    shared by everyone behind it, which is why the cluster limits are raised
    instead of trusting a forwarded header. A configured exchange/panel key
    authenticated by the envelope carries a per-key rate_key (`exchange:...`)
    so it gets its own buckets and is not cut by the NAT address' limits.
    """
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict):
        key = scope.get("rate_key")
        if key:
            return str(key)
    return str(getattr(getattr(request, "client", None), "host", "") or "?")


LOOPBACK_HOSTS = {"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"}

# Any of these headers means a proxy/forwarder is in front of the master: such
# a request is external even when the TCP peer is 127.0.0.1 (audit 17, M-2).
# The check is for PRESENCE, not a truthy value: an empty header still proves
# the request passed a proxy.
PROXY_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host",
                 "x-forwarded-proto", "x-forwarded-port", "x-real-ip",
                 "via", "cf-connecting-ip", "true-client-ip",
                 "x-client-ip", "x-cluster-client-ip")


def is_loopback(request, loopback_hosts=None) -> bool:
    """Did the request come from this machine? (behind a proxy - no).

    Behind a reverse proxy on the same machine all external clients look like
    127.0.0.1; the proxy adds X-Forwarded-For/X-Real-IP/Forwarded/Via, and such
    a request is considered external (audit 17, M-2). A forwarder that adds
    no headers at all cannot be told apart by the address alone - the template
    local worker identification additionally requires the local worker token
    (local_token.py); its result is still CP2K-verified by the master.
    """
    hosts = LOOPBACK_HOSTS if loopback_hosts is None else loopback_hosts
    client = getattr(request, "client", None)
    host = getattr(client, "host", None) or ""
    if str(host) not in hosts:
        return False
    headers = getattr(request, "headers", None) or {}
    for name in PROXY_HEADERS:
        try:
            if name in headers:
                return False
        except Exception:  # noqa: BLE001 - unreadable headers are not local
            return False
    return True
