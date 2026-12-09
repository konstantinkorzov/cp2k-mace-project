"""The listening port this node advertises to other masters.

The address of a caller is known from TCP, but its listening port is not: the
source port of an outgoing connection is ephemeral. So every outgoing peer
request carries ``X-Master-Port`` - the port this node serves on. The value is
a hint only: the receiver pings it back and verifies a signed ``/secure/hello``
before the address becomes a peer (never in the request handler).

The port is set once at start-up from the same value uvicorn binds to.
"""

from __future__ import annotations

_PORT: int | None = None

# This node's transport key (X25519, hex). It is the one name a node has that no
# address can hide: an address may be loopback, LAN or public, with or without a
# trailing slash - the signed hello always carries the same key. Set by the
# encrypted client; peer lists use it to drop "my own address" whoever gossiped
# it.
_IDENTITY: str | None = None


def set_port(port: object) -> int | None:
    """Remember the port this node listens on (invalid values are ignored)."""
    global _PORT
    if isinstance(port, bool):
        value = None
    elif isinstance(port, int):
        value = port
    elif isinstance(port, str) and port.strip().isdigit():
        value = int(port.strip())
    else:
        value = None
    _PORT = value if value is not None and 1 <= value <= 65535 else None
    return _PORT


def set_identity(key: object) -> str | None:
    """Remember this node's transport key (None or "" forgets it)."""
    global _IDENTITY
    text = str(key or "").strip().lower()
    _IDENTITY = text or None
    return _IDENTITY


def identity() -> str | None:
    """This node's transport (X25519) key in hex, or None when not known yet."""
    return _IDENTITY


def port() -> int | None:
    """The advertised listening port, or None when it is not known yet."""
    return _PORT


def port_headers() -> dict[str, str]:
    """Headers that tell a peer where to reach this node (empty if unknown)."""
    value = port()
    return {"X-Master-Port": str(value)} if value else {}
