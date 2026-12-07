#!/usr/bin/env python3
"""Push sync: a master sends missing blocks to a peer that is behind.

The sender's logic is network-free here: get_height/bundle/post_bundle are
fakes, so the order, the stop-on-refusal and the element check are pinned
without a master or CP2K.

No network. Run: python3 test/test_push_sync.py
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master import push  # noqa: E402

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

    # the genesis is consensus: the sender's address is not a trust anchor
    peers = ["http://10.0.0.5:8000"]
    check("loopback may push an empty chain", push.sender_allowed("127.0.0.1", peers=peers, local_height=0) is True)
    check("a configured peer may push an empty chain",
          push.sender_allowed("10.0.0.5", peers=peers, local_height=0) is True)
    check("an unknown address may push an empty chain too",
          push.sender_allowed("10.0.0.9", peers=peers, local_height=0) is True)
    check("a non-empty chain accepts a verified next block from any address",
          push.sender_allowed("10.0.0.9", peers=[], local_height=3) is True)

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

    print()
    print(f"TOTAL: {TOTAL - FAILED}/{TOTAL} checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
