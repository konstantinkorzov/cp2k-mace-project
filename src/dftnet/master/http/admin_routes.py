"""Admin API of the master: status, config, peers, keys, sync, balances.

The routes are wired to the running master through AdminContext: the same objects
the rest of the process uses (state, config, chain handle, wallet), plus the
callbacks that still live in main (admin check, catch-up, persist). Nothing is
copied, so the panel and the CLI see the live node.
"""

import time
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import HTTPException

from dftnet.core import log
from dftnet.master import acceptance, verify_bar
from dftnet.protocol import consensus
from dftnet.wallet import settings as wallet_settings
from dftnet.wallet import store as wallet_store

from .app import ConfigUpdate, PasswordChange, PeerAdd, app


@dataclass(frozen=True)
class AdminContext:
    """What the admin routes need; wired once at start-up."""

    cfg: dict
    state: Any
    lock: Any
    settings: dict
    check_admin: Callable
    chain: Any
    local_head: Callable
    persist_peers: Callable
    persist_config: Callable
    normalize_peer: Callable
    is_master: Callable
    catch_up: Callable
    tr: Callable
    trf: Callable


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
def admin_status(token: str | None = None):
    _CTX.check_admin(token)
    with _CTX.lock:
        active_by_worker = {info["worker_id"]: sid for sid, info in _CTX.state.active_tasks.items()}
        workers = []
        for wid, rec in sorted(_CTX.state.registered_workers.items()):
            sid = active_by_worker.get(wid)
            workers.append({
                "worker_id": wid,
                "name": rec.get("name"),
                "pubkey": (rec.get("pubkey_hash") or "")[:16],
                "active_task": sid,
                "age_sec": (round(time.time() - _CTX.state.active_tasks[sid]["time_sent"], 1)
                            if sid else None),
                "last_seen_sec": (round(time.time() - rec["last_seen"], 1)
                                  if rec.get("last_seen") else None),
            })
        return {
            "paused": _CTX.state.paused,
            "protocol": consensus.PROTOCOL_VERSION,
            "element": _CTX.cfg["element"],
            # Where THIS master's share of the emission goes: the configured
            # reward address (pool role) or the wallet's latest key (legacy).
            "reward_address": _reward_address_of(_CTX.cfg),
            "potential": _CTX.cfg["potential"],
            "pending": len(_CTX.state.pending_tasks),
            "active": len(_CTX.state.active_tasks),
            "verifying": len(_CTX.state.verifying_tasks),
            "completed": len(_CTX.state.completed_tasks),
            "failed": len(_CTX.state.failed_tasks),
            "workers": workers,
            "config": {k: _CTX.cfg.get(k) for k in _CTX.settings},
        }


@app.get("/admin/config")
def admin_config_list(token: str | None = None):
    _CTX.check_admin(token)
    return {k: {"value": _CTX.cfg.get(k), "type": t.__name__} for k, t in _CTX.settings.items()}


@app.post("/admin/config")
def admin_config_set(update: ConfigUpdate, token: str | None = None):
    _CTX.check_admin(token)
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
def admin_pause(token: str | None = None):
    _CTX.check_admin(token)
    _CTX.state.paused = True
    log.event("[Master] task issuance paused (master-cli pause)",
              event="admin.paused")
    return {"status": "ok", "paused": True}


@app.post("/admin/resume")
def admin_resume(token: str | None = None):
    _CTX.check_admin(token)
    _CTX.state.paused = False
    log.event("[Master] task issuance resumed (master-cli resume)",
              event="admin.resumed")
    return {"status": "ok", "paused": False}


@app.get("/admin/chain")
def admin_chain(verify: bool = False, token: str | None = None):
    _CTX.check_admin(token)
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
def admin_verified(cells: int = 160, token: str | None = None):
    """How much of THIS chain the node's own CP2K has verified (panel strip).

    The answer is in chain order: one cell per slice of the chain, filled by
    the share of verified blocks in it, so a verified tip fills the rightmost
    cell and a gap in the middle stays a gap. Genesis counts as verified (it is
    a fixed hash rule), so a fully checked chain reads 100%.
    """
    _CTX.check_admin(token)
    blocks = _CTX.chain.list_blocks(_CTX.cfg["output_dir"])
    status = _CTX.cfg.get("dft_status")
    flags = status.flags(blocks) if status is not None else [True] * len(blocks)
    out = verify_bar.bar(blocks, flags, cells=cells)
    out["element"] = _CTX.cfg["element"]
    return out


@app.get("/admin/peers")
def admin_peers(token: str | None = None):
    _CTX.check_admin(token)
    return {"peers": list(_CTX.cfg.get("peers") or []), "height": _CTX.local_head()[0]}


@app.post("/admin/peers")
def admin_peer_add(req: PeerAdd, token: str | None = None):
    _CTX.check_admin(token)
    url = _CTX.normalize_peer(req.url)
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
    from urllib.parse import urlparse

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
    host = urlparse(url).hostname or ""
    if host not in ("127.0.0.1", "localhost", "::1") and not _CTX.is_master(url):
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


@app.delete("/admin/peers")
def admin_peer_del(url: str, token: str | None = None):
    _CTX.check_admin(token)
    target = _CTX.normalize_peer(url)
    peers = [p for p in (_CTX.cfg.get("peers") or [])
             if _CTX.normalize_peer(p) != target]
    _CTX.cfg["peers"] = peers
    _CTX.persist_peers(peers)
    log.event(f"[Master] - peer {target}", event="admin.peer_removed", peer=target)
    return {"status": "ok", "peers": peers}


@app.post("/admin/sync")
def admin_sync(token: str | None = None):
    _CTX.check_admin(token)
    return {"catch_up": _CTX.catch_up()}


@app.get("/admin/keys")
def admin_keys(token: str | None = None):
    _CTX.check_admin(token)
    wallet = _wallet_or_refuse()
    keys = wallet.keys()
    current = wallet.latest_key()
    return {"current": current["id"] if current else None,
            "count": len(keys), "keys": keys}


@app.post("/admin/keys/new")
def admin_keys_new(token: str | None = None):
    _CTX.check_admin(token)
    key = _wallet_or_refuse().add_key()
    log.event(f"[Master] new key #{key['id']}: {key['address']}",
              event="admin.key_created", key_id=key["id"])
    return {"status": "ok", "key": key}


@app.post("/admin/passwd")
def admin_passwd(req: PasswordChange, token: str | None = None):
    _CTX.check_admin(token)
    try:
        _wallet_or_refuse().change_password(req.old, req.new)
    except wallet_store.WalletError as e:
        raise HTTPException(status_code=400, detail=_CTX.tr(e))
    log.event("[Master] master password changed", event="admin.password_changed")
    return {"status": "ok"}


@app.get("/admin/balances")
def admin_balances(token: str | None = None):
    _CTX.check_admin(token)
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
