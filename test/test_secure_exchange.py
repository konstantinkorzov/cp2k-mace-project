#!/usr/bin/env python3
"""Secure channel for the wallet/exchange panel -> master.

Covers: sealed response headers + X-CP2K-Verified, GET /chain/block inside the
envelope, cp2k_verified/block-meta, public plaintext block and mempool reads
with header stripping, the opt-in 426 closure of the mempool routes,
401/426 not wrapped, exchange client key whitelist/budget, limits and node key
publication. No network, no CP2K.

    python3 test/test_secure_exchange.py
"""

import asyncio
import base64
import hashlib
import json
import json as _json
import os
import sys
import tempfile
from types import SimpleNamespace
from urllib.parse import urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), os.path.join(ROOT, "test"), ROOT]

import _v301_chain as v301  # noqa: E402
from requests.structures import CaseInsensitiveDict  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.master import config_load, dft_status  # noqa: E402
from dftnet.master.http import admin_routes, chain_routes  # noqa: E402
from dftnet.master import peer_http  # noqa: E402
from dftnet.transport import http as transport_http  # noqa: E402
from dftnet.transport import secure  # noqa: E402
from dftnet.transport.client import SecureClient  # noqa: E402
from config_loader import Config  # noqa: E402

TOTAL = 0
FAILED = 0
ADDRESS = ("dft1qf07kl36v5kngrlqt7wdx0uemj93zyseygandtuvvqwuv3s0qmv"
           "3x8jv0v8")


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


class Resp:
    def __init__(self, status, body, headers=None):
        self.status_code = status
        self.content = body
        self.headers = CaseInsensitiveDict(headers or {})

    def json(self):
        return json.loads(self.content.decode("utf-8"))

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class AsgiHttp:
    """requests-like transport that feeds SecureClient into an ASGI app."""

    def __init__(self, app, client_ip="198.51.100.9", extensions=None):
        self.app = app
        self.client_ip = client_ip
        self.extensions = extensions

    def _call(self, method, url, body=b"", headers=None):
        parts = urlsplit(url)
        hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        raw_headers = [(k.encode("latin-1"), v.encode("latin-1"))
                       for k, v in hdrs.items()]
        if body:
            raw_headers.append((b"content-length", str(len(body)).encode()))
        msgs = []

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(msg):
            msgs.append(msg)

        scope = {"type": "http", "method": method.upper(),
                 "path": parts.path or "/", "query_string": b"",
                 "headers": raw_headers,
                 "client": (self.client_ip, 5555),
                 # uvicorn announces ASGI spec 2.3: FileResponse then watches
                 # receive() for a disconnect next to the body stream.
                 "asgi": {"version": "3.0", "spec_version": "2.3"}}
        if self.extensions:
            scope["extensions"] = self.extensions
        asyncio.run(self.app(scope, receive, send))
        status = 500
        out_headers = {}
        out = b""
        for m in msgs:
            if m["type"] == "http.response.start":
                status = m["status"]
                out_headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                               for k, v in (m.get("headers") or [])}
            elif m["type"] == "http.response.body":
                out += m.get("body", b"")
        return Resp(status, out, out_headers)

    def get(self, url, headers=None, **_kw):
        return self._call("GET", url, headers=headers)

    def post(self, url, json=None, data=None, headers=None, **_kw):
        if json is not None:
            body = _json.dumps(json).encode("utf-8")
            hdrs = dict(headers or {})
            hdrs.setdefault("content-type", "application/json")
        else:
            body = data or b""
            hdrs = dict(headers or {})
        return self._call("POST", url, body=body, headers=hdrs)


def make_inner(server_seed, bid, calls=None, mode="zip"):
    """A tiny inner ASGI app with the block routes and a 401 route."""

    async def inner(scope, receive, send):
        path = scope.get("path") or "/"
        method = scope.get("method") or "GET"
        got = b""
        while True:
            msg = await receive()
            got += msg.get("body", b"")
            if not msg.get("more_body"):
                break
        if calls is not None:
            calls.append((path, method, bool(scope.get("secure_channel")),
                          scope.get("secure_from"), scope.get("rate_key")))
        status = 200
        headers = []
        body = b"{}"
        if path == "/secure/hello":
            body = json.dumps(secure.hello_payload(server_seed)).encode()
            headers = [(b"content-type", b"application/json")]
        elif path == "/chain/block/2":
            body = b"PK\x03\x04zip-body" + bytes(range(32))
            headers = [(b"content-type", b"application/zip"),
                       (b"x-cp2k-verified", bid.encode())]
            if mode == "big":
                body = b"x" * 1024
        elif path == "/chain/header/2":
            body = json.dumps({"header": {"seq": 2}, "block_id": bid,
                               "cp2k_verified": True}).encode()
            headers = [(b"content-type", b"application/json")]
        else:
            if path == "/need-401" or path == "/need-426":
                status = 401 if path == "/need-401" else 426
                body = json.dumps({"detail": "no"}).encode()
                headers = [(b"content-type", b"application/json")]
            else:
                body = json.dumps({"ok": True, "path": path}).encode()
                headers = [(b"content-type", b"application/json")]
        await send({"type": "http.response.start", "status": status,
                    "headers": headers})
        await send({"type": "http.response.body", "body": body})

    return inner


def make_chain(element_dir, count=3):
    os.makedirs(element_dir, exist_ok=True)
    v301.write_genesis(element_dir, name="Cu")
    for seq in range(2, count + 1):
        v301.append_block(element_dir, worker=ADDRESS, assembler=ADDRESS,
                          n=2 if seq == 2 else 3, dim=3, nonce=seq,
                          energy=-1.0 - seq)
    blocks = chain.list_blocks(element_dir)
    return blocks, {int(b["seq"]): b for b in blocks}


def main():
    saved_ctx = chain_routes._CTX
    saved_admin = admin_routes._CTX
    saved_allowed = peer_http.netpolicy.fetch_allowed
    try:
        print("--- 1. limits cover a max zip block and chain catch-up ---")
        check("CONVERT_BYTES_PER_MIN is raised for chain sync",
              transport_http.CONVERT_BYTES_PER_MIN >= 256 * 1024 * 1024,
              transport_http.CONVERT_BYTES_PER_MIN)
        check("CONVERT_MAX_BYTES holds base64 of the max zip block",
              transport_http.CONVERT_MAX_BYTES
              >= transport_http.MAX_ZIP_BLOCK_B64,
              (transport_http.CONVERT_MAX_BYTES,
               transport_http.MAX_ZIP_BLOCK_B64))
        check("RESPONSE_MAX_BYTES fits a 64 MiB block",
              transport_http.RESPONSE_MAX_BYTES
              >= transport_http.MAX_ZIP_BLOCK_BYTES,
              transport_http.RESPONSE_MAX_BYTES)
        check("envelope_cap(/chain/block/N) covers base64 of max zip",
              transport_http.envelope_cap("/chain/block/2")
              >= transport_http.MAX_ZIP_BLOCK_B64)
        check("exchange clients have their own larger byte budget",
              transport_http.EXCHANGE_BYTES_PER_MIN
              > transport_http.CONVERT_BYTES_PER_MIN,
              transport_http.EXCHANGE_BYTES_PER_MIN)

        srv_seed = b"\x41" * 32
        cli_seed = b"\x42" * 32
        srv_pub = secure.transport_public(srv_seed)
        cli_pub = secure.transport_public(cli_seed)

        print("--- 2. SecureClient gets sealed headers and binary block ---")
        bid = "a" * 64
        calls = []
        mw = transport_http.SecureASGIMiddleware(
            make_inner(srv_seed, bid, calls),
            seed_provider=lambda: srv_seed, require=True,
            client_keys_provider=lambda: [cli_pub.hex()])
        with tempfile.TemporaryDirectory() as td:
            cl = SecureClient(cli_seed, os.path.join(td, "trust.json"))
            cl._http = AsgiHttp(mw)
            r = cl.get("http://127.0.0.1:8000/chain/block/2")
            check("an encrypted GET /chain/block returns the binary zip",
                  r.status_code == 200 and r.content.startswith(b"PK\x03\x04")
                  and len(r.content) > 30, (r.status_code, len(r.content)))
            check("the sealed response exposes X-CP2K-Verified via headers",
                  r.headers.get("x-cp2k-verified") == bid
                  and r.headers.get("X-CP2K-Verified") == bid,
                  dict(r.headers))
            check("the inner route sees the secure channel marker",
                  calls and calls[-1][2] is True
                  and calls[-1][3] == cli_pub.hex(), calls[-1:])
            check("the exchange client gets its own per-key rate bucket",
                  calls[-1][4] == "exchange:" + cli_pub.hex(), calls[-1:])
            h = cl.get("http://127.0.0.1:8000/chain/header/2")
            check("sealed JSON keeps the cp2k_verified flag",
                  h.status_code == 200 and h.json().get("cp2k_verified") is True,
                  h.json())

            print("--- 3. plaintext: blocks public, mempool closed, header stripped ---")
            http = AsgiHttp(mw)
            # Blocks and headers are public data: a wallet follows the chain
            # over plaintext (wallet/sync.py reads header and block routes).
            for path in ("/chain/header/2", "/chain/block/2", "/chain/block-meta/2"):
                rr = http.get("http://127.0.0.1:8000" + path)
                check("plaintext external " + path + " is readable (public blocks)",
                      rr.status_code == 200, rr.status_code)
            rr = http.get("http://127.0.0.1:8000/chain/block/2")
            check("the plaintext block keeps its bytes but not X-CP2K-Verified",
                  rr.status_code == 200 and rr.content.startswith(b"PK\x03\x04")
                  and "x-cp2k-verified" not in rr.headers,
                  (rr.status_code, dict(rr.headers)))
            # With require_reads on (opt-in hardening) the mempool routes stay
            # closed to plaintext non-loopback clients.
            for path in ("/tx/mempool", "/tx/by-id/" + "b" * 64):
                rr = http.get("http://127.0.0.1:8000" + path)
                check("opt-in require_reads: plaintext " + path + " is 426",
                      rr.status_code == 426, rr.status_code)
            check("plaintext external /chain/height still works",
                  http.get("http://127.0.0.1:8000/chain/height").status_code == 200)
            loop_mw = transport_http.SecureASGIMiddleware(
                make_inner(srv_seed, bid), seed_provider=lambda: srv_seed,
                require=True, client_keys_provider=lambda: [cli_pub.hex()])
            loop_http = AsgiHttp(loop_mw, client_ip="127.0.0.1")
            rr = loop_http.get("http://127.0.0.1:8000/chain/block/2")
            check("loopback plaintext block works but loses the CP2K header",
                  rr.status_code == 200 and "x-cp2k-verified" not in rr.headers,
                  (rr.status_code, dict(rr.headers)))
            # Proxy header on loopback is external.
            proxy_mw = loop_mw
            scope_http = AsgiHttp(proxy_mw, client_ip="127.0.0.1")
            # The mempool route is the one closed to plaintext outsiders now
            # (blocks/headers are public and stay readable through a proxy).
            parts = {"type": "http", "method": "GET", "path": "/tx/mempool",
                     "query_string": b""}

            # The AsgiHttp helper has no proxy header option; test the rule
            # directly through a small scope with X-Forwarded-For.
            msgs = []

            async def run_proxy():
                async def receive():
                    return {"type": "http", "body": b"", "more_body": False}

                async def send(m):
                    msgs.append(m)

                scope = dict(parts, client=("127.0.0.1", 1), headers=[
                    (b"x-forwarded-for", b"1.2.3.4")])
                await proxy_mw(scope, receive, send)
            asyncio.run(run_proxy())
            st = next((m["status"] for m in msgs
                       if m["type"] == "http.response.start"), None)
            check("a proxy header turns loopback into external (426)", st == 426, st)

            off = transport_http.SecureASGIMiddleware(
                make_inner(srv_seed, bid), seed_provider=lambda: srv_seed,
                require=True, require_reads=False)
            ro = AsgiHttp(off)
            rr = ro.get("http://127.0.0.1:8000/chain/header/2")
            check("require_reads=false keeps old plaintext reads working",
                  rr.status_code == 200 and "x-cp2k-verified" not in rr.headers,
                  rr.status_code)
            # Default policy (require_secure_reads=false): a wallet also sees
            # the mempool over plaintext.
            for path in ("/tx/mempool", "/tx/by-id/" + "b" * 64):
                rr = ro.get("http://127.0.0.1:8000" + path)
                check("default policy: plaintext " + path + " is readable",
                      rr.status_code == 200, rr.status_code)

            print("--- 4. 401/426 are not wrapped in an envelope ---")
            mw401 = transport_http.SecureASGIMiddleware(
                make_inner(srv_seed, bid), seed_provider=lambda: srv_seed,
                require=True)
            c401 = SecureClient(b"\x44" * 32, os.path.join(td, "t401.json"))
            c401._http = AsgiHttp(mw401)
            r401 = c401.get("http://127.0.0.1:8000/need-401")
            check("an inner 401 is a plain outer response, not an envelope",
                  r401.status_code == 401 and r401.content
                  and b'"detail"' in r401.content and b'"v"' not in r401.content,
                  (r401.status_code, r401.content[:80]))
            r426 = c401.get("http://127.0.0.1:8000/need-426")
            check("an inner 426 is a plain outer response, not an envelope",
                  r426.status_code == 426 and r426.content
                  and b'"detail"' in r426.content and b'"v"' not in r426.content,
                  (r426.status_code, r426.content[:80]))
            # A sealed request to an exchange-forbidden path is a plain 403.
            r403 = cl.post("http://127.0.0.1:8000/tx/submit", json={"x": 1})
            check("the exchange key cannot call a non-whitelisted path",
                  r403.status_code == 403, r403.status_code)
            check("the denied path is reported outside the envelope",
                  r403.content and b"not allowed" in r403.content,
                  r403.content[:120])

            print("--- 5. exchange key: separate budget, not IP-limited ---")
            old_conv = transport_http.CONVERT_BYTES_PER_MIN
            transport_http._CONVERT_BYTES.clear()
            transport_http.CONVERT_BYTES_PER_MIN = 10
            try:
                ex_mw = transport_http.SecureASGIMiddleware(
                    make_inner(srv_seed, bid), seed_provider=lambda: srv_seed,
                    require=True, client_keys_provider=lambda: [cli_pub.hex()])
                c_ex = SecureClient(cli_seed, os.path.join(td, "t2.json"))
                c_ex._http = AsgiHttp(ex_mw, client_ip="203.0.113.7")
                rr = c_ex.get("http://127.0.0.1:8000/chain/height")
                check("the exchange key is not cut by the tiny IP budget",
                      rr.status_code == 200, rr.status_code)
                other_seed = b"\x43" * 32
                c_other = SecureClient(other_seed, os.path.join(td, "t3.json"))
                c_other._http = AsgiHttp(ex_mw, client_ip="203.0.113.7")
                rr = c_other.get("http://127.0.0.1:8000/chain/height")
                check("an unlisted key still hits the general IP budget",
                      rr.status_code == 429, rr.status_code)
            finally:
                transport_http.CONVERT_BYTES_PER_MIN = old_conv
                transport_http._CONVERT_BYTES.clear()

        print("--- 6. /chain/header and /chain/block-meta flags ---")
        with tempfile.TemporaryDirectory() as tmp:
            d = os.path.join(tmp, "Cu")
            blocks, by = make_chain(d, 3)
            ids = {s: str(b["block_id"]) for s, b in by.items()}
            st = dft_status.DftStatus(d)
            st.mark(1, ids[1], True, source="local")
            st.mark(2, ids[2], True, source="local")
            chain_routes._CTX = SimpleNamespace(
                cfg={"element": "Cu", "output_dir": d, "dft_status": st},
                chain=chain, ip_rate_ok=lambda *a, **k: True,
                bytes_rate_ok=lambda *a, **k: True,
                client_ip=lambda _r: "198.51.100.9",
                read_per_min=lambda: 1000, tr=lambda s: s,
                trf=lambda s, **k: s)

            class Req:
                def __init__(self, secure=False):
                    self.scope = {"secure_channel": True} if secure else {}
                    self.client = SimpleNamespace(host="198.51.100.9")
                    self.headers = {}

            h = chain_routes.chain_header(2, None)
            check("/chain/header carries cp2k_verified",
                  h.get("block_id") == ids[2]
                  and h.get("cp2k_verified") is True, h)
            h_plain = chain_routes.chain_header(2, Req(False))
            check("plaintext /chain/header does not expose CP2K verification",
                  h_plain.get("cp2k_verified") is False, h_plain)
            h_sec = chain_routes.chain_header(2, Req(True))
            check("sealed /chain/header exposes it", h_sec.get("cp2k_verified") is True)

            meta = chain_routes.chain_block_meta(2, None)
            path = by[2]["path"]
            check("/chain/block-meta returns the exact fields",
                  set(meta.keys()) == {"seq", "block_id", "cp2k_verified",
                                       "size", "sha256"}, meta)
            check("block-meta values match the block file",
                  meta["seq"] == 2 and meta["block_id"] == ids[2]
                  and meta["cp2k_verified"] is True
                  and meta["size"] == os.path.getsize(path)
                  and meta["sha256"]
                  == hashlib.sha256(open(path, "rb").read()).hexdigest(), meta)
            check("unverified block-meta says false",
                  chain_routes.chain_block_meta(3, Req(True))
                  .get("cp2k_verified") is False)
            check("plaintext block-meta hides the flag",
                  chain_routes.chain_block_meta(2, Req(False))
                  .get("cp2k_verified") is False)
            check("genesis is verified in block-meta",
                  chain_routes.chain_block_meta(1, Req(True))
                  .get("cp2k_verified") is True)

            print("--- 7. peer fetch_block/fetch_block_claim over SecureClient ---")
            cli_pub2 = cli_pub.hex()
            mw2 = transport_http.SecureASGIMiddleware(
                make_inner(srv_seed, bid), seed_provider=lambda: srv_seed,
                require=True, client_keys_provider=lambda: [cli_pub2])
            # The inner app has no /chain/block-meta; add a tiny route by
            # wrapping the middleware inner.
            async def meta_inner(scope, receive, send):
                if scope.get("path") == "/chain/block-meta/2":
                    await receive()
                    body = json.dumps({"seq": 2, "block_id": bid,
                                       "cp2k_verified": True}).encode()
                    await send({"type": "http.response.start", "status": 200,
                                "headers": [(b"content-type", b"application/json")]})
                    await send({"type": "http.response.body", "body": body})
                    return
                await make_inner(srv_seed, bid)(scope, receive, send)
            mw2 = transport_http.SecureASGIMiddleware(
                meta_inner, seed_provider=lambda: srv_seed,
                require=True, client_keys_provider=lambda: [cli_pub2])
            with tempfile.TemporaryDirectory() as td:
                cl2 = SecureClient(cli_seed, os.path.join(td, "trust.json"))
                cl2._http = AsgiHttp(mw2)
                saved2 = peer_http.netpolicy.fetch_allowed
                peer_http.netpolicy.fetch_allowed = lambda _u: True
                try:
                    data = peer_http.fetch_block(
                        "http://127.0.0.1:8000", 2, limit_bytes=1 << 20,
                        client=cl2)
                    check("fetch_block(secure) keeps bytes and claim",
                          isinstance(data, peer_http.BlockBytes)
                          and data.startswith(b"PK\x03\x04")
                          and data.cp2k_verified_id == bid,
                          (type(data), getattr(data, "cp2k_verified_id", "")))
                    claim = peer_http.fetch_block_claim(
                        "http://127.0.0.1:8000", 2, client=cl2)
                    check("fetch_block_claim(secure) uses block-meta",
                          claim == bid, claim)
                finally:
                    peer_http.netpolicy.fetch_allowed = saved2

        print("--- 8. master node key fingerprints ---")
        info = secure.node_key_info(srv_seed)
        x = secure.transport_public(srv_seed).hex()
        ed = secure.hello_payload(srv_seed)["ed"]
        check("node_key_info publishes x25519 and ed25519 hex",
              info.get("x25519") == x and info.get("ed25519") == ed, info)
        check("fingerprints are prefixed",
              info.get("x25519_fingerprint") == "x25519:" + x
              and info.get("ed25519_fingerprint") == "ed25519:" + ed, info)
        admin_routes._CTX = SimpleNamespace(
            cfg={}, tr=lambda s: s,
            node_keys=lambda: secure.node_key_info(srv_seed))
        out = admin_routes.admin_node_keys()
        check("/admin/node-keys serves the fingerprints",
              out.get("ok") is True and out.get("x25519") == x
              and out.get("x25519_fingerprint") == "x25519:" + x, out)
        cli_src = open(os.path.join(ROOT, "src", "master", "master-cli.py"),
                       encoding="utf-8").read()
        check("master-cli has a node-keys command",
              '"node-keys"' in cli_src and "/admin/node-keys" in cli_src)

        print("--- 9. exchange key config normalisation ---")
        doc = json.load(open(os.path.join(ROOT, "src", "config.json"),
                             encoding="utf-8"))
        check("config.json has secure_clients and require_secure_reads",
              "secure_clients" in doc and "require_secure_reads" in doc)
        entry = doc.get("require_secure_reads") or {}
        check("config.json require_secure_reads is off by default (public mempool)",
              entry.get("value") is False, entry.get("value"))
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config.load(os.path.join(ROOT, "src", "config.json"))
            cfg["secure_clients"] = "A" * 64 + ", " + "b" * 64 + ", bad"
            cfg["require_secure_reads"] = "0"
            loaded = config_load.load(cfg, tmp, tr=lambda s: s)
            check("secure_clients normalises to lower-case 64-hex keys",
                  loaded.get("secure_clients") == ["a" * 64, "b" * 64],
                  loaded.get("secure_clients"))
            check("require_secure_reads accepts false text",
                  loaded.get("require_secure_reads") is False)
            cfg["require_secure_reads"] = "true"
            loaded_on = config_load.load(cfg, tmp, tr=lambda s: s)
            check("require_secure_reads can still be opted in",
                  loaded_on.get("require_secure_reads") is True)
            # The admin route persists through persist_value: the key must
            # survive a restart (overlay reload) and vanish on return to [].
            overlay = os.path.join(tmp, "config.local.json")
            base = os.path.join(ROOT, "src", "config.json")
            config_load.persist_value(base, overlay, "secure_clients",
                                       ["a" * 64], tr=lambda s: s)
            saved = json.load(open(overlay, encoding="utf-8"))
            reloaded = Config.load(base, overlay)
            check("a saved key lands in config.local.json and survives restart",
                  saved.get("secure_clients") == ["a" * 64]
                  and config_load.normalize_client_keys(
                      reloaded.get("secure_clients")) == ["a" * 64],
                  (saved, reloaded.get("secure_clients")))
            config_load.persist_value(base, overlay, "secure_clients",
                                      [], tr=lambda s: s)
            saved2 = json.load(open(overlay, encoding="utf-8"))
            check("an empty list returns to the release default",
                  "secure_clients" not in saved2, saved2)
            saved_env = os.environ.get("MASTER_SECURE_CLIENTS")
            try:
                os.environ["MASTER_SECURE_CLIENTS"] = " " + "C" * 64 + " "
                check("env_client_keys reads MASTER_SECURE_CLIENTS",
                      config_load.env_client_keys() == ["c" * 64],
                      config_load.env_client_keys())
            finally:
                if saved_env is None:
                    os.environ.pop("MASTER_SECURE_CLIENTS", None)
                else:
                    os.environ["MASTER_SECURE_CLIENTS"] = saved_env

        print("--- 10. sealed FileResponse: pathsend must not empty the body ---")
        with tempfile.TemporaryDirectory() as td:
            blob_path = os.path.join(td, "block.zip")
            blob = b"PK\x03\x04" + bytes(range(256)) * 16
            with open(blob_path, "wb") as f:
                f.write(blob)
            try:
                import starlette.responses  # noqa: F401
                have_file_response = True
            except Exception:  # noqa: BLE001
                have_file_response = False
            async def hello_inner(scope, receive, send):
                return await make_inner(srv_seed, bid)(scope, receive, send)

            def with_hello(inner_fn):
                async def app(scope, receive, send):
                    if (scope.get("path") or "") == "/secure/hello":
                        return await hello_inner(scope, receive, send)
                    return await inner_fn(scope, receive, send)
                return app

            if have_file_response:
                async def file_inner(scope, receive, send):
                    await receive()
                    from starlette.responses import FileResponse
                    resp = FileResponse(blob_path, media_type="application/zip")
                    await resp(scope, receive, send)

                mw_file = transport_http.SecureASGIMiddleware(
                    with_hello(file_inner), seed_provider=lambda: srv_seed,
                    require=True,
                    client_keys_provider=lambda: [cli_pub.hex()])
                clf = SecureClient(cli_seed, os.path.join(td, "trust_file.json"))
                clf._http = AsgiHttp(
                    mw_file, extensions={"http.response.pathsend": {}})
                rf = clf.get("http://127.0.0.1:8000/chain/block/2")
                check("FileResponse behind the sealed channel keeps its body",
                      rf.status_code == 200 and rf.content == blob,
                      (rf.status_code, len(rf.content), len(blob)))
                # The inner app must not see the pathsend extension: with it
                # FileResponse would skip http.response.body entirely.
                seen_ext = {}

                async def ext_inner(scope, receive, send):
                    await receive()
                    seen_ext.update(scope.get("extensions") or {})
                    await send({"type": "http.response.start", "status": 200,
                                "headers": []})
                    await send({"type": "http.response.body", "body": b"ok"})

                mw_ext = transport_http.SecureASGIMiddleware(
                    with_hello(ext_inner), seed_provider=lambda: srv_seed,
                    require=True,
                    client_keys_provider=lambda: [cli_pub.hex()])
                cle = SecureClient(cli_seed, os.path.join(td, "trust_ext.json"))
                cle._http = AsgiHttp(
                    mw_ext, extensions={"http.response.pathsend": {}})
                cle.get("http://127.0.0.1:8000/chain/block/2")
                check("the inner scope hides http.response.pathsend",
                      "http.response.pathsend" not in seen_ext, seen_ext)

            async def raw_pathsend_inner(scope, receive, send):
                await receive()
                await send({"type": "http.response.start", "status": 200,
                            "headers": [(b"content-type", b"application/zip")]})
                await send({"type": "http.response.pathsend",
                            "path": blob_path})

            mw_raw = transport_http.SecureASGIMiddleware(
                with_hello(raw_pathsend_inner), seed_provider=lambda: srv_seed,
                require=True, client_keys_provider=lambda: [cli_pub.hex()])
            clr = SecureClient(cli_seed, os.path.join(td, "trust_raw.json"))
            clr._http = AsgiHttp(
                mw_raw, extensions={"http.response.pathsend": {}})
            rr = clr.get("http://127.0.0.1:8000/chain/block/2")
            check("a raw pathsend message is read defensively",
                  rr.status_code == 200 and rr.content == blob,
                  (rr.status_code, len(rr.content)))
            saved_max = transport_http.RESPONSE_MAX_BYTES
            try:
                transport_http.RESPONSE_MAX_BYTES = 64
                clr2 = SecureClient(cli_seed, os.path.join(td, "trust_raw2.json"))
                clr2._http = AsgiHttp(
                    mw_raw, extensions={"http.response.pathsend": {}})
                rbig = clr2.get("http://127.0.0.1:8000/chain/block/2")
                check("a pathsend file over the response cap is a 413",
                      rbig.status_code == 413, rbig.status_code)
            finally:
                transport_http.RESPONSE_MAX_BYTES = saved_max

        print("--- 11. admin secure_clients: validate, persist, live apply ---")
        import re as _re_mod  # noqa: F401
        k_old = "b" * 64
        k_env = "c" * 64
        k_new = "a" * 64
        persisted = []
        ctx_cfg = {"secure_clients": [k_old]}
        admin_routes._CTX = SimpleNamespace(
            cfg=ctx_cfg, tr=lambda s: s,
            trf=lambda s, **k: (s % k) if k else s,
            persist_config=lambda key, value: persisted.append((key, list(value))),
            secure_client_env=lambda: [k_env])

        def raises(fn, *a, **kw):
            try:
                fn(*a, **kw)
            except Exception as e:  # noqa: BLE001
                return getattr(e, "status_code", None), str(getattr(e, "detail", e))
            return None, None

        view = admin_routes.admin_secure_clients()
        check("GET lists local and env keys",
              view.get("local") == [k_old] and view.get("env") == [k_env]
              and view.get("keys") == sorted([k_old, k_env]), view)
        out = admin_routes.admin_secure_clients_add(
            SimpleNamespace(key="  " + "A" * 64 + "  "))
        check("a valid key is trimmed/lower-cased and added live",
              out.get("local") == [k_old, k_new]
              and ctx_cfg["secure_clients"] == [k_old, k_new], out)
        check("the change is persisted as secure_clients",
              persisted and persisted[-1] == ("secure_clients", [k_old, k_new]),
              persisted)
        st, detail = raises(admin_routes.admin_secure_clients_add,
                            SimpleNamespace(key=k_new))
        check("a duplicate key is an explicit 409", st == 409, (st, detail))
        st, detail = raises(admin_routes.admin_secure_clients_add,
                            SimpleNamespace(key=k_env))
        check("a key from the environment is refused as duplicate",
              st == 409, (st, detail))
        for bad_key in ("xyz", "a" * 63, "g" * 64, "a" * 65, ""):
            st, detail = raises(admin_routes.admin_secure_clients_add,
                                SimpleNamespace(key=bad_key))
            check("an invalid key is a 400: %r" % (bad_key[:8],),
                  st == 400, (st, detail))
        check("invalid and duplicate attempts did not change the list",
              ctx_cfg["secure_clients"] == [k_old, k_new], ctx_cfg)
        st, detail = raises(admin_routes.admin_secure_clients_remove, k_env)
        check("an environment key cannot be removed here", st == 409, (st, detail))
        st, detail = raises(admin_routes.admin_secure_clients_remove, "d" * 64)
        check("removing an absent key is a 404", st == 404, (st, detail))
        out = admin_routes.admin_secure_clients_remove(k_new)
        check("a local key is removed live and persisted",
              out.get("local") == [k_old]
              and ctx_cfg["secure_clients"] == [k_old]
              and persisted[-1] == ("secure_clients", [k_old]), (out, persisted))

        # Live effect on the middleware: the provider reads the same CONFIG
        # and the client presents its own X25519 public key (cli_pub).
        key_live = cli_pub.hex()
        admin_routes.admin_secure_clients_add(SimpleNamespace(key=key_live))
        calls2 = []
        mw_live = transport_http.SecureASGIMiddleware(
            make_inner(srv_seed, bid, calls2), seed_provider=lambda: srv_seed,
            require=True, client_keys_provider=lambda: ctx_cfg["secure_clients"])
        with tempfile.TemporaryDirectory() as td_live:
            cl_live = SecureClient(cli_seed, os.path.join(td_live, "trust_live.json"))
            cl_live._http = AsgiHttp(mw_live)
            r_live = cl_live.get("http://127.0.0.1:8000/chain/header/2")
            check("the added key already passes as an exchange client",
                  r_live.status_code == 200
                  and calls2[-1][4] == "exchange:" + key_live, (r_live.status_code, calls2[-1:]))
            admin_routes.admin_secure_clients_remove(key_live)
            calls2.clear()
            r_after = cl_live.get("http://127.0.0.1:8000/chain/header/2")
            check("a removed key loses the exchange bucket at once",
                  r_after.status_code == 200 and calls2
                  and calls2[-1][4] is None, (r_after.status_code, calls2[-1:]))

    finally:
        chain_routes._CTX = saved_ctx
        admin_routes._CTX = saved_admin
        peer_http.netpolicy.fetch_allowed = saved_allowed

    print(f"\nTOTAL={TOTAL} FAILED={FAILED}")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
