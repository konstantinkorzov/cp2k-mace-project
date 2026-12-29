#!/usr/bin/env python3
"""v30.1 dimension policy: auto/3d/2d, the cell fallback, and the offered dim.

Offline: no CP2K, no HTTP. The geometry sampler itself is covered by
test_v301_protocol/test_v301_block; here the subject is the node policy that
decides which subspace a template is drawn from and where it is wired.

Run: python3 test/test_v301_dim.py
"""

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

import _v301_chain as v301  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.master import config_load  # noqa: E402
from dftnet.master import template_wiring as wiring  # noqa: E402
from dftnet.master import templates as mt  # noqa: E402
from dftnet.master.template_service import TemplateService  # noqa: E402
from dftnet.protocol import (  # noqa: E402
    consensus,  # noqa: E402
    crypto,
    pq,
)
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


def payable(seed_byte):
    seed = bytes([seed_byte]) * 32
    return crypto.address_v2_from_keys(
        crypto.public_key_from_seed(seed),
        pq.public_from_seed(pq.seed_from_ed25519(seed)))


WORKER = payable(0x22)


def policy_rules(policy, block_seq=3):
    """Rules the wired master would return with this dim policy."""
    return {"counts": {}, "floor_n": 2, "formula_size": 1,
            "allowed_bases": {BASE}, "known": [], "head_id": BASE,
            "composition": {"Cu": 1}, "dim_policy": policy,
            "block_seq": block_seq, "atom_diameter": 2.56}


def service(rules):
    svc = TemplateService(
        cfg={"element": "Cu"}, queue=mt.ResultQueue(), rules=lambda: rules,
        verifier=lambda one: {"valid": True}, assemble=lambda item: "block-1",
        charge=0, multiplicity_fn=lambda n: 1)
    return svc


def choose_dim_tests():
    print("--- choosing the subspace ---")
    check("the policy names are shared with the protocol",
          consensus.DIM_POLICIES == ("auto", "3d", "2d"))
    check("auto follows the v30 block schedule (seq 1: 3D)",
          mt.choose_dim(policy="auto", block_seq=1, n_atoms=4,
                        atom_diameter=2.56) == 3)
    check("auto follows the v30 block schedule (seq 2: 2D)",
          mt.choose_dim(policy="auto", block_seq=2, n_atoms=4,
                        atom_diameter=2.56) == 2)
    check("auto matches how a v30 block is checked (seq - 1)", all(
        mt.choose_dim(policy="auto", block_seq=seq, n_atoms=8,
                      atom_diameter=2.56)
        == consensus.dim_for_height(seq - 1, 2.56, 1, 8)
        for seq in range(1, 8)))
    check("auto falls back to 3D when a flat cluster does not fit the cell",
          not consensus.dim2_fits_cell(2000, 2.56)
          and mt.choose_dim(policy="auto", block_seq=2, n_atoms=2000,
                            atom_diameter=2.56) == 3)
    check("3d pins 3D even on a 2D height",
          mt.choose_dim(policy="3d", block_seq=2, n_atoms=4,
                        atom_diameter=2.56) == 3)
    check("2d draws 2D while the cell fits",
          mt.choose_dim(policy="2d", block_seq=1, n_atoms=4,
                        atom_diameter=2.56) == 2)
    check("2d still falls back to 3D for a cluster that does not fit",
          mt.choose_dim(policy="2d", block_seq=1, n_atoms=2000,
                        atom_diameter=2.56) == 3)
    check("a diameter is required for 2D: without it the fallback is 3D",
          mt.choose_dim(policy="2d", block_seq=1, n_atoms=4,
                        atom_diameter=None) == 3)
    try:
        mt.choose_dim(policy="4d", block_seq=2, n_atoms=4,
                      atom_diameter=2.56)
        refused = False
    except ValueError:
        refused = True
    check("an unknown policy is refused, not guessed", refused)


def service_tests():
    print("--- the offered template carries the policy dim ---")
    svc = service(policy_rules("auto", block_seq=2))
    out = svc.issue(WORKER, roll=0)
    template = out.get("template") or {}
    check("a 2D height offers a 2D template",
          out.get("status") == "ok" and template.get("dim") == 2, out)
    check("the 2D template passes the shape gate",
          tpl.template_shape_problems(template) == [])
    check("the template hash binds dim", template.get("dim") == 2
          and template.get("template_hash") == tpl.template_hash_of(template))
    svc = service(policy_rules("auto", block_seq=1))
    out = svc.issue(WORKER, roll=0)
    check("a 3D height offers a 3D template",
          out.get("status") == "ok"
          and (out.get("template") or {}).get("dim") == 3, out)
    svc = service(policy_rules("2d", block_seq=1))
    out = svc.issue(WORKER, roll=0)
    check("the 2d policy overrides the height schedule",
          (out.get("template") or {}).get("dim") == 2, out)
    svc = service(policy_rules("3d", block_seq=2))
    out = svc.issue(WORKER, roll=0)
    check("the 3d policy overrides the height schedule",
          (out.get("template") or {}).get("dim") == 3, out)
    # A rules provider that names a fixed `dim` (tests, callers pinning a
    # subspace) is still honoured.
    rules = policy_rules("auto", block_seq=2)
    rules.pop("dim_policy")
    rules["dim"] = 3
    svc = service(rules)
    out = svc.issue(WORKER, roll=0)
    check("an explicit dim in the rules still wins",
          (out.get("template") or {}).get("dim") == 3, out)


def config_tests():
    print("--- config.json: dim_policy ---")
    tmp = tempfile.mkdtemp(prefix="dim_cfg_")
    try:
        base = {"system": {"name": "Cu", "composition": {"Cu": 1},
                           "atom_diameter": 2.56}}
        cfg = config_load.load(dict(base), tmp, tr=lambda s: s)
        check("dim_policy defaults to auto", cfg.get("dim_policy") == "auto")
        cfg = config_load.load(dict(base, dim_policy="2D"), tmp,
                               tr=lambda s: s)
        check("a policy is normalised (case and spaces)",
              cfg.get("dim_policy") == "2d")
        try:
            config_load.load(dict(base, dim_policy="4d"), tmp, tr=lambda s: s)
            refused = False
        except SystemExit:
            refused = True
        check("a bad dim_policy stops the master at start", refused)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def wiring_tests():
    print("--- the wired rules name the policy, not a fixed dim ---")
    tmp = tempfile.mkdtemp(prefix="dim_rules_")
    try:
        addr = payable(0x22)
        sha = hashlib.sha256(b"state-1").hexdigest()
        cb = chain.make_coinbase(1, addr, 100)
        chain.write_block(tmp, "Cu", 2, sha, f"blobs/{sha}.wfn", [cb])

        class FakeService:
            queue = mt.ResultQueue()

        cfg = {"output_dir": tmp, "composition": {"Cu": 1},
               "atom_diameter": 2.56, "dim_policy": "2d"}
        rules = wiring.rules_for(cfg, chain, FakeService())
        check("the rules carry the policy", rules.get("dim_policy") == "2d")
        check("the rules carry the height the block will take",
              rules.get("block_seq") == 2, rules.get("block_seq"))
        check("the rules carry the diameter for the 2D fallback",
              rules.get("atom_diameter") == 2.56)
        check("the rules no longer pin a fixed dim", "dim" not in rules)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def dim_quota_tests():
    print("--- master-side (n, dim) sub-quotas ---")
    check("small sizes are split evenly", all(
        mt.dim_share_2d(n) == 50 for n in (2, 3, 4, 5, 6)))
    check("7-8 atoms give 40% to 2D",
          mt.dim_share_2d(7) == 40 and mt.dim_share_2d(8) == 40)
    check("9+ atoms shift to 3D (30% to 2D)", all(
        mt.dim_share_2d(n) == 30 for n in (9, 12, 20)))
    check("the two shares add up to the consensus quota", all(
        mt.dim_slots(n, 2) + mt.dim_slots(n, 3) == consensus.size_slots(n)
        for n in range(2, 12)))
    check("Cu quotas: n=5 is 40/40, n=8 is 74/111, n=9 is 68/158",
          (mt.dim_slots(5, 2), mt.dim_slots(5, 3)) == (40, 40)
          and (mt.dim_slots(8, 2), mt.dim_slots(8, 3)) == (74, 111)
          and (mt.dim_slots(9, 2), mt.dim_slots(9, 3)) == (68, 158),
          ((mt.dim_slots(5, 2), mt.dim_slots(5, 3)),
           (mt.dim_slots(8, 2), mt.dim_slots(8, 3)),
           (mt.dim_slots(9, 2), mt.dim_slots(9, 3))))
    counts = {(5, 2): 37, (5, 3): 43}
    check("the 3D share is closed once it is full",
          mt.dim_quota_open(5, 2, counts)
          and not mt.dim_quota_open(5, 3, counts))
    check("preferred dim comes first when both are open",
          mt.open_dims(8, [2, 3], {(8, 2): 1, (8, 3): 1}) == [2, 3])
    check("a full 2D share flips the offer to 3D",
          mt.open_dims(8, [2, 3], {(8, 2): mt.dim_slots(8, 2)}) == [3])
    check("a full 3D share flips the offer to 2D when allowed",
          mt.open_dims(8, [3, 2], {(8, 3): mt.dim_slots(8, 3)}) == [2])
    check("a disallowed dim is never listed (a 3d policy stays 3D)",
          mt.open_dims(8, [3], {(8, 3): mt.dim_slots(8, 3)}) == [])
    check("both shares full: no dim for this size",
          mt.open_dims(8, [2, 3], {(8, 2): mt.dim_slots(8, 2),
                                   (8, 3): mt.dim_slots(8, 3)}) == [],
          (mt.dim_slots(8, 2), mt.dim_slots(8, 3)))
    check("an unknown dim is not open",
          not mt.dim_quota_open(4, 4, {}))
    check("reservations add to the dim counts",
          mt.dim_counts_with_reserved({(4, 2): 3},
                                      {(4, 2): 2, (4, 3): 1})
          == {(4, 2): 5, (4, 3): 1})


def dim_quota_service_tests():
    print("--- the service keeps the (n, dim) shares ---")
    # n=2 quota is 10 -> 5 slots per dim; a 2D height asks 2D first.
    rules = policy_rules("auto", block_seq=2)
    rules["dim_counts"] = {(2, 2): mt.dim_slots(2, 2)}
    svc = service(rules)
    out = svc.issue(WORKER, roll=0)
    template = out.get("template") or {}
    check("a full 2D share flips the offer to 3D",
          out.get("status") == "ok" and template.get("n_atoms") == 2
          and template.get("dim") == 3, out)
    # One 3D slot is left: the first offer takes it and reserves it, so the
    # second offer at the same fresh rules sees the share full and flips.
    rules = policy_rules("auto", block_seq=1)
    rules["dim_counts"] = {(2, 3): mt.dim_slots(2, 3) - 1}
    svc = service(rules)
    first = svc.issue(WORKER, roll=0, trusted=True).get("template") or {}
    second = svc.issue(WORKER, roll=0, trusted=True).get("template") or {}
    check("an offer reserves its (n, dim) share",
          first.get("dim") == 3 and first.get("n_atoms") == 2, first)
    check("the next offer flips once the share is reserved",
          second.get("dim") == 2 and second.get("n_atoms") == 2, second)
    # A closed size is skipped by open_sizes; the next size then flips too.
    rules = policy_rules("auto", block_seq=2)
    rules["counts"] = {2: 10}
    rules["dim_counts"] = {(3, 2): mt.dim_slots(3, 2)}
    svc = service(rules)
    out = svc.issue(WORKER, roll=0)
    template = out.get("template") or {}
    check("a closed size is skipped and the next one flips to 3D",
          template.get("n_atoms") == 3 and template.get("dim") == 3, out)
    # An explicit 3d policy must never flip to 2D: a full 3D share skips
    # the size instead (and does not burn time on undrawable 2D offers).
    rules = policy_rules("3d", block_seq=2)
    rules["dim_counts"] = {(2, 3): mt.dim_slots(2, 3)}
    svc = service(rules)
    out = svc.issue(WORKER, roll=0)
    template = out.get("template") or {}
    check("the 3d policy skips a size whose 3D share is full",
          template.get("n_atoms") == 3 and template.get("dim") == 3, out)
    rules = policy_rules("2d", block_seq=1)
    rules["dim_counts"] = {(2, 2): mt.dim_slots(2, 2)}
    svc = service(rules)
    out = svc.issue(WORKER, roll=0)
    template = out.get("template") or {}
    check("the 2d policy falls back to 3D when its share is full",
          template.get("n_atoms") == 2 and template.get("dim") == 3, out)
    # Queue and pending results hold their (n, dim) share too.
    svc = service(policy_rules("auto", block_seq=1))
    svc._pending["t1"] = {"n": 4, "dim": 2, "at": 0.0}
    svc.queue._items["h"] = {"template": {"n_atoms": 4, "dim": 3}}
    check("pending and queued results count by (n, dim)",
          svc._pending_dim_counts() == {(4, 2): 1}
          and svc._queue_dim_counts() == {(4, 3): 1})


def min_size_tests():
    print("--- temporary smallest-allowed-size switch ---")
    rules = policy_rules("auto", block_seq=1)
    rules["min_size_only"] = True
    rules["floor_n"] = 8
    svc = service(rules)
    out = svc.issue(WORKER, roll=99)
    template = out.get("template") or {}
    check("the switch ignores the roll and takes the floor",
          out.get("status") == "ok" and template.get("n_atoms") == 8, out)
    rules = policy_rules("auto", block_seq=1)
    rules["min_size_only"] = True
    rules["floor_n"] = 8
    rules["counts"] = {8: consensus.size_slots(8)}
    svc = service(rules)
    out = svc.issue(WORKER, roll=99)
    template = out.get("template") or {}
    check("when the floor quota is full it takes the next allowed size",
          template.get("n_atoms") == 9, out)
    rules = policy_rules("auto", block_seq=1)
    rules["floor_n"] = 8
    out = service(rules).issue(WORKER, roll=99)
    template = out.get("template") or {}
    check("without the switch roll 99 still takes floor + 2",
          template.get("n_atoms") == 10, out)


def min_size_cli_tests():
    print("--- master-cli min-size on/off/status ---")
    cli = os.path.join(ROOT, "src", "master", "master-cli.py")
    tmp = tempfile.mkdtemp(prefix="min_size_cli_")
    try:
        def run(action):
            return subprocess.run(
                [sys.executable, cli, "min-size", action,
                 "--results-dir", tmp],
                capture_output=True, text=True, timeout=30)

        marker = os.path.join(tmp, "master.min_size")
        r = run("on")
        check("min-size on creates the marker",
              r.returncode == 0 and os.path.exists(marker),
              (r.returncode, r.stdout, r.stderr))
        r = run("status")
        check("min-size status reports ON",
              r.returncode == 0 and "ON" in r.stdout, r.stdout)
        r = run("off")
        check("min-size off removes the marker",
              r.returncode == 0 and not os.path.exists(marker),
              (r.returncode, r.stdout, r.stderr))
        r = run("status")
        check("min-size status reports OFF",
              r.returncode == 0 and "OFF" in r.stdout, r.stdout)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def chain_dim_counts_tests():
    print("--- (n, dim) counts read from the chain ---")
    tmp = tempfile.mkdtemp(prefix="dim_counts_")
    try:
        element_dir = os.path.join(tmp, "Cu")
        v301.write_genesis(element_dir)
        v301.append_block(element_dir, worker=WORKER, assembler=WORKER,
                          n=3, dim=2, nonce=1)
        v301.append_block(element_dir, worker=WORKER, assembler=WORKER,
                          n=3, dim=3, nonce=2)
        v301.append_block(element_dir, worker=WORKER, assembler=WORKER,
                          n=4, dim=2, nonce=3)
        counts = chain.dim_counts(element_dir)
        check("genesis is not counted in the dim counts",
              sum(counts.values()) == 3, counts)
        check("dim counts split the chain by (n, dim)",
              counts == {(3, 2): 1, (3, 3): 1, (4, 2): 1}, counts)
        check("a height limit stops at the prefix",
              chain.dim_counts(element_dir, height=2) == {(3, 2): 1},
              chain.dim_counts(element_dir, height=2))

        class FakeService:
            queue = mt.ResultQueue()

        cfg = {"output_dir": element_dir, "composition": {"Cu": 1},
               "atom_diameter": 2.56, "element": "Cu"}
        rules = wiring.rules_for(cfg, chain, FakeService())
        check("the wired rules carry the dim counts",
              rules.get("dim_counts") == {(3, 2): 1, (3, 3): 1, (4, 2): 1},
              rules.get("dim_counts"))
        check("the wired rules name the element the master serves",
              rules.get("element") == "Cu", rules.get("element"))
        marker = os.path.join(tmp, "master.min_size")
        with open(marker, "w", encoding="utf-8") as f:
            f.write("1\n")
        try:
            small = wiring.rules_for(cfg, chain, FakeService())
        finally:
            os.remove(marker)
        normal = wiring.rules_for(cfg, chain, FakeService())
        check("the local marker keeps the same network floor",
              small.get("min_size_only") is True
              and small.get("floor_n") == normal.get("floor_n")
              and normal.get("floor_n") == chain.floor_n_at(
                  element_dir, chain.next_seq(element_dir) - 1, 1),
              (small.get("floor_n"), normal.get("floor_n")))
        check("without the marker the normal floor returns",
              normal.get("min_size_only") is False,
              normal.get("min_size_only"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    choose_dim_tests()
    service_tests()
    config_tests()
    wiring_tests()
    dim_quota_tests()
    dim_quota_service_tests()
    min_size_tests()
    min_size_cli_tests()
    chain_dim_counts_tests()
    print(f"\nRESULT: {TOTAL - FAILED}/{TOTAL} passed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
