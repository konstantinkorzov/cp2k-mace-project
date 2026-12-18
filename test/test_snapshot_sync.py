#!/usr/bin/env python3
"""Startup UTXO snapshot sync: an accelerator, never a trust shortcut.

Offline: a small chain in a temp dir, a fake peer fetch, no CP2K, no HTTP.

Run: python3 test/test_snapshot_sync.py
"""

import copy
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

import _v301_chain as v301  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.master import snapshot_sync as snap_mod  # noqa: E402
from dftnet.master.dft_status import DftStatus  # noqa: E402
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


def build_chain(tmp, count=3):
    """Genesis + template blocks; the set is real, the physics is not needed."""
    addr = payable(0x22)
    v301.write_genesis(tmp, name="Cu")
    for seq in range(2, count + 1):
        v301.append_block(tmp, worker=addr, assembler=addr, n=2, dim=3,
                          nonce=seq, energy=-1.0 - seq)


def reset_index(tmp):
    """Drop the UTXO table (the files stay): the next view would replay."""
    chain.index.rebuild(tmp)
    return chain.index.utxo_applied_seq(tmp)


def verified_status(tmp, blocks, seqs=None):
    """A status file that marks the given heights (default: all) verified."""
    status = DftStatus(tmp)
    status.mark_many([(int(b["seq"]), str(b["block_id"]),
                       seqs is None or int(b["seq"]) in seqs, "test")
                      for b in blocks])
    return status


def main():
    tmp = tempfile.mkdtemp(prefix="snapshot_sync_")
    try:
        build_chain(tmp, 3)
        blocks = chain.list_blocks(tmp)
        status = verified_status(tmp, blocks)
        baseline = chain.utxo_set(tmp)
        snap2 = copy.deepcopy(chain.snapshot(tmp, 2))
        check("fixture: a snapshot of block 2 is served",
              snap2.get("ok") is True and snap2.get("seq") == 2, snap2)
        check("fixture: the full set is known", len(baseline) == 4,
              len(baseline))

        calls = []

        def fetch(peer, seq):
            calls.append((peer, seq))
            return copy.deepcopy(snap2)

        print("--- when the accelerator stays off ---")
        reset_index(tmp)
        out = snap_mod.maybe_apply(tmp, peers=["http://p"], status=status,
                                   fetch=fetch, min_blocks=10)
        check("a short chain takes the replay", out.get("applied") is False
              and "short" in str(out.get("reason")) and not calls, out)

        off = verified_status(tmp, blocks, seqs=set())
        out = snap_mod.maybe_apply(tmp, peers=["http://p"], status=off,
                                   fetch=fetch, min_blocks=2)
        check("no locally CP2K-verified block means no snapshot",
              out.get("applied") is False
              and "CP2K-verified" in str(out.get("reason")) and not calls, out)

        chain.utxo_set(tmp)                 # sync the index to the head
        check("fixture: the index is synced", chain.index.utxo_applied_seq(tmp)
              == 3)
        out = snap_mod.maybe_apply(tmp, peers=["http://p"], status=status,
                                   fetch=fetch, min_blocks=2)
        check("a synced index is left alone", out.get("applied") is False
              and "already synced" in str(out.get("reason")) and not calls, out)

        print("--- the verified anchor installs, the tail replays ---")
        reset_index(tmp)
        anchor_status = verified_status(tmp, blocks, seqs={1, 2})
        out = snap_mod.maybe_apply(tmp, peers=["http://master-b"],
                                   status=anchor_status, fetch=fetch,
                                   min_blocks=2)
        check("the snapshot of the verified block is installed",
              out.get("applied") is True and out.get("seq") == 2
              and out.get("peer") == "http://master-b", out)
        check("every leaf of the snapshot is written",
              out.get("count") == len(snap2["entries"]), out)
        check("the index stops at the anchor",
              chain.index.utxo_applied_seq(tmp) == 2)
        after = chain.utxo_set(tmp)
        check("the tail is replayed on top of the snapshot",
              set(after) == set(baseline), (len(after), len(baseline)))
        check("the replayed set matches the values",
              all(after[k]["value"] == baseline[k]["value"] for k in baseline))
        check("the index catches up to the head",
              chain.index.utxo_applied_seq(tmp) == 3)

        print("--- a wrong snapshot is refused, the replay stays ---")
        reset_index(tmp)

        def fetch_bad(peer, seq):
            calls.append((peer, seq))
            doc = copy.deepcopy(snap2)
            doc["entries"][0]["value"] += 1
            return doc

        out = snap_mod.maybe_apply(tmp, peers=["http://evil"], status=status,
                                   fetch=fetch_bad, min_blocks=2)
        check("a changed leaf is refused", out.get("applied") is False, out)
        check("nothing is installed from a wrong set",
              chain.index.utxo_applied_seq(tmp) < 2)

        def fetch_root(peer, seq):
            doc = copy.deepcopy(snap2)
            doc["utxo_root"] = "0" * 64
            return doc

        out = snap_mod.maybe_apply(tmp, peers=["http://evil"], status=status,
                                   fetch=fetch_root, min_blocks=2)
        check("a changed claimed root is refused", out.get("applied") is False,
              out)

        def fetch_down(peer, seq):
            raise ConnectionError("peer is down")

        out = snap_mod.maybe_apply(tmp, peers=["http://down"], status=status,
                                   fetch=fetch_down, min_blocks=2)
        check("an unreachable peer does not stop the node",
              out.get("applied") is False, out)

        print("--- a malformed snapshot is a verdict, one peer is not fatal ---")
        for field, value in (("addresses", 5), ("addresses", "x"),
                             ("value", None), ("height", "q"),
                             ("coinbase", 1)):
            doc = copy.deepcopy(snap2)
            doc["entries"][0][field] = value
            try:
                verdict = chain.verify_snapshot(
                    doc, expect_root=snap2["utxo_root"])
                good = verdict.get("ok") is False and bool(verdict.get("problems"))
                detail = verdict.get("problems", [])[:1]
            except Exception as e:  # noqa: BLE001
                good, detail = False, f"{type(e).__name__}: {e}"
            check(f"malformed {field}={value!r} is refused, not raised",
                  good, detail)

        reset_index(tmp)

        def fetch_first_bad(peer, seq):
            if peer == "http://bad":
                doc = copy.deepcopy(snap2)
                doc["entries"] = [{"key": "ab" * 32 + ":0", "addresses": 5}]
                return doc
            return copy.deepcopy(snap2)

        anchor2 = verified_status(tmp, blocks, seqs={1, 2})
        out = snap_mod.maybe_apply(tmp, peers=["http://bad", "http://good"],
                                   status=anchor2, fetch=fetch_first_bad,
                                   min_blocks=2)
        check("a malformed snapshot from one peer does not stop the next",
              out.get("applied") is True and out.get("peer") == "http://good",
              out)

        print("--- the config switch and the startup entry point ---")
        out = snap_mod.try_at_startup({"output_dir": tmp, "peers": [],
                                       "dft_status": status,
                                       "auto_snapshot": False})
        check("auto_snapshot: false takes the replay",
              out.get("applied") is False
              and "off" in str(out.get("reason")), out)
        reset_index(tmp)
        out = snap_mod.try_at_startup({"output_dir": tmp, "peers": [],
                                       "dft_status": status,
                                       "auto_snapshot": True})
        check("try_at_startup never raises without peers",
              out.get("applied") is False, out)
        out = snap_mod.try_at_startup({"output_dir": "/nonexistent/x",
                                       "peers": ["http://p"],
                                       "dft_status": status})
        check("a broken directory is reported, not raised",
              isinstance(out, dict) and out.get("applied") is False, out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {TOTAL - FAILED}/{TOTAL} passed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
