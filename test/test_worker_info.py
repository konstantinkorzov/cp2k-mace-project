#!/usr/bin/env python3
"""Registered workers: protocol/version saved at registration and shown by
/admin/status; the worker client sends its build in the registration body.

Run: python3 test/test_worker_info.py
"""

import os
import sys
import threading
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.core import version as build_version  # noqa: E402
from dftnet.master import workers  # noqa: E402
from dftnet.master.http import admin_routes  # noqa: E402
from dftnet.master.http.app import WorkerRegistration  # noqa: E402
from dftnet.protocol import consensus  # noqa: E402
from dftnet.worker import client as worker_client  # noqa: E402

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


def main():
    state = SimpleNamespace(registered_workers={}, worker_by_identity={},
                            paused=False)
    registry = workers.Workers(state)
    ctx = workers.RegistrationContext(
        lock=threading.Lock(), max_workers=10, max_per_address=0,
        session_max=2, forget_sec=0, requeue=None,
        drop=lambda *_a: None,
        reasons={"restarted": "r", "silent": "s", "keyless": "k",
                 "idle": "i"})
    res = workers.register(
        registry, "worker-a", "addr-1", "pub-1", verified=True,
        ip="1.2.3.4", node_id="node-1", protocol="v32",
        version="v32.0.99", ctx=ctx, now=1000.0)
    rec = state.registered_workers.get(res.get("worker_id")) or {}
    check("registration stores protocol, version, address and time",
          rec.get("protocol") == "v32" and rec.get("version") == "v32.0.99"
          and rec.get("pubkey_hash") == "addr-1"
          and rec.get("registered_at") == 1000.0, rec)

    again = workers.register(
        registry, "worker-a", "addr-1", "pub-1", verified=True,
        ip="1.2.3.4", node_id="node-1", protocol="v32",
        version="v32.0.100", ctx=ctx, now=2000.0)
    rec2 = state.registered_workers.get(again.get("worker_id")) or {}
    check("a reconnect updates the version and keeps the registration time",
          again.get("known") is True
          and again.get("worker_id") == res.get("worker_id")
          and rec2.get("version") == "v32.0.100"
          and rec2.get("registered_at") == 1000.0, (again, rec2))

    cfg = {"element": "Cu", "reward_address": "dft1reward",
           "potential": "GTH-PBE-q11"}
    old_ctx = admin_routes._CTX
    admin_routes._CTX = SimpleNamespace(
        lock=threading.Lock(), state=state, cfg=cfg, settings={})
    try:
        out = admin_routes.admin_status()
    finally:
        admin_routes._CTX = old_ctx
    w = (out.get("workers") or [{}])[0]
    check("admin/status carries the master version",
          out.get("version") == build_version.software_version(),
          out.get("version"))
    check("admin/status worker row has address, protocol, version and time",
          w.get("worker_id") == res.get("worker_id")
          and w.get("address") == "addr-1"
          and w.get("protocol") == "v32"
          and w.get("version") == "v32.0.100"
          and w.get("registered_at") == 1000.0
          and isinstance(w.get("age_sec"), float),
          w)

    old_body = WorkerRegistration(
        name="worker-a", pubkey_hash="addr-1", public_key="pub-1",
        nonce="n", signature="s", payout_proven=False)
    check("an old worker body without protocol/version still validates",
          old_body.protocol is None and old_body.version is None,
          (old_body.protocol, old_body.version))
    new_body = WorkerRegistration(
        name="worker-a", pubkey_hash="addr-1", public_key="pub-1",
        nonce="n", signature="s", payout_proven=False,
        protocol="v32", version="v32.0.100", future_field="x")
    check("a new worker body with version and extra fields still validates",
          new_body.protocol == "v32" and new_body.version == "v32.0.100",
          (new_body.protocol, new_body.version))

    old_reg = workers.register(
        registry, "worker-old", "addr-2", "pub-2", verified=True,
        ip="1.2.3.4", node_id="node-2", ctx=ctx, now=3000.0)
    old_rec = state.registered_workers.get(old_reg.get("worker_id")) or {}
    check("an old worker registers with empty protocol/version",
          old_rec.get("protocol") == "" and old_rec.get("version") == ""
          and old_rec.get("registered_at") == 3000.0, old_rec)

    seen = {}

    class Resp:
        status_code = 200

        def __init__(self, data):
            self.data = data

        def raise_for_status(self):
            pass

        def json(self):
            return self.data

    class Http:
        def get(self, url, timeout=None):
            return Resp({"nonce": "00" * 16})

        def post(self, url, json=None, timeout=None):
            if "register-challenge" in url:
                return Resp({"nonce": "00" * 16})
            seen["payload"] = dict(json or {})
            return Resp({"worker_id": "worker_1", "session": "sess"})

    old_http = worker_client._http
    old_signer = worker_client.PAYOUT_SIGNER
    worker_client._http = lambda: Http()
    worker_client.PAYOUT_SIGNER = lambda _msg: b"\x01" * 64
    try:
        got = worker_client._register_once(
            "http://127.0.0.1:8000/register-worker", "worker-a",
            "addr-1", "pub-1")
    finally:
        worker_client._http = old_http
        worker_client.PAYOUT_SIGNER = old_signer
    p = seen.get("payload") or {}
    check("the worker client sends protocol and software version",
          bool(got) and p.get("protocol") == consensus.PROTOCOL_VERSION
          and p.get("version") == build_version.software_version(), p)

    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
