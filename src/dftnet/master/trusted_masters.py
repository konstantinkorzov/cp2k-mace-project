"""Operator-trusted master addresses: whose CP2K claim is accepted locally.

Local policy, not consensus: config.json -> trusted_masters lists IP addresses
(or host names) of masters whose CP2K verification claim is trusted. Such a
master marks its block messages with the block_id it verified
(`X-CP2K-Verified: <block_id>` on GET /chain/block, `verified=<block_id>` on
POST /chain/push); the receiver marks that block verified in dft_status without
running CP2K. The claim is only a hint: the receiver checks the source address
against this local list, so a peer that is not listed, or a block without the
flag, is verified the usual way.
"""

import ipaddress
from typing import Any
from urllib.parse import urlsplit


def _one_host(value: Any) -> str:
    """One address/URL/label -> lower-case IP or host string ("" when empty)."""
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if text.startswith("push:"):
        text = text[5:].strip()
    if "://" in text:
        try:
            text = urlsplit(text).hostname or ""
        except ValueError:
            text = ""
    elif text.startswith("["):
        text = text[1:].split("]", 1)[0]
    else:
        try:
            return str(ipaddress.ip_address(text))
        except ValueError:
            if text.count(":") == 1:
                text = text.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return text.rstrip(".")


def normalise(entries: Any) -> list[str]:
    """Normalise the trusted_masters setting: list or comma/space text -> hosts."""
    if entries is None:
        return []
    if isinstance(entries, str):
        raw = entries.replace(",", " ").replace(";", " ").replace("\n", " ").split()
    elif isinstance(entries, (list, tuple, set)):
        raw = list(entries)
    else:
        raw = [entries]
    out: list[str] = []
    for item in raw:
        host = _one_host(item)
        if host and host not in out:
            out.append(host)
    return out


def host_of(source: str) -> str:
    """The IP/host of a peer URL, a `push:<ip>` label or a bare address."""
    return _one_host(source)


def is_trusted(cfg: dict, source: str) -> bool:
    """Is `source` (peer URL, push label or IP) in cfg['trusted_masters']?"""
    host = host_of(source)
    if not host:
        return False
    return host in normalise((cfg or {}).get("trusted_masters"))
