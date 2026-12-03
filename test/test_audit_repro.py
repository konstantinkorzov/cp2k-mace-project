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
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet import chain  # noqa: E402
from dftnet.core import netpolicy  # noqa: E402
from dftnet.master import gossip  # noqa: E402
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
    wa = wallet_store.create_wallet(conn, "a", "root")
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
          any("or inside or" in p for p in chain.policy_problems(nested)),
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


def main():
    tmp = tempfile.mkdtemp(prefix="audit_repro_")
    try:
        policies(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    replay(tmp)
    addresses(tmp)
    passed = sum(RESULTS)
    print("\n" + "=" * 60)
    print(f"TOTAL: {passed}/{len(RESULTS)} checks passed")
    print("=" * 60)
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
