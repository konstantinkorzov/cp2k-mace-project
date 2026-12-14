#!/usr/bin/env python3
"""Regression checks for the uploaded audit pack (audit_repro.zip).

Every check is named after the repro script it comes from, so the finding and
its reproduction stay one search apart.

audit_policies2  - a policy under a wrapper must stay spendable: the branch index
                   of an `or` is read even under timelock/hashlock.
audit_nested_or  - `or` inside `or` has no valid witness: refused by the schema.
audit_replay_dft - an unauthenticated envelope must not touch the replay cache;
                   a captured envelope stays unusable after a flood; a bit-flipped
                   envelope is a ValueError (400), not an escaped InvalidTag (500).
audit_candidates - a stranger's address may not be arbitrarily long.
audit_candidates2/3 - the candidate list stays bounded (URLs and count).
No CP2K, no network.

Run: python3 test/test_audit_repro.py
"""

import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT, os.path.join(ROOT, "test")]

from _maturity import relax  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.core import netpolicy  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.master import gossip, states  # noqa: E402
from dftnet.protocol import consensus  # noqa: E402
from dftnet.transport import secure  # noqa: E402
from dftnet.wallet import store as wallet_store  # noqa: E402

RESULTS = []


def check(name, ok, extra=""):
    RESULTS.append(bool(ok))
    print(f"[{'OK ' if ok else 'FAIL'}] {name} {extra}")


def _chain_with(tmp, policies):
    """A chain whose block 1 pays one coinbase output per policy."""
    d = os.path.join(tmp, "Cu")
    os.makedirs(d, exist_ok=True)
    wfn = os.path.join(tmp, "s.wfn")
    with open(wfn, "wb") as f:
        f.write(b"x" * 1200)
    sha, rel = chain.store_blob(d, wfn)
    per = chain.COINBASE_VALUE // len(policies)
    outputs = [{"value": per, "policy": p} for p in policies]
    hdr = {"prev_id": chain.ZERO_HASH, "nonce": 1, "n_atoms": 2,
           "dim": consensus.dim_for_height(0), "atom_diameter": 2.56,
           "system": "Cu", "composition": {"Cu": 1}}
    chain.write_block(
        d, "Cu", 2, sha, rel,
        [chain.make_coinbase_outputs(1, outputs)],
        cp2k_version="audit", cp2k_build="",
        cp2k_params=dict(consensus.CP2K_PROFILE),
        dft={"energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
             "geometry": chain.expected_geometry(hdr).tolist(),
             "species": ["Cu", "Cu"]},
        nonce=1, atom_diameter=2.56, composition={"Cu": 1})
    cb = chain.read_block_txs(chain.list_blocks(d)[0]["path"])[0]
    return d, chain.txid_of(cb)


def policies(tmp):
    """audit_policies2 + audit_nested_or: a wrapper must not lock the money."""
    conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
    wa = wallet_store.create_wallet(conn, "a", "test-wallet-12")
    addr = wa.latest_key()["address"]
    pre = "11" * 32
    digest = chain.htlc_hash(bytes.fromhex(pre))

    tl_or = {"type": "timelock", "not_before": 5, "inner": {
        "type": "or", "branches": [{"type": "p2pkh", "address": addr},
                                   {"type": "p2pkh", "address": addr}]}}
    hl_or = {"type": "hashlock", "hash": digest, "inner": {
        "type": "or", "branches": [{"type": "p2pkh", "address": addr},
                                   {"type": "p2pkh", "address": addr}]}}
    nested = {"type": "or", "branches": [
        {"type": "or", "branches": [{"type": "p2pkh", "address": addr}]},
        {"type": "p2pkh", "address": addr}]}
    plain = {"type": "p2pkh", "address": addr}

    check("audit_nested_or: or inside or is refused by the schema",
          any("second or" in p for p in chain.policy_problems(nested)),
          chain.policy_problems(nested)[:2])
    check("audit_policies2: a wrapper around or is valid",
          not chain.policy_problems(tl_or) and not chain.policy_problems(hl_or))

    d, tid = _chain_with(tmp, [tl_or, hl_or, plain])

    def spend(key, height, secrets=None):
        tx = chain.build_wallet_transfer(
            wa, d, "", 1_000, height=height, confirmations=0,
            to_policy=plain, include=[key], secrets=secrets)
        if tx is None:
            return None, ["wallet could not build the spend"]
        inp = tx["inputs"][0]
        return (chain.validate_tx(tx, d, height=height, confirmations=0),
                inp)

    (ok, probs), inp = spend((tid, 0), 5)
    check("audit_policies2: timelock{or{..}} is spendable",
          ok and inp.get("branch") in (0, 1), (ok, probs[:2], inp.get("branch")))
    (ok, probs), inp = spend((tid, 1), 5, secrets={digest: pre})
    check("audit_policies2: hashlock{or{..}} is spendable",
          ok and inp.get("branch") in (0, 1) and inp.get("preimage"),
          (ok, probs[:2], inp.get("branch")))

    # The loosened rule must still refuse a field that no `or` can explain.
    plain_key = (tid, 2)
    tx = chain.build_wallet_transfer(wa, d, "", 1_000, height=5,
                                     confirmations=0, to_policy=plain,
                                     include=[plain_key])
    tx["inputs"][0]["branch"] = 0
    tx["txid"] = chain.txid_of(tx)
    ok, probs = chain.validate_tx(tx, d, height=5, confirmations=0)
    check("audit_policies2: branch on a policy without or is still refused",
          (not ok) and any("no or" in p for p in probs), probs[:2])


def replay(tmp):
    """audit_replay_dft: the cache is filled only by envelopes that open."""
    seed_a, seed_b = b"\x11" * 32, b"\x22" * 32
    priv_b, pub_b = secure.transport_keypair(seed_b)
    env = secure.seal_request(seed_a, pub_b, "POST", "/submit-result",
                              body=b'{"x":1}')
    guard = secure.ReplayGuard()
    secure.open_request(priv_b, pub_b, env, "/submit-result", guard)
    t0 = time.time()
    for i in range(2000):
        bad = {"from": "%064x" % (i + 1), "ts": int(time.time()),
               "n": env["n"], "c": "!!"}
        try:
            secure.open_request(priv_b, pub_b, bad, "/submit-result", guard)
        except ValueError:
            pass
    check("audit_replay_dft: unauthenticated envelopes do not enter the cache",
          len(guard._seen) == 1, (len(guard._seen), f"{time.time() - t0:.2f}s"))
    try:
        secure.open_request(priv_b, pub_b, env, "/submit-result", guard)
        replayed = True
    except ValueError as e:
        replayed = "replay" not in str(e)
    check("audit_replay_dft: a captured envelope is still a replay after a flood",
          not replayed)

    flipped = dict(env, c=env["c"][:-8] + ("AAAA" if env["c"][-8:] != "AAAA"
                                         else "BBBB"))
    guard2 = secure.ReplayGuard()
    reason = ""
    try:
        secure.open_request(priv_b, pub_b, flipped, "/submit-result", guard2)
    except ValueError as e:
        reason = str(e)
    check("audit_replay_dft: a bit-flipped envelope is a ValueError, not a 500",
          "does not open" in reason and not guard2._seen, reason[:60])

    long_nonce = ""
    try:
        secure.open_request(priv_b, pub_b, dict(env, n="x" * 1000),
                            "/submit-result", guard2)
    except ValueError as e:
        long_nonce = str(e)
    check("audit_replay_dft: a malformed nonce is refused before decryption",
          "nonce" in long_nonce, long_nonce[:60])


def addresses(tmp):
    """audit_candidates(2/3): a stranger's address is bounded and capped."""
    long_url = "http://" + "a" * 200_000 + ".example"
    check("audit_candidates: an oversized URL is refused",
          not netpolicy.url_allowed(long_url))
    check("audit_candidates: a normal peer URL is still allowed",
          netpolicy.url_allowed("http://127.0.0.1:8000")
          and netpolicy.url_allowed("http://10.0.0.5:8000"))
    check("audit_candidates: the metadata address stays blocked",
          not netpolicy.url_allowed("http://169.254.169.254/"))

    root = tempfile.mkdtemp(prefix="cand_")
    try:
        gossip.persist(root, [long_url, "http://10.0.0.7:8000"])
        stored = gossip.load(root)
        check("audit_candidates2: an oversized URL never reaches the file",
              stored == ["http://10.0.0.7:8000"], stored)

        for i in range(200):
            gossip.persist(root, [f"http://10.0.{i // 250}.{i % 250}:8000"])
        stored = gossip.load(root)
        size = os.path.getsize(gossip.candidates_file(root))
        check("audit_candidates3: the candidate list is capped",
              len(stored) <= gossip.MAX_CANDIDATES
              and size < 16_384, (len(stored), size))

        gossip.persist(root, ["http://10.0.0.7:8000"] * 50)
        check("audit_candidates3: the same address is not stored twice",
              len(gossip.load(root)) == len(set(gossip.load(root))))
        check("audit_candidates3: a remembered peer is not pushed out by a flood",
              "http://10.0.0.7:8000" in gossip.load(root))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def reorg_two_pass():
    """P-06 + the two-pass reorg: hashes, then physics unlocked, then apply.

    The mechanism under test (sync.reorg_from_peer): the branch is charged once
    for the peer, the deep pass runs with BUSY cleared so the node keeps working,
    nothing is stored before the whole branch verified, and the apply - the only
    part under the chain lock - runs with BUSY set again.
    """
    import threading

    from dftnet.master import peer_http, sync

    order, busy_seen = [], []
    busy = threading.Event()
    busy.set()

    class _Chain:
        blocks_count = 1

        def previous_hash(self, element_dir, seq):
            return "aa" * 32

        def read_block_bytes(self, data):
            return {"block_id": "id-" + data.decode(), "n_atoms": 2}, {}, [], []

        def truncate_chain(self, element_dir, ancestor):
            order.append("rollback")
            return [], []

        def list_blocks(self, element_dir):
            # Local work above the ancestor = blocks_count * 2^3 (v24).
            return [{"seq": i, "path": f"local-{i}", "block_id": "aa" * 32}
                    for i in range(1, self.blocks_count + 1)]

        def read_header(self, path):
            return {"block_id": "aa" * 32, "n_atoms": 2}

        def restore_blocks(self, removed):
            pass

    branch = [(2, b"two"), (3, b"three")]
    real_precheck = sync.reorg.precheck_branch
    real_fetch = peer_http.fetch_block
    real_frames = sync.frames.drop_orphan
    real_chain = sync.chain_handle
    sync.chain_handle = _Chain()
    sync.reorg.precheck_branch = lambda *a, **k: order.append("precheck")
    peer_http.fetch_block = lambda peer, seq, limit_bytes=None: dict(branch)[seq]
    sync.frames.drop_orphan = lambda removed, cfg, chain: 0

    def deep(peer, seq, head, data, **kw):
        order.append(f"deep:{seq}")
        busy_seen.append(busy.is_set())
        return True, []

    def store(peer, seq, data):
        order.append(f"store:{seq}")
        busy_seen.append(busy.is_set())
        return []

    charged = []

    def charge(peer, blocks, *, peer_units=1):
        charged.append((peer, blocks, peer_units))
        order.append("attempt" if blocks == 0 else "charge")
        return True

    try:
        res = sync.reorg_from_peer(
            "http://peer:1", 1, 3, cfg={"output_dir": "/tmp/none", "element": "Cu"},
            busy=busy, chain_lock=threading.RLock(),
            bad_peer=lambda p, why: order.append(f"bad:{why}"),
            local_head=lambda: (1, "aa" * 32),
            requeue_orphan_txs=lambda txs: order.append("requeue"),
            prune_mempool=lambda why: None, sync_stage=lambda why: None,
            block_max_bytes=1 << 20, max_blocks=64, max_bytes=1 << 24,
            deadline_sec=5, tr=lambda s: s, trf=lambda s, **k: s.format(**k),
            fetch_blob=lambda *a, **k: None,
            branch_check=deep, store_block=store, charge_branch=charge,
            deep_deadline_sec=60)
    finally:
        sync.reorg.precheck_branch = real_precheck
        peer_http.fetch_block = real_fetch
        sync.frames.drop_orphan = real_frames
        sync.chain_handle = real_chain

    check("P-06: a branch costs one attempt before the hashes and once for the CPU",
          charged == [("http://peer:1", 0, 1), ("http://peer:1", 2, 0)],
          charged)
    check("reorg: the branch is applied after the deep pass",
          order == ["attempt", "precheck", "charge", "deep:2", "deep:3",
                    "rollback", "store:2", "store:3"]
          and res.get("accepted") == 2,
          (order, res))
    check("reorg: the deep pass runs without BUSY (the node keeps working)",
          busy_seen == [False, False, True, True], busy_seen)

    # A failed deep check leaves the chain untouched and stores nothing.
    order.clear()
    busy_seen.clear()
    bad = []

    def deep_fail(peer, seq, head, data, **kw):
        order.append(f"deep:{seq}")
        return (seq != 3), ([] if seq != 3 else ["E differs"])

    sync.reorg.precheck_branch = lambda *a, **k: order.append("precheck")
    peer_http.fetch_block = lambda peer, seq, limit_bytes=None: dict(branch)[seq]
    sync.frames.drop_orphan = lambda removed, cfg, chain: 0
    sync.chain_handle = _Chain()
    try:
        res2 = sync.reorg_from_peer(
            "http://peer:1", 1, 3, cfg={"output_dir": "/tmp/none", "element": "Cu"},
            busy=busy, chain_lock=threading.RLock(),
            bad_peer=lambda p, why: bad.append(why),
            local_head=lambda: (1, "aa" * 32),
            requeue_orphan_txs=lambda txs: order.append("requeue"),
            prune_mempool=lambda why: None, sync_stage=lambda why: None,
            block_max_bytes=1 << 20, max_blocks=64, max_bytes=1 << 24,
            deadline_sec=5, tr=lambda s: s, trf=lambda s, **k: s.format(**k),
            fetch_blob=lambda *a, **k: None,
            branch_check=deep_fail, store_block=lambda p, s, d: order.append("store"),
            charge_branch=lambda p, n, peer_units=1: True,
            deep_deadline_sec=60)
    finally:
        sync.reorg.precheck_branch = real_precheck
        peer_http.fetch_block = real_fetch
        sync.frames.drop_orphan = real_frames
        sync.chain_handle = real_chain
    check("reorg: a refused deep check never reaches the chain",
          res2.get("accepted") == 0 and "rollback" not in order
          and not any(o.startswith("store") for o in order), (order, res2))

    # Our chain grew past the branch while it was verified: nothing to apply.
    sync.reorg.precheck_branch = lambda *a, **k: order.append("precheck")
    peer_http.fetch_block = lambda peer, seq, limit_bytes=None: dict(branch)[seq]
    sync.chain_handle = _Chain()
    sync.chain_handle.blocks_count = 5
    try:
        res3 = sync.reorg_from_peer(
            "http://peer:1", 1, 3, cfg={"output_dir": "/tmp/none", "element": "Cu"},
            busy=busy, chain_lock=threading.RLock(), bad_peer=lambda p, w: None,
            local_head=lambda: (5, "bb" * 32),
            requeue_orphan_txs=lambda txs: None,
            prune_mempool=lambda why: None, sync_stage=lambda why: None,
            block_max_bytes=1 << 20, max_blocks=64, max_bytes=1 << 24,
            deadline_sec=5, tr=lambda s: s, trf=lambda s, **k: s.format(**k),
            fetch_blob=lambda *a, **k: None,
            branch_check=lambda *a, **k: (True, []), store_block=lambda *a: [],
            charge_branch=lambda p, n, peer_units=1: True,
            deep_deadline_sec=60)
    finally:
        sync.reorg.precheck_branch = real_precheck
        peer_http.fetch_block = real_fetch
        sync.chain_handle = real_chain
    check("reorg: a branch we grew past is stale/heavier-less, not applied",
          (res3.get("stale") is True or res3.get("not_heavier") is True)
          and res3.get("accepted") == 0 and res3.get("errors") == [], res3)

    # The budget: one branch costs one peer attempt and `blocks` node units.
    from dftnet.master.peer_budget import PeerBudget
    b = PeerBudget()
    check("P-06: a 10-block branch fits a 6/hour per-peer limit",
          b.allow("p", 60, 6, blocks=10, peer_units=1)
          and len(b._hits) == 10 and len(b._by_peer["p"]) == 1)
    b.reset()
    check("P-06: the node-wide limit still counts every block",
          not b.allow("p", 60, 6, blocks=100) and not b._hits)


def audit_20261203():
    """Check the findings of the 2026-12-03 audit pack (HEAD 9237b29).

    A-01: a second `or` ANYWHERE on a path reused the single branch index - the
    outer `or` chose a wrapped branch, the inner one read the same number and
    sent another owner's witness into a different branch.
    A-02: `{"inputs": 5}` raised TypeError and became HTTP 500 instead of a
    rejection verdict.
    A-03: /submit-state streamed without a timeout, so a stalled client kept a
    .part file, a connection, a reserved quota and a task forever.
    """
    import asyncio

    from dftnet.protocol import crypto, pq
    seed = bytes(range(32))
    pub = crypto.public_key_from_seed(seed)
    pq_pub = pq.public_from_seed(pq.seed_from_ed25519(seed))
    a = crypto.address_v2_from_keys(pub, pq_pub)
    own = {"type": "p2pkh", "address": a}
    wrapped_tl = {"type": "or", "branches": [
        dict(own),
        {"type": "timelock", "not_before": 5,
         "inner": {"type": "or", "branches": [dict(own), dict(own)]}}]}
    wrapped_hl = {"type": "or", "branches": [
        dict(own),
        {"type": "hashlock", "hash": "11" * 32,
         "inner": {"type": "or", "branches": [dict(own), dict(own)]}}]}
    deep = {"type": "or", "branches": [
        dict(own),
        {"type": "timelock", "not_before": 5, "inner": {
            "type": "hashlock", "hash": "11" * 32, "inner": {
                "type": "or", "branches": [dict(own), dict(own)]}}}]}
    check("A-01: or under a timelock inside a branch is refused",
          any("second or" in p for p in chain.policy_problems(wrapped_tl)),
          chain.policy_problems(wrapped_tl)[:2])
    check("A-01: the same with a hashlock under a branch",
          any("second or" in p for p in chain.policy_problems(wrapped_hl)),
          chain.policy_problems(wrapped_hl)[:2])
    check("A-01: the rule is about the path, not the wrapping depth",
          any("second or" in p for p in chain.policy_problems(deep)),
          chain.policy_problems(deep)[:2])
    check("A-01: one or under a wrapper is still a valid policy",
          not chain.policy_problems({"type": "timelock", "not_before": 5,
                                     "inner": {"type": "or", "branches":
                                              [dict(own), dict(own)]}}))

    bad = {"version": consensus.TX_VERSION, "type": "transfer",
           "forkid": "11" * 32, "inputs": 5, "outputs": []}
    reason = ""
    try:
        reason = "; ".join(chain.tx_shape_problems(bad))
    except Exception as e:  # noqa: BLE001
        reason = f"raised {type(e).__name__}: {e}"
    check("A-02: an integer instead of an input list is a verdict, not 500",
          rc.has_code(chain.tx_shape_problems(bad), rc.TX_SHAPE), reason)
    check("A-02: a non-list output is caught the same way",
          rc.has_code(chain.tx_shape_problems(
              {"version": consensus.TX_VERSION, "type": "transfer",
               "forkid": "11" * 32, "inputs": [], "outputs": 7}), rc.TX_SHAPE))

    root = tempfile.mkdtemp(prefix="upload_")
    try:
        async def fast():
            yield b"abc"
            yield b"def"

        async def stalled():
            yield b"x" * 32
            await asyncio.sleep(5)
            yield b"never"

        sha, size = asyncio.run(states.stream_to_incoming(
            fast(), root, limit=1024, chunk_timeout=1.0, total_timeout=5.0))
        check("A-03: a normal upload still lands under its sha256",
              size == 6 and os.path.exists(os.path.join(root, f"{sha}.wfn")))

        timed_out = ""
        try:
            asyncio.run(states.stream_to_incoming(
                stalled(), root, limit=1024, chunk_timeout=0.2,
                total_timeout=5.0))
        except states.UploadTimeout:
            timed_out = "timeout"
        except Exception as e:  # noqa: BLE001
            timed_out = f"{type(e).__name__}: {e}"
        parts = [n for n in os.listdir(root) if n.endswith(".part")]
        check("A-03: a stalled upload is cut by the chunk timeout",
              timed_out == "timeout", timed_out)
        check("A-03: and leaves no .part file behind", not parts, parts)

        async def slow_but_alive():
            # Alive but too slow overall: each chunk is inside the window, the
            # sum is not. The overall deadline has to cut it (audit 2026-12-03, A-03).
            for _ in range(10):
                await asyncio.sleep(0.03)
                yield b"x"

        late = ""
        try:
            asyncio.run(states.stream_to_incoming(
                slow_but_alive(), root, limit=1024, chunk_timeout=1.0,
                total_timeout=0.1))
        except states.UploadTimeout:
            late = "timeout"
        except Exception as e:  # noqa: BLE001
            late = f"{type(e).__name__}: {e}"
        check("A-03: the overall deadline is enforced as well",
              late == "timeout", late)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def audit_20261204():
    """The 2026-12-04 audit pack (HEAD 68bafa9).

    A-01: the wallet signed the whole policy instead of the satisfied path, so
    `m_of_n` with `pq_sha256` under a `timelock`/`hashlock` (or chosen through
    `or`) got no policy key, and an `or` branch that was NOT taken contributed a
    participant entry: `TX_PQ_MISSING`/`TX_PQ_KEY` on a spend the protocol
    accepts.
    A-02: `_file` (a reader bookmark) was accepted from the wire and written
    into a block although `txid` does not cover it.
    A-03: a coinbase could carry 8 unchecked `pq` entries (~42 KB of free
    space).
    """
    import copy

    tmp = tempfile.mkdtemp(prefix="audit_1204_")
    try:
        # ---- A-01: the wallet signs what the policy actually requires ----
        d = os.path.join(tmp, "a01")
        os.makedirs(d, exist_ok=True)
        conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
        w = wallet_store.create_wallet(conn, "aud", "test-wallet-12")
        addr = w.latest_key()["address"]
        mn = {"type": "m_of_n", "m": 1,
              "keys": [k["public_key"] for k in w.keys()]}
        w.attach_policy_pq(mn)
        pre = "22" * 32
        digest = chain.htlc_hash(bytes.fromhex(pre))
        cases = [
            ("timelock{m_of_n(pq)}",
             {"type": "timelock", "not_before": 2, "inner": copy.deepcopy(mn)},
             {}),
            ("hashlock{m_of_n(pq)}",
             {"type": "hashlock", "hash": digest, "inner": copy.deepcopy(mn)},
             {"secrets": {digest: pre}}),
            ("or[m_of_n(pq), p2pkh]",
             {"type": "or", "branches": [copy.deepcopy(mn),
                                         {"type": "p2pkh", "address": addr}]},
             {}),
            ("or[p2pkh, m_of_n(pq)]",
             {"type": "or", "branches": [{"type": "p2pkh", "address": addr},
                                         copy.deepcopy(mn)]},
             {}),
        ]
        chain_dir, cb_tid = _chain_with(d, [p for _, p, _ in cases])
        policy_key = w.policy_pq_key(mn)["public_key"]
        for idx, (name, _policy, extra) in enumerate(cases):
            tx = chain.build_wallet_transfer(
                w, chain_dir, "", 1000, height=2, confirmations=0,
                to_policy={"type": "p2pkh", "address": addr},
                include=[(cb_tid, idx)], **extra)
            ok, probs = chain.validate_tx(tx, chain_dir, height=2,
                                          confirmations=0)
            keys = [e["key"] for e in (tx or {}).get("pq") or []]
            check(f"A-01: the wallet spends {name}", ok and not probs, probs[:1])
            if name.startswith("or[p2pkh"):
                want = w.pq_public_for(addr).hex()
            else:
                want = policy_key
            check(f"A-01: {name} carries exactly its one PQ key",
                  keys == [want], f"{len(keys)} entries")

        # ---- A-02: `_file` is not a wire field and is never stored ----
        d2 = os.path.join(tmp, "a02")
        os.makedirs(d2, exist_ok=True)
        own = {"type": "p2pkh", "address": addr}

        def put(seq, prev, coinbase, extra=()):
            hdr = {"prev_id": prev, "nonce": seq, "n_atoms": 2,
                   "dim": consensus.dim_for_height(seq - 1),
                   "atom_diameter": 2.56, "system": "Cu",
                   "composition": {"Cu": 1}}
            wfn = os.path.join(d2, f"s{seq}.wfn")
            with open(wfn, "wb") as f:
                f.write(bytes([seq]) * 1200)
            sha, rel = chain.store_blob(d2, wfn)
            chain.write_block(
                d2, "Cu", 2, sha, rel, [coinbase] + list(extra),
                cp2k_version="audit", cp2k_build="",
                cp2k_params=dict(consensus.CP2K_PROFILE),
                dft={"energy_ev": -1.0,
                     "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                     "geometry": chain.expected_geometry(hdr).tolist(),
                     "species": ["Cu", "Cu"]},
                nonce=seq, atom_diameter=2.56, composition={"Cu": 1})
            return chain.list_blocks(d2)[-1]

        b1 = put(1, chain.ZERO_HASH,
                 chain.make_coinbase_outputs(
                     1, [{"value": chain.COINBASE_VALUE, "policy": own}]))
        tid = chain.txid_of(chain.read_block_txs(b1["path"])[0])
        tx = chain.build_wallet_transfer(
            w, d2, "", 1000, height=2, confirmations=0,
            to_policy=own, include=[(tid, 0)])
        dirty = dict(tx, _file="tx-0001-transfer.json")
        check("A-02: `_file` on the wire is a shape problem",
              any("_file" in p for p in chain.tx_shape_problems(dirty)))
        b2 = put(2, b1["block_id"],
                 chain.make_coinbase_outputs(
                     2, [{"value": chain.COINBASE_VALUE, "policy": own}]),
                 extra=[dirty])
        stored = chain.read_block_txs(b2["path"])[1]
        check("A-02: the block writer drops `_file`", "_file" not in stored)
        verdict = chain.verify_chain(d2, deep=False)
        check("A-02: the chain still verifies", verdict["ok"],
              verdict["problems"][:1])

        # ---- A-03: a coinbase carries no PQ part ----
        d3 = os.path.join(tmp, "a03")
        os.makedirs(d3, exist_ok=True)
        cb = chain.make_coinbase_outputs(
            1, [{"value": chain.COINBASE_VALUE, "policy": own}])
        cb["pq"] = [{"key": "11" * 1952, "signature": "22" * 3309}]
        check("A-03: a coinbase with `pq` is a shape problem",
              any("coinbase" in p for p in chain.tx_shape_problems(cb)))
        hdr = {"prev_id": chain.ZERO_HASH, "nonce": 1, "n_atoms": 2,
               "dim": consensus.dim_for_height(0), "atom_diameter": 2.56,
               "system": "Cu", "composition": {"Cu": 1}}
        wfn = os.path.join(d3, "s1.wfn")
        with open(wfn, "wb") as f:
            f.write(b"x" * 1200)
        sha, rel = chain.store_blob(d3, wfn)
        chain.write_block(
            d3, "Cu", 2, sha, rel, [cb],
            cp2k_version="audit", cp2k_build="",
            cp2k_params=dict(consensus.CP2K_PROFILE),
            dft={"energy_ev": -1.0,
                 "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                 "geometry": chain.expected_geometry(hdr).tolist(),
                 "species": ["Cu", "Cu"]},
            nonce=1, atom_diameter=2.56, composition={"Cu": 1})
        verdict = chain.verify_chain(d3, deep=False)
        check("A-03: such a block is rejected", not verdict["ok"],
              verdict["problems"][:1])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def audit_20261205():
    """The 2026-12-05 audit: three findings in the peer/reorg/mempool path.

    F-01: pass 1 of a reorg downloaded (and wrote) a branch block's state blob
    before checking the block's own hashes - a peer could make the node write up
    to max_state_bytes(n) per structurally broken block.
    F-02: a branch above a shared ancestor was prechecked with forkid=None, so
    a transaction carrying another chain's forkid passed the cheap pass and the
    whole branch was downloaded before the deep pass refused it.
    F-03: `requeue_orphan` re-admitted transactions without applying their
    outputs, so a child of a parent in the same discarded branch was lost.
    """
    import json
    import zipfile

    from dftnet.master import mempool, reorg, sync

    tmp = tempfile.mkdtemp(prefix="audit_1205_")
    try:
        conn = wallet_store.open_db(os.path.join(tmp, "keys.db"))
        w = wallet_store.create_wallet(conn, "aud", "test-wallet-12")
        own = {"type": "p2pkh", "address": w.latest_key()["address"]}

        def put(directory, seq, outputs, extra=(), wfn=b"x" * 1200):
            """Write the next block of `directory`; returns the index row."""
            hdr = {"prev_id": chain.previous_hash(directory, seq), "nonce": seq,
                   "n_atoms": 2,
                   "dim": consensus.dim_for_height(seq - 1, 2.56, 1, n_atoms=2),
                   "atom_diameter": 2.56, "system": "Cu",
                   "composition": {"Cu": 1}, "charge": 0, "multiplicity": 1}
            path = os.path.join(tmp, f"{os.path.basename(directory)}"
                                     f"-{seq}-{len(wfn)}.wfn")
            with open(path, "wb") as f:
                f.write(wfn)
            sha, rel = chain.store_blob(directory, path)
            chain.write_block(
                directory, "Cu", 2, sha, rel,
                [chain.make_coinbase_outputs(seq, outputs)] + list(extra),
                cp2k_version="audit", cp2k_build="",
                cp2k_params=dict(consensus.CP2K_PROFILE),
                dft={"energy_ev": -1.0,
                     "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                     "geometry": chain.expected_geometry(hdr).tolist(),
                     "species": ["Cu", "Cu"]},
                nonce=seq, atom_diameter=2.56, composition={"Cu": 1})
            return chain.list_blocks(directory)[-1]

        class _Blobs:
            def mark_unused(self, rel):
                pass

            def schedule_delete(self, rel):
                pass

        def precheck(directory, branch, forkid, fetch_blob):
            cfg = {"output_dir": directory, "element": "Cu",
                   "formula_size": 1}
            reorg.precheck_branch(cfg, chain, "http://peer", 1, [(2, branch)],
                                  fetch_blob=fetch_blob, blobs=_Blobs(),
                                  forkid=forkid)

        # ---- F-01: no state download before the block's own hashes ----
        d1 = os.path.join(tmp, "f01", "Cu")
        os.makedirs(d1)
        put(d1, 1, [{"value": chain.COINBASE_VALUE, "policy": own}])
        cb = chain.txid_of(chain.read_block_txs(
            chain.list_blocks(d1)[0]["path"])[0])
        tx = chain.build_wallet_transfer(
            w, d1, "", 20_000_000, fee=100_000, height=2, confirmations=0,
            to_policy=own, include=[(cb, 0)])
        b2dir = os.path.join(tmp, "f01b", "Cu")
        shutil.copytree(d1, b2dir)
        chain.index.invalidate(b2dir)
        b2 = put(b2dir, 2, [{"value": chain.COINBASE_VALUE, "policy": own}],
                 [tx], wfn=b"z" * 4321)   # a blob our chain does not have
        with zipfile.ZipFile(b2["path"]) as z:
            names = sorted(z.namelist())
            data = {n: z.read(n) for n in names}
        header = json.loads(data["header.json"])
        header["tx_root"] = "0" * 64          # broken on purpose
        header["block_id"] = chain.block_id_of(header)
        with zipfile.ZipFile(b2["path"] + ".n", "w",
                             compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr("header.json",
                       json.dumps(header, separators=(",", ":")))
            for name in names:
                if name != "header.json":
                    z.writestr(name, data[name])
        os.replace(b2["path"] + ".n", b2["path"])
        fetched = []
        why = ""
        try:
            precheck(d1, open(b2["path"], "rb").read(), None,
                     fetch_blob=lambda *a, **k: fetched.append(a) or None)
        except Exception as e:  # noqa: BLE001
            why = str(e)
        check("F-01: a broken block is refused before its state is fetched",
              "tx_root" in why and not fetched,
              f"{why[:60]}; fetch calls {len(fetched)}")

        # ---- F-02: a branch above a shared ancestor carries our forkid ----
        d2 = os.path.join(tmp, "f02", "Cu")
        os.makedirs(d2)
        put(d2, 1, [{"value": chain.COINBASE_VALUE, "policy": own}])
        cb2 = chain.txid_of(chain.read_block_txs(
            chain.list_blocks(d2)[0]["path"])[0])
        tx2 = chain.build_wallet_transfer(
            w, d2, "", 20_000_000, fee=100_000, height=2, confirmations=0,
            to_policy=own, include=[(cb2, 0)])
        b2b = os.path.join(tmp, "f02b", "Cu")
        shutil.copytree(d2, b2b)
        chain.index.invalidate(b2b)
        row = put(b2b, 2, [{"value": chain.COINBASE_VALUE, "policy": own}],
                  [tx2])
        with zipfile.ZipFile(row["path"]) as z:
            names = sorted(z.namelist())
            data = {n: z.read(n) for n in names}
        header = json.loads(data["header.json"])
        txs = [json.loads(data[n]) for n in names if n.startswith("tx-")]
        txs[1]["forkid"] = "ab" * 32
        txs[1]["txid"] = chain.txid_of(txs[1])
        chain.sign_transaction(txs[1], w,
                               chain.utxo_set(b2b, before_seq=2), height=2)
        txs[1]["txid"] = chain.txid_of(txs[1])
        header["tx_root"] = chain.tx_root_of(txs)
        header["block_id"] = chain.block_id_of(header)
        with zipfile.ZipFile(row["path"] + ".n", "w",
                             compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr("header.json",
                       json.dumps(header, separators=(",", ":")))
            for name in names:
                if name.startswith("tx-") or name == "header.json":
                    continue
                z.writestr(name, data[name])
            for idx, item in enumerate(txs):
                z.writestr(f"tx-{idx:04d}-{item['type']}.json",
                           json.dumps(item, separators=(",", ":")))
        os.replace(row["path"] + ".n", row["path"])
        branch2 = open(row["path"], "rb").read()
        own_id = chain.forkid(b2b)
        check("F-02: the identity of a fork above 0 is OUR chain's",
              sync.branch_identity(chain, b2b, [(2, branch2)], 1) == own_id,
              f"{str(sync.branch_identity(chain, b2b, [(2, branch2)], 1))[:16]}")
        why = ""
        try:
            precheck(b2b, branch2, own_id,
                     fetch_blob=lambda *a, **k: None)
        except Exception as e:  # noqa: BLE001
            why = str(e)
        check("F-02: a foreign forkid is refused by the cheap pass",
              "another chain" in why, why[:70])

        # ---- F-03: parent and child both come back to the mempool ----
        d3 = os.path.join(tmp, "f03", "Cu")
        os.makedirs(d3)
        put(d3, 1, [{"value": chain.COINBASE_VALUE, "policy": own}])
        cb3 = chain.txid_of(chain.read_block_txs(
            chain.list_blocks(d3)[0]["path"])[0])
        cid3 = chain.forkid(d3)
        utxo3 = chain.utxo_set(d3)
        parent = chain.make_transfer([{"txid": cb3, "vout": 0}],
                                     [{"value": 20_000_000, "policy": own}],
                                     cid3)
        chain.sign_transaction(parent, w, utxo3, height=2)
        parent["txid"] = chain.txid_of(parent)
        with_parent = dict(utxo3)
        with_parent[(parent["txid"], 0)] = {
            "value": 20_000_000, "address": own["address"],
            "addresses": [own["address"]], "policy": own,
            "height": 2, "coinbase": False}
        child = chain.make_transfer([{"txid": parent["txid"], "vout": 0}],
                                    [{"value": 10_000_000, "policy": own}],
                                    cid3)
        chain.sign_transaction(child, w, with_parent, height=2)
        child["txid"] = chain.txid_of(child)
        mp = mempool.Mempool()
        got = mp.requeue_orphan([parent, child], {"output_dir": d3},
                                max_tx=100, max_bytes=10 ** 7,
                                log=lambda *a: None)
        check("F-03: a parent and its child both return to the mempool",
              got == 2 and set(mp.txs) == {parent["txid"], child["txid"]},
              f"added {got} of 2")

        # ---- F-08: the resolved address is checked, not only the spelling ----
        check("F-08: a metadata address is refused",
              not netpolicy.fetch_allowed("http://169.254.169.254/latest"))
        check("F-08: an IPv6 link-local literal is refused",
              not netpolicy.fetch_allowed("http://[fe80::1]/"))
        link_local = [("AF_INET", None, None, "", ("169.254.169.254", 0))]
        loopback = [("AF_INET", None, None, "", ("127.0.0.1", 0))]
        check("F-08: a name resolving to metadata is refused",
              not netpolicy.fetch_allowed("http://peer.example:8000",
                                          resolver=lambda h, p: link_local))
        check("F-08: localhost stays allowed (the LAN is by design)",
              netpolicy.fetch_allowed("http://peer.example:8000",
                                      resolver=lambda h, p: loopback))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def audit_20261206():
    """Regression checks for the external audit of 2026-12-06."""
    print("\n--- audit 2026-12-06: SSRF, binding, deadlines, seed, zip "
          "members ---")
    import io
    import zipfile

    from dftnet.master import acceptance, forks, peer_http
    from dftnet.master import blocks as master_blocks

    # A-01: no outgoing peer request may follow a redirect.
    seen = []

    class _Resp:
        status_code = 302
        content = b""
        headers = {}
        text = ""

        def json(self):
            return {}

    class _FakeRequests:
        def get(self, url, **kw):
            seen.append(("get", kw))
            return _Resp()

        def post(self, url, **kw):
            seen.append(("post", kw))
            return _Resp()

    saved_requests = peer_http.requests
    peer_http.requests = _FakeRequests()
    try:
        peer_http.get("http://127.0.0.1:9/chain/height")
        peer_http.post("http://127.0.0.1:9/chain/announce", json_body={})
    finally:
        peer_http.requests = saved_requests
    check("A-01: peer GET/POST never follow redirects",
          len(seen) == 2 and all(kw.get("allow_redirects") is False
                                 for _m, kw in seen), seen)

    # A-03: a claimed binding is checked even without e_isolated_atom_ev.
    dft = {"energy_ev": -100.0,
           "forces_ev_ang": [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]],
           "e_binding_per_atom_ev": 999.0}
    res = {"energy_ev": -100.0,
           "forces_ev_ang": [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]],
           "props": {}}
    problems, _bad = acceptance.recompute_mismatch(
        dft, res, e_iso=-50.0, expected_n=2, tol_energy_ev=0.02,
        tol_prop={}, tol_force_ev_ang=0.02)
    check("A-03: a foreign e_binding is rejected without the optional field",
          any("e_binding_per_atom_ev" in p for p in problems), problems[:2])

    # A-05: the header walk has a wall-clock deadline.
    class _FakeChain:
        def list_blocks(self, _d):
            return [{"seq": i, "block_id": f"{i:064x}"}
                    for i in range(1, 101)]

        def forkid(self, _d):
            return "a" * 64

    res = forks.observe_peer_tip(
        cfg={"output_dir": "/tmp/none", "element": "Cu"},
        chain=_FakeChain(), peer="http://peer:8000", remote=164,
        peer_head="b" * 64,
        fetch_header=lambda _p, s: {"seq": s, "block_id": "b" * 64,
                                    "prev_id": "c" * 64},
        deadline_sec=0)
    check("A-05: header ranking stops on its deadline",
          not res.get("ok") and "exceeded" in str(res.get("reason")), res)

    # A-06: the master's seed wins over the worker payload.
    cfg = {"element": "Cu", "composition": {"Cu": 1},
           "atom_diameter": 2.56, "charge": 0}
    dft = master_blocks.dft_payload(
        {"energy_ev": -1.0, "state": {}},
        {"seed": "attacker-chosen"}, cfg, 1, "master-seed")
    check("A-06: geometry_seed comes from the task, not the payload",
          dft.get("geometry_seed") == "master-seed", dft.get("geometry_seed"))

    # A-09: a block zip carries only header.json, dft.json and tx-*.json.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("header.json", "{}")
        z.writestr("evil.txt", b"x")
    try:
        chain.read_block_bytes(buf.getvalue())
        extra_rejected = False
    except ValueError:
        extra_rejected = True
    check("A-09: an unexpected zip member is refused", extra_rejected)

    # A-02: the deep pass does not re-check structure against the local chain.
    from dftnet.master import peer_blocks

    captured = {}
    saved_accept = peer_blocks.accept_peer_block

    def _fake_accept(*_a, **kw):
        captured.update(kw)
        return True, []

    class _Lock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    empty = lambda *a, **k: None  # noqa: E731
    wiring = peer_blocks.PeerBlockWiring(
        cfg={}, chain_lock=_Lock(), bad_peer=empty, fetch_blob=empty,
        blobs=empty, verify_busy=RuntimeError, tol_prop={},
        tol_force_ev_ang=0.1, slot=_Lock, cp2k_run=empty, budget_ok=None,
        budget_error=RuntimeError, timeout_sec=1)
    peer_blocks.accept_peer_block = _fake_accept
    try:
        wiring.check_branch_block("http://peer", 2, "a" * 64, b"x")
    finally:
        peer_blocks.accept_peer_block = saved_accept
    check("A-02: the deep pass trusts the branch precheck (no local re-check)",
          captured.get("structure_checked") is True, captured)

    # A-04: index parity compares policy/owners, and a corrupted row is rebuilt.
    import json as _json
    import sqlite3

    tmp = tempfile.mkdtemp(prefix="audit_parity_")
    try:
        d = os.path.join(tmp, "Cu")
        os.makedirs(d)
        conn = wallet_store.open_at(tmp)
        w = wallet_store.create_wallet(conn, "audit-parity", "AuditOnly-2026")
        keys = [w.latest_key()["public_key"]] + [
            w.add_key()["public_key"] for _ in range(2)]
        policy = {"type": "m_of_n", "m": 2,
                  "keys": [k.lower() for k in keys]}
        wfn = os.path.join(d, "s.wfn")
        open(wfn, "wb").write(b"x" * 1200)
        sha, rel = chain.store_blob(d, wfn)
        hdr = {"prev_id": chain.ZERO_HASH, "nonce": 1, "n_atoms": 2,
               "dim": consensus.dim_for_height(0), "atom_diameter": 2.56,
               "system": "Cu", "composition": {"Cu": 1}}
        chain.write_block(
            d, "Cu", 2, sha, rel,
            [chain.make_coinbase_outputs(1, [{"value": 50_000_000,
                                              "policy": policy}])],
            cp2k_version="audit", cp2k_build="",
            cp2k_params=dict(consensus.CP2K_PROFILE),
            dft={"energy_ev": -1.0,
                 "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                 "geometry": chain.expected_geometry(hdr).tolist(),
                 "species": ["Cu", "Cu"]},
            nonce=1, atom_diameter=2.56, composition={"Cu": 1})
        check("A-04: the intact index passes parity",
              chain.index.assert_parity(d).get("ok") is True)
        db = os.path.join(d, "index.db")
        con = sqlite3.connect(db)
        txid, vout = con.execute("SELECT txid, vout FROM utxo").fetchone()
        con.execute("UPDATE utxo SET policy=? WHERE txid=? AND vout=?",
                    (_json.dumps({"type": "p2pkh",
                                  "address": w.latest_key()["address"]},
                                 sort_keys=True), txid, vout))
        con.commit()
        con.close()
        par = chain.index.assert_parity(d)
        check("A-04: a corrupted policy is caught and rebuilt",
              par.get("ok") is False and par.get("rebuilt") is True, par)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def audit_20261208():
    """Regressions for the external audit of 2026-12-08 (HEAD b691640)."""
    print("\n--- audit 2026-12-08: structural gate on sync/push, push pause, "
          "snapshot cache, install gate ---")
    import hashlib
    import io
    import json
    import threading
    import zipfile

    from dftnet.chain import utxo_commit
    from dftnet.master import peer_blocks as pb
    from dftnet.master import push as push_mod
    from dftnet.protocol import crypto
    from dftnet.protocol import pq as pq_sig

    tmp = tempfile.mkdtemp(prefix="audit_1208_")
    try:
        element = "Cu"
        d = os.path.join(tmp, element)
        os.makedirs(d)
        seed = bytes(range(32))
        pub = crypto.public_key_from_seed(seed)
        pq_pub = pq_sig.public_from_seed(pq_sig.seed_from_ed25519(seed))
        addr = crypto.address_v2_from_keys(pub, pq_pub)

        def add_block(directory, seq, value=chain.COINBASE_VALUE):
            state = f"state-{seq}".encode()
            sha = hashlib.sha256(state).hexdigest()
            prev = (chain.ZERO_HASH if seq == 1 else
                    chain.list_blocks(directory)[-1]["block_id"])
            hdr = {"prev_id": prev, "nonce": seq, "n_atoms": 2,
                   "dim": consensus.dim_for_height(seq - 1),
                   "atom_diameter": 2.56, "system": element,
                   "composition": {element: 1}}
            dft = {"energy_ev": -1.0,
                   "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                   "geometry": chain.expected_geometry(hdr).tolist(),
                   "species": [element, element]}
            path = chain.write_block(
                directory, element, 2, sha, f"blobs/{sha}.wfn",
                [chain.make_coinbase(seq, addr, value)],
                cp2k_version="audit", cp2k_build="",
                cp2k_params=dict(consensus.CP2K_PROFILE), dft=dft,
                nonce=seq, atom_diameter=2.56, composition={element: 1})
            return path, sha, state

        add_block(d, 1)
        head = chain.list_blocks(d)[-1]["block_id"]
        block1 = chain.read_header(chain.list_blocks(d)[-1]["path"])

        # The forged block lives in a COPY of the chain: write_block itself does
        # not enforce the coinbase cap, so the block is structurally valid.
        scratch = os.path.join(tmp, "scratch", element)
        shutil.copytree(d, scratch)
        path2, sha2, state2 = add_block(scratch, 2, value=10 ** 9)
        with open(path2, "rb") as f:
            forged = f.read()

        class _Blobs:
            def mark_used(self, rel):
                pass

            def schedule_delete(self, rel):
                pass

        bad_peers = []
        cfg = {"output_dir": d, "element": element,
               "composition": {element: 1}, "formula_size": 1,
               "charge": int(block1.get("charge") or 0),
               "atom_diameter": 2.56, "chemistry": block1.get("chemistry"),
               "genesis_id": head}
        ctx = pb.PeerBlockContext(
            cfg=cfg, chain_lock=threading.RLock(),
            bad_peer=lambda p, w: bad_peers.append(w),
            fetch_blob=lambda *a, **k: None,
            peer_run=lambda *a, **k: {}, blobs=_Blobs(),
            verify_busy=RuntimeError, tol_prop={}, tol_force_ev_ang=0.1,
            dft_status=None)

        # C-1: both pull catch-up and push go through this function with
        # verify_dft=False; the early return used to write the block unchecked.
        ok, why = pb.accept_peer_block("http://peer:1", 2, head, forged,
                                       ctx=ctx, verify_dft=False)
        check("C-1: the structural path refuses a forged coinbase",
              not ok and any("coinbase" in str(w).lower() for w in why), why[:2])
        check("C-1: the forged block did not extend the chain",
              len(chain.list_blocks(d)) == 1, len(chain.list_blocks(d)))

        def _patch_header(data: bytes) -> bytes:
            src = zipfile.ZipFile(io.BytesIO(data))
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w") as z:
                for name in src.namelist():
                    member = src.read(name)
                    if name == "header.json":
                        hdr = json.loads(member)
                        hdr["block_id"] = "0" * 64
                        member = json.dumps(hdr).encode()
                    z.writestr(name, member)
            return out.getvalue()

        ok, why = pb.accept_peer_block("http://peer:1", 2, head,
                                       _patch_header(forged), ctx=ctx,
                                       verify_dft=False)
        check("C-1: a zero block_id is refused on the structural path",
              not ok and any("block_id" in str(w) for w in why), why[:2])

        # H-1: the pause flag is set only after an ACCEPTED block.
        ps = push_mod.PushSync(
            cfg={"output_dir": d, "element": element, "peers": []},
            client=lambda: None,
            local_head=lambda: (1, head),
            peer_wiring=lambda: ctx, busy=threading.Event(),
            verify_busy=RuntimeError, budget_error=RuntimeError,
            prune_mempool=lambda *a: None, sync_stage=lambda *a: None,
            block_max_bytes=lambda: 1 << 20)
        res = ps.push_block(2, b"x", "203.0.113.9", height=10 ** 9)
        check("H-1: one bad POST does not pause task issuing",
              not res.get("ok") and not ps.is_syncing(), res)

        # H-2: a repeated snapshot/proof is served from the cache, not by
        # rebuilding the set (the fallback must not run again).
        snap1 = chain.snapshot(d, 1)
        key = snap1["entries"][0]["key"]
        prf1 = chain.proof(d, 1, key)
        real_state = utxo_commit._utxo_at
        utxo_commit._utxo_at = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("the set was rebuilt again"))
        try:
            snap2 = chain.snapshot(d, 1)
            prf2 = chain.proof(d, 1, key)
        finally:
            utxo_commit._utxo_at = real_state
        check("H-2: a repeated snapshot is served from the cache",
              snap2 == snap1 and snap1.get("ok"), snap2.get("reason"))
        check("H-2: a repeated proof reuses the cached trie",
              prf1.get("ok") and prf2.get("ok")
              and prf1["path"] == prf2["path"], prf2.get("reason"))

        # L-2: a library install without a status must fail closed.
        res = chain.apply_snapshot(d, snap1)
        check("L-2: install without a verification status is refused",
              not res.get("ok"), res)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def audit_20261209():
    """Regressions for the external audit of 2026-12-09 (HEAD 10b59c0)."""
    print("\n--- audit 2026-12-09: index fast path, push state, lazy fallback, "
          "proof entry, snapshot bytes ---")
    import hashlib
    import io
    import json
    import threading
    import zipfile

    from dftnet.chain import files_views
    from dftnet.master import lazy_verify
    from dftnet.master import push as push_mod

    tmp = tempfile.mkdtemp(prefix="audit_1209_")
    element = "Cu"

    def build(directory, count):
        os.makedirs(directory, exist_ok=True)
        for seq in range(1, count + 1):
            state = f"state-{seq}".encode()
            sha = hashlib.sha256(state).hexdigest()
            prev = (chain.ZERO_HASH if seq == 1 else
                    chain.list_blocks(directory)[-1]["block_id"])
            hdr = {"prev_id": prev, "nonce": seq, "n_atoms": 2,
                   "dim": consensus.dim_for_height(seq - 1),
                   "atom_diameter": 2.56, "system": element,
                   "composition": {element: 1}}
            dft = {"energy_ev": -1.0,
                   "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                   "geometry": chain.expected_geometry(hdr).tolist(),
                   "species": [element, element]}
            chain.write_block(
                directory, element, 2, sha, f"blobs/{sha}.wfn",
                [chain.make_coinbase_outputs(
                    seq, [{"value": chain.COINBASE_VALUE,
                           "policy": {"type": "p2pkh",
                                      "address": "dft1" + "q" * 59}}])],
                cp2k_version="audit", cp2k_build="",
                cp2k_params=dict(consensus.CP2K_PROFILE), dft=dft,
                nonce=seq, atom_diameter=2.56, composition={element: 1})
        return directory

    try:
        # H-01: a populated index is the fast path; a file replay is the
        # fallback and must not run for a read-only snapshot/proof.
        d = build(os.path.join(tmp, "h01", element), 3)
        chain.utxo_set(d)                       # fill/sync the index
        real_files = files_views.utxo_set_files

        def _no_files(*_a, **_k):
            raise RuntimeError("files replay must not run")

        files_views.utxo_set_files = _no_files
        try:
            snap = chain.snapshot(d, 3)
            key = snap.get("entries", [{}])[0].get("key", "")
            prf = chain.proof(d, 3, key) if key else {"ok": False}
        finally:
            files_views.utxo_set_files = real_files
        check("H-01: snapshot uses the index, not a files replay",
              snap.get("ok") and snap.get("count") == 3, snap.get("reason"))
        check("H-01: proof uses the index too", prf.get("ok"), prf.get("reason"))

        # M-01: a corrupted policy column (count/sum unchanged) must not be
        # served as a proof entry; the files are the independent source.
        d = build(os.path.join(tmp, "m01", element), 2)
        snap = chain.snapshot(d, 2)
        key = snap["entries"][0]["key"]
        con = chain.index._connect(d)
        try:
            with con:
                con.execute("UPDATE utxo SET policy=? WHERE txid=? AND vout=?",
                            (json.dumps({"type": "p2pkh",
                                         "address": "dft1" + "p" * 59}),
                             *key.rsplit(":", 1)[0:1], int(key.rsplit(":", 1)[1])))
        finally:
            con.close()
        prf = chain.proof(d, 2, key)
        ok_proof = bool(prf.get("ok")) and chain.verify_proof(
            key, prf.get("entry") or {}, prf.get("path") or [],
            prf.get("utxo_root") or "")
        check("M-01: a proof never carries an index record its root rejects",
              ok_proof, prf.get("reason") or prf.get("entry"))

        # H-02: a rejected push leaves no state blob and no temp file.
        d = build(os.path.join(tmp, "h02", element), 1)
        head = chain.list_blocks(d)[-1]["block_id"]
        state = b"S" * (1024 * 1024)
        sha = hashlib.sha256(state).hexdigest()
        hdr = {"version": consensus.BLOCK_VERSION, "seq": 2, "system": element,
               "prev_id": head, "n_atoms": 2000,  # off the schedule: refused
               "state_sha256": sha, "state_path": f"blobs/{sha}.wfn",
               "dft_sha256": "0" * 64, "tx_root": "0" * 64,
               "utxo_root": "0" * 64, "block_id": "0" * 64,
               "atom_diameter": "2.560", "composition": {element: 1}}
        inner = io.BytesIO()
        with zipfile.ZipFile(inner, "w") as z:
            z.writestr("header.json", json.dumps(hdr))
            z.writestr("dft.json", "{}")
        bundle = push_mod.build_bundle(inner.getvalue(), state)

        class _CtxBlobs:
            def mark_used(self, rel):
                pass

            def schedule_delete(self, rel):
                pass

        from dataclasses import dataclass

        @dataclass
        class _Wiring:
            fetch_blob: object
            blobs: object

            def accept(self, *_a, **_k):
                return False, ["n_atoms 2000 != schedule 2 (test refusal)"]

        ps = push_mod.PushSync(
            cfg={"output_dir": d, "element": element, "peers": []},
            client=lambda: None, local_head=lambda: (1, head),
            peer_wiring=lambda: _Wiring(None, _CtxBlobs()),
            busy=threading.Event(),
            verify_busy=RuntimeError, budget_error=RuntimeError,
            prune_mempool=lambda *a: None, sync_stage=lambda *a: None,
            block_max_bytes=lambda: 8 << 20)
        res = ps.push_block(2, bundle, "203.0.113.7", height=0)
        blobs_dir = chain.blobs_dir(d)
        leftovers = [n for n in os.listdir(blobs_dir) if n.endswith(".wfn")
                     or ".push-" in n] if os.path.isdir(blobs_dir) else []
        check("H-02: a rejected push is refused",
              not res.get("ok"), res)
        check("H-02: a rejected push leaves no state behind",
              leftovers == [], leftovers)

        # H-03: a proven lie at the head rolls the chain back to the last
        # verified block, so task issuing resumes.
        d = build(os.path.join(tmp, "h03", element), 2)
        blocks = chain.list_blocks(d)
        verified_id = blocks[0]["block_id"]

        class _Status:
            def is_verified(self, seq, block_id=None):
                return int(seq) == 1 and block_id == verified_id

            def mark(self, *a, **k):
                pass

            def drop_above(self, seq):
                return 0

        cfg = {"output_dir": d, "dft_status": _Status(), "peers": []}
        verifier = lazy_verify.LazyVerifier(cfg, chain, lambda: None)
        check("H-03: a transient refusal is not a lie",
              verifier._proven_lie(["busy: all slots"]) is False
              and verifier._proven_lie(["peer did not give blob abc"]) is False)
        check("H-03: a recomputation mismatch is a proven lie",
              verifier._proven_lie(["energy differs by 1e6 eV"]) is True)
        recovered = verifier._recover(2, "energy differs")
        head_after = chain.list_blocks(d)[-1]
        check("H-03: the unverified tail is dropped",
              recovered and head_after["seq"] == 1
              and head_after["block_id"] == verified_id, head_after["seq"])
        check("H-03: the head is verified again", cfg["dft_status"].is_verified(
            1, head_after["block_id"]))
        check("H-03: recovery is rate limited",
              verifier._recover(2, "again") is False)

        # The hook inside _verify: a failed recomputation at the head triggers
        # the same rollback without an operator.
        d = build(os.path.join(tmp, "h03b", element), 2)
        blocks = chain.list_blocks(d)
        verified_id = blocks[0]["block_id"]

        class _Status2:
            def is_verified(self, seq, block_id=None):
                return int(seq) == 1 and block_id == verified_id

            def mark(self, *a, **k):
                pass

            def drop_above(self, seq):
                return 0

        class _Wiring2:
            def accept(self, *_a, **_k):
                return False, ["energy differs: claimed -123456 eV"]

        verifier2 = lazy_verify.LazyVerifier(
            {"output_dir": d, "dft_status": _Status2(), "peers": []},
            chain, lambda: _Wiring2())
        verifier2._verify(2, blocks)
        check("H-03: a failed verification triggers the rollback",
              chain.list_blocks(d)[-1]["seq"] == 1)

        # A head that never gets its blob is not a proven lie, but it must not
        # pause the node forever either: after MAX_TRANSIENT_TRIES the tail is
        # dropped as well.
        d = build(os.path.join(tmp, "h03c", element), 2)
        blocks = chain.list_blocks(d)
        verified_id = blocks[0]["block_id"]

        class _Status3:
            def is_verified(self, seq, block_id=None):
                return int(seq) == 1 and block_id == verified_id

            def mark(self, *a, **k):
                pass

            def drop_above(self, seq):
                return 0

        class _Wiring3:
            def accept(self, *_a, **_k):
                return False, ["peer did not give blob abc"]

        verifier3 = lazy_verify.LazyVerifier(
            {"output_dir": d, "dft_status": _Status3(), "peers": []},
            chain, lambda: _Wiring3())
        for _ in range(lazy_verify.LazyVerifier.MAX_TRANSIENT_TRIES - 1):
            verifier3._verify(2, blocks)
        check("H-03: a missing blob is tolerated for a while",
              chain.list_blocks(d)[-1]["seq"] == 2)
        verifier3._verify(2, blocks)
        check("H-03: after the transient grace the tail is dropped",
              chain.list_blocks(d)[-1]["seq"] == 1)

        # L-01: the snapshot byte budget is the real serialized size, not
        # count * 400 (a 4 KiB policy undercharged ~10x).
        d = build(os.path.join(tmp, "l01", element), 1)
        from dftnet.master.http import chain_routes
        charged = []

        class _RouteCtx:
            cfg = {"output_dir": d}

            class chain:
                snapshot = staticmethod(chain.snapshot)

            def client_ip(self, request):
                return "198.51.100.1"

            def read_per_min(self):
                return 120

            def ip_rate_ok(self, *a):
                return True

            def bytes_rate_ok(self, kind, ip, size):
                charged.append(size)
                return True

            def tr(self, text):
                return text

            def trf(self, text, **kw):
                return text.format(**kw)

        old = chain_routes._CTX
        chain_routes._CTX = _RouteCtx()
        try:
            out = chain_routes.utxo_snapshot(seq=1, request=object())
        finally:
            chain_routes._CTX = old
        real = len(json.dumps(out, ensure_ascii=False).encode("utf-8"))
        check("L-01: the charged snapshot size is the serialized size",
              charged and charged[0] == real, (charged, real))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    relax()
    tmp = tempfile.mkdtemp(prefix="audit_repro_")

    tmp = tempfile.mkdtemp(prefix="audit_repro_")
    try:
        policies(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    replay(tmp)
    addresses(tmp)
    reorg_two_pass()
    audit_20261203()
    audit_20261204()
    audit_20261205()
    audit_20261206()
    audit_20261208()
    audit_20261209()
    passed = sum(RESULTS)
    print("\n" + "=" * 60)
    print(f"TOTAL: {passed}/{len(RESULTS)} checks passed")
    print("=" * 60)
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
