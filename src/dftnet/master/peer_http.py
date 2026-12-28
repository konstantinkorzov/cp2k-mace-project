"""Peer HTTP: the small, policy-free part of talking to another master.

Only the block/snapshot download lives here for now: a size cap is the whole
point, and it must be impossible to forget. The signed client (X25519) stays in
the master, because it comes from the wallet seed.
"""

import json
import re
from typing import Any

import requests

from ..core import log, netpolicy
from ..transport import selfinfo

# A peer answering 429 is enforcing its per-IP read budget: the block is not
# missing and the peer is not lying. Waiting this long before a retry lets a
# fresh node catch up without excluding its only honest peer.
RATE_LIMIT_BACKOFF_SEC = 1.0


class BlockBytes(bytes):
    """Downloaded block bytes plus the sender's CP2K claim (block_id or "")."""

    cp2k_verified_id: str = ""

    def __new__(cls, data: bytes, cp2k_verified_id: str = ""):
        obj = super().__new__(cls, data)
        obj.cp2k_verified_id = str(cp2k_verified_id or "")
        return obj


class PeerRateLimited(Exception):
    """A peer answered HTTP 429: a temporary limit, not a missing block.

    Treating this like a missing block quarantined an honest peer while a fresh
    node caught up from height 1, and a stale branch could be pushed in during
    the quarantine. Callers keep the peer and retry later.
    """

    def __init__(self, peer: str, retry_after: float = 0.0) -> None:
        self.peer = str(peer)
        self.retry_after = max(0.0, float(retry_after or 0.0))
        super().__init__(f"HTTP 429 (rate limited, retry after "
                         f"{self.retry_after:g} s)")


def retry_after_seconds(response: Any) -> float:
    """Seconds the peer asked to wait in a 429 answer (default backoff)."""
    headers = getattr(response, "headers", None) or {}
    value = None
    if hasattr(headers, "get"):
        for key in ("Retry-After", "retry-after"):
            value = headers.get(key)
            if value is not None:
                break
    try:
        return max(0.0, float(str(value).strip()))
    except (TypeError, ValueError):
        return RATE_LIMIT_BACKOFF_SEC


def _strict_json_loads(text: str):
    """json.loads that refuses NaN/Infinity (not JSON numbers, A-5)."""
    def _reject(value):
        raise ValueError(f"non-finite JSON constant: {value}")

    return json.loads(text, parse_constant=_reject)


def short_error(exc: BaseException | str, *, limit: int = 120) -> str:
    """A short, stable reason for a failed peer request.

    Requests/urllib3 exceptions carry the pool, URL, object address and
    timeout in one huge sentence ("_PinnedHTTPConnectionPool(host=...) ...
    Caused by ConnectTimeoutError(<_PinnedHTTPConnection ... at 0x...>, ...)").
    Logging that on every retry flooded the panel log, so logs say the plain
    cause instead ("connection timed out"); the full text is not needed.
    """
    text = str(exc or "").strip()
    names = (" ".join(cls.__name__ for cls in type(exc).__mro__)
             if isinstance(exc, BaseException) else "")
    haystack = names + " " + text
    if "ConnectTimeout" in haystack:
        return "connection timed out"
    if "ReadTimeout" in haystack:
        return "read timed out"
    if "Connection refused" in text or "Errno 111" in text:
        return "connection refused"
    if "NameResolution" in haystack or "getaddrinfo failed" in text:
        return "name resolution failed"
    if "Max retries exceeded" in text or "NewConnectionError" in haystack:
        return "connection failed"
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None)
    if status:
        return f"HTTP {status}"
    line = text.splitlines()[-1] if text else ""
    line = re.sub(r"\s+", " ", line).strip()
    if len(line) > limit:
        line = line[:limit - 1].rstrip() + "…"
    if line:
        return line
    return type(exc).__name__ if isinstance(exc, BaseException) else "error"


def get(url: str, params: dict | None = None, timeout: float = 10,
        *, client: Any = None, element: str | None = None) -> Any:
    """GET a peer URL; the signed client is used when the master has a wallet.

    `element` asks a peer that has several chains on disk for that one
    (`/chain/height?element=Fe`, ...); the configured chain is the default.
    """
    if element:
        params = dict(params or {})
        params.setdefault("element", str(element))
    if not netpolicy.peer_url_ok(url):
        raise ValueError("admin path is forbidden for a peer")
    if not netpolicy.fetch_allowed(url):
        raise ValueError("address is not allowed for an outgoing request "
                         "(link-local/metadata or unresolvable)")
    if client is None:
        return requests.get(url, params=params, timeout=timeout,
                            headers=selfinfo.port_headers() or None,
                            allow_redirects=False)
    return client.get(url, params=params, timeout=timeout)


def post(url: str, json_body: dict | None = None, timeout: float = 10,
         *, client: Any = None) -> Any:
    """POST to a peer URL, same admin guard as get()."""
    if not netpolicy.peer_url_ok(url):
        raise ValueError("admin path is forbidden for a peer")
    if not netpolicy.fetch_allowed(url):
        raise ValueError("address is not allowed for an outgoing request "
                         "(link-local/metadata or unresolvable)")
    if client is None:
        return requests.post(url, json=json_body, timeout=timeout,
                             headers=selfinfo.port_headers() or None,
                             allow_redirects=False)
    return client.post(url, json=json_body, timeout=timeout)


def hello(url: str, *, client: Any = None, secure: Any = None,
          timeout: float = 5.0) -> dict | None:
    """The VERIFIED /secure/hello of a master, or None when it is not one.

    The payload carries the node's transport key (`x`) and its Ed25519
    self-signature; nothing else about the address is trusted.
    """
    if secure is None:
        return None                 # cannot verify without transport
    try:
        r = get(f"{url}/secure/hello", timeout=timeout, client=client)
        if r.status_code != 200:
            return None
        payload = r.json() or {}
    except Exception as e:  # noqa: BLE001 - a gossip address is best effort
        log.event(f"[Peer] {url}: hello failed: {e}", event="peer.hello_failed",
                  level="debug", peer=url)
        return None
    if not isinstance(payload, dict) or secure.verify_hello(payload) is not None:
        return None
    return payload


def is_self(url: str, *, client: Any = None, secure: Any = None,
            timeout: float = 5.0) -> bool:
    """Is the master at `url` THIS node? (by transport key, not by address)

    A peer may gossip our own address back - public, LAN or loopback, with a
    trailing slash or another port - and a node cannot enumerate its own names.
    The signed hello carries the one key that is unique to us.
    """
    own = selfinfo.identity()
    if not own:
        return False
    payload = hello(url, client=client, secure=secure, timeout=timeout)
    if payload is None:
        return False
    return str(payload.get("x") or "").lower() == own


def is_master(url: str, *, client: Any, secure: Any, timeout: float = 5) -> bool:
    """Is there really a FOREIGN master at the address? (signed /secure/hello)

    A gossip address comes from a foreign node. To avoid turning the master into
    an SSRF client to an arbitrary internal service, we require the self-signature
    of the node key: a foreign service will not provide it. Our OWN key is
    refused too: the address may be our public one, and pinging ourselves would
    make the node a peer of itself.
    """
    payload = hello(url, client=client, secure=secure, timeout=timeout)
    if payload is None:
        return False
    own = selfinfo.identity()
    if own and str(payload.get("x") or "").lower() == own:
        log.event(f"[Peer] {url} is this node - not a peer",
                  event="peer.self_address", level="info", peer=url)
        return False
    return True


def fetch_header(peer: str, seq: int, *, timeout: float = 10,
                 client: Any = None, element: str | None = None) -> dict | None:
    """Fetch one header (JSON) from a peer; None if missing or too large.

    Header-only ranking must never download a full block: a peer that does not
    serve /chain/header is handled by the caller (falls back to blocks).
    """
    url = f"{peer}/chain/header/{int(seq)}"
    if not netpolicy.peer_url_ok(url):
        return None
    if not netpolicy.fetch_allowed(url):
        return None
    params = {"element": str(element)} if element else None
    try:
        if client is None:
            kw = {"params": params} if params else {}
            r = requests.get(url, timeout=timeout,
                             headers=selfinfo.port_headers() or None,
                             allow_redirects=False, **kw)
        else:
            r = (client.get(url, params=params, timeout=timeout)
                 if params else client.get(url, timeout=timeout))
        if r.status_code != 200:
            return None
        raw = r.content
        if len(raw) > 128 * 1024:
            return None
        body = _strict_json_loads(raw.decode("utf-8")) or {}
        header = body.get("header") if isinstance(body, dict) else None
        return header if isinstance(header, dict) else None
    except (requests.RequestException, ValueError):
        return None


def fetch_snapshot(peer: str, seq: int, *, timeout: float = 60,
                   max_bytes: int = 64 * 1024 * 1024,
                   client: Any = None) -> dict | None:
    """One /utxo/snapshot answer of a peer, with a hard byte cap; else None.

    Streamed and capped: a large set is tens of MB, and the cap - not the peer -
    decides the allocation. The caller verifies every leaf and the root against
    the header of block `seq`; this only refuses the obviously insane.
    """
    url = f"{str(peer).rstrip('/')}/utxo/snapshot"
    if not netpolicy.peer_url_ok(url) or not netpolicy.fetch_allowed(url):
        return None
    try:
        if client is None:
            with requests.get(url, params={"seq": int(seq)}, timeout=timeout,
                              headers=selfinfo.port_headers() or None,
                              stream=True, allow_redirects=False) as r:
                return _snapshot_stream(r, max_bytes)
        r = client.get(url, params={"seq": int(seq)}, timeout=timeout)
        if r.status_code != 200:
            return None
        raw = r.content or b""
        return _snapshot_json(raw) if len(raw) <= int(max_bytes) else None
    except (requests.RequestException, ValueError):
        return None


def _snapshot_stream(r, max_bytes: int) -> dict | None:
    """Read a snapshot response in chunks, refusing anything over the cap."""
    if r.status_code != 200:
        return None
    declared = r.headers.get("Content-Length")
    if declared and declared.isdigit() and int(declared) > int(max_bytes):
        return None
    chunks, total = [], 0
    for chunk in r.iter_content(1 << 20):
        total += len(chunk)
        if total > int(max_bytes):
            return None
        chunks.append(chunk)
    return _snapshot_json(b"".join(chunks))


def _snapshot_json(raw: bytes) -> dict | None:
    """Parse a snapshot body; a non-object or non-JSON answer is None."""
    try:
        doc = _strict_json_loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def fetch_block(peer: str, seq: int, *, limit_bytes: int,
                timeout: float = 120, element: str | None = None,
                client: Any = None) -> bytes | None:
    """Download a block with a hard size cap; None if it is missing or too big.

    allow_redirects=False and no admin path: a peer must not turn the master into
    an SSRF client for whatever service sits behind the address. With a signed
    client the whole GET travels inside the encrypted envelope (and the CP2K
    claim comes back in the sealed response headers).
    """
    try:
        if not netpolicy.fetch_allowed(peer):
            return None
        kw = {"params": {"element": str(element)}} if element else {}
        if client is not None:
            r = client.get(f"{peer}/chain/block/{seq}", timeout=timeout, **kw)
            if r.status_code == 429:
                raise PeerRateLimited(peer, retry_after_seconds(r))
            if r.status_code != 200:
                return None
            data = r.content or b""
            if len(data) > limit_bytes:
                return None
            claimed = str((r.headers or {}).get("X-CP2K-Verified") or "").strip().lower()
            if len(claimed) != 64 or any(c not in "0123456789abcdef"
                                         for c in claimed):
                claimed = ""
            return BlockBytes(data, cp2k_verified_id=claimed)
        with requests.get(f"{peer}/chain/block/{seq}", timeout=timeout,
                          headers=selfinfo.port_headers() or None,
                          stream=True, allow_redirects=False, **kw) as r:
            if r.status_code == 429:
                raise PeerRateLimited(peer, retry_after_seconds(r))
            if r.status_code != 200:
                return None
            declared = r.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > limit_bytes:
                return None
            claimed = str(r.headers.get("X-CP2K-Verified") or "").strip().lower()
            if len(claimed) != 64 or any(c not in "0123456789abcdef"
                                         for c in claimed):
                claimed = ""
            chunks, total = [], 0
            for chunk in r.iter_content(1 << 20):
                total += len(chunk)
                if total > limit_bytes:
                    return None
                chunks.append(chunk)
            return BlockBytes(b"".join(chunks), cp2k_verified_id=claimed)
    except requests.RequestException:
        return None

def fetch_block_claim(peer: str, seq: int, *, timeout: float = 10,
                      element: str | None = None, client: Any = None) -> str:
    """The X-CP2K-Verified claim of a peer's copy of a block, without the body.

    The claim travels only with /chain/block, so a block accepted earlier from
    another peer never showed it. Read just the response headers with a one-byte
    Range request: the body is not downloaded, the exact block_id is compared
    against ours by the caller. Returns "" when the peer makes no claim.
    """
    try:
        if not netpolicy.fetch_allowed(peer):
            return ""
        kw = {"params": {"element": str(element)}} if element else {}
        if client is not None:
            # The lightweight JSON metadata carries the flag inside AES-GCM;
            # no zip download and no plaintext header to trust.
            r = client.get(f"{peer}/chain/block-meta/{int(seq)}",
                           timeout=timeout, **kw)
            if r.status_code == 429:
                raise PeerRateLimited(peer, retry_after_seconds(r))
            if r.status_code != 200:
                return ""
            data = r.json() or {}
            bid = str(data.get("block_id") or "").strip().lower()
            flag = data.get("cp2k_verified")
            if len(bid) != 64 or any(c not in "0123456789abcdef" for c in bid):
                return ""
            if flag is True or (isinstance(flag, str)
                                and flag.strip().lower() == bid):
                return bid
            return ""
        headers = dict(selfinfo.port_headers() or {})
        headers["Range"] = "bytes=0-0"
        r = requests.get(f"{peer}/chain/block/{seq}", timeout=timeout,
                         headers=headers, stream=True, allow_redirects=False,
                         **kw)
        try:
            if r.status_code == 429:
                raise PeerRateLimited(peer, retry_after_seconds(r))
            if r.status_code not in (200, 206):
                return ""
            claimed = str(r.headers.get("X-CP2K-Verified") or "").strip().lower()
        finally:
            close = getattr(r, "close", None)
            if callable(close):
                close()
        if len(claimed) != 64 or any(c not in "0123456789abcdef"
                                     for c in claimed):
            return ""
        return claimed
    except requests.RequestException:
        return ""
