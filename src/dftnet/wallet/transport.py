#!/usr/bin/env python3
"""Sealed channel for the wallet: X25519 + AES-GCM with a TOFU pin per master.

Blocks and the mempool are public, so any client MAY read them over plaintext.
A wallet that shows balances to an operator needs more than public data: a
man-in-the-middle could serve a forged chain or fake pending transfers. The
wallet therefore talks to every master through the same encrypted envelope as
workers and peers:

  * its own X25519 node key lives in <results>/node/wallet.json (mode 0600).
    It is a transport key, NOT derived from a wallet seed: the wallet entity
    can be changed or shared without changing the network identity;
  * the X25519 key of each master is remembered on first contact in
    <results>/wallet_trust.json (TOFU, like known_hosts). A changed key is
    refused (SecureError) until the operator re-pins it: edit that file or
    replace the entry with the key from the master's /admin/node-keys (the
    panel's "Node keys" card shows the same x25519 fingerprint). The very
    first contact is TOFU; comparing the fingerprint out-of-band is what
    closes the first-use gap;
  * once a master has a pin the wallet never talks to it in plaintext: a
    broken /secure/hello cannot downgrade the channel. A master without
    /secure/hello (an old build, HTTP 404/405/501) is read over plaintext
    until a pin exists - the legacy path.

`get` / `post` mimic the small part of requests the wallet uses and return an
object with status_code, content, json(), text and headers.
"""

from __future__ import annotations

import os
import threading
from urllib.parse import urlsplit

import requests

from ..transport import identity as node_identity
from ..transport import secure as transport_secure
from ..transport.client import SecureClient, SecureError
from . import settings as wallet_settings

DEFAULT_TIMEOUT = 30.0
HELLO_PROBE_MAX_SEC = 4.0
LEGACY_HELLO_STATUSES = (404, 405, 501)

# Test seam: an object with requests-like get/post (for example an ASGI
# client through the real middleware). None means the real requests module.
HTTP_TRANSPORT = None

_LOCK = threading.RLock()
_CLIENTS: dict[str, SecureClient] = {}
_TRUSTS: dict[str, transport_secure.TrustStore] = {}
_LEGACY: set[tuple[str, str]] = set()


def wallet_root(root: str | None = None) -> str:
    """The results root the wallet keys and pins live under."""
    return os.path.abspath(str(root or wallet_settings.results_root()))


def node_key_path(root: str | None = None) -> str:
    """Transport identity of the wallet (<results>/node/wallet.json)."""
    return node_identity.path_for(wallet_root(root), "wallet")


def trust_path(root: str | None = None) -> str:
    """TOFU pins of master X25519 keys (<results>/wallet_trust.json)."""
    return os.path.join(wallet_root(root), "wallet_trust.json")


def _http():
    return HTTP_TRANSPORT if HTTP_TRANSPORT is not None else requests


class _HttpProxy:
    """Late-bound requests shim: SecureClient keeps one transport for its
    lifetime, while HTTP_TRANSPORT is a process-wide seam (tests swap it)."""

    def get(self, *args, **kwargs):
        return _http().get(*args, **kwargs)

    def post(self, *args, **kwargs):
        return _http().post(*args, **kwargs)


_HTTP_PROXY = _HttpProxy()


def _base(url: str) -> str:
    parts = urlsplit(str(url))
    return f"{parts.scheme}://{parts.netloc}"


def _trust(root_dir: str) -> transport_secure.TrustStore:
    with _LOCK:
        store = _TRUSTS.get(root_dir)
        if store is None:
            store = transport_secure.TrustStore(trust_path(root_dir))
            _TRUSTS[root_dir] = store
        return store


def _client(root_dir: str) -> SecureClient:
    with _LOCK:
        client = _CLIENTS.get(root_dir)
        if client is None:
            seed = node_identity.load_or_create(node_key_path(root_dir))
            client = SecureClient(seed, trust_path(root_dir),
                                  transport=_HTTP_PROXY)
            _CLIENTS[root_dir] = client
        return client


def pins(root: str | None = None) -> dict[str, str]:
    """Remembered master X25519 keys: master base URL -> public key hex."""
    return _trust(wallet_root(root)).entries()


def info(root: str | None = None) -> dict:
    """Transport state for the wallet view (public keys only, no secrets)."""
    root_dir = wallet_root(root)
    try:
        import cryptography  # noqa: F401
        sealed = True
    except Exception:  # noqa: BLE001 - cryptography is absent
        sealed = False
    return {"sealed": sealed, "trust_file": trust_path(root_dir),
            "node_key_file": node_key_path(root_dir),
            "pins": pins(root_dir)}


def _plain(method: str, url: str, timeout, headers, json_body):
    http = _http()
    kwargs = {"timeout": timeout}
    if headers:
        kwargs["headers"] = headers
    if method == "GET":
        return http.get(url, **kwargs)
    kwargs["json"] = json_body
    return http.post(url, **kwargs)


def _probe_hello(base: str, timeout: float) -> int:
    """HTTP status of /secure/hello (plain GET; raises when unreachable)."""
    r = _http().get(base.rstrip("/") + "/secure/hello", timeout=timeout)
    return int(getattr(r, "status_code", 0) or 0)


def request(method: str, url: str, *, root: str | None = None,
            timeout: float | None = None, headers: dict | None = None,
            json_body=None):
    """One master request: sealed (TOFU-pinned) when the master supports it."""
    root_dir = wallet_root(root)
    base = _base(url)
    tmo = float(timeout) if timeout is not None else DEFAULT_TIMEOUT
    method = str(method or "GET").upper()
    with _LOCK:
        legacy = (root_dir, base) in _LEGACY
    if legacy:
        return _plain(method, url, timeout, headers, json_body)
    pinned = _trust(root_dir).get(base)
    if pinned is None:
        # A network failure here means "the master does not answer": do not
        # turn it into a second plaintext timeout.
        status = _probe_hello(base, min(tmo, HELLO_PROBE_MAX_SEC))
        if status != 200:
            # 404/405/501 = an old master without the sealed API; another
            # non-200 without a pin cannot be told apart from an old build,
            # so it is read as legacy. After a pin this branch is never taken.
            with _LOCK:
                _LEGACY.add((root_dir, base))
            return _plain(method, url, timeout, headers, json_body)
    client = _client(root_dir)
    try:
        if method == "GET":
            return client.get(url, timeout=tmo, headers=headers)
        return client.post(url, json=json_body, timeout=tmo, headers=headers)
    except SecureError:
        raise
    except requests.exceptions.HTTPError:
        # peer_key() got a non-2xx /secure/hello after the pin check passed
        # (a race with a dying master). With a pin there is no downgrade.
        if _trust(root_dir).get(base) is not None:
            raise
        with _LOCK:
            _LEGACY.add((root_dir, base))
        return _plain(method, url, timeout, headers, json_body)


def get(url: str, timeout: float | None = None, headers: dict | None = None,
        root: str | None = None):
    """Sealed GET for a master URL (plaintext for a legacy master)."""
    return request("GET", url, root=root, timeout=timeout, headers=headers)


def post(url: str, json=None, timeout: float | None = None,
         headers: dict | None = None, root: str | None = None):
    """Sealed POST for a master URL (plaintext for a legacy master)."""
    return request("POST", url, root=root, timeout=timeout, headers=headers,
                   json_body=json)
