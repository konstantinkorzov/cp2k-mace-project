#!/usr/bin/env python3
"""v30.1 protocol rules: the job template, quotas and the floor helpers.

No chain files and no CP2K: this covers the pure rules that the master, the
worker and a peer all have to agree on before the block layer is touched.

Run: python3 test/test_v301_protocol.py
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.chain import schedule  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.protocol import consensus, crypto, pq  # noqa: E402
from dftnet.protocol import geometry as draw  # noqa: E402
from dftnet.protocol import template as tpl  # noqa: E402

TOTAL = 0
FAILED = 0
BASE = "ab" * 32


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def payable(seed_byte: int = 0x11) -> str:
    """A valid payable dft1 address (hybrid keys, no private use here)."""
    seed = bytes([seed_byte]) * 32
    public = crypto.public_key_from_seed(seed)
    pq_public = pq.public_from_seed(pq.seed_from_ed25519(seed))
    return crypto.address_v2_from_keys(public, pq_public)


def valid_template(**changes):
    fields = {
        "system": "Cu", "composition": {"Cu": 1}, "dim": 3,
        "n_atoms": 2, "nonce": 7, "base_id": BASE,
        "worker_address": payable(),
    }
    fields.update(changes)
    return tpl.make_template(**fields)


def template_tests():
    print("--- the job template ---")
    check("the protocol version is the v32 fork",
          consensus.PROTOCOL_VERSION == "v32", consensus.PROTOCOL_VERSION)
    t = valid_template()
    check("a valid template has no problems",
          tpl.template_shape_problems(t) == [],
          tpl.template_shape_problems(t)[:2])
    check("the hash is 64 hex", len(t["template_hash"]) == 64,
          t["template_hash"])
    check("the hash covers the body",
          t["template_hash"] == tpl.template_hash_of(t))
    again = tpl.make_template(
        system="Cu", composition={"Cu": 1}, dim=3, n_atoms=2, nonce=7,
        base_id=BASE, worker_address=t["worker_address"])
    check("the same fields give the same hash",
          again["template_hash"] == t["template_hash"])
    check("the seed is deterministic and positive",
          tpl.template_seed(t) == tpl.template_seed(t)
          and tpl.template_seed(t) > 0)

    other_addr = valid_template(worker_address=payable(0x22))
    check("another payout address changes the hash and the seed",
          other_addr["template_hash"] != t["template_hash"]
          and tpl.template_seed(other_addr) != tpl.template_seed(t))
    other_base = valid_template(base_id="cd" * 32)
    check("another base changes the hash and the seed",
          other_base["template_hash"] != t["template_hash"]
          and tpl.template_seed(other_base) != tpl.template_seed(t))
    other_size = valid_template(n_atoms=4)
    check("another size changes the hash and the seed",
          other_size["template_hash"] != t["template_hash"]
          and tpl.template_seed(other_size) != tpl.template_seed(t))

    bad = dict(t, template_hash="0" * 64)
    check("a tampered hash is rejected",
          rc.has_code(tpl.template_shape_problems(bad), rc.TEMPLATE_HASH))
    bad = dict(t, version=2)
    check("another template version is rejected",
          rc.has_code(tpl.template_shape_problems(bad), rc.TEMPLATE_SHAPE))
    bad = dict(t, dim=4)
    check("dim other than 2/3 is rejected",
          rc.has_code(tpl.template_shape_problems(bad), rc.TEMPLATE_SHAPE))
    bad = dict(t, n_atoms=1)
    check("n_atoms below 2 is rejected",
          rc.has_code(tpl.template_shape_problems(bad), rc.N_ATOMS_OUT_OF_RANGE))
    bad = valid_template(system="Al2O3", composition={"Al": 2, "O": 3},
                         n_atoms=4)
    check("n_atoms not a multiple of the formula is rejected",
          rc.has_code(tpl.template_shape_problems(bad), rc.TEMPLATE_SHAPE))
    bad = dict(t, base_id="0" * 64)
    check("the zero base is rejected",
          rc.has_code(tpl.template_shape_problems(bad), rc.TEMPLATE_BASE))
    bad = dict(t, worker_address="dft1notanaddress")
    check("an unpaid address is rejected",
          rc.has_code(tpl.template_shape_problems(bad), rc.TEMPLATE_PAYOUT))
    bad = dict(t, extra="x")
    check("an unknown field is rejected",
          rc.has_code(tpl.template_shape_problems(bad), rc.TEMPLATE_SHAPE))

    al = valid_template(system="Al2O3", composition={"Al": 2, "O": 3},
                        n_atoms=5)
    check("a compound template is valid", tpl.template_shape_problems(al) == [])
    bad = valid_template(system="Al2O3", composition={"Al": 2, "O": 3},
                         n_atoms=4)
    check("a compound size must be a formula multiple",
          rc.has_code(tpl.template_shape_problems(bad), rc.TEMPLATE_SHAPE))


def geometry_tests():
    print("--- the v30.1 draw ---")
    t3 = valid_template(n_atoms=5, dim=3)
    species3, points3 = draw.expected_template_geometry(t3)
    check("3D: one species per atom", len(species3) == 5 and len(points3) == 5)
    check("3D: the composition is Cu5", species3.count("Cu") == 5)
    check("3D: the draw is deterministic",
          (draw.expected_template_geometry(t3)[1] == points3).all())
    check("3D: the template geometry passes its own check",
          draw.template_geometry_problems(t3, points3.tolist(), species3) == [],
          draw.template_geometry_problems(t3, points3.tolist(), species3)[:2])

    t2 = valid_template(n_atoms=5, dim=2)
    species2, points2 = draw.expected_template_geometry(t2)
    check("2D: z is exactly zero",
          all(abs(float(point[2])) < 1e-12 for point in points2))
    check("2D: the template geometry passes its own check",
          draw.template_geometry_problems(t2, points2.tolist(), species2) == [])
    check("2D and 3D are different draws",
          not (points2 == points3).all())

    other = valid_template(n_atoms=5, dim=3, base_id="cd" * 32)
    check("another base draws another structure",
          not (draw.expected_template_geometry(other)[1] == points3).all())

    moved = [list(point) for point in points3.tolist()]
    moved[0][0] += 0.5
    check("a moved atom is not the template draw",
          rc.has_code(draw.template_geometry_problems(t3, moved, species3),
                      rc.BLOCK_GEOMETRY))
    check("another species list is refused",
          rc.has_code(draw.template_geometry_problems(
              t3, points3.tolist(), ["H"] * 5), rc.DFT_SPECIES))
    check("a compound draw uses both species",
          set(draw.expected_template_geometry(valid_template(
              system="Al2O3", composition={"Al": 2, "O": 3},
              n_atoms=5))[0]) == {"Al", "O"})


def quota_tests():
    print("--- quotas (row B) ---")
    cu = {2: 10, 3: 28, 4: 52, 5: 80, 6: 112, 7: 147, 8: 185, 9: 226,
          10: 270}
    for n, want in cu.items():
        got = consensus.size_slots(n)
        check(f"Cu n={n}: {want} slots", got == want, got)
    al = {5: 10, 10: 28, 15: 52, 20: 80, 25: 112, 30: 147}
    for n, want in al.items():
        got = consensus.size_slots(n, 5)
        check(f"Al2O3 n={n}: {want} slots", got == want, got)
    check("the quota grows monotonically with the size (no flat cap)",
          all(consensus.size_slots(n) < consensus.size_slots(n + 1)
              for n in range(2, 60))
          and consensus.size_slots(2000) > consensus.size_slots(100),
          (consensus.size_slots(5), consensus.size_slots(6),
           consensus.size_slots(2000)))
    check("a non-multiple of the formula has no slots",
          consensus.size_slots(6, 5) == 0)
    check("a size below the minimum has no slots",
          consensus.size_slots(1) == 0)

    check("an empty chain starts at the first size",
          consensus.first_open_size({}) == 2)
    check("a filled size is skipped",
          consensus.first_open_size({2: 10}) == 3)
    check("the first two filled sizes move to n=4",
          consensus.first_open_size({2: 10, 3: 28}) == 4)
    check("a partially filled size stays open",
          consensus.first_open_size({2: 9}) == 2)
    check("a compound chain starts at its formula size",
          consensus.first_open_size({}, start=5, step=5) == 5)
    check("a filled compound size moves by one formula unit",
          consensus.first_open_size({5: 10}, start=5, step=5) == 10)
    check("the floor respects the requested start",
          consensus.first_open_size({2: 10, 3: 28}, start=4) == 4)


def schedule_tests():
    print("--- schedule helpers ---")
    check("size_counts exists and is exported",
          "size_counts" in schedule.__all__
          and "floor_n_at" in schedule.__all__)
    check("an empty directory has no sizes",
          schedule.size_counts("/nonexistent/v301") == {})
    check("an empty chain floor is the smallest open size",
          schedule.floor_n_at("/nonexistent/v301", 0) == 2)


def main():
    template_tests()
    geometry_tests()
    quota_tests()
    schedule_tests()
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
