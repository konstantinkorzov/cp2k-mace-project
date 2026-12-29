#!/usr/bin/env python3
"""Monitoring routes: /health and /metrics (loopback only).

The handlers are called directly with a tiny request stand-in (the image has
no httpx TestClient); the chain is a temp zip with a real header.json so the
head-age reader is exercised end to end.

Run: python3 test/test_health_metrics.py
"""

import json
import os
import shutil
import sys
import tempfile
import time
import zipfile
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from fastapi import HTTPException  # noqa: E402

from dftnet.core import version as build_version  # noqa: E402
from dftnet.master.http import health_routes  # noqa: E402
from dftnet.protocol import consensus  # noqa: E402
from dftnet.protocol.block import format_block_time  # noqa: E402

TOTAL = 0
FAILED = 0


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def req(host="127.0.0.1", headers=None):
    return SimpleNamespace(client=SimpleNamespace(host=host),
                           headers=headers or {})


def make_block(directory, seq, created_at):
    name = f"{seq:06d}_Cu_2.zip"
    path = os.path.join(directory, name)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("header.json", json.dumps({"seq": seq,
                                              "created_at": created_at}))
        z.writestr("dft.json", "{}")
    return {"seq": seq, "path": path, "block_id": f"id{seq}"}


class FakeChain:
    def __init__(self, blocks=None, fail=False):
        self.blocks = blocks or []
        self.fail = fail

    def list_blocks(self, _dir):
        if self.fail:
            raise RuntimeError("index broken")
        return list(self.blocks)


def wire(tmp, blocks, *, height, head="id", peers=None, tstats=None,
         paused=False, now=None, fail=False, peer_versions=None):
    stamp = float(now if now is not None else time.time())
    health_routes.use(health_routes.HealthContext(
        cfg={"output_dir": tmp, "element": "Cu"},
        chain=FakeChain(blocks, fail=fail),
        local_head=lambda: (height, head),
        peer_heights=lambda: dict(peers or {}),
        template_stats=lambda: dict(tstats or {}),
        paused=lambda: paused,
        now=lambda: stamp,
        peer_versions=lambda: dict(peer_versions or {})))


def test_health_and_alerts():
    print("--- /health snapshot and alerts ---")
    tmp = tempfile.mkdtemp(prefix="health-")
    old_disk = health_routes.LOW_DISK_BYTES
    try:
        now = time.time()
        b2 = make_block(tmp, 2, format_block_time(int(now) - 10))
        wire(tmp, [b2], height=2, peers={"http://a": 4, "http://b": None},
             tstats={"pending": 25, "active": 3, "verifying": 1},
             paused=True, now=now,
             peer_versions={"http://a": {"version": "v32.0.99",
                                         "protocol": "v32"}})
        h = health_routes.health(req())
        check("health is ok and reports the protocol/element",
              h.get("ok") is True and h.get("protocol") == consensus.PROTOCOL_VERSION
              and h.get("element") == "Cu", h)
        check("health reports chain height and head id",
              h.get("height") == 2 and h.get("head_block_id") == "id", h)
        check("head block age is measured from created_at",
              isinstance(h.get("head_block_age_sec"), (int, float))
              and 0 <= h["head_block_age_sec"] < 120, h)
        check("health reports peers: one healthy, max 4",
              h.get("peers_total") == 2 and h.get("peers_healthy") == 1
              and h.get("peer_max_height") == 4, h)
        check("health reports the software version and peer versions",
              h.get("version") == build_version.software_version()
              and h.get("version")
              and h.get("peer_versions", {}).get("http://a", {})
              .get("version") == "v32.0.99", h)
        check("health reports template queue and pause",
              h.get("template") == {"pending": 25, "active": 3,
                                    "verifying": 1}
              and h.get("paused") is True, h)
        alerts = h.get("alerts") or []
        check("master_behind and queue_depth fire, chain_stalled does not",
              "master_behind" in alerts and "queue_depth" in alerts
              and "chain_stalled" not in alerts, alerts)
        check("health has no internal time field",
              "time" not in h, h)

        # A stale head is a stalled chain (height > 1).
        b2 = make_block(tmp, 2, format_block_time(int(now) - 7200))
        wire(tmp, [b2], height=2, now=now)
        h2 = health_routes.health(req())
        check("an old head fires chain_stalled",
              "chain_stalled" in (h2.get("alerts") or []), h2)

        # A genesis-only chain is not called stalled (genesis time is fixed).
        b1 = make_block(tmp, 1, format_block_time(int(now) - 7200))
        wire(tmp, [b1], height=1, now=now)
        h3 = health_routes.health(req())
        check("a genesis-only chain does not fire chain_stalled",
              "chain_stalled" not in (h3.get("alerts") or []), h3)

        # Low disk space is an alert.
        health_routes.LOW_DISK_BYTES = 1 << 80
        wire(tmp, [b2], height=2, now=now)
        h4 = health_routes.health(req())
        check("low disk space fires disk_free",
              "disk_free" in (h4.get("alerts") or []), h4)
    finally:
        health_routes.LOW_DISK_BYTES = old_disk
        shutil.rmtree(tmp, ignore_errors=True)


def test_metrics():
    print("--- /metrics exposition ---")
    tmp = tempfile.mkdtemp(prefix="metrics-")
    try:
        now = time.time()
        b2 = make_block(tmp, 2, format_block_time(int(now) - 5))
        wire(tmp, [b2], height=2, peers={"http://a": 5},
             tstats={"pending": 0, "active": 2, "verifying": 0},
             paused=False, now=now)
        r = health_routes.metrics(req())
        text = (getattr(r, "body", None)
                or getattr(r, "content", None)
                or getattr(r, "text", ""))
        if isinstance(text, bytes):
            text = text.decode("utf-8")
        check("metrics is text/plain",
              "text/plain" in str(getattr(r, "media_type", "")), r.media_type)
        check("metrics carries the info gauge with labels",
              f'cp2k_info{{protocol="{consensus.PROTOCOL_VERSION}",element="Cu"}} 1'
              in text, text[:400])
        check("metrics carries the build version gauge",
              f'cp2k_build_info{{version="{build_version.software_version()}"}} 1'
              in text, text[:400])
        check("metrics carries height, queue and disk gauges",
              "cp2k_chain_height 2" in text
              and "cp2k_template_active 2" in text
              and "cp2k_disk_free_bytes" in text, text)
        check("metrics fires master_behind and not queue_depth",
              "cp2k_alert_master_behind 1" in text
              and "cp2k_alert_queue_depth 0" in text, text)
        check("metrics has HELP/TYPE and ends with a newline",
              "# TYPE cp2k_chain_height gauge" in text
              and text.endswith("\n"), text[-200:])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_loopback_only():
    print("--- monitoring is loopback-only ---")
    tmp = tempfile.mkdtemp(prefix="monitor-")
    try:
        wire(tmp, [], height=0)
        for name, fn in (("health", health_routes.health),
                         ("metrics", health_routes.metrics)):
            try:
                fn(req(host="203.0.113.9"))
                check(f"/{name} refuses a remote caller", False)
            except HTTPException as e:
                check(f"/{name} refuses a remote caller",
                      e.status_code == 403, e.status_code)
            try:
                fn(req(host="127.0.0.1",
                       headers={"x-forwarded-for": "203.0.113.9"}))
                check(f"/{name} treats a proxied request as external", False)
            except HTTPException as e:
                check(f"/{name} treats a proxied request as external",
                      e.status_code == 403, e.status_code)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_loopback_guard_headers():
    print("--- the loopback guard rejects proxy headers, even empty ones ---")
    from dftnet.master.http import guards
    check("plain loopback is local",
          guards.is_loopback(req(host="127.0.0.1")) is True)
    check("a remote address is not local",
          guards.is_loopback(req(host="203.0.113.9")) is False)
    for name in ("x-forwarded-for", "x-real-ip", "forwarded", "via",
                 "x-forwarded-proto", "cf-connecting-ip", "true-client-ip"):
        check(f"an empty {name} marks a proxy (not local)",
              guards.is_loopback(
                  req(host="127.0.0.1", headers={name: ""})) is False)
        check(f"a set {name} marks a proxy (not local)",
              guards.is_loopback(
                  req(host="127.0.0.1", headers={name: "203.0.113.9"}))
              is False)


def test_broken_probes():
    print("--- broken probes never fail the endpoint ---")
    tmp = tempfile.mkdtemp(prefix="broken-")
    try:
        wire(tmp, [], height=0, fail=True)
        h = health_routes.health(req())
        check("a broken chain index still answers ok with zeros",
              h.get("ok") is True and h.get("height") == 0
              and h.get("peers_total") == 0, h)
        r = health_routes.metrics(req())
        text = (getattr(r, "body", None)
                or getattr(r, "content", None)
                or getattr(r, "text", ""))
        if isinstance(text, bytes):
            text = text.decode("utf-8")
        check("metrics still renders with a broken chain index",
              "cp2k_chain_height 0" in text, text[:300])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_health_and_alerts()
    test_metrics()
    test_loopback_only()
    test_loopback_guard_headers()
    test_broken_probes()
    print()
    print(f"RESULT: {'PASS' if FAILED == 0 else 'FAIL'} ({TOTAL - FAILED}/{TOTAL})")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
