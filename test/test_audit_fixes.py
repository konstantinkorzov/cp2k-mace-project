#!/usr/bin/env python3
"""Regression checks for the independent audit at HEAD 6e0b05f.

C-01: the v17 epoch step must keep n_atoms a multiple of the formula.
H-01: the light client must use the v17 schedule, not the v16 staircase.
L-01: the single-block gate must refuse a mid-chain composition change.
No CP2K, no network.

Run: python3 test/test_audit_fixes.py
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet import chain  # noqa: E402
from dftnet.core.elements import chemistry_for  # noqa: E402
from dftnet.protocol import consensus  # noqa: E402
from dftnet.protocol.block import format_block_time, validate_header  # noqa: E402
from dftnet.protocol.geometry import assign_species, expected_geometry  # noqa: E402
from dftnet.protocol.hashing import (block_id_of, dft_sha256, geometry_seed,
                                     tx_root_of)  # noqa: E402
from mace_pipeline.light import client as light  # noqa: E402

RESULTS = []


def check(name, ok, extra=""):
    RESULTS.append(bool(ok))
    print(f"[{'OK ' if ok else 'FAIL'}] {name} {extra}")


def c01():
    unit = 5                       # Al2O3
    boot = consensus.bootstrap_height(unit)
    sched = consensus.Schedule(unit)
    t = 1_700_000_000
    for h in range(boot):
        sched.record(t, consensus.expected_n_atoms(h, unit))
        t += 600
    sizes = [sched.n_at(h) for h in range(boot, boot + 3)]
    check("C-01: v17 sizes stay a multiple of the formula",
          all(n % unit == 0 for n in sizes), sizes)


def l01(tmp):
    e = "Cu"
    d = os.path.join(tmp, "Cu")
    os.makedirs(d, exist_ok=True)

    def state():
        wfn = os.path.join(tempfile.mkdtemp(prefix="wfn_"), "s.wfn")
        with open(wfn, "wb") as f:
            f.write(b"x" * 1200)
        return chain.store_blob(d, wfn)

    def block(seq, comp, nonce):
        sha, rel = state()
        h = {"prev_id": chain.previous_hash(d, seq), "nonce": nonce,
             "n_atoms": 2, "dim": consensus.dim_for_height(seq - 1),
             "atom_diameter": 2.56, "system": e, "composition": comp}
        return chain.write_block(
            d, e, 2, sha, rel,
            [chain.make_coinbase_outputs(
                seq, [{"value": chain.COINBASE_VALUE,
                       "address": "dft156pw0e2sd3cj5zellphjx4lqy2vxu7aaqzvyree8c84gge9dlr2sd9shmh"}],
                chain=e)],
            cp2k_version="audit", cp2k_build="",
            cp2k_params=dict(consensus.CP2K_PROFILE),
            dft={"energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                 "geometry": chain.expected_geometry(h).tolist(),
                 "species": [e, e]},
            nonce=nonce, atom_diameter=2.56, composition=comp)

    block(1, {e: 1}, 1)
    p2 = block(2, {e: 2}, 2)
    v = chain.verify_block(d, p2, expected_seq=2)
    check("L-01: the block gate refuses a composition change",
          not v["ok"] and any("composition" in p for p in v["problems"]),
          v["problems"][:1])


def h01():
    e, unit = "Cu", 1
    boot = consensus.bootstrap_height(unit)
    sched = consensus.Schedule(unit)
    t = 1_700_000_000
    for h in range(boot):
        sched.record(t, consensus.expected_n_atoms(h, unit))
        t += 600
    n17 = sched.n_at(boot)
    seq = boot + 1
    hdr = {
        "version": consensus.BLOCK_VERSION, "seq": seq, "system": e,
        "composition": {e: 1}, "chemistry": chemistry_for({e: 1}),
        "charge": 0, "multiplicity": 2, "n_atoms": n17,
        "dim": consensus.dim_for_height(seq - 1, 2.56, 1, n_atoms=n17),
        "atom_diameter": "2.560", "prev_id": "ab" * 32,
        "created_at": format_block_time(t), "state_sha256": "cd" * 32,
        "state_path": "blobs/" + "cd" * 32 + ".wfn", "cp2k_version": "2026.2",
        "cp2k_build": "", "cp2k_params": dict(consensus.CP2K_PROFILE),
        "tx_root": tx_root_of([]), "nonce": 7, "dft_sha256": "",
        "geom_version": consensus.GEOM_VERSION,
    }
    dft = {"energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * n17,
           "geometry": expected_geometry(hdr).tolist(),
           "species": assign_species(n17, {"composition": {e: 1}},
                                     seed=geometry_seed(hdr["prev_id"], hdr["nonce"]))}
    hdr["dft_sha256"] = dft_sha256(dft)
    hdr["block_id"] = block_id_of(hdr)

    with_sched = light.verify_block(hdr, dft, [], expected_seq=seq,
                                    expected_prev=hdr["prev_id"], element=e,
                                    expected_n_atoms=n17)
    without = light.verify_block(hdr, dft, [], expected_seq=seq,
                                 expected_prev=hdr["prev_id"], element=e)
    check("H-01: the client accepts the schedule size the master issues",
          with_sched == [], with_sched[:1])
    check("H-01: without the schedule the client still rejects (guard works)",
          any("schedule" in p for p in without), without[:1])


def main():
    c01()
    h01()
    tmp = tempfile.mkdtemp(prefix="audit_fix_")
    try:
        l01(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    passed = sum(RESULTS)
    print("\n" + "=" * 60)
    print(f"TOTAL: {passed}/{len(RESULTS)} checks passed")
    print("=" * 60)
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
