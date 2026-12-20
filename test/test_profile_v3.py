#!/usr/bin/env python3
"""Flexible CP2K profile v3: bounds, template hash, block, worker rejection.

Run: python3 test/test_profile_v3.py
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

import _v301_chain as v301  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.master import acceptance  # noqa: E402
from dftnet.master import templates as mt  # noqa: E402
from dftnet.master.template_service import TemplateService  # noqa: E402
from dftnet.protocol import consensus, crypto, pq  # noqa: E402
from dftnet.protocol import template as tpl  # noqa: E402
from dftnet.worker import profile_policy  # noqa: E402
from dftnet.worker.template_client import Outbox, TemplateClient  # noqa: E402
from dftnet.worker.template_compute import compute_with_runner  # noqa: E402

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


def payable(seed_byte: int) -> str:
    seed = bytes([seed_byte]) * 32
    return crypto.address_v2_from_keys(
        crypto.public_key_from_seed(seed),
        pq.public_from_seed(pq.seed_from_ed25519(seed)))


WORKER = payable(0x22)
ASSEMBLER = payable(0x11)
PROFILE = dict(consensus.CP2K_PROFILE, eps_scf=1e-7,
               ot_preconditioner="FULL_ALL", ot_linesearch="3PNT",
               ot_energy_gap=0.05)
SMEAR_PROFILE = dict(consensus.CP2K_PROFILE, eps_scf=1e-5,
                     scf_solver="SMEAR", smear_temperature=300.0,
                     mix_method="KERKER_MIXING", mix_alpha=0.05,
                     mix_beta=1.5, added_mos=16)


def make(profile=PROFILE, geom_version=7, **kw):
    return tpl.make_template(
        system="Cu", composition={"Cu": 1}, dim=3, n_atoms=2, nonce=7,
        base_id=BASE, worker_address=WORKER, geom_version=geom_version,
        profile=profile, **kw)


def profile_tests():
    print("--- consensus profile envelope ---")
    check("the consensus floor profile is valid",
          consensus.profile_valid(dict(consensus.CP2K_PROFILE)) == []
          and consensus.CP2K_PROFILE["eps_scf"] == 1e-5)
    check("a tighter/more expensive profile is valid",
          consensus.profile_valid(PROFILE) == [],
          consensus.profile_valid(PROFILE))
    bad = dict(consensus.CP2K_PROFILE, cutoff=300)
    check("cutoff below the floor is refused",
          any("cutoff" in x for x in consensus.profile_valid(bad)))
    check("the v32 cutoff floor is 600 Ry (500 is refused)",
          any("cutoff" in x for x in consensus.profile_valid(
              dict(consensus.CP2K_PROFILE, cutoff=500))))
    bad = dict(consensus.CP2K_PROFILE, eps_scf=1e-4)
    check("eps_scf above the 1e-5 fork floor is refused",
          any("eps_scf" in x for x in consensus.profile_valid(bad)))
    check("eps_scf 1e-5 is accepted and 1e-6 (tighter) stays valid",
          consensus.profile_valid(dict(consensus.CP2K_PROFILE,
                                       eps_scf=1e-5)) == []
          and consensus.profile_valid(dict(consensus.CP2K_PROFILE,
                                           eps_scf=1e-6)) == [])
    bad = dict(consensus.CP2K_PROFILE, eps_default=1e-8)
    check("looser eps_default is refused",
          any("eps_default" in x for x in consensus.profile_valid(bad)))
    bad = dict(consensus.CP2K_PROFILE, dftd3_type="DFTD3")
    check("changing D3 is refused",
          any("dftd3_type" in x for x in consensus.profile_valid(bad)))
    bad = dict(consensus.CP2K_PROFILE, cell_padding_frac=0.05)
    check("changing the cell rule is refused",
          any("cell_padding_frac" in x for x in consensus.profile_valid(bad)))
    bad = dict(consensus.CP2K_PROFILE, cutoff=600.0)
    check("non-canonical numeric type is refused",
          any("not int" in x for x in consensus.profile_valid(bad)))
    bad = dict(consensus.CP2K_PROFILE, extra=1)
    check("unknown profile keys are refused",
          any("unknown" in x for x in consensus.profile_valid(bad)))
    bad = dict(consensus.CP2K_PROFILE)
    bad.pop("cutoff")
    check("missing required keys are refused",
          any("missing" in x for x in consensus.profile_valid(bad)))
    bad = dict(consensus.CP2K_PROFILE, ot_preconditioner="NOPE")
    check("an unknown preconditioner is refused",
          any("ot_preconditioner" in x for x in consensus.profile_valid(bad)))
    check("box padding may only grow from the v32 5 A floor",
          consensus.profile_valid(dict(consensus.CP2K_PROFILE,
                                       box_padding=6.0)) == []
          and consensus.profile_valid(dict(consensus.CP2K_PROFILE,
                                           box_padding=4.0)))

    print("--- validated SMEAR solver profile ---")
    check("a complete SMEAR profile is valid",
          consensus.profile_valid(SMEAR_PROFILE) == [],
          consensus.profile_valid(SMEAR_PROFILE))
    missing = dict(SMEAR_PROFILE)
    missing.pop("smear_temperature")
    check("SMEAR requires smear_temperature",
          any("smear_temperature" in x
              for x in consensus.profile_valid(missing)))
    missing = dict(SMEAR_PROFILE)
    missing.pop("added_mos")
    check("SMEAR requires added_mos",
          any("added_mos" in x for x in consensus.profile_valid(missing)))
    missing = dict(SMEAR_PROFILE)
    missing.pop("mix_beta")
    check("KERKER requires mix_beta (BETA is the Kerker denominator)",
          any("mix_beta" in x for x in consensus.profile_valid(missing)))
    check("smearing at the 300 K cap is accepted",
          consensus.profile_valid(dict(SMEAR_PROFILE,
                                       smear_temperature=300.0)) == [])
    bad = dict(SMEAR_PROFILE, smear_temperature=301.0)
    check("smearing above the 300 K cap is refused",
          any("smear_temperature" in x
              for x in consensus.profile_valid(bad)))
    bad = dict(SMEAR_PROFILE, added_mos=0)
    check("added_mos below 1 is refused",
          any("added_mos" in x for x in consensus.profile_valid(bad)))
    bad = dict(SMEAR_PROFILE, added_mos=1000)
    check("added_mos above the cost cap is refused",
          any("added_mos" in x for x in consensus.profile_valid(bad)))
    bad = dict(SMEAR_PROFILE, mix_method="NOPE")
    check("an unknown mixer is refused",
          any("mix_method" in x for x in consensus.profile_valid(bad)))
    bad = dict(consensus.CP2K_PROFILE, added_mos=16)
    check("SMEAR keys without scf_solver=SMEAR are refused",
          any("smear keys" in x for x in consensus.profile_valid(bad)))
    check("SMEAR profile changes the template hash",
          make(profile=SMEAR_PROFILE)["template_hash"]
          != make(profile=PROFILE)["template_hash"])
    tsmear = make(profile=SMEAR_PROFILE)
    hsmear = dict(tsmear)
    hsmear["base"] = hsmear.pop("base_id")
    hsmear["template_hash"] = tsmear["template_hash"]
    check("SMEAR template round-trips through the header",
          tpl.template_from_header(hsmear) == tsmear
          and tpl.template_shape_problems(tsmear) == [])


def template_tests():
    print("--- template v3 ---")
    t = make()
    check("v3 carries the profile and geom_version and is valid",
          t["version"] == tpl.TEMPLATE_VERSION
          and t["cp2k_params"] == PROFILE and t["geom_version"] == 7
          and tpl.template_shape_problems(t) == [],
          tpl.template_shape_problems(t))
    check("template_profile returns the v3 profile",
          tpl.template_profile(t) == PROFILE)
    check("the profile is in the hash",
          make(profile=dict(PROFILE, cutoff=700))["template_hash"]
          != t["template_hash"])
    bad = dict(t, cp2k_params=dict(PROFILE, cutoff=300))
    check("a tampered/low profile fails template shape",
          rc.has_code(tpl.template_shape_problems(bad), rc.TEMPLATE_HASH)
          or rc.has_code(tpl.template_shape_problems(bad), rc.TEMPLATE_SHAPE))
    bad = dict(t, template_hash="0" * 64)
    check("a tampered v3 hash is rejected",
          rc.has_code(tpl.template_shape_problems(bad), rc.TEMPLATE_HASH))
    t8 = make(geom_version=8)
    check("v3 works with geometry v8",
          t8["geom_version"] == 8
          and tpl.template_geometry_version(t8) == 8
          and tpl.template_shape_problems(t8) == [])
    # reconstruction from a block header, both v3 and legacy v1
    header3 = {"system": "Cu", "composition": {"Cu": 1}, "dim": 3,
               "n_atoms": 2, "nonce": 7, "base": BASE,
               "worker_address": WORKER, "geom_version": 7,
               "cp2k_params": PROFILE, "template_hash": t["template_hash"]}
    back = tpl.template_from_header(header3)
    check("a v3 template is rebuilt from the header by its hash",
          back["version"] == 3 and back["cp2k_params"] == PROFILE
          and tpl.template_hash_of(back) == t["template_hash"])
    print("--- old v1/v2 templates are not supported by the fork ---")
    old_body = {"version": 1, "system": "Cu", "composition": {"Cu": 1},
                "dim": 3, "n_atoms": 2, "nonce": 7, "base_id": BASE,
                "worker_address": WORKER}
    old_body["template_hash"] = tpl.template_hash_of(old_body)
    check("a v1 template without geom_version/cp2k_params is refused",
          bool(tpl.template_shape_problems(old_body)))
    header1 = {"system": "Cu", "composition": {"Cu": 1}, "dim": 3,
               "n_atoms": 2, "nonce": 7, "base": BASE,
               "worker_address": WORKER, "geom_version": 7,
               "template_hash": old_body["template_hash"]}
    back1 = tpl.template_from_header(header1)
    check("a header without cp2k_params is not a valid template",
          bool(tpl.template_shape_problems(back1)))


def block_tests(tmp):
    print("--- v3 block round trip ---")
    d = os.path.join(tmp, "Cu")
    v301.write_genesis(d, name="Cu")
    h1 = chain.list_blocks(d)[-1]
    t = tpl.make_template(
        system="Cu", composition={"Cu": 1}, dim=3, n_atoms=2, nonce=17,
        base_id=h1["block_id"], worker_address=WORKER, geom_version=7,
        profile=PROFILE)
    hdr = v301.append_block(d, worker=WORKER, assembler=ASSEMBLER,
                            template=t)
    check("a v3 block header carries the exact profile",
          hdr["cp2k_params"] == PROFILE, hdr.get("cp2k_params"))
    path = chain.list_blocks(d)[-1]["path"]
    v = chain.verify_block(d, path)
    check("a v3 block verifies", v["ok"], v.get("problems", [])[:2])
    # chain verify with v3 also sees the profile
    check("the chain with a v3 block verifies",
          chain.verify_chain(d)["ok"], chain.verify_chain(d)["problems"][:2])


def service_tests():
    print("--- master chooses the profile ---")
    snapshot = {"counts": {}, "floor_n": 2, "formula_size": 1,
                "allowed_bases": {BASE}, "head_id": BASE,
                "composition": {"Cu": 1}, "dim": 3, "known": []}
    cfg = {"element": "Cu", "composition": {"Cu": 1},
           "cp2k_profile": PROFILE}
    svc = TemplateService(cfg=cfg, queue=mt.ResultQueue(),
                          rules=lambda: snapshot,
                          verifier=lambda one: {"valid": True},
                          assemble=lambda item: "block",
                          charge=0, multiplicity_fn=lambda n: 1)
    out = svc.issue(WORKER, roll=0)
    check("the master issues a v3 template with its profile",
          out.get("status") == "ok"
          and out["template"]["version"] == 3
          and out["template"]["cp2k_params"] == PROFILE
          and tpl.template_shape_problems(out["template"]) == [], out)
    check("the task_cfg carries the same profile",
          out["cfg"].get("cutoff") == 600
          and out["cfg"].get("eps_scf") == 1e-7)
    ints = dict(consensus.CP2K_PROFILE, box_padding=5,
                cell_max_factor=4, dftd3_r_cutoff=15)
    check("integer JSON spellings are refused as a canonical profile",
          consensus.profile_valid(ints) != [])
    fixed = consensus.normalize_profile(ints)
    check("normalize_profile makes the float fields canonical",
          fixed["box_padding"] == 5.0 and type(fixed["box_padding"]) is float
          and fixed["cell_max_factor"] == 4.0
          and fixed["dftd3_r_cutoff"] == 15.0
          and consensus.profile_valid(fixed) == []
          and type(ints["box_padding"]) is int, fixed)
    svc_ints = TemplateService(
        cfg={"element": "Cu", "composition": {"Cu": 1}, "cp2k_profile": ints},
        queue=mt.ResultQueue(), rules=lambda: snapshot,
        verifier=lambda one: {"valid": True}, assemble=lambda item: "block",
        charge=0, multiplicity_fn=lambda n: 1)
    fixed_out = svc_ints.issue(WORKER, roll=0)
    check("a master with integer-spelled config profile issues canonical floats",
          fixed_out.get("status") == "ok"
          and fixed_out["template"]["cp2k_params"]["box_padding"] == 5.0
          and fixed_out["template"]["cp2k_params"]["dftd3_r_cutoff"] == 15.0
          and tpl.template_shape_problems(fixed_out["template"]) == [],
          fixed_out.get("reason") if fixed_out.get("status") != "ok"
          else fixed_out["template"]["cp2k_params"])
    bad_cfg = dict(cfg, cp2k_profile=dict(consensus.CP2K_PROFILE, cutoff=100))
    svc_bad = TemplateService(cfg=bad_cfg, queue=mt.ResultQueue(),
                              rules=lambda: snapshot,
                              verifier=lambda one: {"valid": True},
                              assemble=lambda item: "block",
                              charge=0, multiplicity_fn=lambda n: 1)
    bad = svc_bad.issue(WORKER, roll=0)
    check("an invalid master profile is refused at issue",
          bad.get("status") == "rejected"
          and bad.get("code") == rc.TEMPLATE_SHAPE, bad)


def worker_tests():
    print("--- worker local rejection and profile application ---")
    t = make()
    check("a profile inside local limits is accepted",
          profile_policy.profile_problems(
              t, limits={"max_cutoff": 600, "max_box_padding": 8.0,
                         "max_profile_scf": 400,
                         "allowed_minimizers": ("DIIS",)}) == [])
    why = profile_policy.profile_problems(
        t, limits={"max_cutoff": 450, "max_box_padding": 4.0,
                   "max_profile_scf": 100,
                   "allowed_minimizers": ("CG",)})
    check("local limits reject a too-expensive profile",
          len(why) >= 3, why)

    calls = {"fetch": 0, "compute": 0}

    def fetch(address):
        calls["fetch"] += 1
        return {"status": "ok", "template": t}

    def compute(template, species, points):
        calls["compute"] += 1
        return {"state_path": "/tmp/x.wfn"}

    client = TemplateClient(
        worker_address=WORKER, fetch=fetch, compute=compute,
        upload_state=lambda p: "ab" * 32,
        submit=lambda r: {"status": "queued"},
        outbox=Outbox(), profile_check=lambda template: ["too expensive"])
    out = client.run_once()
    check("the worker rejects a template locally before CP2K",
          out.get("status") == "rejected_local"
          and calls["compute"] == 0 and calls["fetch"] == 1, out)

    seen = {}

    def run_task(task, cfg, logger, **kw):
        seen.update(cfg)
        return True, {"wfn_path": "/tmp/x.wfn", "energy_ev": -1.0,
                      "scf_steps": 3}

    class Log:
        def info(self, *a, **k):
            pass

        def warning(self, *a, **k):
            pass

    compute_fn = compute_with_runner(
        run_task, {"element": "Cu", "cutoff": 400, "eps_scf": 1e-6}, Log())
    out = compute_fn(t, ["Cu", "Cu"], [[0, 0, 0], [2.0, 0, 0]])
    check("the template profile overrides the master task_cfg",
          out.get("state_path") == "/tmp/x.wfn"
          and seen.get("cutoff") == 600 and seen.get("eps_scf") == 1e-7
          and seen.get("ot_preconditioner") == "FULL_ALL", seen)


def peer_tests():
    print("--- peer recompute uses the header profile ---")
    captured = {}

    class FakeChain:
        @staticmethod
        def materialize_blob(element_dir, rel, dst, max_bytes=None):
            with open(dst, "wb") as f:
                f.write(b"wfn")
            return dst

    def verify(coords, raw, run_cfg):
        captured.update(run_cfg)
        return {"valid": True}

    header = {"cp2k_params": PROFILE, "state_path": "blobs/" + "ab" * 32 + ".wfn"}
    dft = {"geometry": [[0, 0, 0], [2, 0, 0]], "species": ["Cu", "Cu"]}
    acceptance.peer_recompute(
        {"element": "Cu", "cutoff": 400, "eps_scf": 1e-6}, FakeChain, dft,
        header, element_dir="/tmp", expected_n=2, verify=verify)
    check("a peer verifies a block with the profile from its header",
          captured.get("cutoff") == 600 and captured.get("eps_scf") == 1e-7
          and captured.get("ot_preconditioner") == "FULL_ALL", captured)


def main():
    tmp = tempfile.mkdtemp(prefix="profile_v3_")
    try:
        profile_tests()
        template_tests()
        block_tests(tmp)
        service_tests()
        worker_tests()
        peer_tests()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
