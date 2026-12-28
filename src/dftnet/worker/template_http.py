"""Wire shapes for the template client: plain callables over an HTTP post.

The client takes `fetch(worker_address)` and `submit(record)`; this module is
how the live worker binds them to the master API. The transport itself is
injected as `post(path, body) -> dict`, so the encrypted client, a test double
and a different transport all look the same here.

A transport failure is an ANSWER, not an exception: the client treats
`unreachable` as "keep the result and try another master".
"""

import json

RESULT_FIELDS = ("template", "geometry", "species", "state_sha256",
                 "energy_ev", "energy_hartree", "forces_ev_ang",
                 "gap", "mag", "props", "scf", "scf_steps",
                 "e_isolated_atom")


def _retry_after_seconds(value) -> float | None:
    """A Retry-After header as seconds (None when absent or not a number)."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if seconds != seconds or seconds < 0:
        return None
    return min(seconds, 3600.0)


def answer_from_http(status_code: int, text: str, retry_after=None) -> dict:
    """Map one master answer to the client's vocabulary.

    200 + object: the answer as is. 503: busy (the client keeps the result and
    tries the next master). 401/403: auth - the session is gone (a master
    restart), so the client keeps the result and registers again. Anything
    else: rejected, with the route's detail (a dict with reason/code, or a
    sentence) when there is one. A 429/503 with a Retry-After header carries
    the master's wait as `retry_after` seconds: the runner honours it instead
    of asking again inside the rate window.
    """
    try:
        parsed = json.loads(text or "")
    except (TypeError, ValueError):
        parsed = None
    if status_code < 400 and isinstance(parsed, dict):
        return parsed
    if status_code < 400:
        # A 200 that is not a JSON object is a protocol failure, not a verdict:
        # keep the result and try another master.
        return {"status": "unreachable",
                "reason": "the master answered no JSON object"}
    if status_code in (429, 503):
        # 429 is this node's rate limit, 503 its busy verifier: both are
        # temporary and another master may take the result now.
        out = {"status": "busy", "code": int(status_code),
               "reason": "master is busy"}
        hint = _retry_after_seconds(retry_after)
        if hint is not None:
            out["retry_after"] = hint
        return out
    detail = parsed.get("detail") if isinstance(parsed, dict) else None
    if status_code in (401, 403):
        if isinstance(detail, dict):
            return dict(detail)
        return {"status": "auth", "code": int(status_code),
                "reason": str(detail or text or "HTTP "
                              + str(status_code))[:300]}
    if isinstance(detail, dict):
        out = dict(detail)
        out.setdefault("status", "rejected")
        return out
    return {"status": "rejected", "code": int(status_code),
            "reason": str(detail or text or "HTTP " + str(status_code))[:300]}


# The master verifies a result with its own CP2K run (3 SCF steps) BEFORE
# it answers /submit-template-result: for a larger cluster that takes minutes.
# The old 60 s timeout fired mid-verification, the worker kept the result as
# "unreachable", and the retry could meet a chain whose floor had already
# moved (live 2026-12-16). The upload timeout is the same order of magnitude.
SUBMIT_TIMEOUT_SEC = 1800.0


def _retry_after_header(answer) -> str | None:
    """The Retry-After value of one HTTP response (None when it has none)."""
    headers = getattr(answer, "headers", None) or {}
    for key, value in headers.items():
        if str(key).lower() == "retry-after":
            return str(value)
    return None


def _is_loopback_target(base_url: str) -> bool:
    """Is this master on THIS machine? The local token never leaves it."""
    from urllib.parse import urlsplit
    try:
        host = (urlsplit(str(base_url or "")).hostname or "").lower()
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1", "::ffff:127.0.0.1")


def http_post(base_url: str, timeout: float = 60.0, params=None,
              submit_timeout: float = SUBMIT_TIMEOUT_SEC, local_token=None):
    """A `post(path, body)` over the HTTP API of one master.

    params carries the auth query (`worker_id`, `session`): the template
    routes read the identity from the query. A dict or a callable (the
    heartbeat refreshes the session). When the worker has an encrypted
    transport (`client.CLIENT`), requests go through it: off loopback the
    template routes require an envelope just like registration. The state
    upload is NOT here: it needs the ticket plumbing and stays
    `worker.client._upload_state`.

    A result submission waits `submit_timeout` (the master runs CP2K before
    it answers), every other request keeps the short `timeout`.
    """
    import requests

    base = str(base_url).rstrip("/")

    def post(path: str, body: dict) -> dict:
        query = params() if callable(params) else (params or {})
        wait = (submit_timeout
                if str(path).rstrip("/").endswith("/submit-template-result")
                else timeout)
        headers = None
        if local_token is not None and _is_loopback_target(base):
            try:
                tok = local_token() if callable(local_token) else local_token
            except Exception:  # noqa: BLE001 - no token means remote
                tok = ""
            if tok:
                headers = {"X-Local-Token": str(tok)}
        try:
            from . import client as worker_client
            kw = {"params": query, "json": body, "timeout": wait}
            if headers:
                kw["headers"] = headers
            answer = worker_client._http().post(base + path, **kw)
        except (requests.RequestException, OSError, TimeoutError,
                RuntimeError, ValueError) as e:
            return {"status": "unreachable",
                    "reason": f"{type(e).__name__}: {e}"}
        return answer_from_http(answer.status_code, answer.text,
                                retry_after=_retry_after_header(answer))

    return post


def _ask(post, path: str, body: dict) -> dict:
    """One POST; a transport error becomes {"status": "unreachable"}."""
    try:
        answer = post(path, body)
    except (OSError, TimeoutError, RuntimeError) as e:
        return {"status": "unreachable", "reason": f"{type(e).__name__}: {e}"}
    return answer if isinstance(answer, dict) else {
        "status": "rejected", "reason": "the master answered no JSON object"}


def fetch_template(post, worker_address: str,
                   only_element: str | None = None) -> dict:
    """Ask a master for one template for this payout address.

    only_element is the optional filter of a new worker ("I work only on this
    element"). The field is omitted when unset, so the request of an old
    worker is byte-for-byte unchanged; an old master ignores it.
    """
    body = {"worker_address": str(worker_address)}
    if only_element:
        body["only_element"] = str(only_element)
    return _ask(post, "/get-template", body)


def template_status(post, template: dict) -> dict:
    """Ask a master whether this template is still worth computing."""
    template = template if isinstance(template, dict) else {}
    n_atoms = template.get("n_atoms")
    body = {"template_hash": str(template.get("template_hash") or ""),
            "base_id": str(template.get("base_id") or ""),
            "n_atoms": int(n_atoms) if type(n_atoms) is int else 0}
    return _ask(post, "/template-status", body)


def result_status(post, template_hash: str) -> dict:
    """Ask a master for the final/pending state of one submitted result."""
    return _ask(post, "/template-result-status",
                {"template_hash": str(template_hash or "")})


def submit_result(post, record: dict, masters=None) -> dict:
    """Submit one finished result (only the fields the protocol knows).

    masters, when given, is an iterable or a callable returning the live
    master addresses this worker knows. They travel as the gossip field so
    the answerer can keep them as candidates for its peer loop.
    """
    body = {key: record.get(key) for key in RESULT_FIELDS}
    if masters is not None:
        live = masters() if callable(masters) else masters
        body["masters"] = [str(m) for m in (live or [])]
    return _ask(post, "/submit-template-result", body)


def state_uploader(base_url: str, worker_id, session, logger,
                   struct_id: str = "template", timeout: int = 1800):
    """`upload_state(path)` over the worker's own streamed upload.

    The state must go through the SAME path as a v30 result (a stream plus the
    session/ticket), so this binds worker.client._upload_state instead of
    re-implementing it. `session` and `worker_id` may be strings or callables:
    the heartbeat refreshes the session, and every master issues its own worker
    id, so the worker builds one uploader per master. An empty string means the
    upload did not land.
    """
    from .client import _upload_state

    base = str(base_url).rstrip("/")

    def upload(path: str) -> str:
        sid = session() if callable(session) else session
        wid = worker_id() if callable(worker_id) else worker_id
        sha = _upload_state(base, str(sid), str(wid), str(struct_id),
                            path, logger, timeout=timeout)
        return sha if isinstance(sha, str) and len(sha) == 64 else ""

    return upload


def upload_state(post, worker_id: str, state_path: str) -> str:
    """Upload a state file and return its sha256 ("" when it did not land).

    The route streams the file; a real transport streams it too, so `post`
    here receives the path as the body. A refusal is an empty string: the
    client then keeps the result for the next cycle instead of submitting it
    to a master that cannot see the state.
    """
    answer = _ask(post, "/submit-state", {"worker_id": str(worker_id),
                                          "path": str(state_path)})
    sha = answer.get("sha256") if answer.get("status") == "ok" else None
    return sha if isinstance(sha, str) and len(sha) == 64 else ""
