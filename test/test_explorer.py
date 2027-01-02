#!/usr/bin/env python3
"""Local block explorer: SQLite index, tx/block/address lookups.

Offline: a tiny v30.1 chain is written with the test helper, then the explorer
builds its index and answers queries. Run: python3 test/test_explorer.py
"""

import os
import re
import shutil
import sys
import tempfile

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT, os.path.join(ROOT, "test")]

import _v301_chain as v301  # noqa: E402
from dftnet import chain  # noqa: E402
from dftnet import explorer  # noqa: E402
from dftnet.protocol import crypto, pq  # noqa: E402
from dftnet.protocol import consensus  # noqa: E402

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


def main():
    tmp = tempfile.mkdtemp(prefix="explorer_")
    try:
        results = os.path.join(tmp, "results")
        os.makedirs(results)
        el = os.path.join(results, "Cu")
        worker = payable(0x22)
        assembler = payable(0x11)
        v301.write_genesis(el, name="Cu")
        v301.append_block(el, worker=worker, assembler=assembler, n=3,
                          nonce=11)
        v301.append_block(el, worker=worker, assembler=assembler, n=3,
                          nonce=12)
        blocks = chain.list_blocks(el)
        header0, _dft0, txs0, _n0 = chain.read_block(blocks[1]["path"])
        txid0 = txs0[0]["txid"]
        bid0 = header0["block_id"]
        head = len(blocks)

        print("--- tx by hash")
        out = explorer.search(results, txid0)
        check("the index is created on the first query",
              os.path.isfile(os.path.join(results, "explorer.db")))
        check("a transaction is found by its hash",
              out.get("ok") and out.get("kind") == "tx"
              and out.get("txid") == txid0, out)
        check("the transaction names its block and confirmations",
              out.get("block", {}).get("seq") == 2
              and out.get("confirmations") == head - 2 + 1, out.get("block"))
        check("coinbase output pays the worker address",
              any(worker in (o.get("addresses") or [])
                  for o in out.get("outputs") or []), out.get("outputs"))
        check("coinbase input is marked as coinbase",
              any(i.get("coinbase") for i in out.get("inputs") or []),
              out.get("inputs"))
        check("the output to the worker is unspent",
              all(o.get("spent_by") is None for o in out.get("outputs") or []),
              out.get("outputs"))

        print("--- block by hash and number")
        out_b = explorer.search(results, bid0)
        check("a block is found by its hash",
              out_b.get("ok") and out_b.get("kind") == "block"
              and out_b.get("block", {}).get("block_id") == bid0, out_b)
        check("the block lists its transactions",
              [t["txid"] for t in out_b.get("txs") or []] == [txid0],
              out_b.get("txs"))
        out_n = explorer.search(results, "2")
        check("a block is found by its number",
              out_n.get("ok") and out_n.get("kind") == "block"
              and out_n.get("block", {}).get("seq") == 2, out_n)

        print("--- address")
        out_a = explorer.search(results, worker)
        check("an address with history is found",
              out_a.get("ok") and out_a.get("kind") == "address"
              and out_a.get("found") is True, out_a)
        one = (out_a.get("systems") or [{}])[0]
        check("the address balance is the sum of its coinbase rewards",
              one.get("balance") == 2 * consensus.REWARD_VALUE
              and one.get("tx_count") == 2, one.get("balance"))
        check("the address keeps one unspent output per block",
              len(one.get("utxos") or []) == 2, one.get("utxos"))
        check("coinbase history is labelled as a reward",
              all(t.get("direction") == "coinbase"
                  for t in one.get("txs") or []), one.get("txs"))
        out_z = explorer.search(results, payable(0x33))
        check("an address without history answers an empty result",
              out_z.get("ok") and out_z.get("kind") == "address"
              and out_z.get("found") is False, out_z)

        print("--- incremental sync and errors")
        v301.append_block(el, worker=worker, assembler=assembler, n=3,
                          nonce=13)
        out2 = explorer.search(results, txid0)
        check("a new block raises confirmations without a rebuild",
              out2.get("confirmations") == head - 2 + 2, out2.get("confirmations"))
        out_n3 = explorer.search(results, "4")
        check("the new block is indexed incrementally",
              out_n3.get("ok") and out_n3.get("block", {}).get("seq") == 4,
              out_n3)
        check("an unknown 64-hex hash is reported as not found",
              explorer.search(results, "0" * 64).get("kind") == "not_found")
        check("empty and malformed queries are refused",
              explorer.search(results, "").get("code") == "empty"
              and explorer.search(results, "hello").get("code") == "bad_format")
        check("a malformed dft1 address is refused by checksum",
              explorer.search(results, "dft1notanaddress")
              .get("code") == "bad_address")

        print("--- recent blocks")
        rec = explorer.recent(results, limit=2)
        rec_blocks = rec.get("blocks") or []
        check("recent returns the newest blocks first",
              rec.get("ok") is True and rec.get("kind") == "recent"
              and [b.get("seq") for b in rec_blocks] == [4, 3],
              [b.get("seq") for b in rec_blocks])
        b0 = rec_blocks[0] if rec_blocks else {}
        check("recent rows carry the explorer table fields",
              all(k in b0 for k in ("system", "seq", "block_id",
                                    "created_at", "n_atoms", "tx_count")),
              sorted(b0))
        check("recent limit is clamped to the available blocks",
              len((explorer.recent(results, limit=50).get("blocks") or [])) == 4)

        print("--- CLI output is one JSON object")
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = explorer.main(["search", "--results-root", results,
                                "--query", txid0])
        import json
        parsed = json.loads(buf.getvalue())
        check("the CLI prints JSON and returns 0 on success",
              rc == 0 and parsed.get("txid") == txid0, (rc, buf.getvalue()[:120]))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = explorer.main(["recent", "--results-root", results,
                                "--limit", "2"])
        parsed = json.loads(buf.getvalue())
        check("the CLI recent action prints the newest blocks",
              rc == 0 and parsed.get("kind") == "recent"
              and [b.get("seq") for b in parsed.get("blocks") or []] == [4, 3],
              (rc, buf.getvalue()[:120]))

        print("--- chain selection and the fresh wallet view")
        ch = explorer.chains(results)
        heights = {c["name"]: c["height"] for c in ch.get("chains") or []}
        check("chains lists the available chains with heights",
              ch.get("ok") is True and ch.get("kind") == "chains"
              and heights.get("Cu") == 4 and ch.get("element") == "Cu",
              (ch.get("element"), heights))
        only_cu = explorer.recent(results, limit=10, system="Cu")
        check("recent of one chain shows only that chain",
              only_cu.get("ok") is True
              and all(b.get("system") == "Cu"
                      for b in only_cu.get("blocks") or [])
              and [b.get("seq") for b in only_cu.get("blocks") or []] == [4, 3, 2, 1],
              [b.get("seq") for b in only_cu.get("blocks") or []])
        check("search is limited to the selected chain",
              explorer.search(results, txid0, system="Cu").get("ok") is True
              and explorer.search(results, txid0, system="Fe")
              .get("kind") == "not_found")
        check("an invalid chain name is refused",
              explorer.recent(results, system="../Cu").get("code") == "bad_system"
              and explorer.search(results, "1", system="Cu/../Fe")
              .get("code") == "bad_system")

        # The wallet keeps its own synced view (results/.wallet/chain/<sys>):
        # a stopped local master must not freeze the Explorer at 528 when the
        # view already has more blocks.
        view_root = os.path.join(results, ".wallet", "chain")
        os.makedirs(view_root, exist_ok=True)
        view = os.path.join(view_root, "Cu")
        shutil.copytree(el, view)
        v301.append_block(view, worker=worker, assembler=assembler, n=3,
                          nonce=14)
        fresh = explorer.recent(results, limit=1, system="Cu")
        check("the fresh wallet view wins over the stale local chain",
              [b.get("seq") for b in fresh.get("blocks") or []] == [5]
              and fresh.get("blocks", [{}])[0].get("system") == "Cu",
              [b.get("seq") for b in fresh.get("blocks") or []])
        check("chains reports the view height",
              {c["name"]: c["height"] for c in explorer.chains(results)
               .get("chains") or []}.get("Cu") == 5)
        check("search finds a block that exists only in the view",
              explorer.search(results, "5", system="Cu")
              .get("block", {}).get("seq") == 5)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = explorer.main(["chains", "--results-root", results])
        parsed = json.loads(buf.getvalue())
        check("the CLI chains action prints the chain list",
              rc == 0 and parsed.get("kind") == "chains"
              and any(c.get("name") == "Cu" and c.get("height") == 5
                      for c in parsed.get("chains") or []),
              (rc, buf.getvalue()[:120]))

        print("--- explorer refreshes its view from masters on its own")
        remote = os.path.join(tmp, "remote_Cu")
        shutil.copytree(view, remote)
        v301.append_block(remote, worker=worker, assembler=assembler,
                          n=3, nonce=15)
        v301.append_block(remote, worker=worker, assembler=assembler,
                          n=3, nonce=16)
        remote_paths = {int(b["seq"]): b["path"]
                        for b in chain.list_blocks(remote)}
        remote_fork = chain.forkid(remote)
        master = "http://master:8000"

        class _Resp:
            def __init__(self, code, body=b"", payload=None):
                self.status_code = code
                self.content = body
                self._payload = payload

            def json(self):
                return self._payload

        def fake_get(url, timeout=None):
            u = str(url)
            if u.endswith("/chain/height"):
                return _Resp(200, payload={
                    "element": "Cu", "height": 7, "forkid": remote_fork})
            m = re.search(r"/chain/header/(\d+)$", u)
            if m:
                seq = int(m.group(1))
                path = remote_paths.get(seq)
                if path and os.path.exists(path):
                    header, _d, _t, _n = chain.read_block(path)
                    return _Resp(200, payload={
                        "header": header,
                        "block_id": str(header.get("block_id") or "")})
                return _Resp(404)
            m = re.search(r"/chain/block/(\d+)$", u)
            if m:
                path = remote_paths.get(int(m.group(1)))
                if path and os.path.exists(path):
                    with open(path, "rb") as f:
                        return _Resp(200, body=f.read())
                return _Resp(404)
            return _Resp(404)

        def drop_view_tail():
            for seq in (6, 7):
                for name in os.listdir(os.path.join(view, "blocks")):
                    if name.startswith(f"{seq:06d}_"):
                        os.remove(os.path.join(view, "blocks", name))

        saved_get = requests.get
        requests.get = fake_get
        try:
            ch2 = explorer.chains(results, masters=[master])
            h2 = {c["name"]: c["height"]
                  for c in ch2.get("chains") or []}
            check("chains refreshes the wallet view from the masters",
                  h2.get("Cu") == 7, (h2, ch2))
            check("the refreshed view contains the fetched blocks",
                  len(os.listdir(os.path.join(view, "blocks"))) == 7)
            drop_view_tail()
            found7 = explorer.search(results, "7", system="Cu",
                                     masters=[master])
            check("search refreshes the view from masters too",
                  found7.get("ok") is True
                  and found7.get("block", {}).get("seq") == 7,
                  (found7, len(os.listdir(os.path.join(view, "blocks")))))
            drop_view_tail()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = explorer.main(["chains", "--results-root", results,
                                    "--master", master])
            parsed = json.loads(buf.getvalue())
            check("the CLI chains --master refreshes and reports height 7",
                  rc == 0 and any(c.get("name") == "Cu"
                                  and c.get("height") == 7
                                  for c in parsed.get("chains") or []),
                  (rc, buf.getvalue()[:160]))
            drop_view_tail()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = explorer.main(["sync", "--results-root", results,
                                    "--master", master])
            parsed = json.loads(buf.getvalue())
            check("the CLI sync --master refreshes the view before indexing",
                  rc == 0 and parsed.get("ok") is True
                  and len(os.listdir(os.path.join(view, "blocks"))) == 7,
                  (rc, buf.getvalue()[:160],
                   len(os.listdir(os.path.join(view, "blocks")))))
            # The background refresh reports height, download percent and
            # leaves the SQLite index at the new height (the UI flow).
            drop_view_tail()
            events = []
            refreshed = explorer.refresh(
                results, "Cu", [master],
                progress=lambda ev: events.append(dict(ev)))
            phases = [e.get("phase") for e in events]
            downloads = [e for e in events
                         if e.get("phase") == "download"]
            check("refresh reports height, download percent and done",
                  refreshed.get("ok") is True
                  and refreshed.get("target") == 7
                  and "height" in phases
                  and any(e.get("percent") == 50 for e in downloads)
                  and downloads
                  and downloads[-1].get("percent") == 100
                  and "index" in phases and phases[-1] == "done",
                  (refreshed,
                   [(e.get("phase"), e.get("percent"))
                    for e in events]))
            found_after = explorer.search(results, "7", system="Cu")
            check("refresh leaves the index at the new height",
                  found_after.get("ok") is True
                  and found_after.get("block", {}).get("seq") == 7,
                  found_after)
            drop_view_tail()
            out_path = os.path.join(tmp, "progress.json")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = explorer.main([
                    "refresh", "--results-root", results,
                    "--element", "Cu", "--master", master,
                    "--progress", out_path])
            parsed = json.loads(buf.getvalue())
            with open(out_path, encoding="utf-8") as f:
                final_progress = json.load(f)
            check("the CLI refresh writes the final 100% progress",
                  rc == 0 and parsed.get("kind") == "refresh"
                  and final_progress.get("phase") == "done"
                  and final_progress.get("percent") == 100,
                  (rc, parsed, final_progress))
        finally:
            requests.get = saved_get
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} ({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
