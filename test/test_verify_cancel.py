#!/usr/bin/env python3
"""Force-stop a local CP2K verification when a trusted master verified the block.

While this node recomputes a block with CP2K, a trusted master may announce
that the same block (the same block_id) is CP2K-verified. The claim marks the
block here and must cancel the in-flight CP2K run (kill the child, no verdict,
no peer quarantine). A claim for another block id at the same height changes
nothing.

Run: python3 test/test_verify_cancel.py
"""

import os
import shutil
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), os.path.join(ROOT, "test"), ROOT]

import _v301_chain as v301  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.core.elements import get_potential  # noqa: E402
from dftnet.master import blobs as blobs_mod  # noqa: E402
from dftnet.master import dft_status  # noqa: E402
from dftnet.master import peer_blocks  # noqa: E402
from dftnet.master import sync as sync_mod  # noqa: E402
from dftnet.master import verification  # noqa: E402
from dftnet.master import verify_cancel  # noqa: E402
from dftnet.protocol import consensus  # noqa: E402
from dftnet.worker import cp2k as cp2k_runner  # noqa: E402

from test_trusted_masters import (  # noqa: E402
    TRUSTED_IP, TRUSTED_URL, make_chain)
from test_v31_gap import make_wfn  # noqa: E402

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


def main():
    print("--- 1. cancel registry: exact block id only ---")
    bid = "a" * 64
    other = "b" * 64
    check("no verification is active",
          verify_cancel.active() == [] and verify_cancel.current() is None)
    with verify_cancel.scope(bid) as ev:
        check("scope registers the block id",
              verify_cancel.active() == [bid]
              and verify_cancel.current() is ev)
        check("a claim for another block does not cancel it",
              verify_cancel.cancel(other) == 0 and not ev.is_set()
              and not verify_cancel.is_cancelled())
        check("the exact block id cancels the event",
              verify_cancel.cancel(bid) == 1 and ev.is_set()
              and verify_cancel.is_cancelled())
    check("scope cleanup restores the previous state",
          verify_cancel.active() == [] and verify_cancel.current() is None)

    print("--- 2. trusted claim cancels only the exact block ---")
    with tempfile.TemporaryDirectory() as tmp:
        d = os.path.join(tmp, "Cu")
        blocks, by = make_chain(d, 2)
        ids = {s: str(b["block_id"]) for s, b in by.items()}
        st = dft_status.DftStatus(d)
        st.mark(1, ids[1], True, source="local")
        cfg_t = {"trusted_masters": [TRUSTED_IP]}
        with verify_cancel.scope(ids[2]) as ev:
            res = sync_mod.refresh_trusted_claims(
                TRUSTED_URL, cfg=cfg_t, blocks=blocks, status=st,
                fetch_claim=lambda _p, _s: "f" * 64)
            check("a claim for another block id neither marks nor cancels",
                  res.get("marked") == 0 and not ev.is_set()
                  and not st.is_verified(2, ids[2]),
                  (res, ev.is_set()))
        with verify_cancel.scope(ids[2]) as ev:
            res = sync_mod.refresh_trusted_claims(
                TRUSTED_URL, cfg=cfg_t, blocks=blocks, status=st,
                fetch_claim=lambda _p, _s: ids[2])
            check("the trusted claim marks the block and cancels its CP2K run",
                  res.get("marked") == 1 and ev.is_set()
                  and st.is_verified(2, ids[2]), (res, ev.is_set()))

    print("--- 3. a running CP2K verification is killed on cancel ---")
    with tempfile.TemporaryDirectory() as tmp:
        fake = os.path.join(tmp, "fake_cp2k.py")
        with open(fake, "w", encoding="utf-8") as f:
            f.write(
                "import time\n"
                "print('    1 OT DIIS     0.15E+00    0.1     1.0E-04"
                "     -10.0 -1.0E-03', flush=True)\n"
                "for i in range(2, 400):\n"
                "    time.sleep(0.2)\n"
                "    print(f'    {i} OT DIIS     0.15E+00    0.2"
                "     1.0E-04     -10.0 -1.0E-03', flush=True)\n")
        coords = [[0.0, 0.0, 0.0], [2.4, 0.0, 0.0]]
        wfn = os.path.join(tmp, "state.wfn")
        make_wfn(wfn)
        cfg = {"cp2k_cmd": f"{sys.executable} {fake}",
               "cp2k_timeout_sec": 30, "harness": "test",
               "hartree_to_ev": 27.211386245988,
               "hartree_bohr_to_ev_ang": 51.4220674763,
               "element": "Cu", "potential": get_potential("Cu"),
               "charge": 0, "multiplicity": 1,
               "species": ["Cu", "Cu"], "print_level": "LOW",
               "grid_backend": "CPU", "output_dir": tmp,
               "require_restart_read_confirmation": True}
        cfg.update(consensus.CP2K_PROFILE)

        live = os.path.join(tmp, cp2k_runner.MASTER_LIVE_DIR)
        run_bid = "c" * 64
        result = {}

        def work():
            with verify_cancel.scope(run_bid):
                result["res"] = verification.master_verify_cp2k(
                    coords, wfn, cfg, project="peer_91", compute_gap=False)

        t0 = time.time()
        th = threading.Thread(target=work)
        th.start()
        out_path = os.path.join(live, "peer_91.out")
        deadline = time.time() + 10
        while time.time() < deadline and not os.path.exists(out_path):
            time.sleep(0.05)
        check("the fake CP2K verification started", os.path.exists(out_path))
        time.sleep(0.6)
        stopped = verify_cancel.cancel(run_bid)
        th.join(timeout=15)
        wall = time.time() - t0
        res = result.get("res") or {}
        check("cancel reaches the running verification",
              stopped == 1 and not th.is_alive(), (stopped, th.is_alive()))
        check("the killed verification returns a cancelled verdict",
              res.get("ok") is False and res.get("cancelled") is True
              and str(res.get("reason")).startswith("cancelled"), res)
        check("it stops quickly instead of running to completion",
              wall < 8.0, round(wall, 2))

        pre_bid = "d" * 64
        with verify_cancel.scope(pre_bid) as ev2:
            ev2.set()
            res2 = verification.master_verify_cp2k(
                coords, wfn, cfg, project="peer_92", compute_gap=False)
        check("a cancel before the launch skips CP2K entirely",
              res2.get("cancelled") is True and res2.get("ok") is False
              and not os.path.exists(os.path.join(live, "peer_92.out")),
              (res2, os.listdir(live) if os.path.isdir(live) else None))

    print("--- 4. accept_peer_block stops and does not blame the peer ---")
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src", "Cu")
        blocks, by = make_chain(src, 2)
        ids = {s: str(b["block_id"]) for s, b in by.items()}
        with open(by[2]["path"], "rb") as f:
            data2 = f.read()
        header, _dft, _txs, _names = chain.read_block(by[2]["path"])
        dst = os.path.join(tmp, "dst", "Cu")
        v301.write_genesis(dst, name="Cu")
        os.makedirs(os.path.join(dst, "blobs"), exist_ok=True)
        shutil.copyfile(os.path.join(src, header["state_path"]),
                        os.path.join(dst, header["state_path"]))
        st = dft_status.DftStatus(dst)
        st.mark(1, ids[1], True, source="local")
        bad = []
        ctx = peer_blocks.PeerBlockContext(
            cfg={"output_dir": dst, "element": "Cu",
                 "composition": {"Cu": 1}, "genesis_id": chain.forkid(dst),
                 "trusted_masters": [TRUSTED_IP]},
            chain_lock=threading.RLock(),
            bad_peer=lambda *a: bad.append(a),
            fetch_blob=lambda *a, **k: None,
            peer_run=lambda *a, **k: {"ok": True},
            blobs=blobs_mod.Blobs(), verify_busy=RuntimeError,
            tol_prop={}, tol_force_ev_ang=0.05, dft_status=st)
        saved = peer_blocks.acceptance.peer_recompute
        seen = {}

        def fake_recompute(_cfg, _chain, _dft, header_, **kw):
            seen["block_id"] = str(header_.get("block_id") or "")
            seen["cancel"] = verify_cancel.current()
            return {"ok": False, "cancelled": True, "reason": "cancelled: test"}

        peer_blocks.acceptance.peer_recompute = fake_recompute
        try:
            ok, why = peer_blocks.accept_peer_block(
                TRUSTED_URL, 2, ids[1], data2, ctx=ctx, verify_dft=True,
                write=False)
        finally:
            peer_blocks.acceptance.peer_recompute = saved
        check("the CP2K recompute runs inside the block's cancel scope",
              seen.get("block_id") == ids[2]
              and isinstance(seen.get("cancel"), threading.Event), seen)
        check("a cancelled recompute is not a verdict on the peer",
              ok is False and why == ["cancelled"] and bad == []
              and not st.is_verified(2, ids[2]), (ok, why, bad))

        # A block marked verified before the CP2K launch is not recomputed:
        # the claim may arrive while the acceptance is still preparing.
        st.mark(2, ids[2], True, source=f"trusted:{TRUSTED_IP}")
        called = []

        def recording_recompute(*a, **k):
            called.append(True)
            return {"ok": True}

        peer_blocks.acceptance.peer_recompute = recording_recompute
        try:
            ok0, why0 = peer_blocks.accept_peer_block(
                TRUSTED_URL, 2, ids[1], data2, ctx=ctx, verify_dft=True,
                write=False)
        finally:
            peer_blocks.acceptance.peer_recompute = saved
        check("an already verified block skips CP2K entirely",
              ok0 is False and why0 == ["cancelled"] and called == []
              and bad == [], (ok0, why0, called, bad))

    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
