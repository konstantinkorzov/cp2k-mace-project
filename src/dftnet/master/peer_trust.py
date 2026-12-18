"""Re-pinning a peer node key (TOFU rotation by the operator).

A changed node key is refused on purpose: that is what makes TOFU protect a
node from substitution. When the operator knows the peer was rebuilt (its
`results/node` was recreated and it really has a new key), the admin API can
re-pin it. The new key is taken from a VERIFIED `/secure/hello`, so the
operator sees the exact old -> new pair, and the pin is replaced only after an
explicit confirmation.

`inspect()` plans the operation, `rekey()` applies it. The hello fetch is
injectable so tests need no network.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from dftnet.transport import secure as secure_mod

from . import peer_http

_TRUST_CACHE: dict[str, Any] = {}


def replay_known(from_hex: str, cfg: dict, workers: dict) -> bool:
    """Is this envelope key a node the master already knows?

    Used by ReplayGuard to keep known senders' nonces out of reach of a flood
    of arbitrary keys (audit 2026-12-19, A-11): pinned peer masters
    (master_trust.json) and registered workers (their node key, recorded by
    /register-worker from the authenticated envelope).
    """
    key = str(from_hex or "").strip().lower()
    if not key:
        return False
    path = os.path.join(str(cfg.get("results_root") or ""),
                        "master_trust.json")
    store = _TRUST_CACHE.get(path)
    if store is None:
        store = secure_mod.TrustStore(path)
        _TRUST_CACHE[path] = store
    if key in {str(v).lower() for v in store.entries().values()}:
        return True
    try:
        recs = list(workers.values())
    except Exception:  # noqa: BLE001 - the registry is being mutated
        return False
    return any(isinstance(rec, dict)
               and str(rec.get("node_id") or "").lower() == key
               for rec in recs)


def provider(cfg: dict, state: Any) -> Callable[[str], bool]:
    """known_provider callback for ReplayGuard (audit 2026-12-19, A-11)."""
    return lambda from_hex: replay_known(from_hex, cfg,
                                         state.registered_workers)


def trust_host(url: str) -> str:
    """The TrustStore key of a peer: scheme://netloc, no trailing slash."""
    parts = urlsplit(str(url or ""))
    if parts.scheme and parts.netloc:
        return f"{parts.scheme.lower()}://{parts.netloc}"
    return str(url or "").rstrip("/")


def inspect(url: str, *, trust: Any, secure: Any = secure_mod,
            hello: Callable[..., dict | None] | None = None,
            timeout: float = 5.0) -> dict:
    """Compare the pinned key of `url` with the key its signed hello presents.

    Returns a plan: old (pinned), new (verified hello key), verified, changed.
    Nothing is written. `trust` is a TrustStore (master_trust.json or
    worker_trust.json); the caller passes its own.
    """
    host = trust_host(url)
    old = trust.get(host)
    fetch = peer_http.hello if hello is None else hello
    payload = fetch(url, secure=secure, timeout=timeout)
    if payload is None:
        return {"url": url, "host": host, "pinned": old is not None,
                "old": old, "new": None, "verified": False, "changed": False,
                "reason": "unverified"}
    new = str(payload.get("x") or "").lower()
    return {"url": url, "host": host, "pinned": old is not None,
            "old": old, "new": new, "verified": True,
            "changed": bool(old is not None and old != new),
            "reason": None}


def rekey(url: str, *, trust: Any, confirm: bool = False,
          on_rekey: Callable[[str], None] | None = None,
          secure: Any = secure_mod,
          hello: Callable[..., dict | None] | None = None,
          timeout: float = 5.0) -> dict:
    """Plan or apply a re-pin of a peer's node key.

    Without `confirm` the plan is returned and the store is untouched. With
    `confirm` the old pin is replaced by the verified hello key and
    `on_rekey(host)` (the node's own in-memory cache reset) is called.
    Reasons: unverified / unpinned / unchanged / confirm_required / rekeyed.
    """
    info = inspect(url, trust=trust, secure=secure, hello=hello,
                   timeout=timeout)
    if not info["verified"]:
        info.update(ok=False, rekeyed=False, needs_confirm=False)
        return info
    if not info["pinned"]:
        info.update(ok=False, rekeyed=False, needs_confirm=False,
                    reason="unpinned")
        return info
    if not info["changed"]:
        info.update(ok=True, rekeyed=False, needs_confirm=False,
                    reason="unchanged")
        return info
    if not confirm:
        info.update(ok=False, rekeyed=False, needs_confirm=True,
                    reason="confirm_required")
        return info
    trust.rekey(info["host"], info["new"])
    if on_rekey is not None:
        on_rekey(info["host"])
    info.update(ok=True, rekeyed=True, needs_confirm=False, reason="rekeyed")
    return info
