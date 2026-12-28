"""Forget one master address from every local setting.

An address that did not answer for two days is not a peer any more: the master
drops it from cfg["peers"]/peers.json, and this helper removes the same host
from the other places that remember it:

  * peers_candidates.json - the gossip candidate list;
  * master_trust.json / worker_trust.json - pinned node keys (TOFU);
  * config.json + results/config.local.json - peers and trusted_masters;
  * peer_downtime.json - the persisted first-failure time;
  * panel_masters.json / panel_processes.json - the panel's address book and
    the saved --master lists (the panel also does this on its own refresh).

Matching is by the normalised endpoint (scheme, host and port) when a port is
given: the same dead node is one address even if one list wrote
http://ip:8000 and another ip:8000, while a dead http://ip:9000 never removes
a live http://ip:8000 or its TOFU pin. A bare trusted_masters host has no port;
it is removed only for a dead peer on the usual master port (8000/80/443).
Loopback addresses (127.*, ::1, localhost, ::ffff:127.*) are never removed
automatically.
"""

from __future__ import annotations

import json
import os
from typing import Any
from urllib.parse import urlsplit

from dftnet.core import local_config
from dftnet.master import gossip, trusted_masters
from dftnet.transport import secure as secure_mod


def _host(value: Any) -> str:
    """IP/host of a URL, a bare address or a push label."""
    return trusted_masters.host_of(value)


def _is_loopback(value: Any) -> bool:
    host = _host(value)
    return (host == "localhost" or host in ("::1", "0.0.0.0")
            or host.startswith("127.") or host.startswith("::ffff:127."))


def _endpoint(value: Any) -> tuple[str, str]:
    """(host, scheme://host:port) of an address; port-less uses its scheme."""
    s = str(value or "").strip()
    if not s:
        return "", ""
    if s.startswith("push:"):
        s = s[5:].strip()
    if "://" not in s:
        s = "http://" + s
    try:
        u = urlsplit(s)
        host = (u.hostname or "").lower()
        port = u.port
    except ValueError:
        return "", s.lower().rstrip("/")
    scheme = (u.scheme or "http").lower()
    if port is None:
        port = 443 if scheme in ("https", "wss") else 80
    return host, f"{scheme}://{host}:{port}"


def _same_endpoint(a: Any, b: Any) -> bool:
    ha, ea = _endpoint(a)
    hb, eb = _endpoint(b)
    return bool(ha) and ha == hb and ea == eb


def _trusted_host_matches(entry: Any, url: str) -> bool:
    """A trusted_masters entry: bare host is removed for a default-port peer."""
    entry = str(entry or "").strip().lower()
    if not entry:
        return False
    if "://" in entry or ":" in entry:
        return _same_endpoint(entry, url)
    dead_host, dead_ep = _endpoint(url)
    if entry != dead_host:
        return False
    try:
        u = urlsplit(dead_ep)
        port = u.port
    except ValueError:
        return False
    # A bare host in trusted_masters names the master on the usual port; a
    # dead peer on a non-standard port must not drop trust in another port.
    return port in (None, 80, 443, 8000)


def _read_any(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_any(path: str, data: Any) -> None:
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    try:
        st = os.stat(path)
        os.chown(tmp, st.st_uid, st.st_gid)
    except OSError:
        pass
    os.replace(tmp, path)


def _value(entry: Any) -> Any:
    if (isinstance(entry, dict) and "value" in entry
            and set(entry) <= {"value", "help"}):
        return entry["value"]
    return entry


def _list(value: Any) -> list:
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, str):
        return value.replace(",", " ").replace(";", " ").split()
    return []


def forget_peer(url: str, cfg: dict, *, config_path: str | None = None,
                overlay_path: str | None = None,
                results_root: str | None = None) -> dict:
    """Remove the host of `url` from every saved list; return what changed."""
    host = _host(url)
    out: dict = {"host": host, "changed": []}
    if not host:
        return out
    if _is_loopback(url):
        out["skipped"] = "loopback"
        return out
    root = (results_root or cfg.get("results_root")
            or os.path.dirname(str(cfg.get("output_dir") or "")))
    if not root:
        return out

    # 1. Gossip candidates.
    try:
        cands = gossip.load(root)
        kept = [u for u in cands if not _same_endpoint(u, url)]
        if len(kept) != len(cands):
            gossip.save(root, kept)
            out["changed"].append(gossip.CANDIDATES_NAME)
    except Exception:  # noqa: BLE001 - a cleanup must not break the node
        pass

    # 2. Pinned node keys (master peer client and worker trust book).
    for name in ("master_trust.json", "worker_trust.json"):
        path = os.path.join(root, name)
        try:
            store = secure_mod.TrustStore(path)
            changed = False
            for key in list(store.entries()):
                if _same_endpoint(key, url) and store.forget(key):
                    changed = True
            if changed:
                out["changed"].append(name)
        except Exception:  # noqa: BLE001
            pass

    # 3. Persisted unavailability timer of the peer loop.
    down_path = os.path.join(root, "peer_downtime.json")
    down = _read_any(down_path)
    if isinstance(down, dict):
        kept_down = {k: v for k, v in down.items()
                     if not _same_endpoint(k, url)}
        if len(kept_down) != len(down):
            try:
                _write_any(down_path, kept_down)
                out["changed"].append("peer_downtime.json")
            except OSError:
                pass

    # 4. Panel address book and saved process --master lists.
    book_path = os.path.join(root, "panel_masters.json")
    book = _read_any(book_path)
    if isinstance(book, dict) and isinstance(book.get("masters"), dict):
        kept_book = {u: rec for u, rec in book["masters"].items()
                     if not _same_endpoint(u, url)}
        if len(kept_book) != len(book["masters"]):
            book["masters"] = kept_book
            try:
                _write_any(book_path, book)
                out["changed"].append("panel_masters.json")
            except OSError:
                pass
    proc_path = os.path.join(root, "panel_processes.json")
    procs = _read_any(proc_path)
    if isinstance(procs, list):
        proc_changed = False
        for rec in procs:
            if not isinstance(rec, dict):
                continue
            for key in ("masters", "peers"):
                if isinstance(rec.get(key), list):
                    kept = [u for u in rec[key]
                            if not _same_endpoint(u, url)]
                    if len(kept) != len(rec[key]):
                        rec[key] = kept
                        proc_changed = True
        if proc_changed:
            try:
                _write_any(proc_path, procs)
                out["changed"].append("panel_processes.json")
            except OSError:
                pass

    # 5. Operator settings: effective peers + trusted_masters in the overlay.
    if config_path and overlay_path:
        base = local_config.read_json(config_path) or {}
        overlay = local_config.read_json(overlay_path) or {}
        overlay_changed = False
        base_peers = [str(u) for u in _list(_value(base.get("peers")))]
        eff_peers = ([str(u) for u in overlay["peers"]]
                     if isinstance(overlay.get("peers"), list) else base_peers)
        kept_peers = [u for u in eff_peers if not _same_endpoint(u, url)]
        if len(kept_peers) != len(eff_peers):
            if local_config.values_equal(kept_peers, base_peers):
                overlay.pop("peers", None)
            else:
                overlay["peers"] = kept_peers
            overlay_changed = True
        base_trusted = trusted_masters.normalise(
            _value(base.get("trusted_masters")))
        eff_trusted = (trusted_masters.normalise(overlay.get("trusted_masters"))
                       if "trusted_masters" in overlay else base_trusted)
        kept_trusted = [h for h in eff_trusted
                        if not _trusted_host_matches(h, url)]
        if len(kept_trusted) != len(eff_trusted):
            if local_config.values_equal(kept_trusted, base_trusted):
                overlay.pop("trusted_masters", None)
            else:
                overlay["trusted_masters"] = kept_trusted
            overlay_changed = True
        if overlay_changed:
            try:
                local_config.write_overlay(overlay_path, overlay)
                out["changed"].append("config.local.json")
            except OSError:
                pass
    return out
