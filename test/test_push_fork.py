#!/usr/bin/env python3
"""Push sync of a competing branch: header announcement, staging, work gate.

A node behind NAT cannot be fetched from, so when its branch diverged from the
receiver's chain the block-by-block push was refused forever ("does not extend
our head") and the receiver never learned about the heavier branch. The sender
now announces its branch headers over the push channel; the receiver validates
them like a pulled branch, ranks them against its CP2K-verified work, accepts
the branch blocks + states into a staging area and lets the normal reorg path
verify them with CP2K before switching.

No network, no CP2K. Run: python3 test/test_push_fork.py
"""

import asyncio
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT, os.path.join(ROOT, "test")]

import _v301_chain as v301  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.master import blobs as blobs_mod  # noqa: E402
from dftnet.master import forks, push  # noqa: E402
from dftnet.master import sync as sync_mod  # noqa: E402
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


def payable(seed_byte: int) -> str:
    seed = bytes([seed_byte]) * 32
    return crypto.address_v2_from_keys(
        crypto.public_key_from_seed(seed),
        pq.public_from_seed(pq.seed_from_ed25519(seed)))


ASSEMBLER = payable(0x11)
WORKER = payable(0x22)


def make_chain(base: str, name: str, sizes):
    d = os.path.join(base, name)
    v301.write_genesis(d, name="Cu")
    for i, n in enumerate(sizes, start=2):
        v301.append_block(d, worker=WORKER, assembler=ASSEMBLER, n=n,
                          nonce=10 + i)
    return d


def header_payload(local_dir, branch_dir, ancestor=1):
    _, local_head = chain.local_head(local_dir)
    _, branch_head = chain.local_head(branch_dir)
    headers = []
    for block in chain.list_blocks(branch_dir):
        if int(block["seq"]) > ancestor:
            headers.append(chain.read_header(block["path"]))
    return {
        "element": "Cu",
        "forkid": chain.forkid(local_dir),
        "ancestor": ancestor,
        "height": len(headers) + ancestor,
        "head": branch_head,
        "headers": headers,
    }


def block_and_state(branch_dir, seq, raw_dir):
    found = [b for b in chain.list_blocks(branch_dir)
             if int(b["seq"]) == int(seq)][0]
    with open(found["path"], "rb") as f:
        block_bytes = f.read()
    header = chain.read_header(found["path"])
    raw = os.path.join(raw_dir, f"state-{seq}.wfn")
    chain.materialize_blob(branch_dir, header["state_path"], raw,
                           max_bytes=1 << 20)
    with open(raw, "rb") as f:
        state_bytes = f.read()
    return block_bytes, state_bytes


def receiver(local_dir, run_fork_reorg=None, bad_peers=None,
             max_state=None, **extra):
    kw = dict(extra)
    if max_state is not None:
        kw["max_state"] = max_state
    return push.PushSync(
        cfg={"output_dir": local_dir, "element": "Cu"}, client=None,
        local_head=lambda: chain.local_head(local_dir), peer_wiring=lambda: None,
        busy=threading.Event(), verify_busy=RuntimeError,
        budget_error=RuntimeError, prune_mempool=lambda *a: None,
        block_max_bytes=lambda: 1 << 20, run_fork_reorg=run_fork_reorg,
        bad_peers=bad_peers, **kw)


def wait_for(pred, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def receiver_tests(tmp):
    print("--- receiver: announce + stage + work gate ---")
    local_dir = make_chain(tmp, "local", [2, 2])          # height 3, work 16
    branch_dir = make_chain(tmp, "branch", [4, 2, 2])     # height 4, work 80
    sync = receiver(local_dir)
    payload = header_payload(local_dir, branch_dir)

    ans = sync.push_headers(payload, "10.0.0.5")
    check("a heavier branch is ranked worth a deep check",
          ans.get("ok") and ans.get("better") is True, ans)
    check("the receiver asks for every branch block",
          ans.get("need") == [2, 3, 4], ans)
    check("the branch is staged under the tip",
          os.path.isfile(os.path.join(sync._stage_dir(ans["tip"]), "meta.json")))

    # another sender cannot feed the stage of this branch
    b2, s2 = block_and_state(branch_dir, 2, tmp)
    body2 = push.build_bundle(b2, s2)
    bad = sync.push_candidate_block(2, ans["tip"], body2, "10.0.0.9")
    check("another sender cannot stage blocks for the branch",
          bad.get("ok") is False and "another sender" in bad.get("reason", ""),
          bad)

    # a block that is not the announced header is refused
    bad_block, _ = block_and_state(local_dir, 2, tmp)
    wrong = sync.push_candidate_block(2, ans["tip"],
                                      push.build_bundle(bad_block, s2), "10.0.0.5")
    check("a block from another branch is refused",
          wrong.get("ok") is False
          and "does not match the announced branch" in wrong.get("reason", ""),
          wrong)

    # a state that does not match its sha256 is refused
    wrong_state = sync.push_candidate_block(
        2, ans["tip"], push.build_bundle(b2, b"not the state" * 20), "10.0.0.5")
    check("a state that does not match its sha256 is refused",
          wrong_state.get("ok") is False
          and "does not match its sha256" in wrong_state.get("reason", ""),
          wrong_state)

    progress = []
    for seq in (2, 3):
        b, s = block_and_state(branch_dir, seq, tmp)
        r = sync.push_candidate_block(seq, ans["tip"], push.build_bundle(b, s),
                                      "10.0.0.5")
        progress.append(r)
    dup = sync.push_candidate_block(2, ans["tip"], body2, "10.0.0.5")
    check("a duplicate staged block is acknowledged",
          dup.get("duplicate") is True and dup.get("complete") is False, dup)
    b, s = block_and_state(branch_dir, 4, tmp)
    progress.append(sync.push_candidate_block(
        4, ans["tip"], push.build_bundle(b, s), "10.0.0.5"))
    check("the branch blocks are staged in order",
          all(r.get("ok") for r in progress)
          and progress[-1].get("received") == 3
          and progress[-1].get("complete") is True, progress)
    check("staging alone does not change the chain",
          chain.local_head(local_dir)[0] == 3)

    # branch lighter than our verified work: refused before any staging
    heavy_local = make_chain(tmp, "heavy", [4, 4, 4])     # work 192
    light_branch = make_chain(tmp, "light", [2, 2])
    light_tip = chain.local_head(light_branch)[1]
    # a stale lighter candidate from an older run must be dropped, not kept
    forks.app_forks().record(heavy_local, chain.forkid(heavy_local), {
        "peer": "http://p", "ancestor": 1, "tip_seq": 3,
        "tip_block_id": light_tip, "work": 16, "local_work": 192,
        "local_verified": 192, "headers": [], "status": "seen",
    })
    sync2 = receiver(heavy_local)
    ans2 = sync2.push_headers(header_payload(heavy_local, light_branch),
                              "10.0.0.5")
    check("a lighter branch is refused before any block is staged",
          ans2.get("ok") and ans2.get("better") is False
          and not os.path.exists(sync2._cand_root()), ans2)
    check("a lighter branch is ignored, not remembered (and a stale entry is dropped)",
          forks.app_forks().list(heavy_local) == [],
          forks.app_forks().list(heavy_local))

    light_headers = {int(b["seq"]): chain.read_header(b["path"])
                     for b in chain.list_blocks(light_branch)}
    pulled = forks.observe_peer_tip(
        cfg={"output_dir": heavy_local, "element": "Cu"}, chain=chain,
        peer="http://p:8000", remote=3, peer_head=light_tip,
        fetch_header=lambda _p, seq: light_headers.get(int(seq)))
    check("pull observation also ignores a lighter branch",
          pulled.get("ok") and pulled.get("better") is False
          and pulled.get("candidate") is None
          and forks.app_forks().list(heavy_local) == [], pulled)

    # A peer that is on OUR head has no active competing branch: its
    # stale fork rows must be dropped (a fork seen during downtime used
    # to stay in the panel until the 24 h TTL).
    stale_peer = "http://54.39.17.90:8000"
    forks.app_forks().record(heavy_local, chain.forkid(heavy_local), {
        "peer": stale_peer, "ancestor": 1, "tip_seq": 3,
        "tip_block_id": "stale-934", "work": 88835,
        "local_work": 88482, "local_verified": 88482,
        "headers": [], "status": "seen",
    })
    same = forks.observe_peer_tip(
        cfg={"output_dir": heavy_local, "element": "Cu"}, chain=chain,
        peer=stale_peer, remote=4,
        peer_head=chain.local_head(heavy_local)[1],
        fetch_header=lambda _p, seq: None)
    check("a peer on our head clears its stale fork candidates",
          same.get("same") is True
          and forks.app_forks().list(heavy_local) == [],
          (same, forks.app_forks().list(heavy_local)))
    # A lighter observation clears stale rows of that peer from OLDER
    # ancestors too, not only the exact ancestor of this observation.
    forks.app_forks().record(heavy_local, chain.forkid(heavy_local), {
        "peer": "http://p:8000", "ancestor": 900, "tip_seq": 934,
        "tip_block_id": "stale-934b", "work": 88835,
        "local_work": 88482, "local_verified": 88482,
        "headers": [], "status": "seen",
    })
    pulled2 = forks.observe_peer_tip(
        cfg={"output_dir": heavy_local, "element": "Cu"}, chain=chain,
        peer="http://p:8000", remote=3, peer_head=light_tip,
        fetch_header=lambda _p, seq: light_headers.get(int(seq)))
    check("a lighter observation clears old-ancestor candidates of the peer",
          pulled2.get("ok") and pulled2.get("better") is False
          and forks.app_forks().list(heavy_local) == [],
          (pulled2, forks.app_forks().list(heavy_local)))

    # An OLD tip of the same peer/ancestor is obsolete too: a lighter
    # observation must clear every candidate of that branch, not only
    # the one with the exact same tip.
    forks.app_forks().record(heavy_local, chain.forkid(heavy_local), {
        "peer": sync2._peer_label("10.0.0.5"), "ancestor": 1,
        "tip_seq": 2, "tip_block_id": "old-branch-tip", "work": 99999,
        "local_work": 192, "local_verified": 192, "headers": [],
        "status": "failed", "reason": "block 911: system: old failure",
    })
    ans2b = sync2.push_headers(header_payload(heavy_local, light_branch),
                               "10.0.0.5")
    check("a lighter branch clears every old candidate of same peer/ancestor",
          ans2b.get("ok") and ans2b.get("better") is False
          and forks.app_forks().list(heavy_local) == [],
          (ans2b, forks.app_forks().list(heavy_local)))

    # a broken prev chain is rejected
    broken = json.loads(json.dumps(payload))
    broken["headers"][1]["prev_id"] = "00" * 32
    broken["headers"][1]["block_id"] = "11" * 32
    ans3 = sync2.push_headers(broken, "10.0.0.5")
    check("a broken header chain is rejected",
          ans3.get("ok") is False and "breaks the chain" in ans3.get("reason", ""),
          ans3)

    # A-2: attacker headers from another IP must not erase honest staging;
    # stale stages are swept by TTL and every stage is cleared on restart.
    local_s = make_chain(tmp, "stage_local", [2, 2])
    honest = make_chain(tmp, "stage_honest", [4, 2, 2])
    attacker = make_chain(tmp, "stage_attacker", [6, 2, 2])
    sync_s = receiver(local_s)
    ah = sync_s.push_headers(header_payload(local_s, honest), "10.0.0.5")
    honest_stage = sync_s._stage_dir(ah["tip"])
    b2h, s2h = block_and_state(honest, 2, tmp)
    sync_s.push_candidate_block(2, ah["tip"], push.build_bundle(b2h, s2h),
                                "10.0.0.5")
    at = sync_s.push_headers(header_payload(local_s, attacker),
                             "198.51.100.77")
    check("A-2: attacker headers do not erase another sender's staging",
          at.get("ok") and at.get("better") and os.path.isdir(honest_stage),
          (at, os.path.isdir(honest_stage)))
    attacker_stage = sync_s._stage_dir(at["tip"])
    meta = sync_s._read_meta(attacker_stage) or {}
    meta["created_at"] = time.time() - 10.0
    meta["updated_at"] = 100.0
    sync_s._write_meta(attacker_stage, meta)
    # A-1: a rejected upload must not renew updated_at before validation
    bad_upload = sync_s.push_candidate_block(
        2, at["tip"], b"not a bundle", "198.51.100.77")
    after = sync_s._read_meta(attacker_stage) or {}
    check("A-1: a rejected upload does not renew the staging TTL",
          bad_upload.get("ok") is False
          and "bad or oversized" in str(bad_upload.get("reason"))
          and float(after.get("updated_at") or 0) == 100.0, (bad_upload, after))
    # A-2: an absolute TTL from created_at expires the stage even if the
    # upload was retried above.
    meta["created_at"] = 100.0
    sync_s._write_meta(attacker_stage, meta)
    swept = sync_s._sweep_candidates(
        now=100.0 + push.PUSH_FORK_TTL_SEC + 1)
    check("A-2: an expired staging directory is swept by absolute TTL",
          swept >= 1 and not os.path.exists(attacker_stage), swept)
    receiver(local_s)  # a fresh process clears all staged uploads at startup
    check("A-2: staging is cleared on startup",
          not os.path.exists(honest_stage) or not os.listdir(sync_s._cand_root()),
          sync_s._cand_root())

    # A-2: busy/budget failure keeps the completed stage for retry
    local_b = make_chain(tmp, "busy_local", [2, 2])
    branch_b = make_chain(tmp, "busy_branch", [4, 2, 2])
    busy_done = threading.Event()

    def busy_reorg(peer, ancestor, remote, *, fetch_block=None, fetch_blob=None):
        busy_done.set()
        return {"accepted": 0, "errors": [], "busy": True}

    sync_b = receiver(local_b, run_fork_reorg=busy_reorg)
    ab = sync_b.push_headers(header_payload(local_b, branch_b), "10.0.0.5")
    stage_b = sync_b._stage_dir(ab["tip"])
    for seq in (2, 3, 4):
        bb, sb = block_and_state(branch_b, seq, tmp)
        sync_b.push_candidate_block(seq, ab["tip"], push.build_bundle(bb, sb),
                                    "10.0.0.5")
    busy_done.wait(3.0)
    check("A-2: a busy verifier keeps the staged branch for retry",
          wait_for(lambda: sync_b._fork_running is False)
          and os.path.isdir(stage_b), stage_b)

    # The verify slot is already taken: the push worker must not run the
    # fork reorg at all. Otherwise its precheck publishes 10+ state blobs
    # into blobs/ only to drop them again when the deep pass says busy.
    local_v = make_chain(tmp, "vslot_local", [2, 2])
    branch_v = make_chain(tmp, "vslot_branch", [4, 2, 2])
    vcalled = threading.Event()

    def vreorg(peer, ancestor, remote, *, fetch_block=None, fetch_blob=None):
        vcalled.set()
        return {"accepted": 0, "errors": []}

    blobs_v = os.path.join(local_v, "blobs")
    blobs_before = (set(os.listdir(blobs_v))
                    if os.path.isdir(blobs_v) else set())
    sync_v = receiver(local_v, run_fork_reorg=vreorg,
                      verify_slot_free=lambda: False)
    av = sync_v.push_headers(header_payload(local_v, branch_v), "10.0.0.5")
    stage_v = sync_v._stage_dir(av["tip"])
    for seq in (2, 3, 4):
        bb, sb = block_and_state(branch_v, seq, tmp)
        sync_v.push_candidate_block(seq, av["tip"],
                                    push.build_bundle(bb, sb), "10.0.0.5")
    check("a busy verify slot keeps the staged branch without running reorg",
          wait_for(lambda: sync_v._fork_running is False)
          and os.path.isdir(stage_v) and not vcalled.is_set()
          and float((sync_v._read_meta(stage_v) or {}).get("next_retry_at") or 0)
          > time.time(),
          (vcalled.is_set(), os.path.isdir(stage_v)))
    blobs_after = (set(os.listdir(blobs_v))
                   if os.path.isdir(blobs_v) else set())
    check("the busy branch never publishes state blobs into blobs/",
          blobs_after == blobs_before,
          sorted(blobs_after - blobs_before))

    # A-2: budget_exceeded keeps the stage, but repeated headers wait for
    # the retry cooldown instead of re-running precheck immediately.
    local_b2 = make_chain(tmp, "budget_local", [2, 2])
    branch_b2 = make_chain(tmp, "budget_branch", [4, 2, 2])
    budget_calls = []

    def budget_reorg(peer, ancestor, remote, *, fetch_block=None, fetch_blob=None):
        budget_calls.append(1)
        return {"accepted": 0, "budget_exceeded": True,
                "errors": ["peer block recompute budget exhausted"]}

    sync_b2 = receiver(local_b2, run_fork_reorg=budget_reorg)
    payload_b2 = header_payload(local_b2, branch_b2)
    ab2 = sync_b2.push_headers(payload_b2, "10.0.0.5")
    stage_b2 = sync_b2._stage_dir(ab2["tip"])
    body2_b2 = None
    for seq in (2, 3, 4):
        bb, sb = block_and_state(branch_b2, seq, tmp)
        if seq == 2:
            body2_b2 = push.build_bundle(bb, sb)
        sync_b2.push_candidate_block(seq, ab2["tip"], push.build_bundle(bb, sb),
                                     "10.0.0.5")
    check("A-2: budget_exceeded keeps staging",
          wait_for(lambda: len(budget_calls) == 1
                   and sync_b2._fork_running is False)
          and os.path.isdir(stage_b2), (budget_calls, stage_b2))
    re2 = sync_b2.push_headers(payload_b2, "10.0.0.5")
    check("A-2: repeated headers during cooldown do not rerun reorg/precheck",
          re2.get("ok") and re2.get("verifying") and len(budget_calls) == 1,
          (re2, budget_calls))
    dup2 = sync_b2.push_candidate_block(2, ab2["tip"], body2_b2, "10.0.0.5")
    check("A-1: a duplicate block upload also honors the retry cooldown",
          dup2.get("ok") and dup2.get("duplicate")
          and dup2.get("verifying") and len(budget_calls) == 1,
          (dup2, budget_calls))
    meta2 = sync_b2._read_meta(stage_b2) or {}
    meta2["next_retry_at"] = time.time() - 1
    sync_b2._write_meta(stage_b2, meta2)
    sync_b2.push_headers(payload_b2, "10.0.0.5")
    check("A-2: after the retry cooldown a new attempt is allowed",
          wait_for(lambda: len(budget_calls) >= 2), budget_calls)

    # A-1: global staging cap evicts the oldest branch; per-IP quota rejects
    old_cap = push.PUSH_FORK_MAX_STAGES
    try:
        push.PUSH_FORK_MAX_STAGES = 1
        local_lru = make_chain(tmp, "lru_local", [2, 2])
        lru_a = make_chain(tmp, "lru_a", [4, 2, 2])
        lru_b = make_chain(tmp, "lru_b", [5, 2, 2])
        sync_lru = receiver(local_lru)
        la = sync_lru.push_headers(header_payload(local_lru, lru_a), "10.0.0.5")
        lb = sync_lru.push_headers(header_payload(local_lru, lru_b), "10.0.0.6")
        check("A-1: the global staging cap evicts the oldest branch",
              la.get("ok") and lb.get("ok")
              and os.path.isdir(sync_lru._stage_dir(lb["tip"]))
              and not os.path.exists(sync_lru._stage_dir(la["tip"])),
              os.listdir(sync_lru._cand_root()))
    finally:
        push.PUSH_FORK_MAX_STAGES = old_cap
    old_ip = push.PUSH_FORK_IP_MAX_BYTES
    try:
        push.PUSH_FORK_IP_MAX_BYTES = 1
        local_ip = make_chain(tmp, "ip_local", [2, 2])
        branch_ip = make_chain(tmp, "ip_branch", [4, 2, 2])
        sync_ip = receiver(local_ip)
        ai = sync_ip.push_headers(header_payload(local_ip, branch_ip),
                                  "10.0.0.5")
        bi, si = block_and_state(branch_ip, 2, tmp)
        ri = sync_ip.push_candidate_block(2, ai["tip"], push.build_bundle(bi, si),
                                          "10.0.0.5")
        check("A-1: the per-sender staging quota rejects an oversized upload",
              ri.get("ok") is False and "quota" in str(ri.get("reason")), ri)
    finally:
        push.PUSH_FORK_IP_MAX_BYTES = old_ip

    # A-2: the structural precheck pays one node unit before it runs.
    budget_seen = []
    precheck_called = []
    orig_precheck = sync_mod.reorg.precheck_branch

    def spy_precheck(*a, **k):
        precheck_called.append(1)
        return orig_precheck(*a, **k)

    def deny_charge(peer, blocks=1, **kw):
        budget_seen.append((blocks, kw.get("peer_units")))
        return False

    local_c = make_chain(tmp, "charge_local", [2, 2])
    branch_c = make_chain(tmp, "charge_branch", [4, 2, 2])
    branch_blocks = [(int(b["seq"]),
                      open(b["path"], "rb").read())
                     for b in chain.list_blocks(branch_c) if int(b["seq"]) > 1]
    sync_mod.reorg.precheck_branch = spy_precheck
    try:
        res_budget = sync_mod.reorg_from_peer(
            "push:198.51.100.9", 1, 4,
            cfg={"output_dir": local_c, "element": "Cu",
                 "genesis_id": chain.forkid(local_c), "dft_status": None},
            busy=threading.Event(), chain_lock=threading.RLock(),
            bad_peer=lambda *a: None,
            local_head=lambda: chain.local_head(local_c),
            requeue_orphan_txs=lambda *a: None, prune_mempool=lambda *a: None,
            sync_stage=None, block_max_bytes=1 << 20, max_blocks=64,
            max_bytes=1 << 24, deadline_sec=10.0, deep_deadline_sec=10.0,
            tr=lambda s: s, trf=lambda s, **k: str(s).format(**k),
            fetch_blob=lambda *a, **k: None,
            branch_check=lambda *a, **k: (True, []),
            store_block=lambda *a, **k: [],
            charge_branch=deny_charge,
            fetch_block=lambda _p, seq, limit_bytes=None, **kw:
            branch_blocks[int(seq) - 2][1])
    finally:
        sync_mod.reorg.precheck_branch = orig_precheck
    check("A-2: precheck is not run when the node budget denies the attempt",
          res_budget.get("budget_exceeded") is True and not precheck_called,
          (res_budget, precheck_called))
    check("A-2: the precheck attempt charges node and peer units before running",
          budget_seen and budget_seen[0] == (1, 1), budget_seen)

    # A-5: push routes honor the quarantine book
    class _Bad:
        def bad(self, label):
            return "10.0.0.5" in str(label)

    q_local = make_chain(tmp, "q_local", [2, 2])
    q_branch = make_chain(tmp, "q_branch", [4, 2, 2])
    sync_q = receiver(q_local, bad_peers=_Bad())
    rq = sync_q.push_headers(header_payload(q_local, q_branch), "10.0.0.5")
    check("A-5: a quarantined sender is refused on push headers",
          rq.get("ok") is False and "quarantined" in str(rq.get("reason")), rq)

    # A-4: default push state ceiling covers valid 7 MiB states (consensus
    # allows 64 MiB for n=2); the boundary is inclusive up to max_state.
    big = os.path.join(tmp, "big_state")
    v301.write_genesis(big, name="Cu")
    big_sha, big_rel = v301.dummy_blob(big, "big7", size=7 * 1024 * 1024)
    v301.append_block(big, worker=WORKER, assembler=ASSEMBLER, n=2, nonce=88,
                      sha=big_sha, rel=big_rel)
    big_block = chain.list_blocks(big)[-1]["path"]
    sync_big = receiver(big)
    bundle_big = sync_big._bundle(big_block)
    check("A-4: a valid 7 MiB-state block can be bundled for push",
          bundle_big is not None
          and push.PUSH_STATE_MAX_BYTES >= 7 * 1024 * 1024, len(bundle_big or b""))
    sync_big_exact = receiver(big, max_state=7 * 1024 * 1024)
    sync_big_over = receiver(big, max_state=7 * 1024 * 1024 - 1)
    check("A-4: the push state limit boundary is enforced",
          sync_big_exact._bundle(big_block) is not None
          and sync_big_over._bundle(big_block) is None)

    # A-3: a pushed branch with a foreign genesis is rejected before staging
    evil = os.path.join(tmp, "evil_Cu")
    v301.write_genesis(evil, name="Cu", charge=1)
    v301.append_block(evil, worker=WORKER, assembler=ASSEMBLER, n=6,
                      nonce=555)
    evil_blocks = chain.list_blocks(evil)
    evil_headers = [chain.read_header(b["path"]) for b in evil_blocks]
    victim = make_chain(tmp, "victim_cu", [2, 2])
    sync_e = receiver(victim)
    evil_payload = {
        "element": "Cu", "forkid": chain.forkid(victim), "ancestor": 0,
        "height": len(evil_headers), "head": evil_blocks[-1]["block_id"],
        "headers": evil_headers,
    }
    re = sync_e.push_headers(evil_payload, "198.51.100.66")
    check("A-3: a pushed branch with another genesis is rejected",
          re.get("ok") is False
          and "genesis" in str(re.get("reason") or "")
          and not os.path.exists(sync_e._cand_root()), re)

    # A-4: /chain/push/headers refuses NaN/Infinity JSON on parse
    def reject_json_equals_false():
        return {"ok": True}

    stub = []
    chain_routes.use(chain_routes.ChainContext(
        cfg={"element": "Cu"}, chain=chain, blobs=None, mempool=None,
        mempool_lock=None, client_ip=lambda _r: "10.0.0.5",
        is_loopback=lambda _r: False, ip_rate_ok=lambda *a, **k: True,
        bytes_rate_ok=lambda *a, **k: True, local_head=lambda: (1, "x"),
        read_per_min=lambda: 120, start_sync=lambda *a: False,
        tr=lambda s: s, trf=lambda s, **k: str(s).format(**k),
        push_headers=lambda payload, ip: stub.append((payload, ip))
        or {"ok": True}))

    class _Req:
        headers = {}

        def __init__(self, raw):
            self.raw = raw

        async def body(self):
            return self.raw

    def route_call(raw):
        try:
            return asyncio.run(chain_routes.chain_push_headers(_Req(raw))), None
        except HTTPException as e:
            return None, e

    _, err_nan = route_call(b'{"element":"Cu","ancestor":NaN}')
    check("A-4: /chain/push/headers refuses NaN on parse",
          err_nan is not None and err_nan.status_code == 400, err_nan)
    ans_ok, err_ok = route_call(b'{"element":"Cu","ancestor":1}')
    check("A-4: a normal headers body reaches the handler",
          err_ok is None and ans_ok and ans_ok.get("ok")
          and stub and stub[0][1] == "10.0.0.5", (ans_ok, err_ok))

    # the normal reorg path is triggered once staging is complete
    called = threading.Event()
    seen = {}

    def fake_reorg(peer, ancestor, remote, *, fetch_block=None, fetch_blob=None):
        seen.update({"peer": peer, "ancestor": ancestor, "remote": remote,
                     "blocks": [seq for seq in (2, 3, 4)
                                if fetch_block("p", seq) is not None]})
        called.set()
        return {"accepted": 3, "errors": []}

    local2 = make_chain(tmp, "local2", [2, 2])
    branch2 = make_chain(tmp, "branch2", [4, 2, 2])
    sync3 = receiver(local2, run_fork_reorg=fake_reorg)
    ans4 = sync3.push_headers(header_payload(local2, branch2), "10.0.0.5")
    stage = sync3._stage_dir(ans4["tip"])
    for seq in (2, 3, 4):
        b, s = block_and_state(branch2, seq, tmp)
        sync3.push_candidate_block(seq, ans4["tip"], push.build_bundle(b, s),
                                   "10.0.0.5")
    check("the receiver triggers the reorg after the last branch block",
          called.wait(3.0), seen)
    check("the reorg receives the full staged branch",
          seen.get("ancestor") == 1 and seen.get("remote") == 4
          and seen.get("blocks") == [2, 3, 4], seen)
    check("the staging directory is removed after the check",
          wait_for(lambda: not os.path.exists(stage)), stage)


def sender_tests():
    print("--- sender: ancestor + headers + branch blocks ---")
    local_by_seq = {1: "g", 2: "a2", 3: "a3", 4: "a4"}
    headers = {
        1: {"seq": 1, "block_id": "g"},
        2: {"seq": 2, "prev_id": "g", "block_id": "a2"},
        3: {"seq": 3, "prev_id": "a2", "block_id": "a3"},
        4: {"seq": 4, "prev_id": "a3", "block_id": "a4"},
    }
    peer_headers = {1: {"block_id": "g"}, 2: {"block_id": "other2"},
                    3: {"block_id": "other3"}}

    def common(fetch_header):
        return dict(element="Cu", local_height=4,
                    local_head="a4", local_by_seq=local_by_seq,
                    header_of=lambda s: headers.get(s), local_forkid="f" * 64,
                    info={"element": "Cu", "height": 3,
                          "head_sha256": "other3", "forkid": "f" * 64},
                    fetch_header=fetch_header,
                    bundle_for=lambda s: f"B{s}".encode(),
                    post_headers=lambda p, payload: {
                        "ok": True, "better": True, "need": [2, 3, 4],
                        "tip": "a4"},
                    post_bundle=lambda p, seq, tip, data: {"ok": True})

    sent = []
    calls = common(lambda p, s: peer_headers.get(s))
    base_post = calls["post_headers"]
    calls["post_headers"] = lambda p, payload: (
        sent.append(("headers", payload)) or base_post(p, payload))
    bundles = []
    calls["post_bundle"] = lambda p, seq, tip, data: (
        bundles.append((seq, tip, data)) or {"ok": True})
    res = push.push_fork("http://p:8000", **calls)
    check("the sender finds the ancestor and pushes the branch blocks",
          res.get("ok") and res.get("fork") == "verifying"
          and [b[0] for b in bundles] == [2, 3, 4], (res, bundles))
    check("the announced payload carries the branch headers",
          sent and sent[0][1].get("ancestor") == 1
          and len(sent[0][1].get("headers") or []) == 3, sent)

    calls2 = common(lambda p, s: peer_headers.get(s))
    calls2["post_headers"] = lambda p, payload: {
        "ok": True, "better": True, "verifying": True, "need": []}
    blocks = []
    calls2["post_bundle"] = lambda *a: blocks.append(a) or {"ok": True}
    res2 = push.push_fork("http://p:8000", **calls2)
    check("a branch already being verified is not pushed again",
          res2.get("ok") and res2.get("fork") == "verifying" and not blocks,
          (res2, blocks))

    calls3 = common(lambda p, s: peer_headers.get(s))
    calls3["post_headers"] = lambda p, payload: {"ok": True, "better": False}
    res3 = push.push_fork("http://p:8000", **calls3)
    check("a lighter branch is not pushed",
          res3.get("ok") and res3.get("fork") == "lighter"
          and res3.get("pushed") == 0, res3)

    calls4 = common(lambda p, s: {"block_id": "x" * 64})
    res4 = push.push_fork("http://p:8000", **calls4)
    check("no common ancestor stops the fork push",
          res4.get("ok") is False
          and "no common ancestor" in res4.get("reason", ""), res4)

    calls5 = common(lambda p, s: peer_headers.get(s))
    calls5["info"] = dict(calls5["info"], forkid="e" * 64)
    res5 = push.push_fork("http://p:8000", **calls5)
    check("another genesis is never adopted",
          res5.get("ok") is False and "another genesis" in res5.get("reason", ""),
          res5)

    calls6 = common(lambda p, s: peer_headers.get(s))
    calls6["post_bundle"] = lambda p, seq, tip, data: (
        {"ok": True} if seq != 3 else {"ok": False, "reason": "bad block"})
    res6 = push.push_fork("http://p:8000", **calls6)
    check("a refusal stops the branch push",
          res6.get("ok") is False and res6.get("pushed") == 1
          and "bad block" in res6.get("reason", ""), res6)


def staged_blob_cleanup_tests(tmp):
    """Staged state copies in blobs/ are removed unless the branch is applied."""
    print("--- staged state blobs: cleanup on refusal, retry and apply ---")
    stage = os.path.join(tmp, "stg_direct")
    os.makedirs(os.path.join(stage, "states"), exist_ok=True)
    state = b"staged-wfn-content" * 8
    sha = hashlib.sha256(state).hexdigest()
    with open(os.path.join(stage, "states", f"{sha}.wfn"), "wb") as f:
        f.write(state)
    element_dir = os.path.join(tmp, "stg_direct_el")
    os.makedirs(element_dir, exist_ok=True)
    published = []
    fetch = push.staged_blob_fetcher(stage, element_dir, published)
    path = fetch("push", sha, 2)
    check("the staged fetcher publishes a copy and records its path",
          path == os.path.join(element_dir, "blobs", f"{sha}.wfn")
          and os.path.isfile(path)
          and published == [f"blobs/{sha}.wfn"], (path, published))
    published2 = []
    fetch2 = push.staged_blob_fetcher(stage, element_dir, published2)
    fetch2("push", sha, 2)
    check("an already present blob is not recorded for cleanup",
          published2 == [], published2)

    def run_branch(name, result_for, finish):
        local_dir = make_chain(tmp, name + "_local", [2, 2])
        branch_dir = make_chain(tmp, name + "_branch", [4, 2, 2])
        seen = []
        done = threading.Event()

        def fake_reorg(peer, ancestor, remote, *, fetch_block=None,
                       fetch_blob=None):
            for block in chain.list_blocks(branch_dir):
                if int(block["seq"]) <= ancestor:
                    continue
                header = chain.read_header(block["path"])
                sha = str(header["state_sha256"])
                seen.append(sha)
                fetch_blob(peer, sha, int(header["n_atoms"]))
            done.set()
            return dict(result_for)

        sync = receiver(local_dir, run_fork_reorg=fake_reorg)
        ans = sync.push_headers(header_payload(local_dir, branch_dir),
                                "10.0.0.5")
        for seq in (2, 3, 4):
            block_bytes, state_bytes = block_and_state(branch_dir, seq, tmp)
            sync.push_candidate_block(seq, ans["tip"],
                                      push.build_bundle(block_bytes,
                                                        state_bytes),
                                      "10.0.0.5")
        finish(done, sync, seen)
        return local_dir, seen

    def wait_done(done, sync, _seen):
        check("the branch verification ran",
              wait_for(lambda: done.is_set()
                       and sync._fork_running is False))

    def branch_only(local_dir, seen):
        own = {str(chain.read_header(block["path"])["state_sha256"])
               for block in chain.list_blocks(local_dir)}
        return [sha for sha in seen if sha not in own]

    local_r, seen_r = run_branch(
        "stg_reject", {"accepted": 0, "errors": ["block 2: rejected"]},
        wait_done)
    blobs_r = chain.blobs_dir(local_r)
    new_r = branch_only(local_r, seen_r)
    check("a rejected branch leaves no staged state blob in blobs/",
          bool(new_r) and all(not os.path.exists(os.path.join(blobs_r,
                                                             s + ".wfn"))
                              for s in new_r), (new_r, os.listdir(blobs_r)))
    book = blobs_mod.app_blobs()
    check("the staged blobs of a rejected branch are not pinned as used",
          bool(new_r) and all(f"blobs/{s}.wfn" not in book.used
                              for s in new_r), (new_r, list(book.used)))

    def check_busy(done, sync, _seen):
        wait_for(lambda: done.is_set() and sync._fork_running is False)
        check("a busy branch keeps its staged upload for a retry",
              done.is_set() and sync._fork_running is False
              and os.path.isdir(sync._cand_root())
              and len(os.listdir(sync._cand_root())) == 1,
              sync._cand_root())

    local_b, seen_b = run_branch(
        "stg_busy", {"accepted": 0, "errors": [], "busy": True}, check_busy)
    blobs_b = chain.blobs_dir(local_b)
    new_b = branch_only(local_b, seen_b)
    check("a busy branch drops its published state copies",
          bool(new_b) and all(not os.path.exists(os.path.join(blobs_b,
                                                             s + ".wfn"))
                              for s in new_b), (new_b, os.listdir(blobs_b)))

    local_a, seen_a = run_branch(
        "stg_apply", {"accepted": 3, "errors": []}, wait_done)
    blobs_a = chain.blobs_dir(local_a)
    check("an applied branch keeps its state blobs",
          seen_a and all(os.path.exists(os.path.join(blobs_a, s + ".wfn"))
                         for s in seen_a), (seen_a, os.listdir(blobs_a)))


def fork_log_throttle_tests():
    """Repeated fork-ranking log lines are throttled, not the gate."""
    print("--- fork ranking log throttle ---")
    seen = []
    orig = forks.log.event
    forks.log.event = lambda msg, **kw: seen.append((msg, kw))
    try:
        forks._log_fork_ranked("push:203.0.113.1", 512, 36070, 0,
                               False, now=1000.0)
        forks._log_fork_ranked("push:203.0.113.1", 512, 36070, 0,
                               False, now=1030.0)
        forks._log_fork_ranked("push:203.0.113.1", 512, 36070, 0,
                               False, now=1119.0)
        check("the first fork ranking line is logged",
              len(seen) == 1 and "claimed 512" in seen[0][0], seen)
        forks._log_fork_ranked("push:203.0.113.1", 512, 36070, 0,
                               False, now=1120.0)
        check("a repeat within 120 s is suppressed",
              len(seen) == 2 and "kept ours" in seen[1][0], seen)
        check("the second line carries the suppressed count",
              "2 repeated suppressed" in seen[1][0]
              and seen[1][1].get("suppressed") == 2, seen)
        forks._log_fork_ranked("push:203.0.113.1", 4096, 36070, 0,
                               True, now=1121.0)
        check("a changed verdict is logged at once",
              len(seen) == 3 and "worth a deep check" in seen[2][0]
              and seen[2][1].get("better") is True, seen)
        forks._log_fork_ranked("push:203.0.113.2", 512, 36070, 0,
                               False, now=1122.0)
        check("another peer has its own interval",
              len(seen) == 4 and "203.0.113.2" in seen[3][0], seen)
    finally:
        forks.log.event = orig


def main():
    push.forks.app_forks().reset()
    tmp = tempfile.mkdtemp(prefix="push_fork_")
    try:
        receiver_tests(tmp)
        staged_blob_cleanup_tests(tmp)
        fork_log_throttle_tests()
        sender_tests()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
