#!/usr/bin/env python3
"""Blob retention/replication: missing-blob metric and the multi-peer fallback.

Run: python3 test/test_blob_ops.py
"""

import os
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master import blobs as blobs_mod  # noqa: E402
from dftnet.master.http import health_routes  # noqa: E402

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


def test_missing_used():
    print("--- referenced state files missing on disk ---")
    tmp = tempfile.mkdtemp(prefix="blob-missing-")
    app = blobs_mod.app_blobs()
    old_used = set(app.used)
    try:
        with open(os.path.join(tmp, "aa" * 32 + ".wfn"), "wb") as f:
            f.write(b"state")
        app.used = {"blobs/" + "aa" * 32 + ".wfn",
                    "blobs/" + "bb" * 32 + ".wfn"}
        check("one referenced blob exists, one is missing",
              blobs_mod.missing_used(app, tmp) == 1,
              blobs_mod.missing_used(app, tmp))
        app.used = set()
        check("no references, no missing blobs",
              blobs_mod.missing_used(app, tmp) == 0)
    finally:
        app.used = old_used
        shutil.rmtree(tmp, ignore_errors=True)


def test_fetch_fallback():
    print("--- a missing blob is asked from the next peer ---")
    real = blobs_mod._fetch_from
    calls = []

    def fake(blobs, peer, sha, n_atoms, *, cfg, max_bytes):
        calls.append(peer)
        if peer == "http://b:8000":
            return "/tmp/b.wfn"
        return None

    blobs_mod._fetch_from = fake
    try:
        cfg = {"output_dir": "/tmp", "peers": ["http://b:8000",
                                               "http://a:8000",
                                               "http://b:8000/"]}
        got = blobs_mod.fetch_blob(
            blobs_mod.app_blobs(), "http://a:8000/", "ab" * 32, 4,
            cfg=cfg, max_bytes=1 << 30)
        check("the primary 404 falls through to the next peer",
              got == "/tmp/b.wfn", got)
        check("the primary is asked once and duplicates are skipped",
              calls == ["http://a:8000", "http://b:8000"], calls)
        calls.clear()
        got2 = blobs_mod.fetch_blob(
            blobs_mod.app_blobs(), "http://c:8000", "ab" * 32, 4,
            cfg={"output_dir": "/tmp", "peers": []},
            max_bytes=1 << 30)
        check("no peer has it -> None", got2 is None and calls == [
            "http://c:8000"], (got2, calls))
    finally:
        blobs_mod._fetch_from = real


def test_health_metric():
    print("--- /health and /metrics expose blocks_without_blob ---")
    tmp = tempfile.mkdtemp(prefix="blob-health-")
    old_ctx = health_routes._CTX
    app = blobs_mod.app_blobs()
    old_used = set(app.used)
    try:
        with open(os.path.join(tmp, "cc" * 32 + ".wfn"), "wb") as f:
            f.write(b"state")
        app.used = {"blobs/" + "cc" * 32 + ".wfn",
                    "blobs/" + "dd" * 32 + ".wfn"}

        class FakeChain:
            def list_blocks(self, _d):
                return []

            def blobs_dir(self, _d):
                return tmp

        health_routes.use(health_routes.HealthContext(
            cfg={"output_dir": tmp, "element": "Cu"},
            chain=FakeChain(), local_head=lambda: (1, "id"),
            peer_heights=lambda: {}, template_stats=lambda: {},
            paused=lambda: False, now=lambda: time.time()))
        req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"),
                              headers={})
        h = health_routes.health(req)
        check("health reports blocks_without_blob",
              h.get("blocks_without_blob") == 1, h.get("blocks_without_blob"))
        r = health_routes.metrics(req)
        text = (getattr(r, "body", None) or getattr(r, "content", None)
                or getattr(r, "text", ""))
        if isinstance(text, bytes):
            text = text.decode("utf-8")
        check("metrics has cp2k_blocks_without_blob 1",
              "cp2k_blocks_without_blob 1" in text, text[:400])
    finally:
        health_routes._CTX = old_ctx
        app.used = old_used
        shutil.rmtree(tmp, ignore_errors=True)


def test_owner_refcount():
    print("--- one state, two owners: releasing one keeps the blob ---")
    tmp = tempfile.mkdtemp(prefix="blob-owners-")
    book = blobs_mod.Blobs()
    sha = "ee" * 32
    rel = "blobs/" + sha + ".wfn"
    path = os.path.join(tmp, sha + ".wfn")
    try:
        with open(path, "wb") as f:
            f.write(b"state")
        book.mark_used(rel, owner="chain")
        book.mark_used(rel, owner="backup")
        book.mark_unused(rel, owner="backup")
        gone = book.gc(tmp, 10 ** 9, pending_sec=0, orphan_sec=0)
        check("clearing the backup keeps the state of the active chain",
              gone == 0 and os.path.exists(path) and rel in book.used,
              (gone, rel in book.used))
        book.mark_unused(rel, owner="chain")
        gone2 = book.gc(tmp, 10 ** 9, pending_sec=0, orphan_sec=0)
        check("with no owners left the GC removes the state",
              gone2 == 1 and not os.path.exists(path)
              and rel not in book.used, (gone2, rel in book.used))
        # A path inserted straight into `used` (legacy callers/tests) is still
        # released by mark_unused without an owner record.
        rel2 = "blobs/" + "ff" * 32 + ".wfn"
        book.used.add(rel2)
        book.mark_unused(rel2)
        check("a legacy direct mark is released",
              rel2 not in book.used, sorted(book.used))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    test_missing_used()
    test_fetch_fallback()
    test_health_metric()
    test_owner_refcount()
    print()
    print(f"RESULT: {'PASS' if FAILED == 0 else 'FAIL'} ({TOTAL - FAILED}/{TOTAL})")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
