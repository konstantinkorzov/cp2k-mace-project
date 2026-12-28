#!/usr/bin/env python3
"""
Tests of transport encryption (offline, no network).

    python3 test/test_secure.py
"""

import asyncio
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "src"))

from dftnet.transport import secure  # noqa: E402

RESULTS = []


def check(name, ok, extra=""):
    RESULTS.append((name, bool(ok)))
    print(f"[{'OK ' if ok else 'FAIL'}] {name} {extra}")


def main():
    a = os.urandom(32)
    b = os.urandom(32)
    priv_a, pub_a = secure.transport_keypair(a)
    priv_b, pub_b = secure.transport_keypair(b)

    # keys are deterministic and different
    check("node key is deterministic", secure.transport_public(a) == pub_a)
    check("keys of different nodes differ", pub_a != pub_b)

    # hello: the self-signature is verified
    hello = secure.hello_payload(a)
    check("hello passes signature verification", secure.verify_hello(hello) is None)
    bad = dict(hello, x=pub_b.hex())
    check("key substitution in hello is caught", secure.verify_hello(bad) is not None)

    # request: decrypted by the server
    env = secure.seal_request(a, pub_b, "GET", "/get-task",
                              query={"worker_id": "w1", "session": "s3cret"})
    guard = secure.ReplayGuard()
    from_hex, method, path, query, body = secure.open_request(
        priv_b, pub_b, env, "/get-task", guard)
    check("envelope decrypted", (method, path) == ("GET", "/get-task"))
    check("query (including session) is inside the cipher", query.get("session") == "s3cret")
    check("sender identified by key", from_hex == pub_a.hex())

    # a replay does not pass
    try:
        secure.open_request(priv_b, pub_b, env, "/get-task", guard)
        check("replay rejected", False)
    except ValueError as e:
        check("replay rejected", "replay" in str(e), str(e))

    # A-11: strangers get a bounded share; a known sender is never blocked.
    import base64 as _b64
    g_known = secure.ReplayGuard(max_entries=10, max_per_sender=5,
                                 known_provider=lambda s: s == pub_a.hex())
    _n = lambda i: _b64.b64encode(i.to_bytes(12, "big")).decode()
    for _k in range(2):
        for _i in range(5):
            g_known.check(f"{_k:064x}", _n(_k * 50 + _i), 0)
    check("A-11: strangers fill only their share",
          len(g_known._unknown_seen) <= g_known.unknown_max,
          (len(g_known._unknown_seen), g_known.unknown_max))
    check("A-11: a known sender is still accepted",
          g_known.check(pub_a.hex(), _n(1), 0) is None)
    check("A-11: the known sender's replay is refused",
          g_known.check(pub_a.hex(), _n(1), 0) == "envelope: replay")

    # H4: nonce is exactly 12 bytes of base64, the cache is bounded by count
    try:
        secure.open_request(priv_b, pub_b, dict(env, n="x" * 1000),
                            "/get-task", guard)
        check("H4: a long nonce is rejected", False)
    except ValueError as e:
        check("H4: a long nonce is rejected", "nonce" in str(e), str(e))
    g2 = secure.ReplayGuard(max_entries=100)
    for i in range(200):
        g2.check("a" * 64, _b64.b64encode(i.to_bytes(12, "big")).decode(), 0)
    check("H4: the nonce cache is bounded by count", len(g2._seen) <= 100,
          len(g2._seen))

    # A binary body (block+state zip on /chain/push) must survive the envelope:
    # bytes outside UTF-8 used to fail with "surrogates not allowed".
    binary = bytes(range(256)) * 3 + b"\x00\xffpush"
    env_bin = secure.seal_request(a, pub_b, "POST", "/chain/push",
                                  query={"seq": 2}, body=binary)
    _, m_bin, p_bin, q_bin, body_bin = secure.open_request(
        priv_b, pub_b, env_bin, "/chain/push")
    check("a binary body survives the envelope",
          (m_bin, p_bin, q_bin.get("seq"), body_bin) ==
          ("POST", "/chain/push", "2", binary),
          f"{len(body_bin)} bytes")

    # a foreign key cannot decrypt
    env2 = secure.seal_request(a, pub_b, "POST", "/submit-result", body=b'{"x":1}')
    try:
        secure.open_request(secure.transport_keypair(os.urandom(32))[0],
                            pub_a, env2, "/submit-result")
        check("a foreign node cannot decrypt", False)
    except Exception:
        check("a foreign node cannot decrypt", True)

    # ciphertext substitution
    env3 = json.loads(json.dumps(env2))
    import base64
    ct = bytearray(base64.b64decode(env3["c"]))
    ct[0] ^= 0xFF
    env3["c"] = base64.b64encode(bytes(ct)).decode()
    try:
        secure.open_request(priv_b, pub_b, env3, "/submit-result")
        check("ciphertext substitution is caught", False)
    except Exception:
        check("ciphertext substitution is caught", True)

    # timestamp outside the tolerance
    old = secure.seal_request(a, pub_b, "GET", "/x", ts=int(time.time()) - 3600)
    try:
        secure.open_request(priv_b, pub_b, old, "/x")
        check("old envelope rejected", False)
    except ValueError as e:
        check("old envelope rejected", "timestamp" in str(e), str(e))

    # TOFU: the key is remembered, a change is refused
    trust = os.path.join(tempfile.mkdtemp(), "trust.json")
    store = secure.TrustStore(trust)
    check("first contact pins the key",
          store.pin("http://m1:8000", pub_a.hex()) is None
          and secure.TrustStore(trust).get("http://m1:8000") == pub_a.hex())
    check("key change is caught",
          secure.TrustStore(trust).pin("http://m1:8000", pub_b.hex()) is not None)

    from dftnet.transport import http as transport_http
    required = transport_http.SECURE_REQUIRED_PREFIXES
    check("template worker routes require encryption off loopback",
          "/get-template" in required
          and "/submit-template-result" in required, required)

    # A-1: a 2 MB binary state/bundle on /chain/push/block must survive the
    # envelope: the old 8 MiB cap rejected it with 413 before decryption.
    srv_seed = b"\x33" * 32
    srv_pub = secure.transport_public(srv_seed)
    bundle = b"PK" + os.urandom(2000) + os.urandom(2_000_000)
    env_push = secure.seal_request(
        a, srv_pub, "POST", "/chain/push/block",
        query={"seq": "2", "tip": "a" * 64}, body=bundle)
    wire = json.dumps(env_push).encode("utf-8")
    box = {}

    async def push_inner(scope, receive, send):
        got = b""
        while True:
            msg = await receive()
            got += msg.get("body", b"")
            if not msg.get("more_body"):
                break
        box["body"] = got
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def push_roundtrip():
        mw = transport_http.SecureASGIMiddleware(
            push_inner, seed_provider=lambda: srv_seed, require=True)
        msgs = []

        async def receive():
            return {"type": "http.request", "body": wire, "more_body": False}

        async def send(msg):
            msgs.append(msg)

        scope = {"type": "http", "method": "POST", "path": "/chain/push/block",
                 "headers": [(b"x-secure", b"1"),
                             (b"content-type", b"application/json"),
                             (b"content-length", str(len(wire)).encode())],
                 "client": ("198.51.100.9", 5555),
                 "query_string": b"seq=2&tip=" + b"a" * 64}
        await mw(scope, receive, send)
        return next((m["status"] for m in msgs
                     if m["type"] == "http.response.start"), None)

    status = asyncio.run(push_roundtrip())
    check("A-1: a 2 MB state through /chain/push/block reaches the route",
          status == 200 and box.get("body") == bundle,
          (status, len(wire), len(box.get("body") or b"")))
    check("A-1: the push envelope cap covers the push block envelope",
          transport_http.envelope_cap("/chain/push/block")
          >= transport_http.CONVERT_MAX_BYTES_PUSH
          and transport_http.CONVERT_MAX_BYTES
          >= transport_http.MAX_ZIP_BLOCK_B64,
          (len(wire), transport_http.envelope_cap("/chain/push/block"),
           transport_http.CONVERT_MAX_BYTES))

    # A-3: /chain/push/headers keeps a small cap even though push blocks use 48 MiB
    hcap = transport_http.envelope_cap("/chain/push/headers")
    check("A-3: /chain/push/headers has a small envelope cap",
          hcap == transport_http.CONVERT_MAX_BYTES_PUSH_HEADERS
          and hcap < transport_http.CONVERT_MAX_BYTES_PUSH
          and hcap > 1024 * 1024, hcap)

    async def headers_too_big():
        mw = transport_http.SecureASGIMiddleware(
            push_inner, seed_provider=lambda: srv_seed, require=True)
        msgs = []
        huge = b"x" * (hcap + 1)

        async def receive():
            return {"type": "http.request", "body": huge, "more_body": False}

        async def send(msg):
            msgs.append(msg)

        scope = {"type": "http", "method": "POST", "path": "/chain/push/headers",
                 "headers": [(b"x-secure", b"1"),
                             (b"content-length", str(len(huge)).encode())],
                 "client": ("198.51.100.9", 5555), "query_string": b""}
        await mw(scope, receive, send)
        return next((m["status"] for m in msgs
                     if m["type"] == "http.response.start"), None)

    check("A-3: an envelope over the headers cap gets 413 in middleware",
          asyncio.run(headers_too_big()) == 413)

    ok = sum(1 for _n, passed in RESULTS if passed)
    print(f"\nTOTAL: {ok}/{len(RESULTS)}")
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
