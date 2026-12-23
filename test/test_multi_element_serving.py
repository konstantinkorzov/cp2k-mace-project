#!/usr/bin/env python3
"""A master serves the chains of other elements it has on disk.

One node may have built Cu, then Fe, then Ag chains under results/<element>.
A peer syncing Fe asks /chain/height?element=Fe, /chain/block/<seq>?element=Fe
and /chain/blob/<sha>?element=Fe; the master working on Cu answers from
results/Fe without switching its own chain. Unknown elements stay 404.

Offline: no network, no CP2K.
Run: python3 test/test_multi_element_serving.py
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

import _v301_chain as v301  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.master import blobs as blobs_mod  # noqa: E402
from dftnet.master import peer_http, sync  # noqa: E402
from dftnet.master.http import chain_routes  # noqa: E402
from dftnet.protocol import crypto, pq  # noqa: E402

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


def payable(seed_byte):
    seed = bytes([seed_byte]) * 32
    return crypto.address_v2_from_keys(
        crypto.public_key_from_seed(seed),
        pq.public_from_seed(pq.seed_from_ed25519(seed)))


class Req:
    def __init__(self, element=None):
        self.headers = {"x-chain-element": element} if element else {}

    def __repr__(self):
        return "Req()"


def make_chain(root, element, first_nonce):
    d = os.path.join(root, element)
    v301.write_genesis(d, name=element)
    address = payable(0x22)
    v301.append_block(d, worker=address, assembler=address, name=element,
                      n=2, nonce=first_nonce)
    v301.append_block(d, worker=address, assembler=address, name=element,
                      n=2, nonce=first_nonce + 1)
    return d


def route(seq=0, sha="", element=None, request=None):
    return chain_routes


def main():
    tmp = tempfile.mkdtemp(prefix="multi-element-")
    try:
        results = os.path.join(tmp, "results")
        cu = make_chain(results, "Cu", 11)
        fe = make_chain(results, "Fe", 31)
        cu_blocks = chain.list_blocks(cu)
        fe_blocks = chain.list_blocks(fe)
        fe_head = chain.read_header(fe_blocks[-1]["path"])
        state = blobs_mod.Blobs()
        for b in cu_blocks:
            h = chain.read_header(b["path"])
            if h.get("state_path"):
                state.mark_used(h["state_path"])
        chain_routes.use(chain_routes.ChainContext(
            cfg={"element": "Cu", "output_dir": cu},
            chain=chain, blobs=state, mempool=None, mempool_lock=None,
            client_ip=lambda _r: "10.0.0.5", is_loopback=lambda _r: False,
            ip_rate_ok=lambda *a, **k: True,
            bytes_rate_ok=lambda *a, **k: True,
            local_head=lambda: chain.local_head(cu),
            read_per_min=lambda: 120, start_sync=lambda *a: False,
            tr=lambda s: s, trf=lambda s, **k: str(s).format(**k)))

        print("--- the configured chain stays the default ---")
        cu_h = chain_routes.chain_height(None)
        check("no element answers with the configured Cu chain",
              cu_h.get("element") == "Cu" and cu_h.get("height") == 3
              and cu_h.get("forkid") == chain.forkid(cu), cu_h)

        print("--- another element on disk is served read-only ---")
        fe_h = chain_routes.chain_height(None, element="Fe")
        check("element=Fe is answered from results/Fe",
              fe_h.get("element") == "Fe" and fe_h.get("height") == 3
              and fe_h.get("forkid") == chain.forkid(fe), fe_h)
        check("the Cu root chain was not changed",
              chain.local_head(cu)[0] == 3)
        fe_h2 = chain_routes.chain_height(Req("Fe"))
        check("the X-Chain-Element header works too",
              fe_h2.get("element") == "Fe" and fe_h2.get("height") == 3,
              fe_h2)

        got = chain_routes.chain_header(3, None, element="Fe")
        check("the Fe header is served",
              got.get("block_id") == fe_head.get("block_id"), got)
        resp = chain_routes.chain_block(2, None, element="Fe")
        check("the Fe block file is served",
              os.path.basename(str(resp.path)).endswith("_Fe_2.zip")
              or "Fe" in os.path.basename(str(resp.path)),
              getattr(resp, "path", None))
        fe_sha = fe_head.get("state_sha256")
        blob = chain_routes.chain_blob(fe_sha, None, element="Fe")
        check("a state blob referenced by Fe is served",
              os.path.exists(str(getattr(blob, "path", ""))), fe_sha)
        cu_head = chain.read_header(cu_blocks[-1]["path"])
        try:
            chain_routes.chain_blob(cu_head.get("state_sha256"), None,
                                    element="Fe")
            denied = False
        except HTTPException as e:
            denied = e.status_code == 404
        check("a Cu blob is not served as Fe", denied)

        print("--- unknown or invalid elements are refused ---")
        for value, code in (("Ag", 404), ("../etc", 400), ("", 200)):
            try:
                ans = chain_routes.chain_height(None, element=value)
                got_code = 200 if ans.get("element") == "Cu" else 0
            except HTTPException as e:
                got_code = e.status_code
            check(f"element={value!r} -> {got_code}", got_code == code,
                  got_code)

        print("--- the client asks a peer for its element ---")
        seen = {}

        class Resp:
            status_code = 200

            def json(self):
                return {"element": "Fe", "height": 3}

        orig_get = peer_http.requests.get
        orig_allowed = peer_http.netpolicy.fetch_allowed
        try:
            def fake_get(url, **kw):
                seen.update(url=url, params=kw.get("params"))
                return Resp()
            peer_http.requests.get = fake_get
            peer_http.netpolicy.fetch_allowed = lambda *a, **k: True
            peer_http.get("http://master.example:8000/chain/height",
                          element="Fe")
        finally:
            peer_http.requests.get = orig_get
            peer_http.netpolicy.fetch_allowed = orig_allowed
        check("peer_http.get sends element as a query parameter",
              seen.get("params") == {"element": "Fe"}, seen)

        orig = peer_http.get
        try:
            peer_http.get = lambda url, **kw: type("R", (), {
                "status_code": 404})()
            out = sync.sync_from_peer(
                "http://p:8000", cfg={"element": "Fe", "output_dir": fe},
                client=lambda: None, fetch_block=lambda *a: None,
                accept_block=lambda *a: (False, []),
                verify_budget_error=RuntimeError, local_head=lambda: (0, ""),
                bad_peer=lambda *a: None, prune_mempool=lambda *a: None,
                sync_stage=None, reorg_from_peer=lambda *a, **k: {},
                fork_limits=(0, 0, 0), tr=lambda s: s, bad_cooldown=60)
        finally:
            peer_http.get = orig
        check("a peer without this element chain is ignored, not quarantined",
              out.get("ok") is True and out.get("ignored") is True
              and out.get("accepted") == 0, out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
