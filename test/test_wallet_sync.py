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

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), os.path.join(ROOT, "test")]

from dftnet import chain  # noqa: E402
from dftnet.chain import schedule as chain_schedule  # noqa: E402
from dftnet.protocol import consensus  # noqa: E402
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


def make_chain(dir_path, blocks=3):
    """A real chain of `blocks` blocks with stored blobs (no CP2K)."""
    os.makedirs(dir_path, exist_ok=True)
    address = ("dft1qf07kl36v5kngrlqt7wdx0uemj93zyseygandtuvvqwuv3s0qmv"
               "3x8jv0v8")
    paths = {}
    prev = chain.ZERO_HASH
    for seq in range(1, blocks + 1):
        wfn = os.path.join(dir_path, f"s{seq}.wfn")
        with open(wfn, "wb") as f:
            f.write(b"x" * (1200 + seq))
        sha, rel = chain.store_blob(dir_path, wfn)
        cb = chain.make_coinbase(seq, address, chain.COINBASE_VALUE)
        # the same dimension the chain itself picks for this height
        want_n = chain_schedule.expected_n_at(dir_path, seq - 1, 1)
        header = {"prev_id": prev, "nonce": seq, "n_atoms": 2,
                  "dim": consensus.dim_for_height(seq - 1, 2.56, 1,
                                                  n_atoms=want_n),
                  "atom_diameter": 2.56, "system": "Cu",
                  "composition": {"Cu": 1}}
        path = chain.write_block(
            dir_path, "Cu", 2, sha, rel, [cb],
            cp2k_version="test", cp2k_build="",
            cp2k_params=dict(consensus.CP2K_PROFILE),
            dft={"energy_ev": -1.0 - seq,
                 "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                 "geometry": chain.expected_geometry(header).tolist(),
                 "species": ["Cu", "Cu"]},
            nonce=seq, atom_diameter=2.56, composition={"Cu": 1})
        paths[seq] = path
        prev = chain.read_header(path).get("block_id") or chain.ZERO_HASH
    return paths


def fake_get_factory(block_paths, height, element="Cu", forkid=None):
    """A requests.get that serves one chain and nothing else."""
    def fake_get(url, timeout=None):
        if str(url).endswith("/chain/height"):
            if height is None:          # a master that does not answer
                return Resp(404)
            return Resp(200, payload={"element": element, "height": height,
                                      "forkid": forkid})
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

        saved = sync.requests.get
        sync.requests.get = fake_get_factory(paths, 3, forkid=fork)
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

            print("--- 3. no master: the cached view stays, no view = fallback")
            sync.requests.get = fake_get_factory({}, None)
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
        finally:
            sync.requests.get = saved

    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
