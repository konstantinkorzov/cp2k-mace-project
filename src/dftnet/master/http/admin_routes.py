"""Admin API of the master: status, config, peers, keys, sync, balances.

The routes are wired to the running master through AdminContext: the same objects
the rest of the process uses (state, config, chain handle, wallet), plus the
callbacks that still live in main (admin check, catch-up, persist). Nothing is
copied, so the panel and the CLI see the live node.
"""

import re
import time
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import HTTPException

from dftnet.core import log
from dftnet.core import version as build_version
from dftnet.master import acceptance, health, verify_bar
from dftnet.protocol import consensus
from dftnet.wallet import settings as wallet_settings
from dftnet.wallet import store as wallet_store

from .app import ConfigUpdate, PasswordChange, PeerAdd, PeerRekey, SecureClientKey, app


@dataclass(frozen=True)
class AdminContext:
    """What the admin routes need; wired once at start-up."""

    cfg: dict
    state: Any
    lock: Any
    settings: dict
    chain: Any
    local_head: Callable
    persist_peers: Callable
    persist_config: Callable
    normalize_peer: Callable
    is_master: Callable
    peer_client: Callable
    catch_up: Callable
    tr: Callable
    trf: Callable
    forget_peer: Callable | None = None
    node_keys: Callable | None = None
    secure_client_env: Callable | None = None


_CTX: Any = None


def use(ctx: AdminContext) -> None:
    """Bind the routes to the master (called from main at import)."""
    global _CTX
    _CTX = ctx


def _reward_address_of(cfg: dict):
    """The master's own payout address, or None when nothing is configured."""
    reward = cfg.get("reward_address")
    if reward:
        return str(reward)
    wallet = cfg.get("wallet")
    if wallet is None:
        return None
    try:
        latest = wallet.latest_key() or {}
        return str(latest.get("address") or "") or None
    except Exception as e:  # noqa: BLE001 - the card simply shows no address
        log.event(f"[Master] reward address of the wallet: {e}",
                  event="admin.reward_address", level="debug")
        return None


def _wallet_or_refuse():
    """The master wallet, or a clear 409 in the pool (address-only) mode.

    A master started with `--reward-address` has no wallet and must not open
    one: its coinbase share goes to the configured address. Key/password
    operations belong to the separate wallet entity, not to the role.
    """
    wallet = _CTX.cfg.get("wallet")
    if wallet is None:
        raise HTTPException(
            status_code=409,
            detail=_CTX.tr("this master uses a reward address, not a wallet; "
                           "manage keys with src/wallet/wallet.py"))
    return wallet


@app.get("/admin/status")
def admin_status():
    with _CTX.lock:
        workers = []
        now = time.time()
        for wid, rec in sorted(_CTX.state.registered_workers.items()):
            reg_at = rec.get("registered_at")
            last = rec.get("last_seen")
            workers.append({
                "worker_id": wid,
                "name": rec.get("name"),
                "pubkey": (rec.get("pubkey_hash") or "")[:16],
                "address": str(rec.get("pubkey_hash") or ""),
                "node_id": str(rec.get("node_id") or ""),
                "protocol": str(rec.get("protocol") or ""),
                "version": str(rec.get("version") or ""),
                "payout_proven": bool(rec.get("payout_proven")),
                "registered_at": reg_at,
                "active_task": None,
                "age_sec": (round(now - float(reg_at), 1)
                            if reg_at else None),
                "last_seen": last,
                "last_seen_sec": (round(now - float(last), 1)
                                  if last else None),
            })
        return {
            "paused": _CTX.state.paused,
            "protocol": consensus.PROTOCOL_VERSION,
            "version": build_version.software_version(),
            "element": _CTX.cfg["element"],
            # Where THIS master's share of the emission goes: the configured
            # reward address (pool role) or the wallet's latest key (legacy).
            "reward_address": _reward_address_of(_CTX.cfg),
            "potential": _CTX.cfg["potential"],
            "pending": 0,
            "active": 0,
            "verifying": 0,
            "completed": 0,
            "failed": 0,
            "workers": workers,
            "warnings": health.master_warnings(
                _CTX.cfg, _CTX.cfg.get("dft_status")),
            "config": {k: _CTX.cfg.get(k) for k in _CTX.settings},
        }


@app.get("/admin/config")
def admin_config_list():
    return {k: {"value": _CTX.cfg.get(k), "type": t.__name__} for k, t in _CTX.settings.items()}


@app.post("/admin/config")
def admin_config_set(update: ConfigUpdate):
    key = update.key
    if key not in _CTX.settings:
        raise HTTPException(status_code=400,
                            detail=_CTX.trf("cannot change {key!r}; available: {keys}",
                                       key=key, keys=sorted(_CTX.settings)))
    value: Any
    try:
        if _CTX.settings[key] is bool:
            if isinstance(update.value, str):
                value = update.value.strip().lower() in ("1", "true", "yes", "on")
            else:
                value = bool(update.value)
        else:
            value = _CTX.settings[key](update.value)
    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=400,
                            detail=_CTX.trf("invalid value: {err}", err=e))

    if key == "atom_diameter":
        # The same canonicalization as when writing a block (3 decimals, truncation),
        # otherwise the next block would silently diverge from the chain.
        try:
            value = consensus.canonical_diameter(value)
        except (ValueError, ArithmeticError) as e:
            raise HTTPException(status_code=400, detail=f"atom_diameter: {e}")

    _CTX.cfg[key] = value
    _CTX.persist_config(key, value)
    log.event(f"[Master] setting {key} = {value!r} (changed via admin API)",
              event="admin.config_set", key=key)
    return {"status": "ok", "key": key, "value": value}


@app.post("/admin/pause")
def admin_pause():
    _CTX.state.paused = True
    log.event("[Master] task issuance paused (master-cli pause)",
              event="admin.paused")
    return {"status": "ok", "paused": True}


@app.post("/admin/resume")
def admin_resume():
    _CTX.state.paused = False
    log.event("[Master] task issuance resumed (master-cli resume)",
              event="admin.resumed")
    return {"status": "ok", "paused": False}


@app.get("/admin/chain")
def admin_chain(verify: bool = False):
    element = _CTX.cfg["element"]
    blocks = _CTX.chain.list_blocks(_CTX.cfg["output_dir"])
    result = {
        "element": element,
        # list_blocks returns "system" (the chain slug), not "element":
        # the "element" key raised KeyError on the very first height (audit-7, L5).
        "blocks": [{k: b[k] for k in ("seq", "system", "n_atoms", "name")}
                   for b in blocks],
    }
    if verify:
        result["chain"] = _CTX.chain.verify_chain(
            _CTX.cfg["output_dir"], element,
            multiplicity_check=lambda n: acceptance.effective_multiplicity(
                n, _CTX.cfg))
    return result


@app.get("/admin/verified")
def admin_verified(cells: int = 160):
    """How much of THIS chain the node's own CP2K has verified (panel strip).

    The answer is in chain order: one cell per slice of the chain, filled by
    the share of verified blocks in it, so a verified tip fills the rightmost
    cell and a gap in the middle stays a gap. Genesis counts as verified (it is
    a fixed hash rule), so a fully checked chain reads 100%.
    """
    blocks = _CTX.chain.list_blocks(_CTX.cfg["output_dir"])
    status = _CTX.cfg.get("dft_status")
    flags = status.flags(blocks) if status is not None else [True] * len(blocks)
    out = verify_bar.bar(blocks, flags, cells=cells)
    out["element"] = _CTX.cfg["element"]
    return out


@app.get("/admin/peers")
def admin_peers():
    return {"peers": list(_CTX.cfg.get("peers") or []), "height": _CTX.local_head()[0]}


@app.get("/admin/trust")
def admin_trust():
    """Pinned peer node keys (the master's TOFU book) for the panel list."""
    get_client = getattr(_CTX, "peer_client", None)
    client = get_client() if get_client is not None else None
    if client is None:
        return {"pins": [], "available": False}
    pins = [{"url": url, "key": key}
            for url, key in sorted(client.trust.entries().items())]
    return {"pins": pins, "available": True}


def _check_peer_url(raw: str) -> str:
    """A peer URL from the panel/CLI: normalized, allowed, not this master."""
    url = _CTX.normalize_peer(raw)
    if not url:
        raise HTTPException(status_code=400, detail=_CTX.tr("empty url"))
    from dftnet.core import netpolicy
    # The URL comes from the panel/CLI, but the master then fetches it itself:
    # filtering the scheme and addresses (link-local/metadata) is mandatory, plus
    # we ask it to prove the node key when that is available (audit-10, M6).
    if not netpolicy.url_allowed(url):
        raise HTTPException(status_code=400,
                            detail=_CTX.tr("peer address is not allowed (http(s) only, "
                                      "no link-local/metadata)"))
    from dftnet.master import peer_http
    from dftnet.transport import secure as secure_mod
    # A loopback address needs no signature (the panel runs next to the master
    # and an old build may not answer hello), but it may be THIS master: adding
    # it would make the node a peer of itself. The identity check is by transport
    # key, so "127.0.0.1", "0.0.0.0", the LAN name and the public address are one
    # answer.
    if peer_http.is_self(url, secure=secure_mod):
        raise HTTPException(status_code=400,
                            detail=_CTX.tr("this is this master's own address"))
    return url


def _rekey_peer(url: str, confirm: bool) -> dict:
    """Plan or apply a TOFU re-pin through the master's peer client."""
    from dftnet.master import peer_trust
    get_client = getattr(_CTX, "peer_client", None)
    client = get_client() if get_client is not None else None
    if client is None:
        return {"ok": False, "verified": False, "changed": False,
                "rekeyed": False, "needs_confirm": False,
                "reason": "client_unavailable", "old": None, "new": None}
    return peer_trust.rekey(url, trust=client.trust, confirm=confirm,
                            on_rekey=client.clear_peer_cache)


_REKEY_REASONS = {
    "unverified": ("no master with a node key signature responds at the address", 400),
    "unpinned": ("there is no remembered key for the address", 400),
    "unchanged": ("the node key is unchanged", 200),
    "confirm_required": ("the node key has changed; confirm the new key", 200),
    "rekeyed": ("the node key is updated", 200),
}


@app.post("/admin/peers")
def admin_peer_add(req: PeerAdd):
    url = _check_peer_url(req.url)
    from urllib.parse import urlparse
    host = urlparse(url).hostname or ""
    if host not in ("127.0.0.1", "localhost", "::1") and not _CTX.is_master(url):
        # The address is refused by TOFU, not dead: show the old -> new key pair
        # so the operator can confirm the re-pin from the panel or the CLI.
        info = _rekey_peer(url, False)
        if info.get("verified") and info.get("changed"):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "peer_key_changed",
                    "url": url,
                    "old": info.get("old"),
                    "new": info.get("new"),
                    "message": _CTX.tr(
                        "the node key of this master has changed; confirm the "
                        "new key before adding the peer"),
                })
        raise HTTPException(status_code=400,
                            detail=_CTX.tr("no master with a node key signature "
                                      "responds at the address"))
    peers = list(_CTX.cfg.get("peers") or [])
    if url not in peers:
        peers.append(url)
        _CTX.cfg["peers"] = peers
        _CTX.persist_peers(peers)
    log.event(f"[Master] + peer {url}", event="admin.peer_added", peer=url)
    return {"status": "ok", "peers": peers}


@app.post("/admin/trust/rekey")
def admin_trust_rekey(req: PeerRekey):
    """Re-pin a peer whose node key changed (TOFU rotation by the operator).

    The new key is taken from a verified /secure/hello; nothing changes until
    `confirm` is true, so the panel can show the old -> new pair first.
    """
    url = _check_peer_url(req.url)
    info = _rekey_peer(url, bool(req.confirm))
    reason = str(info.get("reason") or "unverified")
    if reason == "client_unavailable":
        raise HTTPException(
            status_code=503,
            detail=_CTX.tr("encrypted peer client is unavailable: "
                           "the node key is not usable"))
    message, status = _REKEY_REASONS.get(reason, _REKEY_REASONS["unverified"])
    if status != 200:
        raise HTTPException(status_code=status, detail=_CTX.tr(message))
    if info.get("rekeyed"):
        log.event(f"[Master] peer {url} re-pinned: {str(info['old'])[:12]}... -> "
                  f"{str(info['new'])[:12]}...", event="admin.peer_rekeyed",
                  peer=url)
    return {
        "status": "ok",
        "ok": True,
        "url": url,
        "old": info.get("old"),
        "new": info.get("new"),
        "changed": bool(info.get("changed")),
        "rekeyed": bool(info.get("rekeyed")),
        "needs_confirm": bool(info.get("needs_confirm")),
        "message": _CTX.tr(message),
    }


@app.delete("/admin/peers")
def admin_peer_del(url: str):
    target = _CTX.normalize_peer(url)
    peers = [p for p in (_CTX.cfg.get("peers") or [])
             if _CTX.normalize_peer(p) != target]
    _CTX.cfg["peers"] = peers
    _CTX.persist_peers(peers)
    forget = getattr(_CTX, "forget_peer", None)
    if callable(forget):
        try:
            forget(target)
        except Exception:  # noqa: BLE001 - cleanup must not break the reply
            pass
    log.event(f"[Master] - peer {target}", event="admin.peer_removed", peer=target)
    return {"status": "ok", "peers": peers}


@app.post("/admin/sync")
def admin_sync():
    return {"catch_up": _CTX.catch_up()}


def _node_keys() -> dict | None:
    """Transport X25519/Ed25519 keys + fingerprints (not wallet keys)."""
    fn = getattr(_CTX, "node_keys", None)
    if not callable(fn):
        return None
    try:
        info = fn()
    except Exception:  # noqa: BLE001
        return None
    return info if isinstance(info, dict) else None


@app.get("/admin/node-keys")
def admin_node_keys():
    """Publish the master's transport keys for the exchange operator."""
    info = _node_keys()
    if not info:
        raise HTTPException(status_code=503,
                            detail=_CTX.tr("transport keys are unavailable"))
    return {"ok": True, **info}


_CLIENT_KEY_RE = re.compile(r"^[0-9a-f]{64}$")


def _client_key(value) -> str:
    """Normalise one trusted client key: trim + lower-case, exactly 64 hex."""
    key = str(value or "").strip().lower()
    if not _CLIENT_KEY_RE.match(key):
        raise HTTPException(
            status_code=400,
            detail=_CTX.tr("a public key must be exactly 64 hex characters"))
    return key


def _secure_clients_local() -> list[str]:
    raw = _CTX.cfg.get("secure_clients")
    return [str(k) for k in raw] if isinstance(raw, (list, tuple)) else []


def _secure_clients_env() -> list[str]:
    """Keys from MASTER_SECURE_CLIENTS (environment) through the main callback."""
    fn = getattr(_CTX, "secure_client_env", None)
    if not callable(fn):
        return []
    try:
        return [str(k) for k in (fn() or [])]
    except Exception:  # noqa: BLE001 - the view must still answer
        return []


def _secure_clients_view() -> dict:
    local = _secure_clients_local()
    env = _secure_clients_env()
    return {"status": "ok", "ok": True,
            "keys": sorted(set(local) | set(env)),
            "local": local, "env": sorted(set(env))}


@app.get("/admin/secure-clients")
def admin_secure_clients():
    """Trusted client keys (secure_clients) loaded by this running master."""
    return _secure_clients_view()


@app.post("/admin/secure-clients")
def admin_secure_clients_add(req: SecureClientKey):
    """Add one trusted client key: live list + overlay, effective immediately."""
    key = _client_key(req.key)
    local = _secure_clients_local()
    if key in local or key in _secure_clients_env():
        raise HTTPException(
            status_code=409,
            detail=_CTX.tr("this key is already in the trusted list"))
    local.append(key)
    _CTX.cfg["secure_clients"] = local
    _CTX.persist_config("secure_clients", local)
    log.event(f"[Master] + trusted client key {key}",
              event="admin.secure_client_added", key=key)
    return _secure_clients_view()


@app.delete("/admin/secure-clients")
def admin_secure_clients_remove(key: str):
    """Remove one trusted client key; the next request is no longer a client."""
    target = _client_key(key)
    local = _secure_clients_local()
    if target in _secure_clients_env():
        raise HTTPException(
            status_code=409,
            detail=_CTX.tr("this key comes from MASTER_SECURE_CLIENTS "
                           "(environment) and cannot be removed here"))
    if target not in local:
        raise HTTPException(
            status_code=404,
            detail=_CTX.tr("this key is not in the trusted list"))
    local = [k for k in local if k != target]
    _CTX.cfg["secure_clients"] = local
    _CTX.persist_config("secure_clients", local)
    log.event(f"[Master] - trusted client key {target}",
              event="admin.secure_client_removed", key=target)
    return _secure_clients_view()


@app.get("/admin/keys")
def admin_keys():
    wallet = _wallet_or_refuse()
    keys = wallet.keys()
    current = wallet.latest_key()
    out = {"current": current["id"] if current else None,
           "count": len(keys), "keys": keys}
    node = _node_keys()
    if node:
        out["node"] = node
    return out


@app.post("/admin/keys/new")
def admin_keys_new():
    key = _wallet_or_refuse().add_key()
    log.event(f"[Master] new key #{key['id']}: {key['address']}",
              event="admin.key_created", key_id=key["id"])
    return {"status": "ok", "key": key}


@app.post("/admin/passwd")
def admin_passwd(req: PasswordChange):
    try:
        _wallet_or_refuse().change_password(req.old, req.new)
    except wallet_store.WalletError as e:
        raise HTTPException(status_code=400, detail=_CTX.tr(e))
    log.event("[Master] master password changed", event="admin.password_changed")
    return {"status": "ok"}


@app.get("/admin/balances")
def admin_balances():
    wallet = _CTX.cfg.get("wallet")
    if wallet is not None:
        master_addresses = wallet.addresses()
    else:
        # Pool mode: the master's own share goes to the configured address.
        master_addresses = {str(_CTX.cfg.get("reward_address") or "")} - {""}
    # A display of the master's own wallet, not a mempool rule: available/
    # pending follow the wallet policy (src/wallet.json) like the wallet tab.
    conf = wallet_settings.confirmations()
    all_bal = _CTX.chain.balances(_CTX.cfg["output_dir"], None, conf)
    return {
        "confirmations": conf,
        "master": {a: b for a, b in all_bal.items() if a in master_addresses},
        "workers": {a: b for a, b in all_bal.items() if a not in master_addresses},
    }
