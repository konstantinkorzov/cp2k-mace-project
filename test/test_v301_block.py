#!/usr/bin/env python3
"""v30.1 block layer: a template block lives in a v30 chain safely.

No CP2K: geometry is generated (milliseconds for n=2..3), the blob is a dummy
file, and every rule is checked through the modules that own it - the header
validator, `write_block` and `verify_chain`.

Run: python3 test/test_v301_block.py
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet import chain  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.protocol import consensus, crypto, pq  # noqa: E402
from dftnet.protocol import geometry_v301 as draw  # noqa: E402
from dftnet.protocol import template as tpl  # noqa: E402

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


def dummy_blob(element_dir: str, tag: str) -> tuple[str, str]:
    path = os.path.join(os.path.dirname(element_dir), f"state-{tag}.wfn")
    with open(path, "wb") as f:
        f.write((tag.encode() * 128)[:1200])
    return chain.store_blob(element_dir, path)


def start_chain(tmp: str, name: str = "Cu") -> tuple[str, dict, str, str]:
    """Block 1 is a plain v30 block; returns (dir, header, sha, rel)."""
    d = os.path.join(tmp, name)
    os.makedirs(d)
    sha, rel = dummy_blob(d, "one")
    hdr = {"prev_id": chain.ZERO_HASH, "nonce": 1, "n_atoms": 2,
           "dim": consensus.dim_for_height(0), "atom_diameter": 2.56,
           "system": name, "composition": {name: 1}}
    path = chain.write_block(
        d, name, 2, sha, rel,
        [chain.make_coinbase_outputs(1, [{"value": chain.COINBASE_VALUE,
                                          "address": ASSEMBLER}])],
        cp2k_version="audit", cp2k_build="",
        cp2k_params=dict(consensus.CP2K_PROFILE),
        dft={"energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
             "geometry": chain.expected_geometry(hdr).tolist(),
             "species": [name, name]},
        nonce=1, atom_diameter=2.56, composition={name: 1})
    return d, chain.read_block(path)[0], sha, rel


def append_v301(d: str, base_id: str, sha: str, rel: str, *, n: int = 3,
                dim: int = 3, nonce: int = 7, worker: str = WORKER,
                composition: dict | None = None,
                coinbase=None) -> dict:
    composition = composition or {"Cu": 1}
    t = tpl.make_template(system="Cu", composition=composition, dim=dim,
                          n_atoms=n, nonce=nonce, base_id=base_id,
                          worker_address=worker)
    species, points = draw.expected_template_geometry(t)
    seq = chain.next_seq(d)
    if coinbase is None:
        coinbase = [{"value": consensus.REWARD_VALUE, "address": worker},
                    {"value": consensus.COINBASE_VALUE - consensus.REWARD_VALUE,
                     "address": ASSEMBLER}]
    path = chain.write_block(
        d, "Cu", n, sha, rel,
        [chain.make_coinbase_outputs(seq, coinbase)],
        cp2k_version="audit", cp2k_build="",
        cp2k_params=dict(consensus.CP2K_PROFILE),
        dft={"energy_ev": -2.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * n,
             "geometry": points.tolist(), "species": species},
        nonce=nonce, dim=dim, composition=composition,
        template_hash=t["template_hash"], base=base_id, worker_address=worker)
    return chain.read_block(path)[0]


def coinbase_tx(seq: int, outputs: list[tuple[str, int]]) -> dict:
    return chain.make_coinbase_outputs(
        seq, [{"value": value, "address": address}
              for address, value in outputs])


def block_tests(tmp: str):
    print("--- a template block in a v30 chain ---")
    d, h1, sha, rel = start_chain(tmp)
    h2 = append_v301(d, h1["block_id"], sha, rel)

    check("the v30 block is still valid",
          chain.validate_header(h1) == [], chain.validate_header(h1)[:2])
    check("the v30 block keeps geom_version 5",
          h1.get("geom_version") == consensus.GEOM_VERSION)
    check("the template block carries its three fields",
          h2.get("template_hash") and h2.get("base") == h1["block_id"]
          and h2.get("worker_address") == WORKER)
    check("the template block uses the v30.1 generator",
          h2.get("geom_version") == consensus.GEOM_VERSION_V301)
    check("block_id is recomputed from the header",
          h2.get("block_id") == chain.block_id_of(h2))
    check("the template block passes the header rules",
          chain.validate_header(h2, allowed_bases={h1["block_id"]}) == [],
          chain.validate_header(h2, allowed_bases={h1["block_id"]})[:3])
    check("atom_diameter is derived from the draw",
          consensus.canonical_diameter_text(h2["atom_diameter"])
          == consensus.canonical_diameter_text(draw.draw_diameter(
              draw.expected_header_geometry(h2))))
    report = chain.verify_chain(d)
    check("the two-block chain verifies in full", report["ok"],
          report["problems"][:3])

    # --- the template hash binds the payout: an edited header is refused ---
    edited = dict(h2, worker_address=ASSEMBLER)
    edited["block_id"] = chain.block_id_of(edited)
    probs = chain.validate_header(edited, allowed_bases={h1["block_id"]})
    check("an edited payout address breaks the template hash",
          rc.has_code(probs, rc.TEMPLATE_HASH), probs[:3])

    swapped = dict(h2, template_hash="ab" * 32)
    swapped["block_id"] = chain.block_id_of(swapped)
    probs = chain.validate_header(swapped, allowed_bases={h1["block_id"]})
    check("a template_hash from another template is refused",
          rc.has_code(probs, rc.TEMPLATE_HASH), probs[:3])

    old_gen = dict(h2, geom_version=consensus.GEOM_VERSION)
    old_gen["block_id"] = chain.block_id_of(old_gen)
    probs = chain.validate_header(old_gen, allowed_bases={h1["block_id"]})
    check("a template block with the v30 geom_version is refused",
          rc.has_code(probs, rc.BLOCK_HEADER_FIELDS), probs[:3])

    tiny = dict(h2, n_atoms=1)
    tiny["block_id"] = chain.block_id_of(tiny)
    probs = chain.validate_header(tiny, allowed_bases={h1["block_id"]})
    check("a one-atom template is refused",
          rc.has_code(probs, rc.N_ATOMS_OUT_OF_RANGE), probs[:3])


def base_tests(tmp: str):
    print("--- the base is an ancestor within the window ---")
    d, h1, sha, rel = start_chain(tmp, name="Cu")
    h2 = append_v301(d, h1["block_id"], sha, rel)
    check("base = the head is accepted",
          chain.validate_header(h2, allowed_bases={h1["block_id"]}) == [])

    # Window boundary, pure rule: age W is inside, age W+1 is not.
    window = consensus.TEMPLATE_WINDOW_BLOCKS
    ids = [f"{i:064x}" for i in range(1, window + 2)]
    hdr = dict(h2, base=ids[0])
    hdr["block_id"] = chain.block_id_of(hdr)
    t = tpl.make_template(system="Cu", composition={"Cu": 1}, dim=3,
                          n_atoms=3, nonce=7, base_id=ids[0],
                          worker_address=WORKER)
    hdr["template_hash"] = t["template_hash"]
    hdr["block_id"] = chain.block_id_of(hdr)
    inside = set(ids[0:window])    # the base is exactly W blocks back
    probs = chain.validate_header(hdr, allowed_bases=inside)
    check("base exactly at the window edge is accepted", probs == [], probs[:3])
    probs = chain.validate_header(hdr, allowed_bases=set(ids[1:window + 1]))
    check("an older base is refused by the header rule",
          rc.has_code(probs, rc.TEMPLATE_BASE), probs[:3])

    # A sibling block id (any other chain's block) is not an ancestor.
    sibling = "cd" * 32
    probs = chain.validate_header(h2, allowed_bases={sibling})
    check("a base from another (sibling) branch is refused",
          rc.has_code(probs, rc.TEMPLATE_BASE), probs[:3])

    # write_block owns the same rule: it refuses before writing anything.
    try:
        append_v301(d, "ef" * 32, sha, rel)
        refused = False
    except ValueError as e:
        refused = "not a block of the last" in str(e)
    check("write_block refuses a base outside the window", refused)
    try:
        append_v301(d, "00" * 32, sha, rel)
        refused = False
    except ValueError:
        refused = True
    check("write_block refuses the zero hash as a base", refused)

    # W+1 more v30 blocks push block 1 out of the window.
    t = tpl.make_template(system="Cu", composition={"Cu": 1}, dim=3,
                          n_atoms=2, nonce=9, base_id=h1["block_id"],
                          worker_address=WORKER)
    species, points = draw.expected_template_geometry(t)
    for _ in range(window + 1):
        seq = chain.next_seq(d)
        chain.write_block(
            d, "Cu", 2, sha, rel,
            [chain.make_coinbase_outputs(seq, [{"value": chain.COINBASE_VALUE,
                                                "address": ASSEMBLER}])],
            cp2k_version="audit", cp2k_build="",
            cp2k_params=dict(consensus.CP2K_PROFILE),
            dft={"energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                 "geometry": chain.expected_geometry(
                     {"prev_id": chain.previous_hash(d, seq), "nonce": seq,
                      "n_atoms": 2, "dim": 3, "atom_diameter": 2.56,
                      "system": "Cu", "composition": {"Cu": 1}}).tolist(),
                 "species": ["Cu", "Cu"]},
            nonce=seq, dim=3, atom_diameter=2.56, composition={"Cu": 1})
    try:
        chain.write_block(
            d, "Cu", 2, sha, rel,
            [chain.make_coinbase_outputs(chain.next_seq(d),
                                         [{"value": chain.COINBASE_VALUE,
                                           "address": ASSEMBLER}])],
            cp2k_version="audit", cp2k_build="",
            cp2k_params=dict(consensus.CP2K_PROFILE),
            dft={"energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                 "geometry": points.tolist(), "species": species},
            nonce=9, dim=3, composition={"Cu": 1},
            template_hash=t["template_hash"], base=h1["block_id"],
            worker_address=WORKER)
        stale_ok = True
    except ValueError:
        stale_ok = False
    check("a base beyond the window is refused by write_block", not stale_ok)


def coinbase_tests(tmp: str):
    print("--- the coinbase pays the template address ---")
    d, h1, sha, rel = start_chain(tmp, name="Cu")
    h2 = append_v301(d, h1["block_id"], sha, rel)

    txs = [coinbase_tx(2, [(WORKER, consensus.REWARD_VALUE),
                           (ASSEMBLER, consensus.REWARD_VALUE)])]
    check("the template payout is accepted",
          chain.template_coinbase_problems(h2, txs) == [])
    wrong = [coinbase_tx(2, [(ASSEMBLER, consensus.REWARD_VALUE),
                             (ASSEMBLER, consensus.REWARD_VALUE)])]
    probs = chain.template_coinbase_problems(h2, wrong)
    check("a coinbase that pays another address is refused",
          rc.has_code(probs, rc.TEMPLATE_REWARD), probs[:2])
    short = [coinbase_tx(2, [(WORKER, consensus.REWARD_VALUE - 1),
                             (ASSEMBLER, consensus.REWARD_VALUE + 1)])]
    probs = chain.template_coinbase_problems(h2, short)
    check("a worker share below 25M is refused",
          rc.has_code(probs, rc.TEMPLATE_REWARD), probs[:2])
    split = [coinbase_tx(2, [(WORKER, consensus.REWARD_VALUE),
                             (ASSEMBLER, 10),
                             (ASSEMBLER, consensus.REWARD_VALUE - 10)])]
    probs = chain.template_coinbase_problems(h2, split)
    check("the remainder must be one output", rc.has_code(probs, rc.TEMPLATE_REWARD),
          probs[:2])
    v30 = chain.template_coinbase_problems(h1, split)
    check("a v30 block keeps its old coinbase rule", v30 == [])


def flat_tests(tmp: str):
    print("--- 2D is a sampling mode, not a separate chain ---")
    d, h1, sha, rel = start_chain(tmp, name="Cu")
    h2 = append_v301(d, h1["block_id"], sha, rel, n=3, dim=2)
    species, points = draw.expected_template_geometry(
        tpl.template_from_header(h2))
    check("the header keeps dim 2", h2.get("dim") == 2)
    check("every z coordinate is zero",
          all(abs(float(p[2])) == 0.0 for p in points))
    check("the 2D block passes the header rules",
          chain.validate_header(h2, allowed_bases={h1["block_id"]}) == [],
          chain.validate_header(h2, allowed_bases={h1["block_id"]})[:3])
    report = chain.verify_chain(d)
    check("the 3D+2D chain verifies in full", report["ok"],
          report["problems"][:3])

    try:
        append_v301(d, h1["block_id"], sha, rel, dim=1)
        refused = False
    except ValueError:
        refused = True
    check("dim 1 has no draw", refused)


def main():
    tmp = tempfile.mkdtemp(prefix="v301_block_")
    try:
        block_tests(tmp)
        base_tests(os.path.join(tmp, "base"))
        coinbase_tests(os.path.join(tmp, "cb"))
        flat_tests(os.path.join(tmp, "flat"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("--- the branch base window follows the branch ---")
    from dftnet.master import reorg

    window = [f"{i:02d}" * 32 for i in range(10)]
    grown = reorg.next_base_window(window, "aa" * 32)
    check("the window keeps ten ids and drops the oldest",
          len(grown) == 10 and grown[-1] == "aa" * 32
          and grown[0] == window[1], grown)
    check("an empty block id keeps the window",
          reorg.next_base_window(window, "") == window)

    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
