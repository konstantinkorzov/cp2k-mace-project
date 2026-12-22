#!/usr/bin/env python3
"""Push sync: a master sends missing blocks to a peer that is behind.

The sender's logic is network-free here: get_height/bundle/post_bundle are
fakes, so the order, the stop-on-refusal and the element check are pinned
without a master or CP2K.

No network. Run: python3 test/test_push_sync.py
"""

import gzip
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.core import log as applog  # noqa: E402
from dftnet.master import peer_http, push  # noqa: E402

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
    # bundle round trip
    bundle = push.build_bundle(b"BLOCK", b"STATE")
    block, state = push.unpack_bundle(bundle)
    check("bundle keeps the block and the state", block == b"BLOCK" and state == b"STATE")
    check("a malformed bundle is refused", push.unpack_bundle(b"not a zip") == (None, None))

    # A gzip-compressed blob on disk must be sent uncompressed: the receiver
    # compares the bytes with the UNCOMPRESSED state_sha256.
    with tempfile.TemporaryDirectory() as root:
        d = os.path.join(root, "Cu")
        os.makedirs(os.path.join(d, "blocks"))
        os.makedirs(os.path.join(d, "blobs"))
        raw_state = b"WFN" + bytes(range(256)) * 8
        sha = hashlib.sha256(raw_state).hexdigest()
        blob = os.path.join(d, "blobs", f"{sha}.wfn")
        with gzip.open(blob, "wb") as f:
            f.write(raw_state)
        block_path = os.path.join(d, "blocks", "000001_Cu_2.zip")
        with zipfile.ZipFile(block_path, "w") as z:
            z.writestr("header.json", json.dumps(
                {"state_sha256": sha, "state_path": f"blobs/{sha}.wfn"}))
        sync = push.PushSync(
            cfg={"output_dir": d, "element": "Cu"}, client=None,
            local_head=lambda: (0, ""), peer_wiring=lambda: None, busy=None,
            verify_busy=RuntimeError, budget_error=RuntimeError,
            prune_mempool=lambda *a: None, sync_stage=lambda *a: None,
            block_max_bytes=lambda: 1 << 20)
        block, state = push.unpack_bundle(sync._bundle(block_path))
        check("a gzip blob is pushed uncompressed", state == raw_state)
        check("the block part is unchanged", block == open(block_path, "rb").read())

        class _PostClient:
            def __init__(self):
                self.url = ""

            def post(self, url, **kw):
                self.url = url
                return type("R", (), {"status_code": 200,
                                      "content": b'{"ok":true}'})()

        post = _PostClient()
        sync._post("http://p:8000", 2, b"x", post, height=5)
        check("push carries the sender height", "height=5" in post.url, post.url)
        sync._syncing_until = time.time() + 10
        check("a multi-block push pauses task issuing", sync.is_syncing() is True)
        sync._syncing_until = 0
        check("the pause ends after the sequence", sync.is_syncing() is False)

    # the genesis is consensus: the sender's address is not a trust anchor
    peers = ["http://10.0.0.5:8000"]
    check("loopback may push an empty chain", push.sender_allowed("127.0.0.1", peers=peers, local_height=0) is True)
    check("a configured peer may push an empty chain",
          push.sender_allowed("10.0.0.5", peers=peers, local_height=0) is True)
    check("an unknown address may push an empty chain too",
          push.sender_allowed("10.0.0.9", peers=peers, local_height=0) is True)
    check("a non-empty chain accepts a verified next block from any address",
          push.sender_allowed("10.0.0.9", peers=[], local_height=3) is True)

    check("a failed push is retried periodically",
          int(push.PUSH_RETRY_SEC) >= 5, push.PUSH_RETRY_SEC)

    # the sender's loop
    calls = []

    def make(local, height, elem="Cu", fail_at=None):
        def get_height(_peer):
            return {"element": elem, "height": height}

        def bundle(seq):
            return f"B{seq}".encode()

        def post(peer, seq, data):
            calls.append((peer, seq, data))
            if fail_at is not None and seq == fail_at:
                return {"ok": False, "reason": "not the next block", "height": seq - 1}
            return {"ok": True, "height": seq}

        return push.push_blocks("http://p:8000", element="Cu", local_height=local,
                                get_height=get_height, bundle=bundle,
                                post_bundle=post)

    calls.clear()
    res = make(4, 2)
    check("pushes exactly the missing blocks", [c[1] for c in calls] == [3, 4], calls)
    check("a complete push says ok", res["ok"] is True and res["pushed"] == 2, res)

    calls.clear()
    res = make(4, 4)
    check("nothing to push when the peer is level", not calls and res["pushed"] == 0, res)

    calls.clear()
    res = make(4, 2, elem="Fe")
    check("an element mismatch stops the push", not calls and res["ok"] is False, res)

    calls.clear()
    res = make(4, 2, fail_at=3)
    check("a refusal stops the push", [c[1] for c in calls] == [3] and res["ok"] is False, res)
    check("a refusal carries the reason", "not the next" in res.get("reason", ""), res)

    calls.clear()
    res = push.push_blocks("http://p:8000", element="Cu", local_height=4,
                           get_height=lambda _p: (_ for _ in ()).throw(RuntimeError("down")),
                           bundle=lambda s: b"",
                           post_bundle=lambda p, s, d: {"ok": True})
    check("an unreachable peer is a failure, not a crash",
          res["ok"] is False and "down" in res.get("reason", ""), res)

    res = push.push_blocks("http://p:8000", element="Cu", local_height=4,
                           get_height=lambda _p: {"element": "Cu", "height": 2},
                           bundle=lambda s: None,
                           post_bundle=lambda p, s, d: {"ok": True})
    check("a block without a readable state is not pushed",
          res["ok"] is False and "not readable" in res.get("reason", ""), res)

    # Short error reasons: no urllib3 pool/object reprs in the panel log.
    class ConnectTimeoutError(OSError):
        pass

    long_copy = ("_PinnedHTTPConnectionPool(host='10.0.0.5', port=8000): Max "
                 "retries exceeded with url: /chain/height (Caused by "
                 "ConnectTimeoutError(<_PinnedHTTPConnection(host='10.0.0.5', "
                 "port=8000) at 0x7ad3b8745e20>, 'Connection to 10.0.0.5 "
                 "timed out. (connect timeout=10)'))")
    check("a connect timeout is a short reason",
          peer_http.short_error(ConnectTimeoutError(long_copy))
          == "connection timed out", peer_http.short_error(long_copy))
    check("a refused connection is a short reason",
          peer_http.short_error(OSError("NewConnectionError: [Errno 111] "
                                        "Connection refused"))
          == "connection refused")
    check("a short exception text is kept",
          peer_http.short_error(RuntimeError("down")) == "down")

    # Push logs a dead peer once per reason and does not poke quarantined ones.
    with tempfile.TemporaryDirectory() as root:
        d = os.path.join(root, "Cu")
        os.makedirs(d, exist_ok=True)

        class _Bad:
            def __init__(self, label=None):
                self.label = label

            def bad(self, peer):
                return self.label is not None and self.label in str(peer)

        class _Client:
            pass

        stream = io.StringIO()
        applog.configure(stream=stream, level="info")
        try:
            failed = {"on": True}
            sync = push.PushSync(
                cfg={"output_dir": d, "element": "Cu",
                     "peers": ["http://10.0.0.5:8000"]},
                client=lambda: _Client(), local_head=lambda: (4, "h"),
                peer_wiring=lambda: None, busy=None,
                verify_busy=RuntimeError, budget_error=RuntimeError,
                prune_mempool=lambda *a: None, sync_stage=lambda *a: None,
                block_max_bytes=lambda: 1 << 20)
            sync._height = lambda _peer, _client: (_ for _ in ()).throw(
                ConnectTimeoutError(long_copy)) if failed["on"] else {
                    "element": "Cu", "height": 4, "head_sha256": "h"}
            sync._round()
            sync._round()
            out = stream.getvalue()
            check("a dead peer is logged once, not every round",
                  out.count("not pushed") == 1, out)
            check("the panel log has no urllib3 ConnectTimeoutError text",
                  "ConnectTimeoutError" not in out
                  and "_PinnedHTTPConnectionPool" not in out, out)
            failed["on"] = False
            sync._round()
            sync._round()
            out = stream.getvalue()
            check("a recovered peer is logged once",
                  out.count("reachable again") == 1, out)

            stream.truncate(0)
            stream.seek(0)
            sync.bad_peers = _Bad("10.0.0.5")
            failed["on"] = True
            sync._round()
            check("a quarantined peer is not pinged by push",
                  stream.getvalue() == "", stream.getvalue())
        finally:
            applog.configure(stream=None, level=None)

    print()
    print(f"TOTAL: {TOTAL - FAILED}/{TOTAL} checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
