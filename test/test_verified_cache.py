#!/usr/bin/env python3
"""Verified-work cache: a block verified once is not re-run after a reorg.

Offline: a small v30.1 chain and a stub peer_run. Run:
    python3 test/test_verified_cache.py
"""

import contextlib
import os
import shutil
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT, os.path.join(ROOT, "test")]

import _v301_chain as v301  # noqa: E402
from dftnet import chain  # noqa: E402
from dftnet.master import blobs as blobs_mod  # noqa: E402
from dftnet.master import blocks as block_assembly  # noqa: E402
from dftnet.master import peer_blocks, verified_cache, verify_policy  # noqa: E402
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


def main():
    tmp = tempfile.mkdtemp(prefix="verified_cache_")
    try:
        print("--- verifier fingerprint")
        cfg = {"element": "Cu", "composition": {"Cu": 1},
               "cp2k_build": "cp2k/test-build",
               "e_isolated_atom_by_element": {"Cu": -1306.0}}
        fp = verified_cache.fingerprint(cfg)
        check("the fingerprint is stable for the same config",
              fp == verified_cache.fingerprint(dict(cfg)))
        check("a CP2K build change changes the fingerprint",
              fp != verified_cache.fingerprint(
                  dict(cfg, cp2k_build="cp2k/other")))
        check("a tolerance change changes the fingerprint",
              fp != verified_cache.fingerprint(
                  cfg, tol_force_ev_ang=0.03)
              and fp != verified_cache.fingerprint(
                  cfg, tol_prop={"homo_lumo_gap_ev": (0.5, "eV")}))
        check("the rules version is part of the fingerprint",
              verify_policy.RULES_VERSION >= 1)

        print("--- cache store and persistence")
        el = os.path.join(tmp, "Cu")
        cache = verified_cache.VerifiedCache()
        bid = "a" * 64
        check("an unknown block is a miss", cache.hit(el, cfg, bid) is False)
        cache.remember(el, cfg, bid, source="peer")
        check("a remembered block is a hit", cache.hit(el, cfg, bid) is True)
        check("a cache file is written",
              os.path.isfile(os.path.join(el, verified_cache.CACHE_FILE)))
        other = verified_cache.VerifiedCache()
        check("a new process instance sees the persisted hit",
              other.hit(el, cfg, bid) is True)
        check("another block is still a miss",
              other.hit(el, cfg, "b" * 64) is False)
        check("a changed verifier fingerprint misses",
              other.hit(el, dict(cfg, cp2k_build="cp2k/other"), bid) is False)

        print("--- branch verification hook: no CP2K on the second pass")
        v301.write_genesis(el, name="Cu")
        worker = payable(0x22)
        assembler = payable(0x11)
        v301.append_block(el, worker=worker, assembler=assembler, n=3,
                          nonce=11)
        blocks = chain.list_blocks(el)
        b1_id = chain.read_header(blocks[0]["path"])["block_id"]
        b2_path = blocks[1]["path"]
        with open(b2_path, "rb") as f:
            b2_bytes = f.read()
        hdr, dft, _txs, _names = chain.read_block(b2_path)
        cfg2 = {"output_dir": el, "element": "Cu",
                "composition": {"Cu": 1}, "cp2k_build": "cp2k/test-build",
                "genesis_id": chain.forkid(el)}
        cache2 = verified_cache.VerifiedCache()
        status = DftStatus(el)
        bad = []
        calls = []

        def peer_run(_peer, seq, _coords, _raw, _run_cfg):
            calls.append(int(seq))
            return {"ok": True, "energy_ev": dft["energy_ev"],
                    "elapsed": 0.01}

        ctx = peer_blocks.PeerBlockContext(
            cfg=cfg2, chain_lock=threading.RLock(),
            bad_peer=lambda peer, why: bad.append((peer, why)),
            fetch_blob=lambda *a, **k: None,
            peer_run=peer_run,
            blobs=blobs_mod.Blobs(),
            verify_busy=RuntimeError,
            tol_prop=verify_policy.PEER_TOL_PROP,
            tol_force_ev_ang=verify_policy.PEER_TOL_FORCE_EV_ANG,
            dft_status=status, verified_cache=cache2)
        wiring = peer_blocks.PeerBlockWiring(
            cfg=cfg2, chain_lock=threading.RLock(),
            bad_peer=ctx.bad_peer, fetch_blob=ctx.fetch_blob,
            blobs=ctx.blobs, verify_busy=RuntimeError,
            tol_prop=ctx.tol_prop, tol_force_ev_ang=ctx.tol_force_ev_ang,
            slot=lambda: contextlib.nullcontext(),
            cp2k_run=lambda *a, **k: {"ok": True},
            budget_ok=None, budget_error=lambda *a: RuntimeError("budget"),
            timeout_sec=5, dft_status=status, verified_cache=cache2)
        check("the peer wiring passes the cache into its context",
              wiring.ctx().verified_cache is cache2)

        ok1, why1 = peer_blocks.accept_peer_block(
            "peer:1", 2, b1_id, b2_bytes, ctx=ctx, write=False)
        check("the first branch check runs CP2K once",
              ok1 and not why1 and calls == [2], (ok1, why1, calls))
        ok2, why2 = peer_blocks.accept_peer_block(
            "peer:1", 2, b1_id, b2_bytes, ctx=ctx, write=False)
        check("a repeated check of the same block reuses the cache",
              ok2 and not why2 and calls == [2], (ok2, why2, calls))
        check("the hit is bound to block_id and verifier fingerprint",
              cache2.hit(el, cfg2, hdr["block_id"]) is True
              and cache2.hit(el, dict(cfg2, cp2k_build="cp2k/other"),
                             hdr["block_id"]) is False)
        # A changed CP2K build invalidates the entry and runs CP2K again.
        ctx.cfg.update({"cp2k_build": "cp2k/other"})
        ok4, why4 = peer_blocks.accept_peer_block(
            "peer:1", 2, b1_id, b2_bytes, ctx=ctx, write=False)
        check("a changed verifier fingerprint forces a new CP2K run",
              ok4 and not why4 and calls == [2, 2],
              (ok4, why4, calls))

        print("--- locally written blocks are remembered too")
        cache3 = verified_cache.VerifiedCache()
        saved = verified_cache.app_cache
        verified_cache.app_cache = lambda: cache3
        try:
            cfg3 = dict(cfg2, cp2k_build="cp2k/test-build")
            block_assembly._remember_verified(
                cfg3, {"block_id": hdr["block_id"]})
        finally:
            verified_cache.app_cache = saved
        check("a locally written verified block is in the cache",
              cache3.hit(el, cfg3, hdr["block_id"]) is True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} ({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
