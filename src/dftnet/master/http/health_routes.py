"""Loopback monitoring: /health (JSON) and /metrics (Prometheus text).

Both endpoints are local-only: the same loopback rule as the admin API,
including the proxy-header check (a reverse proxy on 127.0.0.1 does not make
the caller local). They only read: chain height, head block age, peer heights
from the last ping (no network I/O), template queue depth, disk space and the
pause flag. A probe that fails becomes null/alert, never a 500.

The running master needs no wiring call: when no explicit HealthContext is
bound (tests do that), snapshot() resolves the live config, chain, peer loop,
template service and state singletons on each request.
"""

import os
import shutil
import time
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import HTTPException, Request
from fastapi.responses import PlainTextResponse

from ...core import version as build_version
from ...protocol import consensus
from . import guards
from .app import app

# Alert thresholds; a test or an operator (via env) may change them.
STALL_SEC = float(os.environ.get("HEALTH_STALL_SEC", "3600"))
LOW_DISK_BYTES = int(float(os.environ.get("HEALTH_LOW_DISK_BYTES",
                                          str(1024 ** 3))))
QUEUE_HIGH = int(os.environ.get("HEALTH_QUEUE_HIGH", "20"))
ALERTS = ("chain_stalled", "master_behind", "queue_depth", "disk_free")
EMPTY_QUEUE = {"pending": 0, "active": 0, "verifying": 0}


def _no_peer_versions() -> dict[str, dict]:
    return {}


@dataclass(frozen=True)
class HealthContext:
    """What monitoring needs from the master; wired once at start-up."""

    cfg: dict
    chain: Any
    local_head: Callable[[], tuple[int, str]]
    peer_heights: Callable[[], dict[str, int | None]]
    template_stats: Callable[[], dict]
    paused: Callable[[], bool]
    now: Callable[[], float] = time.time
    peer_versions: Callable[[], dict[str, dict]] = _no_peer_versions


_CTX: HealthContext | None = None


def use(ctx: HealthContext) -> None:
    """Bind the routes to the master (called from main at import)."""
    global _CTX
    _CTX = ctx


def _local_only(request: Any) -> None:
    """Refuse non-loopback monitoring requests with 403."""
    if not guards.is_loopback(request):
        raise HTTPException(status_code=403,
                            detail="monitoring is loopback-only")


def _head_age(blocks: list[dict], now: float) -> float | None:
    """Age of the head block in seconds (None when it cannot be read)."""
    try:
        from ...chain.store import read_header
        from ...protocol.block import parse_block_time
        head = blocks[-1]
        ts = parse_block_time(read_header(str(head["path"])).get("created_at"))
    except Exception:  # noqa: BLE001 - monitoring never fails the endpoint
        ts = None
    if ts is None:
        return None
    return round(max(0.0, float(now) - ts), 1)


def _live_context() -> HealthContext | None:
    """Resolve the running master's objects (the entry point wires none)."""
    try:
        from ... import chain as chain_mod
        from .. import config_load, peerloop, template_wiring
        from .. import state as state_mod
        cfg = config_load.app_config()
    except Exception:  # noqa: BLE001 - not a running master yet
        return None

    def _local_head() -> tuple[int, str]:
        return chain_mod.local_head(cfg["output_dir"])

    def _peers() -> dict[str, int | None]:
        try:
            return peerloop.app_loop().last_peer_heights()
        except Exception:  # noqa: BLE001 - loop not built yet
            return {}

    def _peer_versions() -> dict[str, dict]:
        try:
            return peerloop.app_loop().last_peer_versions()
        except Exception:  # noqa: BLE001 - loop not built yet
            return {}

    def _stats() -> dict:
        svc = template_wiring.current_service()
        return svc.stats() if svc is not None else {}

    def _paused() -> bool:
        return bool(state_mod.app_state().paused)

    return HealthContext(
        cfg=cfg, chain=chain_mod, local_head=_local_head,
        peer_heights=_peers, template_stats=_stats, paused=_paused,
        peer_versions=_peer_versions)


def snapshot() -> dict:
    """Current monitoring snapshot; bad probes yield null/empty values."""
    ctx = _CTX if _CTX is not None else _live_context()
    if ctx is None:
        return {"ok": False, "error": "monitoring is not wired", "alerts": []}
    cfg = ctx.cfg
    now = float(ctx.now())
    out_dir = str(cfg.get("output_dir") or ".")
    blocks: list[dict] = []
    try:
        blocks = list(ctx.chain.list_blocks(out_dir))
    except Exception:  # noqa: BLE001
        blocks = []
    height, head_id = 0, ""
    try:
        h, b = ctx.local_head()
        height, head_id = int(h), str(b)
    except Exception:  # noqa: BLE001
        height = int(blocks[-1]["seq"]) if blocks else 0

    head_age = _head_age(blocks, now) if blocks else None

    peers: dict[str, Any] = {}
    try:
        peers = dict(ctx.peer_heights() or {})
    except Exception:  # noqa: BLE001
        peers = {}
    peer_values = [int(h) for h in peers.values() if h is not None]
    peers_healthy = len(peer_values)
    peer_max = max(peer_values) if peer_values else None
    peer_versions: dict[str, Any] = {}
    try:
        peer_versions = dict(ctx.peer_versions() or {})
    except Exception:  # noqa: BLE001
        peer_versions = {}

    template = dict(EMPTY_QUEUE)
    try:
        stats = ctx.template_stats() or {}
        for key in template:
            template[key] = int(stats.get(key) or 0)
    except Exception:  # noqa: BLE001
        template = dict(EMPTY_QUEUE)

    blocks_without_blob: int | None = None
    try:
        from .. import blobs as blobs_mod
        blocks_without_blob = blobs_mod.missing_used(
            blobs_mod.app_blobs(), ctx.chain.blobs_dir(out_dir))
    except Exception:  # noqa: BLE001
        blocks_without_blob = None

    free_bytes: int | None = None
    total_bytes: int | None = None
    try:
        usage = shutil.disk_usage(out_dir)
        free_bytes, total_bytes = int(usage.free), int(usage.total)
    except Exception:  # noqa: BLE001
        free_bytes, total_bytes = None, None

    try:
        paused = bool(ctx.paused())
    except Exception:  # noqa: BLE001
        paused = False

    alerts: list[str] = []
    if head_age is not None and height > 1 and head_age > STALL_SEC:
        alerts.append("chain_stalled")
    if peer_max is not None and peer_max > height:
        alerts.append("master_behind")
    if template["pending"] >= QUEUE_HIGH:
        alerts.append("queue_depth")
    if free_bytes is not None and free_bytes < LOW_DISK_BYTES:
        alerts.append("disk_free")

    return {
        "ok": True,
        "protocol": consensus.PROTOCOL_VERSION,
        "version": build_version.software_version(),
        "peer_versions": peer_versions,
        "element": cfg.get("element"),
        "height": height,
        "head_block_id": head_id,
        "head_block_age_sec": head_age,
        "paused": paused,
        "peers_total": len(peers),
        "peers_healthy": peers_healthy,
        "peer_max_height": peer_max,
        "template": template,
        "blocks_without_blob": blocks_without_blob,
        "disk_free_bytes": free_bytes,
        "disk_total_bytes": total_bytes,
        "alerts": alerts,
        "time": int(now),
    }


@app.get("/health")
def health(request: Request) -> dict:
    """Loopback health probe: chain, peers, queue, disk and alerts as JSON."""
    _local_only(request)
    snap = snapshot()
    if not snap.get("ok"):
        return snap
    snap.pop("time", None)
    return snap


def _metric(name: str, helptext: str, value: Any,
            labels: str = "") -> list[str]:
    """One Prometheus gauge: HELP, TYPE and the sample line."""
    out: Any = float("nan") if value is None else value
    return [f"# HELP {name} {helptext}",
            f"# TYPE {name} gauge",
            f"{name}{labels} {out}"]


@app.get("/metrics")
def metrics(request: Request) -> PlainTextResponse:
    """Loopback Prometheus text exposition of the master monitoring values."""
    _local_only(request)
    snap = snapshot()
    lines: list[str] = []
    proto = str(snap.get("protocol") or "").replace("\\", "")
    element = str(snap.get("element") or "").replace("\\", "")
    lines += _metric("cp2k_info", "Master protocol and element.", 1,
                     f'{{protocol="{proto}",element="{element}"}}')
    build = str(snap.get("version") or "unknown").replace("\\", "")
    build = build.replace('"', "").replace("\n", "")
    lines += _metric("cp2k_build_info", "Master software subversion.", 1,
                     f'{{version="{build}"}}')
    lines += _metric("cp2k_chain_height", "Local chain height (blocks).",
                     snap.get("height", 0))
    lines += _metric("cp2k_head_block_age_seconds",
                     "Age of the head block in seconds.",
                     snap.get("head_block_age_sec"))
    lines += _metric("cp2k_paused", "1 when template issuance is paused.",
                     1 if snap.get("paused") else 0)
    lines += _metric("cp2k_peers_total", "Peers in the last ping snapshot.",
                     snap.get("peers_total", 0))
    lines += _metric("cp2k_peers_healthy", "Peers with a known height.",
                     snap.get("peers_healthy", 0))
    lines += _metric("cp2k_peer_max_height", "Highest peer height seen.",
                     snap.get("peer_max_height"))
    tpl_stats = snap.get("template") or {}
    lines += _metric("cp2k_template_pending",
                     "Accepted template results waiting for a block.",
                     tpl_stats.get("pending", 0))
    lines += _metric("cp2k_template_active",
                     "Live template offers holding a slot.",
                     tpl_stats.get("active", 0))
    lines += _metric("cp2k_template_verifying",
                     "Template results being verified by CP2K now.",
                     tpl_stats.get("verifying", 0))
    lines += _metric("cp2k_blocks_without_blob",
                     "Referenced state files missing on disk.",
                     snap.get("blocks_without_blob"))
    lines += _metric("cp2k_disk_free_bytes", "Free bytes in the results dir.",
                     snap.get("disk_free_bytes"))
    lines += _metric("cp2k_disk_total_bytes", "Total bytes in the results dir.",
                     snap.get("disk_total_bytes"))
    alerts = set(snap.get("alerts") or [])
    for name in ALERTS:
        lines += _metric(f"cp2k_alert_{name}", f"1 when {name} fires.",
                         1 if name in alerts else 0)
    return PlainTextResponse(
        "\n".join(lines) + "\n",
        media_type="text/plain; version=0.0.4; charset=utf-8")
