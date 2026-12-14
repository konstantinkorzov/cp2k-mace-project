#!/usr/bin/env python3
"""Audit regressions (2026-12-14): durability, cache bounds and the payout.

Run: python3 test/test_v301_audit.py
"""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet import chain  # noqa: E402
from dftnet.chain.verify import template_coinbase_problems  # noqa: E402
from dftnet.master import templates as mt  # noqa: E402
from dftnet.protocol import consensus, crypto, pq  # noqa: E402
from dftnet.protocol import geometry_v301 as draw  # noqa: E402
from dftnet.protocol import template as tpl  # noqa: E402

TOTAL = 0
FAILED = 0
BASE = "ab" * 32


def check(name, cond, detail=""):
    """One named check with a counter."""
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def payable(seed_byte):
    """A valid payable address from one byte."""
    seed = bytes([seed_byte]) * 32
    return crypto.address_v2_from_keys(
        crypto.public_key_from_seed(seed),
        pq.public_from_seed(pq.seed_from_ed25519(seed)))


WORKER = payable(0x22)
ASSEMBLER = payable(0x44)


def make(nonce=91):
    """A valid v30.1 template paying the worker."""
    return tpl.make_template(system="Cu", composition={"Cu": 1}, dim=3,
                             n_atoms=4, nonce=nonce, base_id=BASE,
                             worker_address=WORKER)


def main():
    """Run the audit regressions; returns the process code."""
    tmp = tempfile.mkdtemp(prefix="v301_audit_")
    print("--- a verified result survives a master restart ---")
    q = mt.ResultQueue(os.path.join(tmp, "queue.json"))
    template = make()
    species, points = draw.expected_template_geometry(template)
    fp = mt.template_fingerprint(template, 0, 1)
    q.add(template, {"template": template, "geometry": points.tolist(),
                     "species": species, "state_sha256": "ab" * 32}, fp,
          {"valid": True, "state_sha256": "ab" * 32})
    reloaded = mt.ResultQueue(os.path.join(tmp, "queue.json"))
    written = []
    out = mt.assemble_ready(
        reloaded, counts_fn=lambda: {}, floor_n=2, formula_size=1,
        allowed_bases_fn=lambda: {BASE}, known_fn=lambda: [], charge=0,
        multiplicity=1, multiplicity_fn=lambda n: 1,
        assemble=lambda item: written.append(item) or "block-1")
    check("a reloaded queue still carries its CP2K verdict",
          bool(out) and out[0].get("status") == "written", out)

    print("--- a stuck queue item is dropped, not retried for ever ---")
    stuck = mt.ResultQueue()
    t2 = make(nonce=92)
    species2, points2 = draw.expected_template_geometry(t2)
    fp2 = mt.template_fingerprint(t2, 0, 1)
    stuck.add(t2, {"template": t2, "geometry": points2.tolist(),
                   "species": species2, "state_sha256": "cd" * 32}, fp2,
              {"valid": True, "state_sha256": "cd" * 32})
    outcomes = []
    for _ in range(mt.MAX_ASSEMBLY_ATTEMPTS):
        out = mt.assemble_ready(
            stuck, counts_fn=lambda: {}, floor_n=2, formula_size=1,
            allowed_bases_fn=lambda: {BASE}, known_fn=lambda: [], charge=0,
            multiplicity=1, multiplicity_fn=lambda n: 1,
            assemble=lambda item: None)
        outcomes.append(out[0].get("status"))
    check("the first failed assembly keeps the result",
          outcomes[0] == "failed", outcomes)
    check("after N attempts the item is dropped",
          outcomes[-1] == "dropped" and len(stuck) == 0, outcomes)

    print("--- the prefix cache is bounded by the chain, not the history ---")
    heads = []

    class Fake:
        """A chain of one block that changes its head on every call."""

        @staticmethod
        def list_blocks(_d):
            return [dict(heads[-1])] if heads else []

        @staticmethod
        def read_block(path):
            return ({"charge": 0, "multiplicity": 1},
                    {"geometry": [], "species": []}, [], {})

    real = (mt.chain_mod.list_blocks, mt.chain_mod.read_block)
    mt.chain_mod.list_blocks = Fake.list_blocks
    mt.chain_mod.read_block = Fake.read_block
    try:
        mt._PREFIX_CACHE.clear()
        for i in range(5):
            path = os.path.join(tmp, f"b{i}.zip")
            open(path, "wb").close()
            heads.append({"path": path, "block_id": f"{i:064x}", "seq": i})
            mt.prefix_fingerprints(tmp)
    finally:
        mt.chain_mod.list_blocks, mt.chain_mod.read_block = real
    check("one cache entry per chain, not one per head",
          len(mt._PREFIX_CACHE) == 1, len(mt._PREFIX_CACHE))

    print("--- the coinbase pays the worker ---")
    reward = consensus.REWARD_VALUE

    def policy(address):
        return {"type": "p2pkh", "address": address}

    header = {"template_hash": "cd" * 32, "base": BASE,
              "worker_address": WORKER, "n_atoms": 4, "dim": 3,
              "system": "Cu", "composition": {"Cu": 1}, "nonce": 1}
    self_paid = [{"type": "coinbase", "outputs": [
        {"value": reward, "policy": policy(WORKER)},
        {"value": reward, "policy": policy(WORKER)}]}]
    check("a self-assembling worker may be paid twice (reward + remainder)",
          not template_coinbase_problems(header, self_paid),
          template_coinbase_problems(header, self_paid))
    one = [{"type": "coinbase", "outputs": [
        {"value": reward, "policy": policy(WORKER)},
        {"value": chain.subsidy_for(4) - reward,
         "policy": policy(ASSEMBLER)}]}]
    check("one payment plus one remainder is accepted",
          not template_coinbase_problems(header, one),
          template_coinbase_problems(header, one))
    unpaid = [{"type": "coinbase", "outputs": [
        {"value": reward, "policy": policy(ASSEMBLER)}]}]
    check("a coinbase that does not pay the worker is refused",
          bool(template_coinbase_problems(header, unpaid)))

    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
