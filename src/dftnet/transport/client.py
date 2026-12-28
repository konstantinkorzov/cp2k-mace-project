#!/usr/bin/env python3
"""
Node HTTP client: talks to a master using encrypted envelopes.

The API mirrors requests as far as the calling code needs:
`.get(url, params=..., timeout=...)`, `.post(url, params=..., json=...,
timeout=...)`, and a response object with `.status_code`, `.json()`, `.text`,
`.raise_for_status()`.

The master key is remembered on first contact (TOFU, like known_hosts):
if it changes later, the request will not go through until the record is
removed.
"""

import base64
import json
from urllib.parse import urlsplit

import requests

from ..core import netpolicy
from . import secure, selfinfo


class SecureError(RuntimeError):
    pass


# A ticket request is tiny; an unreachable master must not hold the worker for
# the 30 s default timeout (or the 1800 s state-upload read timeout).
TICKET_TIMEOUT = 5.0


class SecureResponse:
    def __init__(self, status: int, body: bytes, headers: dict | None = None):
        self.status_code = status
        self.content = body
        # Case-insensitive like requests.Response.headers: the sealed response
        # carries the HTTP header map (x-cp2k-verified, content-type, ...).
        from requests.structures import CaseInsensitiveDict
        self.headers = CaseInsensitiveDict({
            str(k): str(v) for k, v in (headers or {}).items()})

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.content.decode("utf-8"))

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(
                f"HTTP {self.status_code}", response=self)


class SecureClient:
    def __init__(self, seed: bytes, trust_path: str, timeout: int = 30,
                 transport=None):
        self.seed = seed
        # The node's own key, for "is this address ME?" checks: a peer may hand
        # our address back in any form, and only the key tells the truth.
        try:
            selfinfo.set_identity(secure.transport_public(seed).hex())
        except Exception:  # noqa: BLE001 - a helper, the client works without it
            selfinfo.set_identity(None)
        self.trust = secure.TrustStore(trust_path)
        self.timeout = timeout
        self._peers: dict[str, str] = {}
        self._http = transport or requests

    @staticmethod
    def _check_url(url: str) -> None:
        """Refuse a URL that resolves to link-local/metadata (SSRF policy)."""
        if not netpolicy.fetch_allowed(str(url)):
            raise SecureError("address is not allowed for an outgoing request "
                              "(link-local/metadata or unresolvable)")

    # ---------------------------------------------------------------- hello
    def peer_key(self, base: str, timeout: float | None = None) -> bytes:
        base = base.rstrip("/")
        self._check_url(base + "/secure/hello")
        if base in self._peers:
            return bytes.fromhex(self._peers[base])
        # The caller's timeout, not a hard 10 s: otherwise polling an
        # unreachable peer stretches catch-up/announce (audit 11, F-05).
        r = self._http.get(base + "/secure/hello",
                           timeout=timeout or getattr(self, "timeout", 10),
                           headers=selfinfo.port_headers() or None,
                           allow_redirects=False)
        r.raise_for_status()
        payload = r.json()
        why = secure.verify_hello(payload)
        if why:
            raise SecureError(why)
        pub = str(payload["x"]).lower()
        if self.trust.get(base) is None:
            self.trust.pin(base, pub)
        else:
            bad = self.trust.pin(base, pub)
            if bad:
                raise SecureError(bad)
        self._peers[base] = pub
        return bytes.fromhex(pub)

    def clear_peer_cache(self, base: str) -> None:
        """Forget the in-memory hello of a peer (the next call re-reads hello)."""
        self._peers.pop(str(base or "").rstrip("/"), None)

    def rekey_peer(self, base: str, pub_hex: str) -> None:
        """Replace the remembered key of a peer (the operator confirmed it).

        The in-memory hello cache goes too: peer_key() answers from it before
        looking at the store, so a stale key would keep failing the envelope
        until a restart.
        """
        base = str(base or "").rstrip("/")
        self.clear_peer_cache(base)
        self.trust.rekey(base, pub_hex)

    # ---------------------------------------------------------------- core
    def request(self, method: str, url: str, params=None, json_body=None,
                body: bytes | None = None, timeout: int | None = None,
                headers: dict | None = None):
        self._check_url(url)
        parts = urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}"
        path = parts.path or "/"
        query = dict(params or {})
        if parts.query:
            for kv in parts.query.split("&"):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    query.setdefault(k, v)
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        env = secure.seal_request(self.seed, self.peer_key(base, timeout),
                                  method, path, query=query, body=body)
        send_headers = {**selfinfo.port_headers(), **(headers or {}),
                        "X-Secure": "1"}
        r = self._http.post(base + path, json=env, timeout=timeout or self.timeout,
                            headers=send_headers, allow_redirects=False)
        if r.status_code != 200:
            # A 426/403 from the master is not an envelope but an error text.
            # A sealed request fails at the middleware when the cached key is
            # stale (the peer was rebuilt, or a pin was updated on disk): drop
            # the cached hello so the next call re-reads /secure/hello and the
            # reloaded trust store. Without it a running worker kept sealing to
            # the old key long after the pin had been re-pinned.
            self.clear_peer_cache(base)
            return SecureResponse(
                r.status_code, r.content,
                headers=dict(getattr(r, "headers", None) or {}))
        return self._open(base, r.json(), path, env.get("ts"))

    def _open(self, base: str, env: dict, path: str, ts) -> SecureResponse:
        from_hex = str(env.get("from") or "").lower()
        own_pub = secure.transport_public(self.seed)
        if from_hex != self._peers.get(base.rstrip("/")):
            # the response must be signed with the key we remembered
            raise SecureError("response came from a different node")
        priv, _ = secure.transport_keypair(self.seed)
        key = secure.derive_key(priv, bytes.fromhex(from_hex),
                                bytes.fromhex(from_hex), own_pub)
        raw = secure.open_sealed(key, env, secure.aad_bytes(
            from_hex, own_pub.hex(), "RESP", path, int(ts or 0)))
        data = json.loads(raw.decode("utf-8"))
        headers = data.get("h") if isinstance(data.get("h"), dict) else {}
        return SecureResponse(int(data.get("status") or 0),
                              base64.b64decode(data.get("b") or ""),
                              headers=headers)

    # ---------------------------------------------------------------- api
    def get(self, url: str, params=None, timeout=None, headers=None, **_kw):
        return self.request("GET", url, params=params, timeout=timeout,
                            headers=headers)

    def post(self, url: str, params=None, json=None, data=None, timeout=None,
             headers=None, **_kw):
        if data is not None and not isinstance(data, (bytes, bytearray)):
            raise SecureError("use upload_state() for streaming uploads")
        if headers:
            return self.request("POST", url, params=params, json_body=json,
                                body=data, timeout=timeout, headers=headers)
        return self.request("POST", url, params=params, json_body=json,
                            body=data, timeout=timeout)

    # ---------------------------------------------------------------- upload
    def upload_state(self, url: str, params: dict, fileobj, timeout: int = 1800):
        """
        Upload -RESTART.wfn: only the ticket request is encrypted; the file
        itself goes in the clear (it is not secret, integrity is checked by
        state_sha256), and the one-time ticket keeps the session out of URLs.
        """
        self._check_url(url)
        parts = urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}"
        ticket_r = self.request(
            "POST", base + "/state-ticket", params=params,
            timeout=min(TICKET_TIMEOUT, float(timeout or TICKET_TIMEOUT)))
        ticket_r.raise_for_status()
        ticket = str((ticket_r.json() or {}).get("ticket") or "")
        if not ticket:
            raise SecureError("master did not issue a ticket")
        connect = min(TICKET_TIMEOUT, float(timeout or TICKET_TIMEOUT))
        r = self._http.post(
            base + "/submit-state",
            params={"ticket": ticket, "worker_id": params.get("worker_id"),
                    "struct_id": params.get("struct_id")},
            data=fileobj, timeout=(connect, timeout),
            headers={"Content-Type": "application/octet-stream"},
            allow_redirects=False)
        return SecureResponse(
            r.status_code, r.content,
            headers=dict(getattr(r, "headers", None) or {}))
