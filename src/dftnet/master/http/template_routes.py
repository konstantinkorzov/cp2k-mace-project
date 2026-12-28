"""Template result submission for a v30.1 master.

Thin on purpose: the route authenticates, reads JSON and maps the service's
status to HTTP; the rules, the verifier, the queue and the block assembly live
in dftnet.master.template_service and dftnet.master.templates.

The route is disabled unless the node sets `enable_templates`: a v30 chain is
built by the task path, and an unasked-for second acceptance path would be a
new attack surface for no gain.
"""

import asyncio
import functools
import json
import re

from fastapi import HTTPException, Request

from ...core import local_token as local_token_mod
from ...core import log
from ...core import reasons as rc
from ...protocol import consensus
from .app import app
from .body_limit import (
    TEMPLATE_BODY_MAX_BYTES,
    TEMPLATE_STATUS_BODY_MAX_BYTES,
    BodyTimeout,
    BodyTooLarge,
    read_body_limited,
)

MAX_BODY_BYTES = TEMPLATE_BODY_MAX_BYTES
# An optional element filter of a new worker ("only Cu"): same shape as the
# panel's own element check; old workers simply do not send it.
ELEMENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,63}$")


class TemplateContext:
    """What the template routes need; wired once at start-up."""

    def __init__(self, *, service, enabled: bool, auth_worker, rate_limit,
                 rate_sec: float, http_error, tr, absorb_masters=None,
                 is_trusted=None, client_ip=None, is_loopback=None,
                 local_token: str = "") -> None:
        """Bind the route to this master (service, auth and translations)."""
        self.service = service
        self.enabled = bool(enabled)
        self.auth_worker = auth_worker
        self.rate_limit = rate_limit
        self.rate_sec = float(rate_sec)
        self.http_error = http_error
        self.tr = tr
        self.absorb_masters = absorb_masters
        self.is_trusted = is_trusted
        self.client_ip = client_ip
        self.is_loopback = is_loopback
        # The local worker's identifying token (local_token.py): it marks the
        # request as this computer's own worker for queue priority only. Every
        # result, local included, goes through the master's CP2K verifier.
        self.local_token = str(local_token or "")


_CTX: TemplateContext | None = None


def use(ctx: TemplateContext) -> None:
    """Bind the routes to the master (called from main at import)."""
    global _CTX
    _CTX = ctx


async def _in_thread(call, *args, **kwargs):
    """Run one blocking service call off the event loop (CP2K is inside).

    The acceptance runs CP2K for minutes; on the event loop it froze every
    other route, so peers timed out and quarantined the node (2026-12-13).
    The service serializes its own state with its own lock.
    """
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, functools.partial(call, *args, **kwargs))


def _strict_loads(raw: bytes):
    """Parse a JSON body, refusing NaN/Infinity (not JSON numbers)."""
    def _reject(value):
        raise ValueError(f"non-finite JSON constant: {value}")

    return json.loads(raw.decode("utf-8"), parse_constant=_reject)


def _disabled() -> HTTPException:
    """404 when the node does not run the v30.1 acceptance path."""
    return HTTPException(status_code=404,
                         detail="template results are not enabled on this master")


def _is_local(request) -> bool:
    """Is this request from this computer's own worker (loopback + token)?

    Such a worker is only prioritized in the queue; its result is still
    verified with CP2K by the master like any remote result. Loopback alone is
    not enough: a same-host forwarder without proxy headers would make an
    external client look local, so the worker must also present the secret of
    <results>/node/local_worker.token in X-Local-Token (local_token.py). A
    proxy cannot read the file, a broken probe or a missing token means no
    (fail closed).
    """
    if _CTX is None or _CTX.is_loopback is None or request is None:
        return False
    try:
        if not _CTX.is_loopback(request):
            return False
        headers = getattr(request, "headers", None) or {}
        provided = str(headers.get(local_token_mod.HEADER) or "")
    except Exception as e:  # noqa: BLE001 - a broken probe is not a local request
        log.event(f"[Master] ! loopback probe failed: "
                  f"{type(e).__name__}: {e}",
                  event="template.loopback_probe_failed", level="warn")
        return False
    return local_token_mod.token_ok(_CTX.local_token, provided)


def _auth_or_401(worker_id: str | None, session: str | None) -> None:
    """Authenticate; a session failure becomes 401 with an auth status.

    A plain 400/403 would read as a final rejection on the worker side, and a
    worker must not drop paid-for work because its session went away with a
    master restart. The client keeps the result and registers again.
    """
    if _CTX is None:                     # a route without wiring is disabled
        raise _disabled()
    try:
        _CTX.auth_worker(worker_id, session)
    except HTTPException as exc:
        raise HTTPException(status_code=401,
                            detail={"status": "auth",
                                    "reason": str(exc.detail),
                                    "code": exc.status_code}) from exc


@app.post("/submit-template-result")
async def submit_template_result(request: Request,
                                 worker_id: str | None = None,
                                 session: str | None = None):
    """One template result from an authenticated worker.

    The body is the result (template, geometry, species, state_sha256, the
    claims); the answer is the master's verdict on it. The worker is the
    session, and the payout is inside the template hash - neither is taken from
    the body.
    """
    if _CTX is None or not _CTX.enabled:
        raise _disabled()
    _auth_or_401(worker_id, session)
    _CTX.rate_limit("template", str(worker_id), _CTX.rate_sec)
    try:
        raw = await read_body_limited(request, MAX_BODY_BYTES, 60.0)
    except BodyTimeout:
        raise _CTX.http_error(408, "body read timeout")
    except BodyTooLarge:
        raise _CTX.http_error(413, "the result is larger than the limit")
    try:
        body = _strict_loads(raw)
    except (UnicodeDecodeError, ValueError):
        raise _CTX.http_error(400, "the body is not JSON")
    if isinstance(body, dict) and _CTX.absorb_masters is not None:
        try:
            _CTX.absorb_masters(body.get("masters"), str(worker_id))
        except Exception as e:  # noqa: BLE001 - optional gossip is not a 500
            log.event(f"[Master] ! worker masters ignored: "
                      f"{type(e).__name__}: {e}",
                      event="worker.candidates_failed", level="warn")
    try:
        out = await _in_thread(_CTX.service.accept, body, str(worker_id),
                               local=_is_local(request))
    except Exception as e:  # noqa: BLE001 - a verdict must not become HTTP 500
        log.event(f"[Master] ! result acceptance crashed: "
                  f"{type(e).__name__}: {e}",
                  event="accept.internal_error", level="error")
        raise _CTX.http_error(400, {
            "status": "rejected",
            "reason": f"result cannot be checked: {type(e).__name__}: {e}",
            "code": rc.TEMPLATE_SHAPE}) from e
    status = out.get("status")
    if status == "queued":
        return {"status": "queued",
                "template_hash": out.get("template_hash"),
                "assembly": out.get("assembly")}
    if status == "duplicate":
        return {"status": "duplicate", "code": out.get("code")}
    if status == "busy":
        raise _CTX.http_error(503, out.get("reason") or "master is busy")
    raise _CTX.http_error(400, {
        "status": "rejected",
        "reason": out.get("reason") or "the result is not accepted",
        "code": out.get("code"),
        "problems": [str(p) for p in out.get("problems") or []][:6],
    })


@app.post("/get-template")
async def get_template(request: Request, worker_id: str | None = None,
                       session: str | None = None):
    """Offer a template to an authenticated worker.

    The worker names its payout address; the master picks an open size (50/25/25),
    draws the structure, refuses duplicates against the chain and the offers in
    flight, and reserves the slot until the result arrives or the offer expires.
    """
    if _CTX is None or not _CTX.enabled:
        raise _disabled()
    _auth_or_401(worker_id, session)
    _CTX.rate_limit("template-get", str(worker_id), _CTX.rate_sec)
    try:
        raw = await read_body_limited(request, MAX_BODY_BYTES, 60.0)
    except BodyTimeout:
        raise _CTX.http_error(408, "body read timeout")
    except BodyTooLarge:
        raise _CTX.http_error(413, "the request is larger than the limit")
    try:
        body = _strict_loads(raw) if raw else {}
    except (UnicodeDecodeError, ValueError):
        raise _CTX.http_error(400, "the body is not JSON")
    if not isinstance(body, dict):
        raise _CTX.http_error(400, "the body is not an object")
    address = str(body.get("worker_address") or "")
    only_element = body.get("only_element")
    if only_element is not None and not isinstance(only_element, str):
        raise _CTX.http_error(400, {
            "status": "rejected", "code": rc.TEMPLATE_SHAPE,
            "reason": "only_element must be an element symbol"})
    only_element = str(only_element or "").strip()
    if only_element and not ELEMENT_RE.match(only_element):
        raise _CTX.http_error(400, {
            "status": "rejected", "code": rc.TEMPLATE_SHAPE,
            "reason": "only_element must be an element symbol"})
    trusted = bool(_CTX.is_trusted and _CTX.is_trusted(str(worker_id or "")))
    local = _is_local(request)
    ip = None
    if _CTX.client_ip is not None and request is not None:
        try:
            ip = _CTX.client_ip(request)
        except Exception:  # noqa: BLE001 - a missing client IP is not fatal
            ip = None
    issue_for_request = getattr(_CTX.service, "issue_for_request", None)
    try:
        if issue_for_request is not None:
            out = await _in_thread(issue_for_request, address,
                                   str(worker_id or ""), trusted=trusted, ip=ip,
                                   local=local,
                                   only_element=only_element or None)
        else:
            out = await _in_thread(_CTX.service.issue, address, None,
                                   str(worker_id or ""), local=local,
                                   only_element=only_element or None)
    except Exception as e:  # noqa: BLE001 - an issue crash is not HTTP 500
        log.event(f"[Master] ! template issue crashed: "
                  f"{type(e).__name__}: {e}",
                  event="template.issue_failed", level="error")
        raise _CTX.http_error(
            503, "the master could not issue a template") from e
    if out.get("status") == "ok":
        return {"status": "ok", "template": out["template"],
                "cfg": out.get("cfg") or {}}
    if out.get("status") == "busy":
        raise _CTX.http_error(503, out.get("reason") or "master is busy")
    raise _CTX.http_error(429 if out.get("code") == 1009 else 400, {
        "status": "rejected",
        "reason": out.get("reason") or "no template can be offered",
        "code": out.get("code"),
    })


@app.post("/template-result-status")
async def template_result_status(request: Request, worker_id: str | None = None,
                                 session: str | None = None):
    """Light status of a submitted result by template_hash.

    Answers queued / verifying / written / dropped / rejected (final) or
    unknown, so a worker can keep its outbox until the block is actually
    written (light acceptance answers `queued` before the lazy CP2K verdict).
    """
    if _CTX is None or not _CTX.enabled:
        raise _disabled()
    _auth_or_401(worker_id, session)
    _CTX.rate_limit("template-result-status", str(worker_id), _CTX.rate_sec)
    try:
        raw = await read_body_limited(
            request, TEMPLATE_STATUS_BODY_MAX_BYTES, 10.0)
    except BodyTimeout:
        raise _CTX.http_error(408, "body read timeout")
    except BodyTooLarge:
        raise _CTX.http_error(413, "the request is larger than the limit")
    try:
        body = _strict_loads(raw) if raw else {}
    except (UnicodeDecodeError, ValueError):
        raise _CTX.http_error(400, "the body is not JSON")
    if not isinstance(body, dict):
        raise _CTX.http_error(400, "the body is not an object")
    template_hash = body.get("template_hash")
    if (not isinstance(template_hash, str) or not template_hash
            or len(template_hash) > 128):
        raise _CTX.http_error(400, {
            "status": "rejected", "code": rc.TEMPLATE_SHAPE,
            "reason": "template-result-status needs template_hash"})
    check = getattr(_CTX.service, "result_status", None)
    if check is None:
        raise _disabled()
    try:
        return await _in_thread(check, template_hash)
    except Exception as e:  # noqa: BLE001 - a probe must not become HTTP 500
        log.event(f"[Master] ! template result status crashed: "
                  f"{type(e).__name__}: {e}",
                  event="template.result_status_failed", level="error")
        raise _CTX.http_error(
            503, "the master could not check the result status") from e


@app.post("/template-status")
async def template_status(request: Request, worker_id: str | None = None,
                          session: str | None = None):
    """Is this template still worth computing? (read-only, cheap)

    The worker asks every master it knows while CP2K runs. A stale base (the
    chain moved more than TEMPLATE_WINDOW_BLOCKS blocks), a floor above the
    size or a closed quota means acceptance would reject the result, so the
    worker can stop the run early. No state changes and no geometry is drawn:
    only the fresh rules snapshot is read. Session required, like the other
    template routes.
    """
    if _CTX is None or not _CTX.enabled:
        raise _disabled()
    _auth_or_401(worker_id, session)
    _CTX.rate_limit("template-status", str(worker_id), _CTX.rate_sec)
    try:
        raw = await read_body_limited(
            request, TEMPLATE_STATUS_BODY_MAX_BYTES, 10.0)
    except BodyTimeout:
        raise _CTX.http_error(408, "body read timeout")
    except BodyTooLarge:
        raise _CTX.http_error(413, "the request is larger than the limit")
    try:
        body = _strict_loads(raw) if raw else {}
    except (UnicodeDecodeError, ValueError):
        raise _CTX.http_error(400, "the body is not JSON")
    if not isinstance(body, dict):
        raise _CTX.http_error(400, "the body is not an object")
    template_hash = body.get("template_hash")
    base_id = body.get("base_id")
    n_atoms = body.get("n_atoms")
    if (not isinstance(template_hash, str) or not template_hash
            or len(template_hash) > 128
            or not isinstance(base_id, str) or not base_id
            or len(base_id) > 128
            or type(n_atoms) is not int
            or not (1 <= n_atoms <= consensus.MAX_TASK_ATOMS)):
        raise _CTX.http_error(400, {
            "status": "rejected", "code": rc.TEMPLATE_SHAPE,
            "reason": "template-status needs template_hash, base_id and n_atoms"})
    check = getattr(_CTX.service, "template_relevance", None)
    if check is None:
        raise _disabled()
    try:
        out = await _in_thread(check, template_hash, base_id, n_atoms,
                               local=_is_local(request))
    except Exception as e:  # noqa: BLE001 - a probe must not become HTTP 500
        log.event(f"[Master] ! template status crashed: "
                  f"{type(e).__name__}: {e}",
                  event="template.status_failed", level="error")
        raise _CTX.http_error(
            503, "the master could not check the template") from e
    if out.get("status") == "busy":
        raise _CTX.http_error(503, out.get("reason") or "master is busy")
    return {"status": "ok",
            "relevant": bool(out.get("relevant")),
            "code": out.get("code") or rc.OK,
            "reason": str(out.get("reason") or ""),
            "head": str(out.get("head") or ""),
            "height": out.get("height")}
