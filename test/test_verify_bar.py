#!/usr/bin/env python3
"""The chain-verification strip of the panel: where the checked blocks are.

`verify_bar` turns blocks + one flag per block into a torrent-like strip: the
chain is cut into cells in order and each cell holds the share of verified
blocks in its slice. Covered here:
  * the slicing (sizes differ by one, contiguous, capped, total preserved);
  * the percentage and the counters;
  * the ORDER - a verified tip fills the last cell, a middle block a middle
    cell, an unchecked stretch stays empty;
  * stale records after a reorg (a verified block_id that is not the current
    one) never count;
  * GET /admin/verified: the payload, the cells cap and a master without a
    dft_status file (an old chain was accepted with CP2K).

Run: python3 test/test_verify_bar.py
"""

import json
import os
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master import verify_bar  # noqa: E402
from dftnet.master.dft_status import DftStatus  # noqa: E402
from dftnet.master.http import admin_routes  # noqa: E402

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


def blocks(n, tag="b"):
    return [{"seq": i, "block_id": f"{tag}{i:04d}"} for i in range(1, n + 1)]


def contiguous(edges):
    return all(b >= a and (i == 0 or a == edges[i - 1][1] + 1)
               for i, (a, b) in enumerate(edges))


def main():
    print("--- 1. the slicing ---")
    check("no chain - no cells", verify_bar.bins(0) == [], verify_bar.bins(0))
    check("one block - one cell", verify_bar.bins(1) == [(1, 1)])
    edges = verify_bar.bins(106, 160)
    check("106 blocks with 160 cells = one cell per block",
          len(edges) == 106 and edges[0] == (1, 1)
          and edges[-1] == (106, 106), edges[:3])
    edges = verify_bar.bins(100, 10)
    check("100 blocks with 10 cells = 10 per cell",
          edges == [(1, 10), (11, 20), (21, 30), (31, 40), (41, 50),
                    (51, 60), (61, 70), (71, 80), (81, 90), (91, 100)], edges)
    edges = verify_bar.bins(103, 10)
    sizes = [b - a + 1 for a, b in edges]
    check("the remainder goes to the first cells, sizes differ by one",
          sizes == [11, 11, 11, 10, 10, 10, 10, 10, 10, 10], sizes)
    check("the slicing is contiguous", contiguous(edges), edges)
    for total, cells in ((1, 1), (7, 400), (999, 160), (100000, 160)):
        edges = verify_bar.bins(total, cells)
        check(f"{total} blocks / {cells} cells cover every block",
              sum(b - a + 1 for a, b in edges) == total
              and edges[0][0] == 1 and edges[-1][1] == total, edges[-3:])
    check("a huge resolution is capped",
          len(verify_bar.bins(100000, 10 ** 6)) == verify_bar.MAX_CELLS)
    check("zero cells still shows one", len(verify_bar.bins(5, 0)) == 1)

    print("--- 2. the percentage and the counters ---")
    out = verify_bar.bar(blocks(10), [True] * 10, cells=10)
    check("a fully checked chain is 100%", out["percent"] == 100.0, out)
    check("every cell is full", all(c["done"] == c["count"]
                                    for c in out["cells"]), out["cells"])
    out = verify_bar.bar(blocks(10), [False] * 10, cells=10)
    check("an unchecked chain is 0%", out["percent"] == 0.0, out)
    check("nothing is counted", out["verified"] == 0 and out["unverified"] == 10,
          out)
    out = verify_bar.bar(blocks(3), [True, False, False], cells=3)
    check("one of three is 33.3%", out["percent"] == 33.3, out["percent"])
    out = verify_bar.bar([], [], cells=10)
    check("an empty chain is safe",
          out["total"] == 0 and out["percent"] == 0.0 and out["cells"] == [],
          out)

    print("--- 3. the order: the tip is the rightmost cell ---")
    flags = [False] * 10
    flags[-1] = True
    out = verify_bar.bar(blocks(10), flags, cells=10)
    check("a verified tip fills the last cell",
          out["cells"][-1]["done"] == 1 and out["cells"][0]["done"] == 0,
          [c["done"] for c in out["cells"]])
    flags = [False] * 10
    flags[4] = True
    out = verify_bar.bar(blocks(10), flags, cells=10)
    check("a verified block in the middle fills a middle cell",
          out["cells"][4]["done"] == 1
          and sum(c["done"] for c in out["cells"]) == 1,
          [c["done"] for c in out["cells"]])
    flags = [True] * 3 + [False] * 7
    out = verify_bar.bar(blocks(10), flags, cells=2)
    check("a slice is filled by its share",
          [(c["done"], c["count"]) for c in out["cells"]] == [(3, 5), (0, 5)],
          out["cells"])
    out = verify_bar.bar(blocks(10), [True] * 7 + [False] * 3, cells=2)
    check("a partially checked slice keeps its ratio",
          [(c["done"], c["count"]) for c in out["cells"]] == [(5, 5), (2, 5)],
          out["cells"])

    print("--- 4. the strip is drawn by seq, not by list position ---")
    # Blocks 97..106 of a 106-block chain: the numbers, not the index, decide
    # which cell is filled - the same rule that puts the tip in the last cell.
    tail = [{"seq": s, "block_id": f"t{s:04d}"} for s in range(97, 107)]
    out = verify_bar.bar(tail, [False] * 9 + [True], cells=10)
    check("seq 106 is the last cell of 1..106", out["height"] == 106, out)
    check("only the last cell is filled",
          out["cells"][-1]["done"] == 1
          and sum(c["done"] for c in out["cells"]) == 1, out["cells"])
    out = verify_bar.bar(blocks(5), [True, True], cells=5)
    check("a short flag list never over-reports",
          out["verified"] == 2 and out["total"] == 5, out)

    print("--- 5. stale records after a reorg do not count ---")
    with tempfile.TemporaryDirectory() as d:
        status = DftStatus(d)
        check("an old chain with no status file is fully checked",
              status.flags(blocks(3)) == [True, True, True])
        with open(os.path.join(d, "dft_status.json"), "w", encoding="utf-8") as f:
            json.dump({"version": 1, "blocks": {
                "1": {"block_id": "b0001", "verified": True},
                "2": {"block_id": "OLD000", "verified": True},
                "3": {"block_id": "b0003", "verified": False},
            }}, f)
        status = DftStatus(d)
        check("a verified block_id counts", status.flags(blocks(3))[0] is True)
        check("a replaced block_id does not",
              status.flags(blocks(3))[1] is False)
        check("an explicit refusal does not",
              status.flags(blocks(3))[2] is False)
        out = verify_bar.bar(blocks(3), status.flags(blocks(3)), cells=3)
        check("the strip shows 1 of 3", out["verified"] == 1
              and out["percent"] == 33.3, out)
        check("genesis is verified by the rule, not by a record",
              status.flags(blocks(3))[0] is True)

    print("--- 6. GET /admin/verified ---")
    with tempfile.TemporaryDirectory() as d:
        blocks10 = blocks(10)
        ctx = types.SimpleNamespace(
            cfg={"output_dir": d, "element": "Cu", "dft_status": None},
            chain=types.SimpleNamespace(list_blocks=lambda _d: blocks10),
            check_admin=lambda token=None: None)
        old = admin_routes._CTX
        admin_routes._CTX = ctx
        try:
            out = admin_routes.admin_verified(cells=10)
            check("the payload names the element", out["element"] == "Cu", out)
            check("ten blocks, ten cells", len(out["cells"]) == 10, out["cells"])
            check("a master without a status file reports 100%",
                  out["percent"] == 100.0, out)
            check("cells=0 still draws a bar",
                  len(admin_routes.admin_verified(cells=0)["cells"]) == 1)
            check("a huge resolution is capped",
                  len(admin_routes.admin_verified(cells=10 ** 6)["cells"])
                  <= verify_bar.MAX_CELLS)
            with open(os.path.join(d, "dft_status.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"version": 1, "blocks": {}}, f)
            ctx.cfg["dft_status"] = DftStatus(d)
            out = admin_routes.admin_verified(cells=10)
            check("an empty status file leaves only genesis (a rule)",
                  out["verified"] == 1 and out["percent"] == 10.0, out)
        finally:
            admin_routes._CTX = old

    print(f"\nRESULT: {TOTAL - FAILED}/{TOTAL} PASS")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
