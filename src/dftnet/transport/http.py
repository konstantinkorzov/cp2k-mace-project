#!/usr/bin/env python3
"""
ASGI middleware: accepts encrypted envelopes and answers with them too.

Enablement rule: requests with `X-Secure: 1` are always decrypted (any path).
Unencrypted requests to the worker API from outside loopback are refused -
otherwise encryption would be voluntary. Local clients (the panel, the wallet
on the same machine) work as before: they are not on the network.
"""

import asyncio
import json
import threading
import time

from . import secure, seen

# Cap on the application response inside an envelope: a block of up to 32 MB
# fits, "gigabytes from a peer" do not (audit 11, F-05).
RESPONSE_MAX_BYTES = 48 * 1024 * 1024

# Paths that must be encrypted when called from outside loopback.
#
# /submit-state is NOT here on purpose: it is a multi-gigabyte stream
# (-RESTART.wfn), and an envelope around it is impossible without buffering the
# file in memory. Instead of encryption the route is closed by a one-time
# ticket issued by /state-ticket - and that path IS in the list, so the ticket
# is issued ONLY on an encrypted request. The wfn itself is not secret:
# integrity is checked by state_sha256, and forging the content is useless -
# the master recomputes the SCF from that density anyway.
# Envelope byte budget per IP per minute: envelopes are decrypted before
# routing, so ordinary handler limits do not apply here.
CONVERT_BYTES_PER_MIN = 64 * 1024 * 1024
_CONVERT_BYTES: dict[str, tuple[float, float]] = {}
_CONVERT_LOCK = None  # lazy threading.Lock: importing the module spawns nothing


def _convert_bytes_ok(client: str, size: int) -> bool:
    """Byte token bucket for envelopes of one client."""
    import threading
    global _CONVERT_LOCK
    if _CONVERT_LOCK is None:
        _CONVERT_LOCK = threading.Lock()
    now = time.time()
    rate = CONVERT_BYTES_PER_MIN / 60.0
    with _CONVERT_LOCK:
        tokens, ts = _CONVERT_BYTES.get(str(client),
                                       (float(CONVERT_BYTES_PER_MIN), now))
        tokens = min(float(CONVERT_BYTES_PER_MIN), tokens + (now - ts) * rate)
        if tokens < max(1.0, float(size)):
            _CONVERT_BYTES[str(client)] = (tokens, now)
            return False
        _CONVERT_BYTES[str(client)] = (tokens - float(size), now)
        if len(_CONVERT_BYTES) > 4096:
            for k, (_t, when) in list(_CONVERT_BYTES.items()):
                if now - when > 300:
                    _CONVERT_BYTES.pop(k, None)
        return True


SECURE_REQUIRED_PREFIXES = (
    "/register-challenge", "/register-worker", "/get-template", "/heartbeat",
    "/submit-template-result", "/state-ticket", "/work/height", "/chain/push",
)
# Routes where a one-time ticket works instead of an envelope (see above).
# Kept here so the decision is visible in one place, not only in the code.
TICKET_AUTHORIZED_PATHS = ("/submit-state",)
LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"}


# An envelope is small JSON. /submit-result may carry a legacy base64 state,
# so its limit is higher.
CONVERT_MAX_BYTES = 8 * 1024 * 1024
# /submit-result now carries only JSON and (for compatibility) a small base64
# state: a large wfn goes as a stream through /submit-state. A 96 MB envelope
# buffered before authentication is a memory DoS (audit 6, F3).
CONVERT_MAX_BYTES_BIG = 12 * 1024 * 1024
# /chain/push and /chain/push/block carry a block zip plus a state (up to
# PushSync.max_state = 8 MiB). The JSON envelope escapes non-UTF-8 bytes as
# \\udcXX and base64-encodes the ciphertext: measured expansion is ~5.1x, so
# an 8 MiB state needs ~42 MiB on the wire. The old 8 MiB cap rejected every
# large state with HTTP 413 (audit 2026-12-20, A-1; push state cap 85a8a11 A-4).
CONVERT_MAX_BYTES_PUSH = 48 * 1024 * 1024
# /chain/push/headers is a small JSON payload (route limit 1 MiB): do not use
# the large push-block envelope cap for it (audit 2026-12-20_85a8a11, A-3).
CONVERT_MAX_BYTES_PUSH_HEADERS = 2 * 1024 * 1024


def envelope_cap(path: str) -> int:
    """Envelope byte cap for one route (see CONVERT_MAX_BYTES*)."""
    p = str(path or "").rstrip("/")
    if p.endswith("/submit-result"):
        return CONVERT_MAX_BYTES_BIG
    if p == "/chain/push/headers":
        return CONVERT_MAX_BYTES_PUSH_HEADERS
    if p == "/chain/push" or p.startswith("/chain/push/"):
        return CONVERT_MAX_BYTES_PUSH
    return CONVERT_MAX_BYTES


class SecureASGIMiddleware:
    def __init__(self, app, seed_provider, require: bool = True,
                 known_provider=None):
        self.app = app
        self.seed_provider = seed_provider      # () -> bytes (32)
        self.require = require
        # known_provider(from_hex) -> bool: a sender the node already knows
        # (pinned peer, registered worker); strangers are kept in a bounded
        # share of the replay cache (audit 2026-12-19, A-11).
        self.guard = secure.ReplayGuard(known_provider=known_provider)
        self._lock = threading.Lock()
        self._priv = None
        self._own_pub = None

    # ---------------------------------------------------------------- keys
    def _keys(self):
        with self._lock:
            if self._priv is None:
                seed = self.seed_provider()
                self._priv, self._own_pub = secure.transport_keypair(seed)
            return self._priv, self._own_pub

    # ---------------------------------------------------------------- asgi
    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers") or []}
        path = scope.get("path") or "/"
        client = (scope.get("client") or ("", 0))[0]
        encrypted = headers.get("x-secure") == "1"
        # A master that calls us advertises the port it listens on: the TCP
        # source port is ephemeral, so this is the only way back. It is a HINT:
        # nothing is dialled here (a request must not become an SSRF probe); the
        # gossip cycle pings the address and checks a signed /secure/hello.
        advertised = headers.get("x-master-port")
        if advertised:
            seen.note(client, advertised)

        if not encrypted:
            if self.require and client not in LOOPBACK and \
                    any(path.startswith(p) for p in SECURE_REQUIRED_PREFIXES):
                return await _reply(send, 426,
                                    {"detail": "encrypted request required "
                                               "(X-Secure: 1); see src/secure.py"})
            return await self.app(scope, receive, send)

        # ---- request decryption (with a cap before reading the whole body)
        cap = envelope_cap(path)
        declared = headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > cap:
            return await _reply(send, 413, {"detail": "envelope too large"})
        # Count IP bytes BEFORE decryption: otherwise cheap flooding with 8 MB
        # envelopes burned AES-GCM CPU with no limit at all.
        size = int(declared) if declared and declared.isdigit() else cap
        if not _convert_bytes_ok(client, size):
            return await _reply(send, 429,
                                {"detail": "too many envelope bytes per minute"})
        try:
            body = await _read_body(receive, cap)
        except ValueError as e:
            # Exceeding the limit is a 413, not a 500/dropped connection
            # (audit 12, L-02).
            return await _reply(send, 413, {"detail": str(e)})
        try:
            env = json.loads(body.decode("utf-8"))
        except Exception:
            return await _reply(send, 400, {"detail": "malformed envelope"})

        priv, own_pub = self._keys()
        try:
            from_hex, method, meta_path, query, plain = secure.open_request(
                priv, own_pub, env, path, self.guard)
        except ValueError as e:
            return await _reply(send, 413, {"detail": str(e)})
        except Exception as e:  # noqa: BLE001
            return await _reply(send, 403, {"detail": f"envelope: {e}"})
        if meta_path != path:
            return await _reply(send, 400, {"detail": "envelope: path mismatch"})

        # ---- sub-request to the real application
        inner = dict(scope)
        # The peer key that the envelope proved: a route may identify a worker
        # by its node, not only by its wallet address (one wallet - many workers).
        inner["secure_from"] = from_hex
        inner["method"] = method.upper()
        inner["query_string"] = "&".join(
            f"{_q(k)}={_q(v)}" for k, v in query.items()).encode("ascii")
        inner["headers"] = [(k, v) for k, v in inner.get("headers") or []
                            if k.lower() not in (b"content-length",)]
        inner["headers"].append((b"content-length", str(len(plain)).encode()))

        sent = {"status": 500, "headers": [], "body": b""}

        async def inner_receive():
            if sent.get("fed"):
                return {"type": "http.disconnect"}
            sent["fed"] = True
            return {"type": "http.request", "body": plain, "more_body": False}

        async def inner_send(msg):
            if msg["type"] == "http.response.start":
                sent["status"] = msg["status"]
                sent["headers"] = msg.get("headers") or []
            elif msg["type"] == "http.response.body":
                chunk = msg.get("body", b"")
                # The response is collected in memory and encrypted as a whole:
                # without a cap a peer could pull gigabytes into `sent["body"]`
                # (audit 11, F-05).
                if len(sent["body"]) + len(chunk) > RESPONSE_MAX_BYTES:
                    sent["too_big"] = True
                    sent["body"] = b""
                elif not sent.get("too_big"):
                    sent["body"] += chunk
                if not msg.get("more_body"):
                    sent["done"] = True

        await self.app(inner, inner_receive, inner_send)
        if sent.get("too_big"):
            sent["status"] = 413
            sent["body"] = json.dumps(
                {"detail": "response exceeds the envelope limit"}).encode("utf-8")

        # ---- response encryption
        peer_pub = bytes.fromhex(from_hex)
        key = secure.derive_key(priv, peer_pub, peer_pub, own_pub)
        import base64
        payload = json.dumps({
            "status": sent["status"],
            "b": base64.b64encode(sent["body"]).decode("ascii"),
        }, ensure_ascii=False).encode("utf-8")
        sealed = secure.seal(key, payload, secure.aad_bytes(
            own_pub.hex(), from_hex, "RESP", path, int(env.get("ts") or 0)))
        out = {"v": secure.SECURE_VERSION, "from": own_pub.hex(),
               "ts": env.get("ts"), **sealed}
        await _reply(send, 200, out, content_type="application/json")


def _q(value: str) -> str:
    from urllib.parse import quote
    return quote(str(value), safe="")


async def _read_body(receive, max_bytes: int = 8 * 1024 * 1024,
                     timeout: float = 60.0) -> bytes:
    """Read the envelope body with a timeout on every chunk.

    Without a timeout a slow client held the connection and the server task
    forever (slowloris); main._body_guard had a timeout, this place did not
    (audit 19, H-03).
    """
    body = b""
    while True:
        try:
            msg = await asyncio.wait_for(receive(), timeout=timeout)
        except asyncio.TimeoutError:
            raise ValueError("body read timeout")
        if msg["type"] != "http.request":
            break
        chunk = msg.get("body", b"")
        if len(body) + len(chunk) > max_bytes:
            raise ValueError("body exceeds the limit")
        body += chunk
        if not msg.get("more_body"):
            break
    return body


async def _reply(send, status: int, obj, content_type: str = "application/json"):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", content_type.encode()),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})
