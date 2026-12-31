#!/usr/bin/env python3
"""Checkpoints: a new master trusts a pinned prefix when all block hashes match.

A checkpoint is a fixed (height, block_id) pair shipped with the software (local
policy, not consensus). A new master that syncs the chain checks every block id
and prev_id link from block 1 up to the checkpoint height; when the block at
that height has the pinned id, the prefix is trusted without CP2K and without
its .wfn files. A block at a pinned height with another id is refused.

No network, no CP2K. Run: python3 test/test_checkpoints.py
"""

import json
import os
import sys
import tempfile
import threading
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), os.path.join(ROOT, "test"), ROOT]

import _v301_chain as v301  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.chain import checkpoints  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.master import blobs as blobs_mod  # noqa: E402
from dftnet.master import blocks as block_assembly  # noqa: E402
from dftnet.master import dft_status, lazy_verify, peer_blocks  # noqa: E402

TOTAL = 0
FAILED = 0
ADDRESS = ("dft1qf07kl36v5kngrlqt7wdx0uemj93zyseygandtuvvqwuv3s0qmv"
           "3x8jv0v8")


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def make_chain(element_dir, count=4):
    """A real fixture chain (genesis + template blocks) with stored blobs."""
    os.makedirs(element_dir, exist_ok=True)
    v301.write_genesis(element_dir, name="Cu")
    for seq in range(2, count + 1):
        v301.append_block(element_dir, worker=ADDRESS, assembler=ADDRESS,
                          n=2 if seq == 2 else 3, dim=3, nonce=seq,
                          energy=-1.0 - seq)
    blocks = chain.list_blocks(element_dir)
    return blocks, {int(b["seq"]): b for b in blocks}


def rewrite_header(path, mutate):
    """Replace header.json inside a block zip (keeps the stored block_id)."""
    tmp = path + ".tmp"
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(
            tmp, "w", compression=zipfile.ZIP_DEFLATED) as dst:
        for name in src.namelist():
            data = src.read(name)
            if name == "header.json":
                header = json.loads(data)
                mutate(header)
                data = json.dumps(header, ensure_ascii=False,
                                  separators=(",", ":")).encode("utf-8")
            dst.writestr(name, data)
    os.replace(tmp, path)
    chain._BLOCK_ID_CACHE.clear()
    chain.index.invalidate(os.path.dirname(os.path.dirname(path)))


def peer_ctx(element_dir, status):
    cfg = {"output_dir": element_dir, "element": "Cu",
           "composition": {"Cu": 1}, "genesis_id": chain.forkid(element_dir)}
    return peer_blocks.PeerBlockContext(
        cfg=cfg, chain_lock=threading.RLock(),
        bad_peer=lambda *a: None, fetch_blob=lambda *a, **k: None,
        peer_run=lambda *a, **k: {"ok": True},
        blobs=blobs_mod.Blobs(), verify_busy=RuntimeError,
        tol_prop={}, tol_force_ev_ang=0.05, dft_status=status)


def main():
    saved_cp = checkpoints.CHECKPOINTS
    try:
        print("--- 1. table, pinned id and the mismatch problem ---")
        check("the built-in table pins the v32 Cu chain at blocks 780 and 416",
              checkpoints.top_height(saved_cp) == 780
              and checkpoints.pinned(
                  780, saved_cp, forkid=checkpoints.V32_CU_FORKID)
              == "209ec67d323ea18acc6f2d79e63a9bfb1588a0db9feeeef11985b6537665bc4f"
              and checkpoints.pinned(
                  416, saved_cp, forkid=checkpoints.V32_CU_FORKID)
              == "1123c53f5e4354827a0eb0b3a090d9473ee492adf403431138c1b5b3d50a65a9",
              saved_cp)
        a64, b64, c64 = "a" * 64, "b" * 64, "c" * 64
        tbl = checkpoints.table({5: a64.upper(), 3: b64, 7: "short",
                                 0: c64})
        check("the table is normalised, highest first, bad rows dropped",
              tbl == ((5, a64), (3, b64)), tbl)
        check("pinned returns the id of the exact height",
              checkpoints.pinned(3, ((3, c64),)) == c64)
        check("a height without a checkpoint has no pin",
              checkpoints.pinned(4, ((3, c64),)) is None)
        bad = checkpoints.mismatch_problem({"seq": 3, "block_id": "d" * 64},
                                           ((3, c64),))
        check("a different block at a pinned height is a coded problem",
              bad is not None and rc.has_code([bad], rc.BLOCK_CHECKPOINT), bad)
        check("the same block at a pinned height has no problem",
              checkpoints.mismatch_problem({"seq": 3, "block_id": c64},
                                           ((3, c64),)) is None)
        check("another height is not pinned",
              checkpoints.mismatch_problem({"seq": 4, "block_id": "d" * 64},
                                           ((3, c64),)) is None)

        print("--- 2. verify_prefix: all block hashes must match ---")
        with tempfile.TemporaryDirectory() as tmp:
            el = os.path.join(tmp, "Cu")
            blocks, by_seq = make_chain(el, 4)
            ids = {s: str(b["block_id"]) for s, b in by_seq.items()}
            cp = ((3, ids[3]),)
            out = checkpoints.verify_prefix(el, checkpoints=cp)
            check("the matching prefix is accepted",
                  out.get("matched") is True and out.get("height") == 3
                  and out.get("checked") == 3, out)
            out = checkpoints.verify_prefix(el, checkpoints=((3, "0" * 64),))
            check("a wrong pinned id is refused",
                  out.get("matched") is False
                  and "checkpoint" in str(out.get("reason")), out)
            out = checkpoints.verify_prefix(el, checkpoints=((5, ids[3]),))
            check("a checkpoint above the chain is not matched",
                  out.get("matched") is False, out)
            rewrite_header(by_seq[2]["path"],
                           lambda h: h.__setitem__("nonce", int(h["nonce"]) + 1))
            out = checkpoints.verify_prefix(el, checkpoints=cp)
            check("one altered block hash breaks the whole prefix",
                  out.get("matched") is False
                  and "block 2" in str(out.get("reason")), out)

        print("--- 3. apply_status marks the prefix checkpoint-trusted ---")
        with tempfile.TemporaryDirectory() as tmp:
            el = os.path.join(tmp, "Cu")
            blocks, by_seq = make_chain(el, 4)
            ids = {s: str(b["block_id"]) for s, b in by_seq.items()}
            status = dft_status.DftStatus(el)
            status.mark(2, ids[2], False, source="peer")
            cp = ((3, ids[3]),)
            out = checkpoints.apply_status(el, status, checkpoints=cp)
            check("the prefix is matched and marked",
                  out.get("matched") is True and out.get("marked") == 3, out)
            check("blocks 1..3 are verified and trusted",
                  all(status.is_trusted(s, ids[s]) for s in (1, 2, 3))
                  and status.is_verified(3, ids[3]),
                  [status.get(s) for s in (1, 2, 3)])
            check("blocks above the checkpoint stay unverified",
                  status.is_verified(4, ids[4]) is False, status.get(4))
            again = checkpoints.apply_status(el, status, checkpoints=cp)
            check("a second call trusts nothing new (no rescan)",
                  again.get("matched") is True and again.get("marked") == 0,
                  again)

        print("--- 4. verify_chain trusts the prefix and skips its .wfn ---")
        with tempfile.TemporaryDirectory() as tmp:
            el = os.path.join(tmp, "Cu")
            blocks, by_seq = make_chain(el, 4)
            ids = {s: str(b["block_id"]) for s, b in by_seq.items()}
            checkpoints.CHECKPOINTS = ((3, ids[3]),)
            status = dft_status.DftStatus(el)
            status.mark_many([(s, ids[s], True, "") for s in (1, 2, 3, 4)],
                             source="peer")
            # No state file for blocks 2..4: the trusted prefix must not need
            # them, while block 4 (above the checkpoint) is still demoted.
            for seq in (2, 3, 4):
                hdr = chain.read_header(by_seq[seq]["path"])
                blob = os.path.join(el, hdr.get("state_path") or "")
                if os.path.exists(blob):
                    os.remove(blob)
            cfg = {"output_dir": el, "element": "Cu",
                   "dft_status": status, "composition": {"Cu": 1},
                   "formula_size": 1, "n_valence": 11, "charge": 0,
                   "multiplicity": 0}
            res = block_assembly.check_chain_integrity(cfg, chain,
                                                       tr=lambda s: s)
            check("the chain is intact", res.get("ok") is True,
                  res.get("problems", [])[:3])
            # A-1: the CP2K-verified records keep their source (a matching
            # checkpoint no longer rewrites them into source=checkpoint).
            check("the CP2K-verified prefix keeps its provenance",
                  status.is_verified(2, ids[2])
                  and status.is_verified(3, ids[3])
                  and str((status.get(2) or {}).get("source")) == "peer"
                  and status.is_trusted(2, ids[2]) is False
                  and status.cp2k_verified(2, ids[2]) is True,
                  [status.get(s) for s in (2, 3)])
            check("a block above the checkpoint is still demoted",
                  status.is_verified(4, ids[4]) is False
                  and "state file is missing"
                  in str((status.get(4) or {}).get("reason")), status.get(4))
            res2 = block_assembly.check_chain_integrity(cfg, chain,
                                                        tr=lambda s: s)
            check("a restart keeps the verified prefix (no demotion)",
                  res2.get("ok") is True
                  and status.is_verified(2, ids[2]),
                  (res2.get("problems", [])[:2], status.get(2)))

            checkpoints.CHECKPOINTS = ((3, "0" * 64),)
            el2 = os.path.join(tmp, "bad", "Cu")
            blocks2, by_seq2 = make_chain(el2, 4)
            ids2 = {s: str(b["block_id"]) for s, b in by_seq2.items()}
            status2 = dft_status.DftStatus(el2)
            status2.mark(1, ids2[1], True, source="peer")
            cfg2 = dict(cfg, output_dir=el2, dft_status=status2)
            bad_res = block_assembly.check_chain_integrity(cfg2, chain,
                                                           tr=lambda s: s)
            check("a chain contradicting the checkpoint is refused",
                  bad_res.get("ok") is False
                  and rc.has_code(bad_res.get("problems") or [],
                                  rc.BLOCK_CHECKPOINT),
                  bad_res.get("problems", [])[:3])
            check("a refused chain is not checkpoint-trusted",
                  status2.is_trusted(3) is False, status2.get(3))

        print("--- 5. sync: a matching block trusts the prefix, no CP2K ---")
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src", "Cu")
            dst = os.path.join(tmp, "dst", "Cu")
            blocks, by_seq = make_chain(src, 4)
            ids = {s: str(b["block_id"]) for s, b in by_seq.items()}
            checkpoints.CHECKPOINTS = ((3, ids[3]),)
            v301.write_genesis(dst, name="Cu")
            status = dft_status.DftStatus(dst)
            status.mark(1, ids[1], True, source=None)
            ctx = peer_ctx(dst, status)
            calls = []

            def peer_run(_peer, seq, _coords, _raw, _cfg):
                calls.append(int(seq))
                return {"ok": True}

            ctx_payload = peer_blocks.PeerBlockContext(
                cfg=ctx.cfg, chain_lock=ctx.chain_lock,
                bad_peer=ctx.bad_peer, fetch_blob=ctx.fetch_blob,
                peer_run=peer_run, blobs=ctx.blobs,
                verify_busy=ctx.verify_busy, tol_prop=ctx.tol_prop,
                tol_force_ev_ang=ctx.tol_force_ev_ang,
                dft_status=status)
            head = ids[1]
            for seq in (2, 3):
                with open(by_seq[seq]["path"], "rb") as f:
                    data = f.read()
                ok, why = peer_blocks.accept_peer_block(
                    "peer:1", seq, head, data, ctx=ctx_payload,
                    verify_dft=False, write=True)
                check(f"structural sync accepts block {seq}",
                      ok is True, why)
                head = ids[seq]
            check("the accepted prefix 1..3 is checkpoint-trusted",
                  status.is_verified(1, ids[1])
                  and all(status.is_trusted(s, ids[s]) for s in (2, 3)),
                  [status.get(s) for s in (1, 2, 3)])
            check("no CP2K run was spent on the trusted prefix", calls == [],
                  calls)
            with open(by_seq[4]["path"], "rb") as f:
                data4 = f.read()
            ok4, why4 = peer_blocks.accept_peer_block(
                "peer:1", 4, head, data4, ctx=ctx_payload,
                verify_dft=False, write=True)
            check("the next block after the checkpoint is accepted and pending",
                  ok4 is True and status.is_verified(4, ids[4]) is False,
                  (ok4, why4, status.get(4)))
            # The lazy verifier must never pick the trusted prefix.
            lv = lazy_verify.LazyVerifier(
                {"output_dir": dst, "dft_status": status}, chain,
                lambda: None, parallel=1)
            pending = checkpoints.apply_status(dst, status)
            check("lazy state is already trusted",
                  pending.get("matched") is True
                  and pending.get("marked") == 0, pending)
            claim = lv._claim(chain.list_blocks(dst))
            check("the lazy verifier claims only the block above the checkpoint",
                  claim == 4, claim)

        print("--- 6. sync: a block contradicting the checkpoint is refused ---")
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src", "Cu")
            dst = os.path.join(tmp, "dst", "Cu")
            blocks, by_seq = make_chain(src, 3)
            ids = {s: str(b["block_id"]) for s, b in by_seq.items()}
            checkpoints.CHECKPOINTS = ((3, "0" * 64),)
            v301.write_genesis(dst, name="Cu")
            status = dft_status.DftStatus(dst)
            status.mark(1, ids[1], True, source=None)
            ctx = peer_ctx(dst, status)
            with open(by_seq[2]["path"], "rb") as f:
                data2 = f.read()
            ok2, why2 = peer_blocks.accept_peer_block(
                "peer:1", 2, ids[1], data2, ctx=ctx,
                verify_dft=False, write=True)
            check("the block before the checkpoint is accepted",
                  ok2 is True, why2)
            with open(by_seq[3]["path"], "rb") as f:
                data3 = f.read()
            ok3, why3 = peer_blocks.accept_peer_block(
                "peer:1", 3, ids[2], data3, ctx=ctx,
                verify_dft=False, write=True)
            check("the block at the pinned height with another id is refused",
                  ok3 is False and rc.has_code(why3, rc.BLOCK_CHECKPOINT),
                  why3)
            check("the refused block is not in the chain",
                  len(chain.list_blocks(dst)) == 2,
                  [b["seq"] for b in chain.list_blocks(dst)])
            vb = chain.verify_block(
                dst, by_seq[3]["path"], expected_seq=3, expected_prev=ids[2],
                forkid=ids[1], require_state=False)
            check("verify_block reports the checkpoint mismatch by code",
                  vb.get("ok") is False
                  and rc.has_code(vb.get("problems") or [],
                                  rc.BLOCK_CHECKPOINT),
                  vb.get("problems", [])[:3])
        print("--- 7. audit A-1: a checkpoint keeps CP2K provenance ---")
        with tempfile.TemporaryDirectory() as tmp:
            el = os.path.join(tmp, "Cu")
            blocks, by_seq = make_chain(el, 4)
            ids = {s: str(b["block_id"]) for s, b in by_seq.items()}
            status = dft_status.DftStatus(el)
            for s in (1, 2, 3):
                status.mark(s, ids[s], True, source="peer:8000")
            out = checkpoints.apply_status(el, status,
                                           checkpoints=((3, ids[3]),))
            check("apply_status marks nothing over verified CP2K records",
                  out.get("matched") is True and out.get("marked") == 0, out)
            check("the CP2K source and cp2k_verified stay intact",
                  all(str((status.get(s) or {}).get("source")) == "peer:8000"
                      and status.cp2k_verified(s, ids[s]) is True
                      for s in (2, 3)), [status.get(s) for s in (2, 3)])
            try:
                os.remove(status.path)
            except OSError:
                pass
            status2 = dft_status.DftStatus(el)
            out2 = checkpoints.apply_status(el, status2,
                                            checkpoints=((3, ids[3]),))
            check("unverified missing blocks are still marked by a checkpoint",
                  out2.get("marked") == 3
                  and all(status2.is_trusted(s, ids[s]) for s in (1, 2, 3)),
                  (out2, [status2.get(s) for s in (1, 2, 3)]))

        print("--- 8. audit A-2: a checkpoint is scoped to its chain ---")
        with tempfile.TemporaryDirectory() as tmp:
            el_cu = os.path.join(tmp, "Cu")
            el_fe = os.path.join(tmp, "Fe")
            blocks_cu, by_cu = make_chain(el_cu, 4)
            v301.write_genesis(el_fe, name="Fe")
            for seq in range(2, 5):
                v301.append_block(el_fe, worker=ADDRESS, assembler=ADDRESS,
                                  name="Fe", n=2 if seq == 2 else 3, dim=3,
                                  nonce=seq, energy=-1.0 - seq)
            blocks_fe = chain.list_blocks(el_fe)
            by_fe = {int(b["seq"]): b for b in blocks_fe}
            id_cu = str(by_cu[3]["block_id"])
            fork_cu = str(by_cu[1]["block_id"])
            fork_fe = str(by_fe[1]["block_id"])
            check("the two fixture chains have different forkids",
                  fork_cu != fork_fe, (fork_cu, fork_fe))
            scoped = ((fork_cu, 3, id_cu),)
            from dftnet.chain.store import read_header
            hdr_fe = read_header(by_fe[3]["path"])
            check("the Cu checkpoint rejects a Cu block with another id",
                  checkpoints.mismatch_problem(
                      {"seq": 3, "block_id": "d" * 64}, scoped,
                      forkid=fork_cu) is not None)
            check("a chain of another element is not rejected",
                  checkpoints.mismatch_problem(
                      hdr_fe, scoped, forkid=fork_fe) is None
                  and checkpoints.mismatch_problem(
                      hdr_fe, scoped) is None,
                  hdr_fe.get("block_id"))
            out_fe = checkpoints.verify_prefix(el_fe, checkpoints=scoped)
            check("verify_prefix of another chain finds no checkpoint",
                  out_fe.get("matched") is False
                  and "no checkpoint for this chain" in out_fe.get("reason", ""),
                  out_fe)
            out_cu = checkpoints.verify_prefix(el_cu, checkpoints=scoped)
            check("verify_prefix of the pinned chain still matches",
                  out_cu.get("matched") is True, out_cu)
            st_fe = dft_status.DftStatus(el_fe)
            out_apply = checkpoints.apply_status(el_fe, st_fe,
                                                 checkpoints=scoped)
            check("apply_status of another chain marks nothing",
                  out_apply.get("matched") is False
                  and out_apply.get("marked") == 0, out_apply)

        print("--- 9. an already verified prefix is not re-scanned or re-logged ---")
        with tempfile.TemporaryDirectory() as tmp:
            el = os.path.join(tmp, "Cu")
            blocks, by_seq = make_chain(el, 4)
            ids = {s: str(b["block_id"]) for s, b in by_seq.items()}
            status = dft_status.DftStatus(el)
            for s in (1, 2, 3, 4):
                status.mark(s, ids[s], True, source="local")
            cp = ((3, ids[3]),)
            from dftnet.core import log as log_mod
            events: list[str] = []
            calls: list[int] = []
            orig_event = log_mod.event
            orig_verify = checkpoints.verify_prefix

            def spy_verify(*a, **k):
                calls.append(1)
                return orig_verify(*a, **k)

            log_mod.event = lambda message="", *a, **k: events.append(str(message))
            checkpoints.verify_prefix = spy_verify
            try:
                out = checkpoints.apply_status(el, status, checkpoints=cp)
                check("a verified prefix needs no header scan and no log line",
                      out.get("matched") is True and out.get("marked") == 0
                      and not calls
                      and not [m for m in events if "trusted prefix" in m],
                      (out, calls, events[-3:]))
                # A hole inside the prefix is filled once, by the checkpoint.
                status.mark(2, ids[2], False, source="peer")
                events.clear()
                out2 = checkpoints.apply_status(el, status, checkpoints=cp)
                check("a hole inside the prefix is marked and logged once",
                      out2.get("matched") is True and out2.get("marked") == 1
                      and status.is_verified(2, ids[2]) is True
                      and str((status.get(2) or {}).get("source"))
                      == "checkpoint"
                      and len([m for m in events
                               if "trusted prefix" in m]) == 1,
                      (out2, calls, events[-3:]))
                events.clear()
                out3 = checkpoints.apply_status(el, status, checkpoints=cp)
                check("the steady state stays quiet after the hole is filled",
                      out3.get("matched") is True and out3.get("marked") == 0
                      and len(calls) == 1
                      and not [m for m in events if "trusted prefix" in m],
                      (out3, calls, events[-3:]))
            finally:
                log_mod.event = orig_event
                checkpoints.verify_prefix = orig_verify

    finally:
        checkpoints.CHECKPOINTS = saved_cp

    print(f"\nTOTAL={TOTAL} FAILED={FAILED}")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
