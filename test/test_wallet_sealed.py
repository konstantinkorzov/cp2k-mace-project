#!/usr/bin/env python3
"""The wallet's sealed channel: X25519 + AES-GCM with a TOFU pin per master.

A wallet showing balances must not trust plaintext answers blindly: a
man-in-the-middle could serve a forged chain or fake pending transfers. These
checks run the real SecureASGIMiddleware behind a fake ASGI transport:

  * a sealed GET/block/mempool/submit works; the master key is pinned in
    wallet_trust.json and the wallet's own node key lives in node/wallet.json;
  * wallet.sync.ensure_view fills the chain over the sealed channel;
  * a changed master key is refused (SecureError) - no plaintext downgrade;
  * a legacy master without /secure/hello is read in plaintext, with no key
    and no pin created.

Run: python3 test/test_wallet_sealed.py
"""

import asyncio
import json as jsonlib
import os
import sys
import tempfile
from urllib.parse import urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), os.path.join(ROOT, "test"), ROOT]

from dftnet import chain  # noqa: E402
from dftnet.transport import http as transport_http  # noqa: E402
from dftnet.transport import identity as node_identity  # noqa: E402
from dftnet.transport import secure  # noqa: E402
from dftnet.transport.client import SecureError  # noqa: E402
from dftnet.wallet import sync  # noqa: E402
from dftnet.wallet import transport as wallet_transport  # noqa: E402

from test_wallet_sync import make_chain  # noqa: E402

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


class Resp:
    def __init__(self, status, body=b"", headers=None):
        self.status_code = status
        self.content = body
        self.headers = headers or {}

    def json(self):
        return jsonlib.loads(self.content.decode("utf-8"))

    @property
    def text(self):
        return self.content.decode("utf-8", "replace")

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class AsgiHttp:
    """requests-like client that feeds the ASGI app (the middleware)."""

    def __init__(self, app, client_ip="198.51.100.9"):
        self.app = app
        self.client_ip = client_ip

    def _call(self, method, url, body=b"", headers=None):
        parts = urlsplit(url)
        hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        raw = [(k.encode("latin-1"), v.encode("latin-1"))
               for k, v in hdrs.items()]
        if body:
            raw.append((b"content-length", str(len(body)).encode()))
        msgs = []

        async def receive():
            await asyncio.sleep(0)
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(msg):
            msgs.append(msg)

        scope = {"type": "http", "method": method.upper(),
                 "path": parts.path or "/",
                 "query_string": (parts.query or "").encode(),
                 "headers": raw, "client": (self.client_ip, 5555),
                 "asgi": {"version": "3.0", "spec_version": "2.3"}}
        asyncio.run(self.app(scope, receive, send))
        status = 500
        out_headers = {}
        out = b""
        for m in msgs:
            if m["type"] == "http.response.start":
                status = m["status"]
                out_headers = {k.decode("latin-1").lower():
                               v.decode("latin-1")
                               for k, v in (m.get("headers") or [])}
            elif m["type"] == "http.response.body":
                out += m.get("body", b"")
        return Resp(status, out, out_headers)

    def get(self, url, timeout=None, headers=None, allow_redirects=False, **kw):
        return self._call("GET", url, headers=headers)

    def post(self, url, json=None, timeout=None, headers=None,
             allow_redirects=False, **kw):
        body = b""
        hdrs = dict(headers or {})
        if json is not None:
            body = jsonlib.dumps(json, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("content-type", "application/json")
        return self._call("POST", url, body=body, headers=hdrs)


def make_inner(server_seed, block_paths, forkid, height):
    """A master behind the middleware: hello, chain, mempool, tx submit."""
    hello = secure.hello_payload(server_seed)

    async def inner(scope, receive, send):
        path = scope.get("path") or "/"
        method = scope.get("method") or "GET"
        while True:
            msg = await receive()
            if not msg.get("more_body"):
                break
        status = 200
        headers = [(b"content-type", b"application/json")]
        out = b"{}"
        if path == "/secure/hello":
            out = jsonlib.dumps(hello).encode("utf-8")
        elif path == "/chain/height":
            out = jsonlib.dumps({"element": "Cu", "height": height,
                                 "forkid": forkid}).encode("utf-8")
        elif path.startswith("/chain/header/"):
            seq = int(path.rsplit("/", 1)[1])
            p = block_paths.get(seq)
            if p and os.path.exists(p):
                header, _d, _t, _n = chain.read_block(p)
                out = jsonlib.dumps({
                    "header": header,
                    "block_id": str(header.get("block_id") or "")}).encode()
            else:
                status = 404
                out = b'{"detail":"block not found"}'
        elif path.startswith("/chain/block/"):
            seq = int(path.rsplit("/", 1)[1])
            p = block_paths.get(seq)
            if p and os.path.exists(p):
                with open(p, "rb") as f:
                    out = f.read()
                headers = [(b"content-type", b"application/zip")]
            else:
                status = 404
                out = b'{"detail":"block not found"}'
        elif path == "/tx/mempool":
            out = jsonlib.dumps({"count": 1,
                                 "txids": ["ab" * 32]}).encode("utf-8")
        elif path.startswith("/tx/by-id/"):
            tid = path.rsplit("/", 1)[1]
            out = jsonlib.dumps({"txid": tid, "tx": {
                "txid": tid, "type": "transfer",
                "inputs": [], "outputs": []}}).encode("utf-8")
        elif path == "/tx/submit" and method == "POST":
            out = jsonlib.dumps({"status": "accepted"}).encode("utf-8")
        else:
            status = 404
            out = b'{"detail":"not found"}'
        await send({"type": "http.response.start", "status": status,
                    "headers": headers})
        await send({"type": "http.response.body", "body": out,
                    "more_body": False})

    return inner


class LegacyHttp:
    """A requests-like client for a master without /secure/hello."""

    def __init__(self):
        self.calls = []

    def get(self, url, timeout=None, headers=None, allow_redirects=False, **kw):
        self.calls.append(("GET", url))
        if url.endswith("/secure/hello"):
            return Resp(404, b'{"detail":"Not Found"}')
        if url.endswith("/chain/height"):
            return Resp(200, jsonlib.dumps(
                {"element": "Cu", "height": 3}).encode())
        return Resp(404, b"{}")

    def post(self, url, json=None, timeout=None, headers=None,
             allow_redirects=False, **kw):
        self.calls.append(("POST", url))
        return Resp(200, b'{"status":"accepted"}')


def main():
    saved_transport = wallet_transport.HTTP_TRANSPORT
    with tempfile.TemporaryDirectory() as tmp:
        try:
            print("--- 0. the wallet has its own node identity path")
            check("path_for(wallet) is <results>/node/wallet.json",
                  node_identity.path_for(tmp, "wallet")
                  == os.path.join(tmp, "node", "wallet.json"),
                  node_identity.path_for(tmp, "wallet"))

            remote = os.path.join(tmp, "remote")
            block_paths = make_chain(remote, 3)
            forkid = chain.forkid(remote)
            master = "http://127.0.0.1:8000"
            server_seed = b"\x51" * 32
            mw = transport_http.SecureASGIMiddleware(
                make_inner(server_seed, block_paths, forkid, 3),
                seed_provider=lambda: server_seed, require=True,
                client_keys_provider=lambda: [])
            wallet_transport.HTTP_TRANSPORT = AsgiHttp(mw)

            print("--- 1. sealed reads and the TOFU pin")
            root = os.path.join(tmp, "results")
            r = wallet_transport.get(master + "/chain/height", timeout=5,
                                     root=root)
            check("a sealed GET reaches the master",
                  r.status_code == 200 and r.json().get("height") == 3,
                  (r.status_code, r.content[:100]))
            trust_file = wallet_transport.trust_path(root)
            pinned = {}
            if os.path.exists(trust_file):
                with open(trust_file, encoding="utf-8") as f:
                    pinned = jsonlib.load(f)
            want_pub = secure.transport_public(server_seed).hex()
            check("the master X25519 key is pinned in wallet_trust.json",
                  pinned.get(master) == want_pub, pinned)
            node_file = wallet_transport.node_key_path(root)
            mode = os.stat(node_file).st_mode if os.path.exists(node_file) else 0
            check("the wallet node key exists with mode 0600",
                  os.path.exists(node_file) and (mode & 0o077) == 0,
                  oct(mode))
            r = wallet_transport.get(master + "/chain/block/2", timeout=5,
                                     root=root)
            with open(block_paths[2], "rb") as f:
                raw = f.read()
            check("sealed block bytes match the block file",
                  r.status_code == 200 and r.content == raw,
                  (r.status_code, len(r.content), len(raw)))
            r = wallet_transport.get(master + "/tx/mempool", timeout=5,
                                     root=root)
            check("the sealed mempool is readable",
                  r.status_code == 200
                  and (r.json().get("txids") or []) == ["ab" * 32],
                  r.content[:100])
            r = wallet_transport.post(master + "/tx/submit",
                                      json={"tx": {"x": 1}}, timeout=5,
                                      root=root)
            check("a sealed tx submit reaches the master",
                  r.status_code == 200
                  and r.json().get("status") == "accepted", r.content[:100])

            print("--- 2. wallet chain sync over the sealed channel")
            root2 = os.path.join(tmp, "results2")
            report = sync.ensure_view(root2, "Cu", [master])
            check("ensure_view fills the view through the sealed channel",
                  report.get("ok") is True and report.get("height") == 3
                  and report.get("fetched") == 3, report)
            info = wallet_transport.info(root2)
            check("transport.info exposes the sealed state and the pin",
                  info.get("sealed") is True
                  and info.get("pins", {}).get(master) == want_pub, info)

            print("--- 3. a changed master key is refused (no downgrade)")
            server_seed2 = b"\x62" * 32
            mw2 = transport_http.SecureASGIMiddleware(
                make_inner(server_seed2, block_paths, forkid, 3),
                seed_provider=lambda: server_seed2, require=True,
                client_keys_provider=lambda: [])
            wallet_transport.HTTP_TRANSPORT = AsgiHttp(mw2)
            client = wallet_transport._client(root2)
            client.clear_peer_cache(master)
            status, err = None, ""
            try:
                rr = wallet_transport.get(master + "/chain/height", timeout=5,
                                          root=root2)
                status = rr.status_code
            except SecureError as e:
                err = str(e)
            check("the changed key raises SecureError, not a plaintext answer",
                  status is None and "changed" in err.lower(),
                  (status, err))
            check("the pin was not overwritten by the changed key",
                  wallet_transport.pins(root2).get(master) == want_pub,
                  wallet_transport.pins(root2))

            print("--- 4. legacy master without /secure/hello: plaintext")
            legacy = LegacyHttp()
            wallet_transport.HTTP_TRANSPORT = legacy
            root3 = os.path.join(tmp, "results3")
            r = wallet_transport.get(master + "/chain/height", timeout=5,
                                     root=root3)
            check("a legacy master is read over plaintext",
                  r.status_code == 200 and r.json().get("height") == 3,
                  r.status_code)
            wallet_transport.get(master + "/chain/height", timeout=5,
                                 root=root3)
            probes = sum(1 for _m, u in legacy.calls
                         if u.endswith("/secure/hello"))
            check("the legacy decision is cached in the process (one probe)",
                  probes == 1, legacy.calls)
            check("no node key and no pin are created for a legacy master",
                  not os.path.exists(wallet_transport.node_key_path(root3))
                  and not os.path.exists(wallet_transport.trust_path(root3)))
            r = wallet_transport.post(master + "/tx/submit", json={"tx": {}},
                                      timeout=5, root=root3)
            check("a legacy master gets the plaintext POST",
                  r.status_code == 200
                  and r.json().get("status") == "accepted", r.status_code)
        finally:
            wallet_transport.HTTP_TRANSPORT = saved_transport

    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
