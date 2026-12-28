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
import os
import threading
import time

from . import secure, seen

# Max zip block on the wire is 64 MiB (main.BLOCK_MAX_MB). The sealed response
# carries the body base64-encoded, so the raw response cap must be above the
# block itself and the request-envelope cap must fit base64 of the largest zip.
MAX_ZIP_BLOCK_BYTES = 64 * 1024 * 1024
MAX_ZIP_BLOCK_B64 = (MAX_ZIP_BLOCK_BYTES * 4 + 2) // 3
RESPONSE_MAX_BYTES = 128 * 1024 * 1024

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
# routing, so ordinary handler limits do not apply here. Raised for chain
# catch-up over the encrypted channel (a node may pull many blocks quickly).
CONVERT_BYTES_PER_MIN = 512 * 1024 * 1024
# A configured exchange/panel client key gets its own, larger per-key bucket:
# the panel may sit behind NAT and share an IP with other traffic, so its coin
# reads must not be cut by the general per-IP limit.
EXCHANGE_BYTES_PER_MIN = 2 * 1024 * 1024 * 1024
# Coarse pre-authentication flood guard per IP (the authenticated sender is not
# known before decryption; the per-key / per-IP budget is applied after it).
PREAUTH_BYTES_PER_MIN = 2 * 1024 * 1024 * 1024
_CONVERT_BYTES: dict[str, tuple[float, float]] = {}
_CONVERT_LOCK = None  # lazy threading.Lock: importing the module spawns nothing


def _bytes_ok(bucket: str, size: int, per_min: float) -> bool:
    """Byte token bucket keyed by an arbitrary bucket name."""
    import threading
    global _CONVERT_LOCK
    if _CONVERT_LOCK is None:
        _CONVERT_LOCK = threading.Lock()
    now = time.time()
    rate = float(per_min) / 60.0
    key = str(bucket)
    with _CONVERT_LOCK:
        tokens, ts = _CONVERT_BYTES.get(key, (float(per_min), now))
        tokens = min(float(per_min), tokens + (now - ts) * rate)
        if tokens < max(1.0, float(size)):
            _CONVERT_BYTES[key] = (tokens, now)
            return False
        _CONVERT_BYTES[key] = (tokens - float(size), now)
        if len(_CONVERT_BYTES) > 4096:
            for k, (_t, when) in list(_CONVERT_BYTES.items()):
                if now - when > 300:
                    _CONVERT_BYTES.pop(k, None)
        return True


def _convert_bytes_ok(client: str, size: int) -> bool:
    """Byte token bucket for envelopes of one IP (default general limit)."""
    return _bytes_ok("ip:" + str(client), size, CONVERT_BYTES_PER_MIN)


def _preauth_bytes_ok(client: str, size: int) -> bool:
    """Coarse pre-decryption flood guard (not the per-key exchange budget)."""
    return _bytes_ok("pre:" + str(client), size, PREAUTH_BYTES_PER_MIN)


def _exchange_bytes_ok(pub_hex: str, size: int) -> bool:
    """Per-key budget for a configured panel/exchange client."""
    return _bytes_ok("key:" + str(pub_hex).lower(), size,
                     EXCHANGE_BYTES_PER_MIN)


SECURE_REQUIRED_PREFIXES = (
    "/register-challenge", "/register-worker", "/get-template", "/heartbeat",
    "/submit-template-result", "/state-ticket", "/work/height", "/chain/push",
)
# Blocks and their headers are PUBLIC data: a wallet must be able to follow
# the chain over a plaintext channel (wallet/sync.py reads /chain/header/N and
# /chain/block/N from any master). The CP2K verification claim is not leaked:
# outside a sealed channel plain_send strips X-CP2K-Verified and the JSON
# `cp2k_verified` flag is false (see chain_routes._cp2k_verified).
# The mempool lookups are public too: a wallet shows pending transactions over
# plaintext. Closing them is an opt-in hardening (config -> require_secure_reads,
# default false; env MASTER_REQUIRE_SECURE_READS): when it is on, non-loopback
# plaintext reads of these prefixes get 426.
SECURE_REQUIRED_READ_PREFIXES = (
    "/tx/mempool", "/tx/by-id",
)
# Routes a configured panel/exchanger key may call over the sealed channel
# (read-only API). The exchange key is a client, not a worker/peer.
EXCHANGE_READ_PATHS = (
    "/secure/hello", "/chain/height", "/tx/mempool", "/utxo/snapshot",
    "/utxo/proof", "/peers",
)
import re as _re  # noqa: E402
EXCHANGE_READ_PATTERNS = (
    _re.compile(r"^/chain/header/\d+$"),
    _re.compile(r"^/chain/block-meta/\d+$"),
    _re.compile(r"^/chain/block/\d+$"),
    _re.compile(r"^/chain/blob/[^/]+$"),
    _re.compile(r"^/tx/by-id/[0-9a-fA-F]{64}$"),
)


def exchange_path_allowed(path: str, method: str = "GET") -> bool:
    """Is this read-only route allowed for a configured exchange client key?"""
    p = str(path or "").rstrip("/") or "/"
    if str(method or "GET").upper() != "GET":
        return False
    if p in EXCHANGE_READ_PATHS:
        return True
    return any(rx.match(p) for rx in EXCHANGE_READ_PATTERNS)
# Routes where a one-time ticket works instead of an envelope (see above).
# Kept here so the decision is visible in one place, not only in the code.
TICKET_AUTHORIZED_PATHS = ("/submit-state",)
LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"}


# An envelope is small JSON, except that the request cap must hold base64 of
# the largest zip block (64 MiB -> ~85.3 MiB) for block routes and push.
CONVERT_MAX_BYTES = MAX_ZIP_BLOCK_B64 + 4 * 1024 * 1024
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
                 known_provider=None, client_keys_provider=None,
                 require_reads: bool = True):
        self.app = app
        self.seed_provider = seed_provider      # () -> bytes (32)
        self.require = require
        self.require_reads = bool(require_reads)
        self.client_keys_provider = client_keys_provider
        self._base_known = known_provider
        # known_provider(from_hex) -> bool: a sender the node already knows
        # (pinned peer, registered worker, operator's secure_clients key);
        # strangers are kept in a bounded share of the replay cache (audit
        # 2026-12-19, A-11).
        self.guard = secure.ReplayGuard(known_provider=self._is_known_sender)
        self._lock = threading.Lock()
        self._priv = None
        self._own_pub = None

    def _client_keys(self) -> set[str]:
        if self.client_keys_provider is None:
            return set()
        try:
            return set(secure.normalize_client_keys(self.client_keys_provider()))
        except Exception:  # noqa: BLE001 - a broken provider is fail-closed
            return set()

    def _is_known_sender(self, from_hex: str) -> bool:
        if from_hex in self._client_keys():
            return True
        if self._base_known is not None:
            try:
                return bool(self._base_known(from_hex))
            except Exception:  # noqa: BLE001
                return False
        return False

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
            loopback = _scope_is_loopback(scope, client, headers)
            if self.require and not loopback and \
                    any(path.startswith(p) for p in SECURE_REQUIRED_PREFIXES):
                return await _reply(send, 426,
                                    {"detail": "encrypted request required "
                                               "(X-Secure: 1); see src/secure.py"})
            if self.require_reads and not loopback and \
                    any(path.startswith(p) for p in SECURE_REQUIRED_READ_PREFIXES):
                return await _reply(
                    send, 426,
                    {"detail": "encrypted request required for this read route "
                               "(X-Secure: 1); see src/secure.py"})
            # The CP2K verification claim is valid only inside the AES-GCM
            # envelope: a plaintext header can be forged by a MITM.
            async def plain_send(msg):
                if msg.get("type") == "http.response.start":
                    kept = [(k, v) for k, v in (msg.get("headers") or [])
                            if k.decode("latin-1").lower() != "x-cp2k-verified"]
                    msg = dict(msg)
                    msg["headers"] = kept
                await send(msg)
            return await self.app(scope, receive, plain_send)

        # ---- request decryption (with a cap before reading the whole body)
        cap = envelope_cap(path)
        declared = headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > cap:
            return await _reply(send, 413, {"detail": "envelope too large"})
        # Coarse IP flood guard BEFORE decryption; the strict per-key / per-IP
        # budget is charged after the sender key is authenticated (a panel key
        # behind NAT gets its own EXCHANGE_BYTES_PER_MIN bucket).
        size = int(declared) if declared and declared.isdigit() else cap
        if not _preauth_bytes_ok(client, size):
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

        exchange = from_hex in self._client_keys()
        if exchange:
            if not exchange_path_allowed(path, method):
                return await _reply(
                    send, 403,
                    {"detail": "path is not allowed for this secure client"})
            if not _exchange_bytes_ok(from_hex, size):
                return await _reply(
                    send, 429,
                    {"detail": "too many envelope bytes per minute "
                               "(exchange client)"})
        elif not _convert_bytes_ok(client, size):
            return await _reply(send, 429,
                                {"detail": "too many envelope bytes per minute"})

        # ---- sub-request to the real application
        inner = dict(scope)
        # Starlette FileResponse (/chain/block, /chain/blob) answers through the
        # http.response.pathsend ASGI extension when the server offers it, and
        # inner_send below collects only http.response.body: the pathsend
        # message was silently dropped, the client got 200 with an empty body
        # (~40% of sealed block reads). Hide the extension from the inner app:
        # FileResponse then streams the file through http.response.body, which
        # is collected and encrypted like any other answer. inner_send still
        # understands a pathsend message defensively (see below).
        _ext = scope.get("extensions")
        if isinstance(_ext, dict) and "http.response.pathsend" in _ext:
            inner["extensions"] = {k: v for k, v in _ext.items()
                                   if k != "http.response.pathsend"}
        # The peer key that the envelope proved: a route may identify a worker
        # by its node, not only by its wallet address (one wallet - many workers).
        inner["secure_from"] = from_hex
        inner["secure_channel"] = True
        if exchange:
            # Per-key route budgets: the panel may be behind NAT and must not
            # share its IP token buckets with unrelated traffic.
            inner["rate_key"] = "exchange:" + from_hex
        inner["method"] = method.upper()
        inner["query_string"] = "&".join(
            f"{_q(k)}={_q(v)}" for k, v in query.items()).encode("ascii")
        inner["headers"] = [(k, v) for k, v in inner.get("headers") or []
                            if k.lower() not in (b"content-length",)]
        inner["headers"].append((b"content-length", str(len(plain)).encode()))

        sent = {"status": 500, "headers": [], "body": b""}
        drain = asyncio.Event()

        async def inner_receive():
            if sent.get("fed"):
                # A real connection does not report a disconnect while the
                # response is still being produced. Starlette FileResponse
                # (uvicorn announces ASGI spec 2.3) watches receive() for a
                # disconnect in a task group next to the body streaming: an
                # immediate http.disconnect there cancelled the stream and
                # produced an empty 200 even after pathsend was handled.
                await drain.wait()
                return {"type": "http.disconnect"}
            sent["fed"] = True
            return {"type": "http.request", "body": plain, "more_body": False}

        async def inner_send(msg):
            if msg["type"] == "http.response.start":
                sent["status"] = msg["status"]
                sent["headers"] = msg.get("headers") or []
            elif msg["type"] == "http.response.pathsend":
                # Defensive path: an inner app that sends pathsend anyway (the
                # extension was stripped above, but a library may not check).
                # Read the file here with the same response cap as a body.
                path_to_send = msg.get("path")
                try:
                    if not path_to_send:
                        raise OSError("pathsend without a path")
                    size = os.path.getsize(str(path_to_send))
                    if len(sent["body"]) + size > RESPONSE_MAX_BYTES:
                        sent["too_big"] = True
                        sent["body"] = b""
                    elif not sent.get("too_big"):
                        with open(str(path_to_send), "rb") as f:
                            sent["body"] += f.read(int(size))
                except OSError:
                    sent["read_error"] = True
                    sent["body"] = b""
                sent["done"] = True
                drain.set()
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
                    drain.set()

        await self.app(inner, inner_receive, inner_send)
        drain.set()
        if sent.get("too_big"):
            sent["status"] = 413
            sent["body"] = json.dumps(
                {"detail": "response exceeds the envelope limit"}).encode("utf-8")
            sent["headers"] = []
        elif sent.get("read_error"):
            sent["status"] = 500
            sent["body"] = json.dumps(
                {"detail": "response file is not readable"}).encode("utf-8")
            sent["headers"] = []

        # 401/426 must reach SecureClient as plain HTTP errors, not inside an
        # envelope: the client treats a non-200 outer answer as an error text.
        if sent["status"] in (401, 426):
            ctype = "application/json"
            for k, v in sent.get("headers") or []:
                if k.decode("latin-1").lower() == "content-type":
                    ctype = v.decode("latin-1")
                    break
            await _reply_raw(send, sent["status"], sent["body"], ctype)
            return

        # ---- response encryption: keep the HTTP header map inside the
        # authenticated ciphertext (X-CP2K-Verified used to vanish here).
        peer_pub = bytes.fromhex(from_hex)
        key = secure.derive_key(priv, peer_pub, peer_pub, own_pub)
        import base64
        hdrs: dict[str, str] = {}
        for k, v in sent.get("headers") or []:
            name = k.decode("latin-1").lower()
            if name in _SKIP_RESPONSE_HEADERS:
                continue
            hdrs[name] = v.decode("latin-1")
        payload = json.dumps({
            "status": sent["status"],
            "b": base64.b64encode(sent["body"]).decode("ascii"),
            "h": hdrs,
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
    await _reply_raw(send, status, body, content_type)


async def _reply_raw(send, status: int, body: bytes,
                     content_type: str = "application/json"):
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", content_type.encode()),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


_SKIP_RESPONSE_HEADERS = {
    "content-length", "connection", "transfer-encoding", "keep-alive",
    "proxy-authenticate", "proxy-authorization", "te", "trailer", "upgrade",
}
_PROXY_HEADERS = (
    "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
    "x-forwarded-port", "x-real-ip", "via", "cf-connecting-ip",
    "true-client-ip", "x-client-ip", "x-cluster-client-ip",
)


def _scope_is_loopback(scope, client: str, headers: dict) -> bool:
    """Loopback TCP peer without proxy headers (the same rule as guards.py)."""
    if client not in LOOPBACK:
        return False
    return not any(name in headers for name in _PROXY_HEADERS)
