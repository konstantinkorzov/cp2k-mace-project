#!/usr/bin/env python3
"""Trusted masters: local IP list + CP2K-verified flag on block messages.

Local policy, not consensus: config.json -> trusted_masters lists master IPs
whose CP2K claim is trusted. A master stamps a block it verified with CP2K
(`X-CP2K-Verified: <block_id>` on /chain/block, `verified=<block_id>` on push);
the receiver marks that block verified without running CP2K only when the
source IP is in its list and the claimed block id equals the block. A peer not
in the list, or a block without the flag, is verified the usual way.

No network, no CP2K. Run: python3 test/test_trusted_masters.py
"""

import asyncio
import json
import os
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), os.path.join(ROOT, "test"), ROOT]

import _v301_chain as v301  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.master import dft_status, peer_blocks, peer_http, push  # noqa: E402
from dftnet.master import blocks as block_assembly  # noqa: E402
from dftnet.master import blobs as blobs_mod  # noqa: E402
from dftnet.master import config_load, trusted_masters  # noqa: E402
from dftnet.master.http import chain_routes  # noqa: E402
from config_loader import Config  # noqa: E402

TOTAL = 0
FAILED = 0
ADDRESS = ("dft1qf07kl36v5kngrlqt7wdx0uemj93zyseygandtuvvqwuv3s0qmv"
           "3x8jv0v8")
TRUSTED_IP = "10.0.0.5"
TRUSTED_URL = "http://10.0.0.5:8000"


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


class Resp:
    def __init__(self, status_code=200, body=b"", headers=None):
        self.status_code = status_code
        self._body = body
        self.headers = dict(headers or {})

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def iter_content(self, _size):
        yield self._body


def make_chain(element_dir, count=2):
    os.makedirs(element_dir, exist_ok=True)
    v301.write_genesis(element_dir, name="Cu")
    for seq in range(2, count + 1):
        v301.append_block(element_dir, worker=ADDRESS, assembler=ADDRESS,
                          n=2 if seq == 2 else 3, dim=3, nonce=seq,
                          energy=-1.0 - seq)
    blocks = chain.list_blocks(element_dir)
    by = {int(b["seq"]): b for b in blocks}
    return blocks, by


def peer_ctx(element_dir, status, trusted):
    cfg = {"output_dir": element_dir, "element": "Cu",
           "composition": {"Cu": 1}, "genesis_id": chain.forkid(element_dir),
           "trusted_masters": list(trusted)}
    return peer_blocks.PeerBlockContext(
        cfg=cfg, chain_lock=threading.RLock(),
        bad_peer=lambda *a: None, fetch_blob=lambda *a, **k: None,
        peer_run=lambda *a, **k: {"ok": True},
        blobs=blobs_mod.Blobs(), verify_busy=RuntimeError,
        tol_prop={}, tol_force_ev_ang=0.05, dft_status=status)


def main():
    saved_get = peer_http.requests.get
    saved_allowed = peer_http.netpolicy.fetch_allowed
    saved_ctx = chain_routes._CTX
    saved_body = chain_routes.read_body_limited
    try:
        print("--- 1. trust list normalisation and matching ---")
        check("an IP, a URL and a push label normalise to one host",
              trusted_masters.normalise(
                  ["http://94.249.197.247:8000", "5.175.217.57",
                   "push:5.175.217.57", "94.249.197.247"])
              == ["94.249.197.247", "5.175.217.57"],
              trusted_masters.normalise(
                  ["http://94.249.197.247:8000", "5.175.217.57",
                   "push:5.175.217.57", "94.249.197.247"]))
        check("comma/space text is accepted too",
              trusted_masters.normalise("10.0.0.5, 10.0.0.6\n10.0.0.5")
              == ["10.0.0.5", "10.0.0.6"])
        check("peer URLs and push labels match a trusted IP",
              trusted_masters.is_trusted(
                  {"trusted_masters": ["10.0.0.5"]}, "http://10.0.0.5:8000")
              and trusted_masters.is_trusted(
                  {"trusted_masters": ["10.0.0.5"]}, "push:10.0.0.5")
              and not trusted_masters.is_trusted(
                  {"trusted_masters": ["10.0.0.5"]}, "http://10.0.0.9:8000"))
        doc = json.load(open(os.path.join(ROOT, "src", "config.json"),
                             encoding="utf-8"))
        check("config.json has trusted_masters (empty by default)",
              "trusted_masters" in doc
              and doc["trusted_masters"].get("value") == []
              and "CP2K" in str(doc["trusted_masters"].get("help")), doc.get(
                  "trusted_masters"))
        with tempfile.TemporaryDirectory() as tmp:
            cfg_doc = Config.load(os.path.join(ROOT, "src", "config.json"))
            cfg_doc["trusted_masters"] = "http://10.0.0.5:8000, 10.0.0.6"
            loaded = config_load.load(cfg_doc, tmp, tr=lambda s: s)
            check("the master config normalises trusted_masters",
                  loaded.get("trusted_masters") == ["10.0.0.5", "10.0.0.6"],
                  loaded.get("trusted_masters"))

        print("--- 2. cp2k_verified vs checkpoint/trusted sources ---")
        with tempfile.TemporaryDirectory() as tmp:
            d = os.path.join(tmp, "Cu")
            st = dft_status.DftStatus(d)
            bid = "a" * 64
            st.mark(2, bid, True, source="local")
            check("a local CP2K result may be claimed",
                  st.cp2k_verified(2, bid) is True
                  and st.is_trusted(2, bid) is False)
            st.mark(2, bid, True, source="http://peer:8000")
            check("a local CP2K run with a peer blob may be claimed",
                  st.cp2k_verified(2, bid) is True)
            st.mark(2, bid, True, source="checkpoint")
            check("a checkpoint trusted block is not a CP2K claim",
                  st.cp2k_verified(2, bid) is False
                  and st.is_trusted(2, bid) is True)
            st.mark(2, bid, True, source=f"trusted:{TRUSTED_IP}")
            check("a trusted-master block is not re-claimed as CP2K",
                  st.cp2k_verified(2, bid) is False
                  and st.is_trusted(2, bid) is True)
            st.mark(2, bid, False, source="peer")
            check("an unverified block cannot be claimed",
                  st.cp2k_verified(2, bid) is False)
            check("another block id never matches", st.cp2k_verified(2, "b" * 64)
                  is False)

        print("--- 3. fetch_block carries the sender's claim ---")
        bid = "b" * 64
        peer_http.netpolicy.fetch_allowed = lambda _url: True
        peer_http.requests.get = lambda url, **kw: Resp(
            200, body=b"block-bytes", headers={"X-CP2K-Verified": bid})
        data = peer_http.fetch_block(TRUSTED_URL, 7, limit_bytes=1 << 20)
        check("the block bytes keep the verified block id",
              isinstance(data, peer_http.BlockBytes) and data == b"block-bytes"
              and data.cp2k_verified_id == bid,
              (type(data), getattr(data, "cp2k_verified_id", None)))
        peer_http.requests.get = lambda url, **kw: Resp(
            200, body=b"plain", headers={"X-CP2K-Verified": "not-an-id"})
        data = peer_http.fetch_block(TRUSTED_URL, 7, limit_bytes=1 << 20)
        check("a malformed claim is ignored",
              data == b"plain" and data.cp2k_verified_id == "")
        peer_http.requests.get = lambda url, **kw: Resp(
            200, body=b"plain")
        data = peer_http.fetch_block(TRUSTED_URL, 7, limit_bytes=1 << 20)
        check("no header means no claim", data.cp2k_verified_id == "")

        print("--- 4. accept_peer_block: trusted claim skips CP2K ---")
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src", "Cu")
            blocks, by = make_chain(src, 2)
            ids = {s: str(b["block_id"]) for s, b in by.items()}
            with open(by[2]["path"], "rb") as f:
                data2 = f.read()

            # trusted master + matching push claim
            dst = os.path.join(tmp, "dst1", "Cu")
            v301.write_genesis(dst, name="Cu")
            st = dft_status.DftStatus(dst)
            ok, why = peer_blocks.accept_peer_block(
                TRUSTED_URL, 2, ids[1], data2,
                ctx=peer_ctx(dst, st, [TRUSTED_IP]), verify_dft=False,
                peer_verified=ids[2])
            check("a block from a trusted master with the flag is accepted",
                  ok is True, why)
            check("it is marked verified without CP2K",
                  st.is_verified(2, ids[2]) is True
                  and st.is_trusted(2, ids[2]) is True
                  and st.cp2k_verified(2, ids[2]) is False,
                  st.get(2))
            check("the record names the trusted host",
                  str((st.get(2) or {}).get("source")) ==
                  f"trusted:{TRUSTED_IP}", st.get(2))

            # untrusted master with the same flag
            dst = os.path.join(tmp, "dst2", "Cu")
            v301.write_genesis(dst, name="Cu")
            st = dft_status.DftStatus(dst)
            ok, _ = peer_blocks.accept_peer_block(
                "http://10.0.0.9:8000", 2, ids[1], data2,
                ctx=peer_ctx(dst, st, [TRUSTED_IP]), verify_dft=False,
                peer_verified=ids[2])
            check("an untrusted master's claim is ignored",
                  ok is True and st.is_verified(2, ids[2]) is False,
                  st.get(2))

            # trusted master without the flag / wrong block id
            dst = os.path.join(tmp, "dst3", "Cu")
            v301.write_genesis(dst, name="Cu")
            st = dft_status.DftStatus(dst)
            ok, _ = peer_blocks.accept_peer_block(
                TRUSTED_URL, 2, ids[1], data2,
                ctx=peer_ctx(dst, st, [TRUSTED_IP]), verify_dft=False)
            check("no flag means normal verification",
                  ok is True and st.is_verified(2, ids[2]) is False)
            dst = os.path.join(tmp, "dst3b", "Cu")
            v301.write_genesis(dst, name="Cu")
            st = dft_status.DftStatus(dst)
            ok, why = peer_blocks.accept_peer_block(
                TRUSTED_URL, 2, ids[1], data2,
                ctx=peer_ctx(dst, st, [TRUSTED_IP]), verify_dft=False,
                peer_verified="f" * 64)
            check("a claim for another block id is ignored",
                  ok is True and st.is_verified(2, ids[2]) is False,
                  (ok, why, st.get(2)))

            # pulled block carries the claim on its bytes
            dst = os.path.join(tmp, "dst4", "Cu")
            v301.write_genesis(dst, name="Cu")
            st = dft_status.DftStatus(dst)
            carried = peer_http.BlockBytes(data2, cp2k_verified_id=ids[2])
            ok, why = peer_blocks.accept_peer_block(
                TRUSTED_URL, 2, ids[1], carried,
                ctx=peer_ctx(dst, st, [TRUSTED_IP]), verify_dft=False)
            check("a pulled BlockBytes claim also marks the block verified",
                  ok is True and st.is_verified(2, ids[2]) is True
                  and st.is_trusted(2, ids[2]) is True, (why, st.get(2)))

            # push:<ip> label
            dst = os.path.join(tmp, "dst5", "Cu")
            v301.write_genesis(dst, name="Cu")
            st = dft_status.DftStatus(dst)
            ok, why = peer_blocks.accept_peer_block(
                f"push:{TRUSTED_IP}", 2, ids[1], data2,
                ctx=peer_ctx(dst, st, [TRUSTED_IP]), verify_dft=False,
                peer_verified=ids[2])
            check("a push label is matched by its IP",
                  ok is True and st.is_trusted(2, ids[2]) is True,
                  (why, st.get(2)))

            # restart check: a trusted block without .wfn is not demoted
            blob = os.path.join(dst, chain.read_header(by[2]["path"])[
                "state_path"])
            if os.path.exists(blob):
                os.remove(blob)
            cfg = {"output_dir": dst, "element": "Cu", "dft_status": st,
                   "composition": {"Cu": 1}, "formula_size": 1,
                   "n_valence": 11, "charge": 0, "multiplicity": 0}
            res = block_assembly.check_chain_integrity(cfg, chain,
                                                       tr=lambda s: s)
            check("a restart keeps a trusted-master block verified without .wfn",
                  res.get("ok") is True and st.is_trusted(2, ids[2]) is True,
                  (res.get("problems", [])[:2], st.get(2)))

        print("--- 5. /chain/block stamps its own CP2K verification ---")
        with tempfile.TemporaryDirectory() as tmp:
            d = os.path.join(tmp, "Cu")
            blocks, by = make_chain(d, 2)
            ids = {s: str(b["block_id"]) for s, b in by.items()}
            st = dft_status.DftStatus(d)
            st.mark(2, ids[2], True, source="local")
            chain_routes._CTX = SimpleNamespace(
                cfg={"element": "Cu", "output_dir": d, "dft_status": st},
                chain=chain)
            resp = chain_routes.chain_block(2, None)
            check("a CP2K-verified block carries the flag with its block id",
                  resp.headers.get("x-cp2k-verified") == ids[2],
                  dict(resp.headers))
            st.mark(2, ids[2], True, source="checkpoint")
            resp = chain_routes.chain_block(2, None)
            check("a checkpoint-trusted block does not claim CP2K",
                  "x-cp2k-verified" not in resp.headers,
                  dict(resp.headers))

        print("--- 6. /chain/push forwards the verified parameter ---")
        seen = {}

        def fake_push_block(seq, body, client, height, verified=""):
            seen.update(seq=seq, body=body, client=client, height=height,
                        verified=verified)
            return {"ok": True}

        async def fake_read(_request, _cap, _timeout):
            return b"bundle"

        chain_routes.read_body_limited = fake_read
        chain_routes._CTX = SimpleNamespace(
            client_ip=lambda _r: "10.0.0.5",
            ip_rate_ok=lambda *a, **k: True, read_per_min=lambda: 60,
            local_head=lambda: (1, "a" * 64),
            push_allowed=None, block_max_bytes=lambda: 1 << 20,
            push_block=fake_push_block)
        out = asyncio.run(chain_routes.chain_push(
            seq=2, height=2, verified="c" * 64, request=object()))
        check("the push route passes the claim to push_block",
              out.get("ok") is True and seen.get("verified") == "c" * 64,
              (out, seen))
        chain_routes._CTX = saved_ctx
        chain_routes.read_body_limited = saved_body

        print("--- 7. push sender stamps only its own CP2K-verified blocks ---")
        with tempfile.TemporaryDirectory() as tmp:
            d = os.path.join(tmp, "Cu")
            blocks, by = make_chain(d, 2)
            ids = {s: str(b["block_id"]) for s, b in by.items()}
            st = dft_status.DftStatus(d)
            st.mark(2, ids[2], True, source="local")

            class _Client:
                def __init__(self):
                    self.url = ""

                def post(self, url, **kw):
                    self.url = url
                    return SimpleNamespace(status_code=200,
                                           content=b'{"ok":true}')

            sync = push.PushSync(
                cfg={"output_dir": d, "element": "Cu", "dft_status": st},
                client=None, local_head=lambda: (2, ids[2]),
                peer_wiring=lambda: None, busy=None,
                verify_busy=RuntimeError, budget_error=RuntimeError,
                prune_mempool=lambda *a: None, block_max_bytes=lambda: 1 << 20)
            check("a locally CP2K-verified block yields its id as the claim",
                  sync._verified_claim(2) == ids[2], sync._verified_claim(2))
            client = _Client()
            sync._post("http://p:8000", 2, b"x", client, height=2,
                       verified=ids[2])
            check("the push URL carries verified=<block_id>",
                  "verified=" + ids[2] in client.url, client.url)
            st.mark(2, ids[2], True, source="checkpoint")
            check("a checkpoint-trusted block is not claimed as CP2K",
                  sync._verified_claim(2) == "")
            st.mark(2, ids[2], True, source="local")
            st.mark(2, ids[2], False, source="peer")
            check("an unverified block gives no claim",
                  sync._verified_claim(2) == "")

            # push_block forwards the claim to the wiring
            class _Blobs:
                def mark_used(self, _rel):
                    pass

            @dataclass
            class _Wiring:
                fetch_blob: object = None
                calls: list = field(default_factory=list)
                blobs: object = field(default_factory=_Blobs)

                def accept(self, peer, seq, head, data, **kw):
                    self.calls.append((peer, seq, kw))
                    return True, []

            src = os.path.join(tmp, "src", "Cu")
            sblocks, sby = make_chain(src, 2)
            raw = os.path.join(tmp, "state2.wfn")
            hdr2 = chain.read_header(sby[2]["path"])
            chain.materialize_blob(src, hdr2["state_path"], raw,
                                   max_bytes=1 << 20)
            with open(sby[2]["path"], "rb") as f:
                block_bytes = f.read()
            with open(raw, "rb") as f:
                state_bytes = f.read()
            bundle = push.build_bundle(block_bytes, state_bytes)
            dst = os.path.join(tmp, "dst", "Cu")
            v301.write_genesis(dst, name="Cu")
            wiring = _Wiring()
            recv = push.PushSync(
                cfg={"output_dir": dst, "element": "Cu",
                     "trusted_masters": [TRUSTED_IP]},
                client=None, local_head=lambda: (1, ids[1]),
                peer_wiring=lambda: wiring, busy=threading.Event(),
                verify_busy=RuntimeError, budget_error=RuntimeError,
                prune_mempool=lambda *a: None, block_max_bytes=lambda: 1 << 20)
            res = recv.push_block(2, bundle, TRUSTED_IP, 2, ids[2])
            check("push_block accepts the block and passes the claim",
                  res.get("ok") is True and wiring.calls
                  and wiring.calls[0][2].get("peer_verified") == ids[2],
                  (res, wiring.calls))
    finally:
        peer_http.requests.get = saved_get
        peer_http.netpolicy.fetch_allowed = saved_allowed
        chain_routes._CTX = saved_ctx
        chain_routes.read_body_limited = saved_body

    print(f"\nTOTAL={TOTAL} FAILED={FAILED}")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
