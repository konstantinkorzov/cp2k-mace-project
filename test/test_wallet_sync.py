#!/usr/bin/env python3
"""The wallet keeps its OWN chain view, fed by any reachable master.

Balances and transfers used to read `results/<system>` - the local master's
chain copy. With that master stopped the chain froze: payments after the last
sync were invisible and a transfer could be built on an already spent output.
`wallet.sync.ensure_view` keeps `results/.wallet/chain/<system>`: the local
blocks are hardlinked in (no copy), the missing tail comes from a master's
public `/chain/block/{seq}`. Covered here:
  * an empty view is filled from the master and has the same identity;
  * a local chain is seeded by hardlink, only the tail is fetched;
  * the second call fetches nothing;
  * no master and no view = fall back (ok=False), a cached view still works.

No network: the master is a fake requests.get.
Run: python3 test/test_wallet_sync.py
"""

import os
import re
import sys
import tempfile

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), os.path.join(ROOT, "test")]

import _v301_chain as v301  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.wallet import sync  # noqa: E402

TOTAL = 0
FAILED = 0


def check(name, cond, detail=""):
    """One assertion with a readable line."""
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


class Resp:
    """A tiny requests.Response for the fake master."""

    def __init__(self, code, body=b"", payload=None):
        self.status_code = code
        self.content = body
        self._payload = payload

    def json(self):
        return self._payload


def make_chain(dir_path, blocks=3, salt=0):
    """A real chain of `blocks` blocks (genesis + template blocks, no CP2K)."""
    os.makedirs(dir_path, exist_ok=True)
    address = ("dft1qf07kl36v5kngrlqt7wdx0uemj93zyseygandtuvvqwuv3s0qmv"
               "3x8jv0v8")
    v301.write_genesis(dir_path, name="Cu")
    paths = {1: chain.list_blocks(dir_path)[0]["path"]}
    for seq in range(2, blocks + 1):
        v301.append_block(dir_path, worker=address, assembler=address, n=2,
                          dim=3, nonce=seq + salt * 100,
                          energy=-1.0 - seq - salt)
        paths[seq] = chain.list_blocks(dir_path)[-1]["path"]
    return paths


def fake_get_factory(block_paths, height, element="Cu", forkid=None):
    """A requests.get that serves one chain and nothing else."""
    def fake_get(url, timeout=None):
        if str(url).endswith("/chain/height"):
            if height is None:          # a master that does not answer
                return Resp(404)
            return Resp(200, payload={"element": element, "height": height,
                                      "forkid": forkid})
        m = re.search(r"/chain/header/(\d+)$", str(url))
        if m:
            seq = int(m.group(1))
            path = block_paths.get(seq)
            if path and os.path.exists(path):
                header, _d, _t, _n = chain.read_block(path)
                return Resp(200, payload={
                    "header": header,
                    "block_id": str(header.get("block_id") or "")})
        m = re.search(r"/chain/block/(\d+)$", str(url))
        if m:
            seq = int(m.group(1))
            path = block_paths.get(seq)
            if path and os.path.exists(path):
                with open(path, "rb") as f:
                    return Resp(200, body=f.read())
        return Resp(404)
    return fake_get


def main():
    """Run the checks; the exit code is the verdict."""
    with tempfile.TemporaryDirectory() as tmp:
        remote = os.path.join(tmp, "remote")
        paths = make_chain(remote, 3)
        fork = chain.forkid(remote)
        master = "http://master:8000"

        saved = requests.get
        requests.get = fake_get_factory(paths, 3, forkid=fork)
        try:
            print("--- 1. an empty view is filled from the master")
            root = os.path.join(tmp, "results")
            report = sync.ensure_view(root, "Cu", [master])
            check("the view is ok", report.get("ok") is True, report)
            check("the height is the master's", report.get("height") == 3,
                  report.get("height"))
            check("three blocks were fetched", report.get("fetched") == 3,
                  report.get("fetched"))
            view = sync.view_dir(root, "Cu")
            check("the view has the same identity",
                  chain.forkid(view) == fork, chain.forkid(view))
            check("the view has three blocks", len(chain.list_blocks(view)) == 3,
                  len(chain.list_blocks(view)))
            check("the files are named like the chain's",
                  os.path.exists(os.path.join(view, "blocks",
                                              "000003_Cu_2.zip")))

            again = sync.ensure_view(root, "Cu", [master])
            check("the second call fetches nothing",
                  again.get("fetched") == 0, again.get("fetched"))

            print("--- 2. a local chain is seeded by hardlink, tail fetched")
            local = os.path.join(tmp, "local")
            os.makedirs(os.path.join(local, "blocks"))
            for seq in (1, 2):
                dst = os.path.join(local, "blocks",
                                   os.path.basename(paths[seq]))
                os.link(paths[seq], dst)
            root2 = os.path.join(tmp, "results2")
            report2 = sync.ensure_view(root2, "Cu", [master], local_dir=local)
            view2 = sync.view_dir(root2, "Cu")
            check("the local blocks are linked, not copied",
                  report2.get("linked") == 2, report2.get("linked"))
            check("only the tail is fetched", report2.get("fetched") == 1,
                  report2.get("fetched"))
            st_local = os.stat(os.path.join(local, "blocks",
                                            "000001_Cu_2.zip"))
            st_view = os.stat(os.path.join(view2, "blocks",
                                           "000001_Cu_2.zip"))
            check("a hardlink shares the inode (no data copy)",
                  st_local.st_ino == st_view.st_ino, (st_local.st_ino,
                                                     st_view.st_ino))
            check("the view is complete", report2.get("height") == 3,
                  report2.get("height"))

            print("--- 2b. a stale longer fork in the view is rebuilt from the master")
            fork_paths = make_chain(os.path.join(tmp, "fork"), 5, salt=1)
            root3 = os.path.join(tmp, "results_stale")
            stale_view = sync.view_dir(root3, "Cu")
            os.makedirs(os.path.join(stale_view, "blocks"), exist_ok=True)
            for seq, path in fork_paths.items():
                dst = os.path.join(stale_view, "blocks",
                                   os.path.basename(path))
                with open(path, "rb") as src, open(dst, "wb") as out:
                    out.write(src.read())
            # A duplicate file from an old local seed must not survive either.
            for seq, path in make_chain(os.path.join(tmp, "local_fork"),
                                        5, salt=2).items():
                if seq == 2:
                    dst = os.path.join(stale_view, "blocks",
                                       "000002_Cu_4.zip")
                    with open(path, "rb") as src, open(dst, "wb") as out:
                        out.write(src.read())
            rebuilt = sync.ensure_view(
                root3, "Cu", [master],
                local_dir=os.path.join(tmp, "local_fork"))
            check("the stale fork view is rebuilt to the master's height",
                  rebuilt.get("ok") is True
                  and rebuilt.get("height") == 3, rebuilt)
            vblocks = chain.list_blocks(stale_view)
            check("the view has no duplicate heights",
                  len(vblocks) == 3
                  and [b["seq"] for b in vblocks] == [1, 2, 3],
                  [b["seq"] for b in vblocks])
            check("the rebuilt view carries the master's blocks",
                  all(vblocks[s - 1]["block_id"]
                      == chain.list_blocks(remote)[s - 1]["block_id"]
                      for s in (1, 2, 3)),
                  [b["block_id"][:8] for b in vblocks])
            check("the fork local chain was not seeded into the view",
                  rebuilt.get("linked") == 0, rebuilt.get("linked"))

            print("--- 3. no master: the cached view stays, no view = fallback")
            requests.get = fake_get_factory({}, None)
            cached = sync.ensure_view(root, "Cu", [master])
            check("a cached view is used without a master",
                  cached.get("ok") is True and cached.get("height") == 3, cached)
            empty = sync.ensure_view(os.path.join(tmp, "results3"), "Cu",
                                     [master])
            check("no master and no chain means the local fallback",
                  empty.get("ok") is False, empty)
            other = sync.ensure_view(os.path.join(tmp, "results4"), "Cu",
                                     [master], )
            check("an unanswered master is not an error to crash on",
                  other.get("ok") is False and other.get("reason"), other)

            print("--- 4. a lagging view catches up in parallel, in order ---")
            import threading
            import time
            remote2 = os.path.join(tmp, "remote2")
            paths2 = make_chain(remote2, 10)
            fork2 = chain.forkid(remote2)
            base_fake = fake_get_factory(paths2, 10, forkid=fork2)
            lock = threading.Lock()
            inflight = {"now": 0, "max": 0}

            def slow_get(url, timeout=None):
                if re.search(r"/chain/block/\d+$", str(url)):
                    with lock:
                        inflight["now"] += 1
                        inflight["max"] = max(inflight["max"], inflight["now"])
                    time.sleep(0.05)
                    with lock:
                        inflight["now"] -= 1
                return base_fake(url, timeout)

            requests.get = slow_get
            root5 = os.path.join(tmp, "results5")
            report5 = sync.ensure_view(root5, "Cu", ["http://master2:8000"])
            check("the missing tail is fetched in one parallel batch",
                  report5.get("ok") is True and report5.get("fetched") == 10
                  and inflight["max"] > 1,
                  (report5, inflight))
            view5 = sync.view_dir(root5, "Cu")
            got5 = chain.list_blocks(view5)
            check("the parallel batch is written in sequence with its links",
                  len(got5) == 10
                  and [int(b["seq"]) for b in got5] == list(range(1, 11))
                  and chain.forkid(view5) == fork2,
                  [b["seq"] for b in got5])
            check("the view matches the master's block ids",
                  all(got5[i]["block_id"]
                      == chain.list_blocks(remote2)[i]["block_id"]
                      for i in range(10)),
                  [b["block_id"][:8] for b in got5][:3])
        finally:
            requests.get = saved

    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
