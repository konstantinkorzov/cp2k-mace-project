#!/usr/bin/env python3
"""Network address policy: which URLs the node is willing to fetch itself.

Needed both by the master (peer gossip) and by the worker (switching between
masters): the address comes from a foreign node, while the request is made by
our own process.
"""

import ipaddress
import socket
from urllib.parse import urlsplit

# Link-local and cloud metadata: the only addresses that must never be fetched.
# Private ranges (10/8, 172.16/12, 192.168/16, localhost) are ALLOWED on
# purpose: by design the network lives in a LAN and in docker.
_BLOCKED_HOSTS = {"169.254.169.254", "metadata.google.internal"}
_BLOCKED_PREFIXES = ("169.254.",)
_ALLOWED_SCHEMES = ("http", "https")

# The same rule by ADDRESS: a hostname check alone is not enough, because a name
# that resolves to 169.254.169.254 passes it and `requests` resolves it itself
# (audit 2026-12-05, F-08). Every outgoing request also checks the resolved
# address.
_BLOCKED_NETS = (
    ipaddress.ip_network("169.254.0.0/16"),      # link-local (IPv4 metadata)
    ipaddress.ip_network("fe80::/10"),           # link-local (IPv6)
    ipaddress.ip_network("fd00:ec2::254/128"),   # AWS metadata over IPv6
)

# IPv6 forms that carry an IPv4 address in their low 32 bits: NAT64
# well-known/local prefixes and the deprecated IPv4-compatible ::/96
# (audit 2026-12-19, A-9). :: and ::1 are not IPv4 addresses.
_EMBEDDED_IPV4_NETS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
    ipaddress.ip_network("::/96"),
)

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


def _address_blocked(text) -> bool:
    """A resolved address that must never be fetched (metadata / link-local)."""
    try:
        addr = ipaddress.ip_address(str(text).split("%")[0])
    except ValueError:
        return True                  # a resolver that gives garbage is refused
    # An IPv4 address can travel inside IPv6: IPv4-mapped (::ffff:169.254.169.254),
    # 6to4 (2002:a9fe:a9fe::/48) and Teredo forms reach the same host while
    # comparing unequal to an IPv4 network (audit 2026-12-19, A-1). Check the
    # embedded address too, not only the outer one.
    candidates = [addr]
    for attr in ("ipv4_mapped", "sixtofour"):
        embedded = getattr(addr, attr, None)
        if embedded is not None:
            candidates.append(embedded)
    teredo = getattr(addr, "teredo", None)
    if teredo is not None:
        candidates.extend(teredo)
    if isinstance(addr, ipaddress.IPv6Address) and int(addr) not in (0, 1):
        for net in _EMBEDDED_IPV4_NETS:
            if addr in net:
                candidates.append(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
                break
    return any(c in net for c in candidates for net in _BLOCKED_NETS)


def resolve_blocked(host: str, *, resolver=None) -> bool:
    """Does `host` resolve to a blocked address? Unresolvable counts as blocked.

    `resolver` is `socket.getaddrinfo`-shaped (tests pass a stub): the answer is
    a list of `(family, type, proto, canonname, sockaddr)`.
    """
    resolver = resolver or socket.getaddrinfo
    try:
        infos = list(resolver(host, None))
    except (OSError, UnicodeError, TypeError):
        return True
    if not infos:
        return True
    return any(_address_blocked(info[4][0]) for info in infos)


def fetch_allowed(url: str, *, resolver=None) -> bool:
    """May THIS node fetch the URL: the string rules AND the resolved address.

    `url_allowed` is a pure string check and stays cheap; every outgoing request
    to an address that came from a foreign node goes through this one, which
    also refuses a name that resolves to link-local/metadata (audit 2026-12-05,
    F-08). Private ranges stay allowed: the network lives in a LAN.
    """
    if not url_allowed(url):
        return False
    try:
        host = urlsplit(url.strip()).hostname or ""
    except ValueError:
        return False
    return not resolve_blocked(host, resolver=resolver)


def peer_url_ok(url: str) -> bool:
    """A peer address must not point at our own admin API.

    Segments are compared decoded: /%61dmin/peers, //admin/peers and
    /./admin/peers bypassed a raw comparison (audit 16, L-01).
    """
    from urllib.parse import unquote, urlsplit
    raw = urlsplit(str(url)).path or "/"
    segments = [s for s in unquote(raw).split("/") if s and s != "."]
    return not (segments and segments[0].lower() == "admin")


def _pinned_new_conn(conn):
    """Connect to the address we resolved and validated, never re-resolve.

    `fetch_allowed` checks the resolution before the request, but requests used
    to resolve the hostname again at connect time: a DNS-rebinding name could
    answer an allowed address first and link-local/metadata second (audit
    2026-12-19 round 3, A-5). Here the name is resolved once, every address is
    checked with `_address_blocked`, and the socket connects to the validated
    sockaddr; TLS still uses `conn.host` for SNI and certificate checks.
    """
    import socket

    from urllib3.exceptions import ConnectTimeoutError, NameResolutionError, NewConnectionError

    host = conn._dns_host
    port = conn.port
    try:
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as e:
        raise NameResolutionError(conn.host, conn, e) from e
    if not infos:
        raise NameResolutionError(conn.host, conn,
                                  "getaddrinfo returned no addresses")
    checked = []
    for info in infos:
        addr = str(info[4][0])
        if _address_blocked(addr):
            raise NewConnectionError(
                conn, f"resolved address {addr} is blocked by netpolicy")
        checked.append(info)
    last: Exception | None = None
    for info in checked:
        af, socktype, proto, _canonname, sockaddr = info
        sock = None
        try:
            sock = socket.socket(af, socktype, proto)
            from urllib3.util import connection as _u3_conn
            set_options = getattr(_u3_conn, "_set_socket_options", None)
            if set_options is not None:
                set_options(sock, conn.socket_options)
            if conn.timeout is not None:
                sock.settimeout(conn.timeout)
            if conn.source_address:
                sock.bind(conn.source_address)
            sock.connect(sockaddr)
            return sock
        except TimeoutError as e:
            last = e
            if sock is not None:
                sock.close()
        except OSError as e:
            last = e
            if sock is not None:
                sock.close()
    if isinstance(last, TimeoutError):
        raise ConnectTimeoutError(
            conn, f"Connection to {conn.host} timed out. "
                  f"(connect timeout={conn.timeout})") from last
    raise NewConnectionError(
        conn, f"Failed to establish a new connection: {last}") from last


def install_pinned_requests() -> None:
    """Make every `requests.Session` resolve and validate once per connection.

    Installed once on import of this module (all node HTTP code imports the
    policy); a test double that replaces `requests.get` is untouched.
    """
    try:
        import requests
        from requests.adapters import HTTPAdapter
        from urllib3.connection import HTTPConnection, HTTPSConnection
        from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
        from urllib3.poolmanager import PoolManager
    except Exception:  # noqa: BLE001 - optional in a minimal environment
        return
    session_cls = requests.sessions.Session
    if getattr(session_cls, "_cp2k_pinned", False):
        return

    class _PinnedHTTPConnection(HTTPConnection):
        def _new_conn(self):
            return _pinned_new_conn(self)

    class _PinnedHTTPSConnection(HTTPSConnection):
        def _new_conn(self):
            return _pinned_new_conn(self)

    class _PinnedHTTPConnectionPool(HTTPConnectionPool):
        ConnectionCls = _PinnedHTTPConnection

    class _PinnedHTTPSConnectionPool(HTTPSConnectionPool):
        ConnectionCls = _PinnedHTTPSConnection

    class _PinnedPoolManager(PoolManager):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.pool_classes_by_scheme = {
                "http": _PinnedHTTPConnectionPool,
                "https": _PinnedHTTPSConnectionPool,
            }

    class PinnedHTTPAdapter(HTTPAdapter):
        def init_poolmanager(self, connections, maxsize, block=False,
                             **pool_kwargs):
            self.poolmanager = _PinnedPoolManager(
                num_pools=connections, maxsize=maxsize, block=block,
                **pool_kwargs)

        def proxy_manager_for(self, proxy, **proxy_kwargs):
            # requests.adapters.HTTPAdapter builds an ordinary urllib3
            # ProxyManager here, whose pools resolve and connect themselves:
            # with HTTP_PROXY set the pinned connection classes never ran and
            # a rebinding name reached link-local through the proxy (audit
            # 2026-12-19, A-15). Node requests never use a proxy.
            raise ValueError(
                "proxies are not supported by the pinned node session "
                "(netpolicy pins DNS and refuses proxy connections)")

    orig_init = session_cls.__init__

    def _init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        # Ignore HTTP_PROXY/HTTPS_PROXY/ALL_PROXY from the environment: an env
        # proxy would take every node request out of the pinned pool.
        self.trust_env = False
        adapter = PinnedHTTPAdapter()
        self.mount("http://", adapter)
        self.mount("https://", adapter)

    session_cls.__init__ = _init
    session_cls._cp2k_pinned = True


install_pinned_requests()
