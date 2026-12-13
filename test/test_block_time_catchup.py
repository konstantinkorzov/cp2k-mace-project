#!/usr/bin/env python3
"""Block time after a long idle: the master steps toward the wall clock.

Implementation rule (TODO 0.1): created_at = min(now, prev + STEP), never
<= prev, so the consensus bound "<= 1 day after the previous block" holds and
the chain can be continued after days of downtime. The rule itself is unchanged.

Run: python3 test/test_block_time_catchup.py
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet import chain  # noqa: E402
from dftnet.chain import blocks as blocks_mod  # noqa: E402
from dftnet.protocol import consensus  # noqa: E402

TOTAL = 0
FAILED = 0
T0 = 1_700_000_000          # far in the past, so "ahead of now" is not triggered
DAY = 86400


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def write_at(d: str, now: int, nonce: int) -> dict:
    seq = chain.next_seq(d)
    sha, rel = chain.store_blob(d, _blob(d, seq))
    hdr = {"prev_id": chain.previous_hash(d, seq), "nonce": nonce,
           "n_atoms": 2, "dim": consensus.dim_for_height(seq - 1, 2.56, 1),
           "atom_diameter": 2.56, "system": "Cu", "composition": {"Cu": 1}}
    original = blocks_mod.time.time
    blocks_mod.time.time = lambda: now
    try:
        path = chain.write_block(
            d, "Cu", 2, sha, rel,
            [chain.make_coinbase_outputs(seq, [{
                "value": chain.COINBASE_VALUE,
                "address": "dft1qgpvudr9h5uljfnyyv5cunu5kmyz8636lq8ywxwr5xm9ccfnnzqj2mj97v9"}])],
            cp2k_version="audit", cp2k_build="",
            cp2k_params=dict(consensus.CP2K_PROFILE),
            dft={"energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                 "geometry": chain.expected_geometry(hdr).tolist(),
                 "species": ["Cu", "Cu"]},
            nonce=nonce, dim=hdr["dim"], atom_diameter=2.56,
            composition={"Cu": 1})
    finally:
        blocks_mod.time.time = original
    return chain.read_block(path)[0]


def _blob(d: str, seq: int) -> str:
    path = os.path.join(os.path.dirname(d), f"state-{seq}.wfn")
    with open(path, "wb") as f:
        f.write((f"blob-{seq}".encode() * 200)[:1500])
    return path


def created(header: dict) -> int:
    from dftnet.protocol.block import parse_block_time
    return int(parse_block_time(header["created_at"]))


def main():
    tmp = tempfile.mkdtemp(prefix="catchup_")
    try:
        d = os.path.join(tmp, "Cu")
        os.makedirs(d)
        h1 = write_at(d, T0, nonce=1)
        check("the first block is written at its time", created(h1) == T0)

        # Three days of downtime: the next block must step, not jump.
        h2 = write_at(d, T0 + 3 * DAY, nonce=2)
        step = consensus.BLOCK_TIME_CATCH_UP_SEC
        check("a 3-day gap is capped by the catch-up step",
              created(h2) == T0 + step, created(h2) - T0)
        check("the consensus bound (<= 1 day, strictly later) holds",
              created(h2) - created(h1) <= DAY and created(h2) > created(h1))

        h3 = write_at(d, T0 + 2 * step, nonce=3)
        check("the next block keeps stepping toward the clock",
              created(h3) == T0 + 2 * step)
        h4 = write_at(d, T0 + 2 * step + 100, nonce=4)
        check("once the clock is near, its own time is written",
              created(h4) == T0 + 2 * step + 100)
        check("the times stay strictly increasing",
              created(h1) < created(h2) < created(h3) < created(h4))

        report = chain.verify_chain(d, system="Cu", deep=False)
        check("the chain verifies with caught-up times", report["ok"],
              report["problems"][:3])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
