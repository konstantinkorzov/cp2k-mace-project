#!/usr/bin/env python3
"""Network address policy: which URLs the node is willing to fetch itself.

Needed both by the master (peer gossip) and by the worker (switching between
masters): the address comes from a foreign node, while the request is made by
our own process.
"""

from urllib.parse import urlsplit

# Link-local and cloud metadata: the only addresses that must never be fetched.
# Private ranges (10/8, 172.16/12, 192.168/16, localhost) are ALLOWED on
# purpose: by design the network lives in a LAN and in docker.
_BLOCKED_HOSTS = {"169.254.169.254", "metadata.google.internal"}
_BLOCKED_PREFIXES = ("169.254.",)
_ALLOWED_SCHEMES = ("http", "https")

# A peer address is compared, logged and written to peers.json / peers_candidates
# .json, and it arrives from a foreign node (worker gossip, /get_masters): an
# unbounded one is a file-filling and CPU weapon - the JSON body allows megabytes,
# and audit_candidates.py passed a 1.4 MB hostname through this check. DNS names
# stop at 253 bytes, and a peer URL carries nothing but host:port and a short
# path, so one generous cap covers every legitimate case.
MAX_URL_LEN = 512
MAX_HOST_LEN = 253


def url_allowed(url: str) -> bool:
    """True if the address may be used for the node's outgoing requests."""
    if not isinstance(url, str) or not url.strip():
        return False
    if len(url.strip()) > MAX_URL_LEN:
        return False
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return False
    if parts.scheme not in _ALLOWED_SCHEMES or not parts.hostname:
        return False
    if len(parts.hostname) > MAX_HOST_LEN:
        return False
    if parts.username or parts.password:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    host = parts.hostname.lower().rstrip(".")
    if host in _BLOCKED_HOSTS:
        return False
    if any(host.startswith(prefix) for prefix in _BLOCKED_PREFIXES):
        return False
    return True


def peer_url_ok(url: str) -> bool:
    """A peer address must not point at our own admin API.

    Segments are compared decoded: /%61dmin/peers, //admin/peers and
    /./admin/peers bypassed a raw comparison (audit 16, L-01).
    """
    from urllib.parse import unquote, urlsplit
    raw = urlsplit(str(url)).path or "/"
    segments = [s for s in unquote(raw).split("/") if s and s != "."]
    return not (segments and segments[0].lower() == "admin")
