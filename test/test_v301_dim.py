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
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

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


def main():
    choose_dim_tests()
    service_tests()
    config_tests()
    wiring_tests()
    print(f"\nRESULT: {TOTAL - FAILED}/{TOTAL} passed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
