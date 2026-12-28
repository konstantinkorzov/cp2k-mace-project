#!/usr/bin/env python3
"""Local money finality: coins are final only when THIS node verified them.

Not consensus: the UTXO set is the same everywhere. The local wallet policy
(`dft_finality` in src/wallet.json: block / warn / off) uses the node's own
`dft_status.json` and treats a UTXO as final only when its creating block and
the ancestry up to it are CP2K-verified locally (contiguous verified prefix).

Covered:
  * `verified_prefix`: genesis by rule; a gap stops the prefix even when a
    later block is verified; a record for another block_id does not count;
    a missing status file leaves only genesis final;
  * `balances_final`: awaiting_dft is split out; `enforce=False` (warn) keeps
    it available; unconfirmed stays pending;
  * `available_utxos(max_utxo_height=...)` filters coins above the final height;
  * web.collect reports dft_finality + warning; web.send refuses coins above
    the locally verified height under policy block.

No CP2K, no network. Run: python3 test/test_local_finality.py
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), os.path.join(ROOT, "test")]

import _v301_chain as v301  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.chain import finality, queries  # noqa: E402
from dftnet.wallet import settings as wallet_settings  # noqa: E402
from dftnet.wallet import store as wallet_store  # noqa: E402
from dftnet.wallet import web as webwallet  # noqa: E402

TOTAL = 0
FAILED = 0
PASSWORD = "correct-horse-battery-staple"


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def blocks_of(ids):
    return [{"seq": seq, "block_id": bid} for seq, bid in enumerate(ids, 1)]


def main():
    print("--- 1. contiguous verified prefix ---")
    blocks = blocks_of(["b1", "b2", "b3", "b4", "b5"])
    status = {
        "1": {"block_id": "b1", "verified": True},
        "2": {"block_id": "b2", "verified": True},
        "3": {"block_id": "b3", "verified": False},
        "4": {"block_id": "b4", "verified": True},
        "5": {"block_id": "b5", "verified": True},
    }
    check("a gap stops the prefix (verified block 4 does not jump over 3)",
          finality.verified_prefix(blocks, status) == 2,
          finality.verified_prefix(blocks, status))
    check("genesis is verified by the rule even without a record",
          finality.verified_prefix(blocks, {}) == 1)
    # A-4: wallet finality follows the local verified decision, including
    # explicit local trust decisions (checkpoint prefix / trusted master).
    trusted_status = {
        "1": {"block_id": "b1", "verified": True, "source": "checkpoint"},
        "2": {"block_id": "b2", "verified": True, "source": "trusted:10.0.0.5"},
        "3": {"block_id": "b3", "verified": True, "source": "checkpoint"},
    }
    check("checkpoint/trusted records count as local finality",
          finality.verified_prefix(blocks, trusted_status) == 3,
          finality.verified_prefix(blocks, trusted_status))
    check("no status file leaves only genesis final",
          finality.verified_prefix(blocks, None) == 1)
    wrong = {
        "1": {"block_id": "b1", "verified": True},
        "2": {"block_id": "OTHER", "verified": True},
    }
    check("a record for another block_id does not verify the block",
          finality.verified_prefix(blocks, wrong) == 1)
    full = {str(s): {"block_id": f"b{s}", "verified": True}
            for s in range(1, 6)}
    check("a fully verified chain reaches the head",
          finality.verified_prefix(blocks, full) == 5)

    print("--- 2. balances split by DFT finality ---")
    addr = "dft1testaddress"
    saved = (finality.utxo_set, finality.next_seq, wallet_settings.load_wallet_config)
    try:
        finality.utxo_set = lambda _d: {
            ("a" * 64, 0): {"value": 100, "address": addr, "height": 2,
                            "coinbase": False},
            ("b" * 64, 0): {"value": 30, "address": addr, "height": 3,
                            "coinbase": False},
            ("c" * 64, 0): {"value": 7, "address": addr, "height": 4,
                            "coinbase": False},
        }
        finality.next_seq = lambda _d: 5
        block = finality.balances_final("x", "x", {addr}, confirmations=0,
                                        final_height=2, enforce=True)[addr]
        check("block: final coin is available, above final is awaiting_dft",
              block["available"] == 100 and block["awaiting_dft"] == 37
              and block["pending"] == 0 and block["total"] == 137, block)
        warn = finality.balances_final("x", "x", {addr}, confirmations=0,
                                       final_height=2, enforce=False)[addr]
        check("warn: awaiting_dft stays available but is still reported",
              warn["available"] == 137 and warn["awaiting_dft"] == 37
              and warn["total"] == 137, warn)
        # confirmations not met (need 10 confirmations at height 5)
        pend = finality.balances_final("x", "x", {addr}, confirmations=10,
                                       final_height=2, enforce=True)[addr]
        check("unconfirmed coins stay pending",
              pend["available"] == 0 and pend["pending"] == 137, pend)
    finally:
        finality.utxo_set, finality.next_seq, wallet_settings.load_wallet_config = saved

    print("--- 3. available_utxos respects max_utxo_height ---")
    saved_utxo = queries.utxo_set
    try:
        policy = {"type": "p2pkh", "address": addr}
        queries.utxo_set = lambda _d: {
            ("a" * 64, 0): {"value": 100, "height": 2, "coinbase": False,
                            "policy": policy},
            ("b" * 64, 0): {"value": 30, "height": 3, "coinbase": False,
                            "policy": policy},
        }
        got = queries.available_utxos("x", {addr}, confirmations=0, height=10)
        check("without the cap both outputs are available",
              len(got) == 2, got)
        got = queries.available_utxos("x", {addr}, confirmations=0, height=10,
                                      max_utxo_height=2)
        check("the cap hides coins above the locally final height",
              [u["height"] for u in got] == [2], got)
    finally:
        queries.utxo_set = saved_utxo

    print("--- 4. wallet web view reports local DFT finality ---")
    tmp = tempfile.mkdtemp(prefix="finality_wallet_")
    try:
        root = os.path.join(tmp, "results")
        os.makedirs(root, exist_ok=True)
        conn = wallet_store.open_db(os.path.join(root, "keys.db"))
        wallet = wallet_store.create_wallet(conn, "w1", PASSWORD)
        addr = wallet.latest_key()["address"]
        element_dir = os.path.join(root, "Cu")
        v301.write_genesis(element_dir, name="Cu")
        v301.append_block(element_dir, worker=addr, assembler=addr, n=2,
                          dim=3, nonce=1, energy=-1.0)
        info = webwallet.collect(root, "w1", PASSWORD, 1,
                                 masters=[], element="Cu")
        fin = info.get("dft_finality") or {}
        check("collect returns the finality report",
              fin.get("policy") == "block" and fin.get("status_file") is False
              and fin.get("final_height") == 1
              and fin.get("unverified_ahead") == 1, fin)
        check("collect warns that coins above final_height are unverified",
              any(w.get("what") == "dft_finality"
                  for w in info.get("warnings") or []),
              info.get("warnings"))
        # The master's own dft_status verifies block 2: finality reaches head.
        from dftnet.master.dft_status import DftStatus
        status = DftStatus(element_dir)
        status.mark(1, chain.list_blocks(element_dir)[0]["block_id"], True)
        status.mark(2, chain.list_blocks(element_dir)[1]["block_id"], True)
        info2 = webwallet.collect(root, "w1", PASSWORD, 1,
                                  masters=[], element="Cu")
        fin2 = info2.get("dft_finality") or {}
        check("a locally verified chain has no unverified tail",
              fin2.get("status_file") is True
              and fin2.get("final_height") == 2
              and fin2.get("unverified_ahead") == 0, fin2)
        check("the warning disappears when the prefix is verified",
              not any(w.get("what") == "dft_finality"
                      for w in info2.get("warnings") or []),
              info2.get("warnings"))
        # send under policy block: no final coin is available (block 2 is a
        # coinbase and not mature), and the refusal names the DFT gate.
        sent = webwallet.send(root, "w1", PASSWORD, addr, 1, 0, [], 0,
                              element="Cu")
        check("send refuses when no locally final coin is spendable",
              sent.get("ok") is False
              and "awaiting local CP2K verification" in str(sent.get("error")),
              sent)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("--- 5. policy setting validation ---")
    check("unknown policy falls back to block",
          wallet_settings.dft_finality({"dft_finality": "yolo"}) == "block")
    check("warn and off are accepted",
          wallet_settings.dft_finality({"dft_finality": "warn"}) == "warn"
          and wallet_settings.dft_finality({"dft_finality": "off"}) == "off")

    print(f"\nRESULT: {TOTAL - FAILED}/{TOTAL} PASS")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
