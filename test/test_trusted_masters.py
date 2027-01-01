#!/usr/bin/env python3
"""Trusted masters: local IP list + CP2K-verified flag on block messages.

Local policy, not consensus: config.json -> trusted_masters lists master IPs
whose CP2K claim is trusted. A master stamps a block it verified with CP2K
(`X-CP2K-Verified: <block_id>` on /chain/block, `verified=<block_id>` on push);
the receiver marks that block verified without running CP2K only when the
source IP is in its list and the claimed block id equals the block. A peer not
in the list, or a block without the flag, is verified the usual way. Because
the header travels with the block, a block accepted earlier from another peer
is refreshed from a trusted master on the ping cycle.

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
from dftnet.master import (dft_status, peer_blocks, peer_http, peerloop,  # noqa: E402
                           push, sync as sync_mod)
from dftnet.master import blocks as block_assembly  # noqa: E402
from dftnet.master import blobs as blobs_mod  # noqa: E402
from dftnet.master import config_load, trusted_masters  # noqa: E402
from dftnet.master.http import chain_routes  # noqa: E402
from config_loader import Config  # noqa: E402

TOTAL = 0
FAILED = 0


def _raises_value_error(status, seq, block_id):
    try:
        status.mark_trusted(seq, block_id, source="peer")
        return False
    except ValueError:
        return True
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

    def close(self):
        pass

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
            # The genesis has no DFT result: always a valid CP2K claim, even
            # when the checkpoint prefix marked its record as checkpoint.
            st.mark(1, "e" * 64, True, source="checkpoint")
            check("the genesis is a CP2K claim even from a checkpoint record",
                  st.cp2k_verified(1, "e" * 64) is True
                  and st.is_trusted(1, "e" * 64) is True,
                  st.get(1))
            st.mark(1, "e" * 64, False, source="peer")
            check("the genesis stays verified without a status record",
                  st.cp2k_verified(1, "e" * 64) is True, st.get(1))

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

        print("--- 4b. the reorg deep pass accepts a trusted master's claim ---")
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src", "Cu")
            blocks, by = make_chain(src, 2)
            ids = {s: str(b["block_id"]) for s, b in by.items()}
            with open(by[2]["path"], "rb") as f:
                data2 = f.read()
            dst = os.path.join(tmp, "dst", "Cu")
            v301.write_genesis(dst, name="Cu")
            st = dft_status.DftStatus(dst)
            st.mark(1, str(chain.list_blocks(dst)[0]["block_id"]), True,
                    source="local")
            calls = []
            base = peer_ctx(dst, st, [TRUSTED_IP])
            ctx = peer_blocks.PeerBlockContext(
                cfg=base.cfg, chain_lock=base.chain_lock,
                bad_peer=base.bad_peer, fetch_blob=base.fetch_blob,
                peer_run=lambda *a, **k: calls.append(a) or {"ok": True},
                blobs=base.blobs, verify_busy=base.verify_busy,
                tol_prop=base.tol_prop,
                tol_force_ev_ang=base.tol_force_ev_ang,
                dft_status=st)
            wiring = object.__new__(peer_blocks.PeerBlockWiring)
            object.__setattr__(wiring, "ctx", lambda charge=False: ctx)
            ok, why = wiring.check_branch_block(
                TRUSTED_URL, 2, ids[1], data2, forkid=ids[1],
                peer_verified=ids[2])
            check("a trusted claim passes the deep pass without CP2K",
                  ok is True and not calls, (ok, why, calls))
            check("the deep pass touches no status record",
                  st.get(2) == {} and st.is_verified(2, ids[2]) is False,
                  st.get(2))
            ok_mismatch, why_mismatch = wiring.check_branch_block(
                TRUSTED_URL, 2, ids[1], data2, forkid=ids[1],
                peer_verified="f" * 64)
            check("a claim for another block id is not accepted",
                  ok_mismatch is False and any(
                      w in str(why_mismatch)
                      for w in ("blob", "DFT", "busy")),
                  (ok_mismatch, why_mismatch))

        print("--- 5. /chain/block stamps its own CP2K verification ---")
        with tempfile.TemporaryDirectory() as tmp:
            d = os.path.join(tmp, "Cu")
            blocks, by = make_chain(d, 3)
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
            check("the flag is exactly the block id (no quotes or spaces)",
                  len(str(resp.headers.get("x-cp2k-verified"))) == 64
                  and str(resp.headers.get("x-cp2k-verified"))
                  == str(chain.read_header(by[2]["path"])["block_id"]),
                  resp.headers.get("x-cp2k-verified"))
            resp = chain_routes.chain_block(3, None)
            check("an unverified block has no flag",
                  "x-cp2k-verified" not in resp.headers,
                  dict(resp.headers))
            # Genesis: the checkpoint marks 1 as trusted, yet it is verified.
            st.mark(1, ids[1], True, source="checkpoint")
            resp = chain_routes.chain_block(1, None)
            check("the genesis carries the flag with its own block id",
                  resp.headers.get("x-cp2k-verified") == ids[1],
                  dict(resp.headers))
            st.mark(2, ids[2], True, source="checkpoint")
            resp = chain_routes.chain_block(2, None)
            check("a checkpoint-trusted block does not claim CP2K",
                  "x-cp2k-verified" not in resp.headers,
                  dict(resp.headers))
            st.mark(2, ids[2], True, source="trusted:10.0.0.5")
            resp = chain_routes.chain_block(2, None)
            check("a trusted-master block does not claim CP2K",
                  "x-cp2k-verified" not in resp.headers,
                  dict(resp.headers))
            # A legacy chain without dft_status.json claims every block.
            d_legacy = os.path.join(tmp, "legacy", "Cu")
            make_chain(d_legacy, 2)
            legacy_st = dft_status.DftStatus(d_legacy)
            check("the legacy status file is really absent",
                  not os.path.exists(legacy_st.path))
            chain_routes._CTX = SimpleNamespace(
                cfg={"element": "Cu", "output_dir": d_legacy,
                     "dft_status": legacy_st},
                chain=chain)
            resp = chain_routes.chain_block(2, None)
            check("a legacy chain without a status file still claims CP2K",
                  resp.headers.get("x-cp2k-verified") == ids[2],
                  dict(resp.headers))
            # The lazy verifier writes mark(..., True, ...) after CP2K, which
            # is what makes the header appear for an old block.
            lazy_src = open(os.path.join(
                ROOT, "src", "dftnet", "master", "lazy_verify.py"),
                encoding="utf-8").read()
            check("the lazy verifier marks a block verified after CP2K",
                  'status.mark(seq, block.get("block_id"), True, source=source)'
                  in lazy_src, "mark call missing")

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
        print("--- 8. fetch_block_claim reads the header, not the body ---")
        bid = "c" * 64
        peer_http.netpolicy.fetch_allowed = lambda _url: True
        seen = {}

        def fake_claim_get(url, **kw):
            seen.update(kw)
            return Resp(206, body=b"x", headers={"X-CP2K-Verified": bid})

        peer_http.requests.get = fake_claim_get
        claim = peer_http.fetch_block_claim(TRUSTED_URL, 7)
        check("the claim comes from a one-byte Range request",
              claim == bid and seen.get("headers", {}).get("Range")
              == "bytes=0-0" and seen.get("stream") is True,
              (claim, seen))
        peer_http.requests.get = lambda url, **kw: Resp(
            200, headers={"X-CP2K-Verified": "not-an-id"})
        check("a malformed claim is ignored by the probe",
              peer_http.fetch_block_claim(TRUSTED_URL, 7) == "")
        peer_http.requests.get = lambda url, **kw: Resp(404)
        check("a missing block means no claim",
              peer_http.fetch_block_claim(TRUSTED_URL, 7) == "")
        peer_http.requests.get = lambda url, **kw: Resp(429)
        try:
            peer_http.fetch_block_claim(TRUSTED_URL, 7)
            rate_raised = False
        except peer_http.PeerRateLimited:
            rate_raised = True
        check("a rate limit is reported, not swallowed", rate_raised)

        print("--- 9. refresh_trusted_claims marks existing blocks ---")
        with tempfile.TemporaryDirectory() as tmp:
            d = os.path.join(tmp, "Cu")
            blocks, by = make_chain(d, 3)
            ids = {seq: str(b["block_id"]) for seq, b in by.items()}
            cfg_t = {"trusted_masters": [TRUSTED_IP]}
            st = dft_status.DftStatus(d)
            st.mark(1, ids[1], True, source="local")

            def all_claims(_peer, seq):
                return ids.get(int(seq), "")

            res = sync_mod.refresh_trusted_claims(
                TRUSTED_URL, cfg=cfg_t, blocks=blocks, status=st,
                fetch_claim=all_claims)
            check("matching claims mark the blocks without CP2K",
                  res.get("checked") == 2 and res.get("marked") == 2
                  and st.is_verified(2, ids[2]) is True
                  and st.is_verified(3, ids[3]) is True
                  and st.is_trusted(3, ids[3]) is True
                  and st.cp2k_verified(3, ids[3]) is False,
                  (res, st.get(2), st.get(3)))
            check("the record names the trusted host",
                  str((st.get(3) or {}).get("source"))
                  == f"trusted:{TRUSTED_IP}", st.get(3))
            again = sync_mod.refresh_trusted_claims(
                TRUSTED_URL, cfg=cfg_t, blocks=blocks, status=st,
                fetch_claim=all_claims)
            check("verified blocks are not asked about again",
                  again.get("checked") == 0 and again.get("marked") == 0,
                  again)

            # wrong block id on one height: only the exact id is accepted
            d2 = os.path.join(tmp, "Cu2")
            blocks2, by2 = make_chain(d2, 3)
            ids2 = {seq: str(b["block_id"]) for seq, b in by2.items()}
            st2 = dft_status.DftStatus(d2)
            st2.mark(1, ids2[1], True, source="local")

            def partial_claims(_peer, seq):
                if int(seq) == 2:
                    return "f" * 64
                return ids2.get(int(seq), "")

            res2 = sync_mod.refresh_trusted_claims(
                TRUSTED_URL, cfg=cfg_t, blocks=blocks2, status=st2,
                fetch_claim=partial_claims)
            check("a claim for another block id is not taken",
                  res2.get("checked") == 2 and res2.get("marked") == 1
                  and st2.is_verified(2, ids2[2]) is False
                  and st2.is_verified(3, ids2[3]) is True,
                  (res2, st2.get(2), st2.get(3)))

            # only the newest unverified blocks are checked in one pass
            d3 = os.path.join(tmp, "Cu3")
            blocks3, by3 = make_chain(d3, 4)
            ids3 = {seq: str(b["block_id"]) for seq, b in by3.items()}
            st3 = dft_status.DftStatus(d3)
            st3.mark(1, ids3[1], True, source="local")
            calls = []

            def newest_first(_peer, seq):
                calls.append(int(seq))
                return ids3.get(int(seq), "")

            res3 = sync_mod.refresh_trusted_claims(
                TRUSTED_URL, cfg=cfg_t, blocks=blocks3, status=st3,
                fetch_claim=newest_first, limit=1)
            check("a pass checks the newest unverified block first",
                  res3.get("marked") == 1 and calls == [4]
                  and st3.is_verified(4, ids3[4]) is True
                  and st3.is_verified(3, ids3[3]) is False,
                  (res3, calls, st3.get(4)))

            # a peer outside the trust list is never asked
            calls.clear()

            def counting_claims(_peer, seq):
                calls.append(int(seq))
                return ids3.get(int(seq), "")

            res4 = sync_mod.refresh_trusted_claims(
                "http://10.0.0.9:8000", cfg=cfg_t, blocks=blocks3,
                status=st3, fetch_claim=counting_claims)
            check("only a trusted master's claim is checked",
                  res4.get("checked") == 0 and res4.get("marked") == 0
                  and calls == [], (res4, calls))

            # a rate-limited peer stops the pass without losing matches
            d4 = os.path.join(tmp, "Cu4")
            blocks4, by4 = make_chain(d4, 2)
            ids4 = {seq: str(b["block_id"]) for seq, b in by4.items()}
            st4 = dft_status.DftStatus(d4)
            st4.mark(1, ids4[1], True, source="local")

            def limited(_peer, _seq):
                raise peer_http.PeerRateLimited(TRUSTED_URL, 5.0)

            res5 = sync_mod.refresh_trusted_claims(
                TRUSTED_URL, cfg=cfg_t, blocks=blocks4, status=st4,
                fetch_claim=limited)
            check("a 429 stops the pass quietly",
                  res5.get("checked") == 0 and res5.get("marked") == 0
                  and bool(res5.get("errors"))
                  and st4.is_verified(2, ids4[2]) is False,
                  (res5, st4.get(2)))

            # A-1 (audit 2026-12-29): the local CP2K of block 2 finishes while
            # the claim request is in flight; the trusted claim must not
            # replace the local record (cp2k_verified stays True).
            d5 = os.path.join(tmp, "Cu5")
            blocks5, by5 = make_chain(d5, 3)
            ids5 = {seq: str(b["block_id"]) for seq, b in by5.items()}
            st5 = dft_status.DftStatus(d5)
            st5.mark(1, ids5[1], True, source="local")
            st5.mark(2, ids5[2], False, source="peer")
            st5.mark(3, ids5[3], False, source="peer")

            def race_claims(_peer, seq):
                if int(seq) == 2:
                    # the local CP2K run completes in this window
                    st5.mark(2, ids5[2], True, source="peer")
                return ids5.get(int(seq), "")

            res_race = sync_mod.refresh_trusted_claims(
                TRUSTED_URL, cfg=cfg_t, blocks=blocks5, status=st5,
                fetch_claim=race_claims)
            rec2 = st5.get(2) or {}
            check("A-1: a claim arriving after local CP2K keeps the local record",
                  res_race.get("checked") == 2 and res_race.get("marked") == 1
                  and rec2.get("source") == "peer"
                  and st5.cp2k_verified(2, ids5[2]) is True
                  and st5.is_trusted(2, ids5[2]) is False
                  and st5.is_trusted(3, ids5[3]) is True,
                  (res_race, rec2, st5.cp2k_verified(2, ids5[2])))
            check("A-1: mark_trusted refuses a verified local record",
                  st5.mark_trusted(2, ids5[2],
                                   source="trusted:10.0.0.9") is False
                  and st5.cp2k_verified(2, ids5[2]) is True, st5.get(2))
            check("A-1: mark_trusted upgrades a checkpoint record",
                  st5.mark(3, ids5[3], True, source="checkpoint") is None
                  and st5.mark_trusted(3, ids5[3],
                                       source="trusted:10.0.0.9",
                                       reason="again") is True
                  and str(st5.get(3).get("source")) == "trusted:10.0.0.9",
                  st5.get(3))
            st5.mark(3, ids5[3], False, source="peer")
            written = st5.mark_many(
                [(1, ids5[1], True, "cp2k prefix"),
                 (2, ids5[2], True, "cp2k prefix"),
                 (3, ids5[3], True, "cp2k prefix")], source="checkpoint")
            check("A-1: mark_many(checkpoint) skips verified local records",
                  written == 1 and st5.cp2k_verified(2, ids5[2]) is True
                  and st5.is_trusted(2, ids5[2]) is False
                  and str(st5.get(1).get("source")) == "local"
                  and st5.is_trusted(3, ids5[3]) is True,
                  (written, st5.get(1), st5.get(2), st5.get(3)))
            check("A-1: mark_trusted only accepts trusted sources",
                  _raises_value_error(st5, 2, ids5[2]),
                  "peer source must be refused")

        print("--- 10. catch_up_chain prefers a trusted master on a tie ---")
        chosen = []

        def fake_sync(peer):
            chosen.append(peer)
            return {"ok": True, "accepted": 1}

        heights = [("http://10.0.0.200:8000", 5), (TRUSTED_URL, 5)]
        out = sync_mod.catch_up_chain(
            busy=SimpleNamespace(set=lambda: None, clear=lambda: None),
            local_head=lambda: (2, "h" * 64),
            peer_heights=lambda: list(heights),
            sync_from_peer=fake_sync, bad_cooldown=300, max_rounds=1,
            bad_peers=SimpleNamespace(mark=lambda *a: None, bad=lambda *a: False),
            is_trusted=lambda p: p == TRUSTED_URL)
        check("the trusted master is picked among equal top heights",
              chosen == [TRUSTED_URL] and out.get("height") == 2,
              (chosen, out))
        chosen.clear()
        sync_mod.catch_up_chain(
            busy=SimpleNamespace(set=lambda: None, clear=lambda: None),
            local_head=lambda: (2, "h" * 64),
            peer_heights=lambda: list(heights),
            sync_from_peer=fake_sync, bad_cooldown=300, max_rounds=1,
            bad_peers=SimpleNamespace(mark=lambda *a: None, bad=lambda *a: False))
        check("without a trust list the first top peer is kept",
              chosen == ["http://10.0.0.200:8000"], chosen)

        print("--- 11. the ping loop kicks the trusted claim refresh ---")
        kicked = []
        saved_get_pl = peer_http.get
        try:
            peer_http.get = lambda url, **kw: SimpleNamespace(
                status_code=200, json=lambda: {"element": "Cu", "height": 1})

            class _Liv:
                def mark_ok(self, _u):
                    pass

                def mark_fail(self, _u):
                    pass

                def last_ok(self, _u):
                    return 0.0

                def is_alive(self, _u, _now, _sec, _fails):
                    return True

            loop = peerloop.PeerLoop(
                {"peers": [TRUSTED_URL], "element": "Cu",
                 "results_root": tempfile.gettempdir()},
                client=lambda: None, secure=None,
                sync_one=lambda _p: {"ok": True, "accepted": 0},
                bad_peer=lambda *_a: None,
                persist_peers=lambda _p: None,
                liveness=_Liv(),
                bad_peers=SimpleNamespace(bad=lambda *a: False,
                                          mark=lambda *a: None),
                local_height=lambda: 1,
                trusted_claims=lambda: kicked.append("refresh"))
            loop._self_checked = True
            res = loop.ping_peers()
            check("a successful ping triggers the trusted claim refresh",
                  res.get("alive") == 1 and kicked == ["refresh"], (res, kicked))
        finally:
            peer_http.get = saved_get_pl

    finally:
        peer_http.requests.get = saved_get
        peer_http.netpolicy.fetch_allowed = saved_allowed
        chain_routes._CTX = saved_ctx
        chain_routes.read_body_limited = saved_body

    print(f"\nTOTAL={TOTAL} FAILED={FAILED}")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
