#!/usr/bin/env python3
"""The consensus genesis: one rule for every system, no artifact per element.

The block is built from constants in `protocol/genesis.py` (fixed nonce/time,
no DFT, no state, no coinbase). Cu and Al2O3 get different ids under the same
rule; a chain with another genesis is refused. No network, no CP2K.

Run: python3 test/test_genesis.py
"""

import hashlib
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet import chain  # noqa: E402
from dftnet.chain import genesis  # noqa: E402
from dftnet.core.elements import chemistry_for  # noqa: E402
from dftnet.protocol import consensus  # noqa: E402
from dftnet.protocol import genesis as rule
from dftnet.protocol.hashing import ZERO_HASH  # noqa: E402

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


def cfg_for(d, comp, valence, diameter=2.56):
    return {
        "element": "Cu" if comp == {"Cu": 1} else "Al2O3",
        "composition": dict(comp),
        "formula_size": sum(comp.values()),
        "chemistry": chemistry_for(comp),
        "charge": 0,
        "multiplicity": 0,
        "n_valence": valence,
        "atom_diameter": diameter,
        "output_dir": d,
    }


def main():
    cu = cfg_for("/tmp/cu", {"Cu": 1}, 11)
    al = cfg_for("/tmp/al", {"Al": 2, "O": 3}, 24)

    h_cu = rule.header_for_cfg(cu)
    h_al = rule.header_for_cfg(al)
    check("genesis seq is 1", h_cu["seq"] == 1)
    check("genesis uses the fixed nonce", h_cu["nonce"] == consensus.GENESIS_NONCE)
    check("genesis carries no dft", h_cu["dft_sha256"] == rule.EMPTY_DFT_SHA256)
    check("genesis carries no transactions", h_cu["tx_root"] == rule.EMPTY_TX_ROOT)
    check("genesis has no coinbase and no state file",
          h_cu["state_path"] == rule.GENESIS_STATE_PATH)
    check("the genesis state commits to the fixed sentence",
          h_cu["state_sha256"] == hashlib.sha256(
              rule.GENESIS_STATE_MESSAGE.encode("utf-8")).hexdigest())
    check("the genesis time is the fixed 2026-12-03",
          h_cu["created_at"] == "2026-12-03T00:00:00Z")
    check("the same rule gives another id for another composition",
          h_al["block_id"] != h_cu["block_id"])
    check("both use the same nonce/time",
          h_al["nonce"] == h_cu["nonce"] and h_al["created_at"] == h_cu["created_at"])

    with tempfile.TemporaryDirectory() as root:
        d = os.path.join(root, "Cu")
        os.makedirs(d)
        cfg = cfg_for(d, {"Cu": 1}, 11)
        res = genesis.ensure(d, cfg)
        check("an empty chain is seeded", res["seeded"] is True)
        check("the seeded id is the rule's id", res["block_id"] == rule.id_for_cfg(cfg))
        blocks = chain.list_blocks(d)
        check("exactly one block after seeding", len(blocks) == 1, str(len(blocks)))
        check("it is block 1", blocks[0]["seq"] == 1)
        v = chain.verify_chain(d, "Cu", deep=True, genesis_id=cfg["genesis_id"])
        check("the seeded chain verifies", v["ok"], v["problems"][:3])
        v = chain.verify_block(d, blocks[0]["path"], expected_seq=1,
                               expected_prev=ZERO_HASH,
                               genesis_id=cfg["genesis_id"])
        check("the genesis block verifies alone", v["ok"], v["problems"][:3])
        again = genesis.ensure(d, cfg)
        check("a second start does not write again", again["seeded"] is False)
        check("first_computed is true right after genesis",
              genesis.first_computed(cfg) is True)

        other = cfg_for(d, {"Al": 2, "O": 3}, 24)
        try:
            genesis.ensure(d, other)
            refused = False
        except genesis.GenesisError:
            refused = True
        check("a chain with another composition's genesis is refused", refused)

        v = chain.verify_block(d, blocks[0]["path"], expected_seq=1,
                               expected_prev=ZERO_HASH,
                               genesis_id=rule.id_for_cfg(other))
        check("a foreign genesis is refused by id", not v["ok"], v["problems"][:2])

    with tempfile.TemporaryDirectory() as root:
        d = os.path.join(root, "Cu")
        os.makedirs(d)
        cfg = cfg_for(d, {"Cu": 1}, 11)
        cfg["__bad"] = True
        # A legacy computed block 1 is not the special genesis.
        check("a legacy block 1 is not recognized as genesis",
              rule.is_genesis({"seq": 1, "nonce": 1}) is False)

    day = 24 * 3600
    late = consensus.GENESIS_TIME + 30 * day
    check("the first real block may come long after genesis",
          consensus.block_time_problem(late, prev_sec=consensus.GENESIS_TIME,
                                       window=[consensus.GENESIS_TIME],
                                       now_sec=late + 1) is None)
    check("the one-day bound still applies after genesis",
          consensus.block_time_problem(consensus.GENESIS_TIME + 3 * day,
                                       prev_sec=consensus.GENESIS_TIME + day,
                                       window=[consensus.GENESIS_TIME],
                                       now_sec=consensus.GENESIS_TIME + 3 * day)
          is not None)

    print(f"\n{TOTAL - FAILED}/{TOTAL} passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
