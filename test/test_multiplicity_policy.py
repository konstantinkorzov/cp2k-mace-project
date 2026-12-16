#!/usr/bin/env python3
"""Deterministic multiplicity / open-shell policy (consensus rule).

The rule (protocol/spin.py): ionic valence configurations, Hund's rule
(high-spin 3d, low-spin 4d/5d); a partially filled d shell couples
ferromagnetically, everything else gets the minimum spin from electron parity.
No CP2K: pure values, block headers and a chain.

Run: python3 test/test_multiplicity_policy.py
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

import _v301_chain as v301  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.core import elements as elem  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.master import acceptance  # noqa: E402
from dftnet.master import templates as mt  # noqa: E402
from dftnet.master.template_service import TemplateService  # noqa: E402
from dftnet.protocol import consensus, crypto, pq, spin  # noqa: E402
from dftnet.protocol import geometry_v301 as draw  # noqa: E402
from dftnet.protocol import template as tpl  # noqa: E402
from dftnet.worker import cp2k_input  # noqa: E402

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


def payable(seed_byte: int) -> str:
    """A valid payable address from one seed byte."""
    seed = bytes([seed_byte]) * 32
    return crypto.address_v2_from_keys(
        crypto.public_key_from_seed(seed),
        pq.public_from_seed(pq.seed_from_ed25519(seed)))


WORKER = payable(0x22)
ASSEMBLER = payable(0x11)


def rule(comp: dict, n_atoms: int, charge: int = 0) -> int:
    """The consensus multiplicity of one composition/size."""
    chemistry = elem.chemistry_for(comp)
    return consensus.multiplicity_for(
        n_atoms, n_valence=sum(chemistry[s]["valence"] * c
                               for s, c in comp.items()),
        formula_size=sum(comp.values()), charge=charge, multiplicity=0,
        composition=comp, chemistry=chemistry)


def electrons(comp: dict, n_atoms: int, charge: int = 0) -> int:
    """Total valence electrons of the cluster."""
    chemistry = elem.chemistry_for(comp)
    return (sum(chemistry[s]["valence"] * c for s, c in comp.items())
            * n_atoms // sum(comp.values()) - charge)


def catalogue_tests():
    print("--- the valence-shell table is the element catalogue ---")
    for sym, potential in elem.PSEUDOPOTENTIALS.items():
        q = int(str(potential).rsplit("-q", 1)[1])
        shells = elem.VALENCE_SHELLS.get(sym)
        check(f"{sym}: shells exist and sum to valence {q}",
              bool(shells) and sum(c for _l, c in shells) == q,
              str(shells))
        unpaired = spin.unpaired_electrons(sym, 0)
        check(f"{sym}: neutral atom unpaired + 1 = ground multiplicity",
              unpaired is not None
              and unpaired + 1 == elem.ATOM_GROUND_MULTIPLICITY[sym],
              f"{unpaired} vs {elem.ATOM_GROUND_MULTIPLICITY[sym]}")
    check("an element without the shell table gives None",
          spin.unpaired_electrons("Xx", 0) is None)
    check("an impossible oxidation state gives None",
          spin.unpaired_electrons("Fe", 99) is None)


def rule_tests():
    print("--- closed-shell systems keep the old parity rule ---")
    cases = (
        ("H2O n=3", {"H": 2, "O": 1}, 3, 1),
        ("CO2 n=3", {"C": 1, "O": 2}, 3, 1),
        ("CH4 n=5", {"C": 1, "H": 4}, 5, 1),
        ("NaCl n=2", {"Na": 1, "Cl": 1}, 2, 1),
        ("MgO n=2", {"Mg": 1, "O": 1}, 2, 1),
        ("Al2O3 n=5", {"Al": 2, "O": 3}, 5, 1),
        ("Cu n=2", {"Cu": 1}, 2, 1),
        ("Cu n=3", {"Cu": 1}, 3, 2),
        ("Cu n=4", {"Cu": 1}, 4, 1),
        ("Au n=3", {"Au": 1}, 3, 2),
        ("Cu2O n=3", {"Cu": 2, "O": 1}, 3, 1),
    )
    for name, comp, n, want in cases:
        check(f"{name}: multiplicity {want}", rule(comp, n) == want,
              str(rule(comp, n)))
    print("--- open d shell: high-spin ionic coupling ---")
    cases = (
        ("Fe n=3 (d6, 4 each)", {"Fe": 1}, 3, 13),
        ("Fe2O3 n=5 (Fe3+ d5, 5 each)", {"Fe": 2, "O": 3}, 5, 11),
        ("Fe2O3 n=10 (two units)", {"Fe": 2, "O": 3}, 10, 21),
        ("FeO n=2 (Fe2+ d6, 4)", {"Fe": 1, "O": 1}, 2, 5),
        ("CuO n=2 (Cu2+ d9, 1)", {"Cu": 1, "O": 1}, 2, 2),
        ("CuO n=4 (two units, 2)", {"Cu": 1, "O": 1}, 4, 3),
        ("MnO n=2 (Mn2+ d5, 5)", {"Mn": 1, "O": 1}, 2, 6),
        ("MnO2 n=3 (Mn4+ d3, 3)", {"Mn": 1, "O": 2}, 3, 4),
        ("NiO n=2 (Ni2+ d8, 2)", {"Ni": 1, "O": 1}, 2, 3),
        ("Cr2O3 n=5 (Cr3+ d3, 6)", {"Cr": 2, "O": 3}, 5, 7),
        ("Ti n=3 (d2, 2 each)", {"Ti": 1}, 3, 7),
        ("Cr n=3 (d5 s1, 6 each)", {"Cr": 1}, 3, 19),
    )
    for name, comp, n, want in cases:
        got = rule(comp, n)
        check(f"{name}: multiplicity {want}", got == want, str(got))
    print("--- parity invariant: 2S has the parity of the electron count ---")
    for name, comp, n, _want in cases:
        got = rule(comp, n)
        e = electrons(comp, n)
        check(f"{name}: (mult-1) % 2 == electrons % 2",
              (got - 1) % 2 == e % 2, f"mult={got} e={e}")
    check("the same composition/size is deterministic",
          rule({"Fe": 2, "O": 3}, 5) == rule({"Fe": 2, "O": 3}, 5))
    check("an unparseable system falls back to parity",
          consensus.multiplicity_for(
              3, n_valence=11, formula_size=1, charge=0, multiplicity=0)
          == 2)


def acceptance_tests():
    print("--- the config value is not a spin override ---")
    cuo_cfg = {
        "element": "CuO", "composition": {"Cu": 1, "O": 1},
        "chemistry": elem.chemistry_for({"Cu": 1, "O": 1}),
        "charge": 0, "multiplicity": 4, "formula_size": 2,
    }
    check("CuO n=2 stays 2 even with config multiplicity 4",
          acceptance.effective_multiplicity(2, cuo_cfg) == 2)
    fe_cfg = {
        "element": "Fe", "composition": {"Fe": 1},
        "chemistry": elem.chemistry_for({"Fe": 1}),
        "charge": 0, "multiplicity": 1, "formula_size": 1,
    }
    check("Fe n=3 is 13 even with config multiplicity 1",
          acceptance.effective_multiplicity(3, fe_cfg) == 13)
    no_chem = {"element": "Cu", "composition": {"Cu": 1}, "charge": 0,
               "multiplicity": 0}
    check("a config without chemistry still gets the rule",
          acceptance.effective_multiplicity(3, no_chem) == 2)

    print("--- the service offers the resolved spin to the worker ---")
    cfg = {"element": "Fe", "composition": {"Fe": 1},
           "chemistry": elem.chemistry_for({"Fe": 1}), "charge": 0,
           "formula_size": 1}
    rules = {"counts": {}, "floor_n": 2, "formula_size": 1,
             "allowed_bases": {BASE}, "known": [], "head_id": BASE,
             "composition": {"Fe": 1}, "dim": 3}
    svc = TemplateService(
        cfg=cfg, queue=mt.ResultQueue(), rules=lambda: rules,
        verifier=lambda one: {"valid": True},
        assemble=lambda item: "block-1", charge=0,
        multiplicity_fn=lambda n: acceptance.effective_multiplicity(n, cfg))
    offer = svc.issue(WORKER, roll=0)
    check("a Fe template is issued", offer.get("status") == "ok", offer)
    check("the offer's task cfg carries the resolved multiplicity 9 (n=2)",
          offer.get("cfg", {}).get("multiplicity") == 9,
          str(offer.get("cfg", {}).get("multiplicity")))
    text = cp2k_input.render_cp2k_input(
        "spin", [[0.0, 0.0, 0.0]] * 3,
        {"element": "Fe", "potential": elem.get_potential("Fe"),
         "charge": 0, "multiplicity": 13,
         **dict(consensus.CP2K_PROFILE)}, run_type="ENERGY")
    check("CP2K input spells MULTIPLICITY 13 for Fe3",
          "MULTIPLICITY 13" in text)


def header_tests(tmp: str):
    print("--- header validation enforces the rule, not just a range ---")
    d = os.path.join(tmp, "Fe")
    h1, _cfg = v301.write_genesis(d, name="Fe")
    base = h1["block_id"]
    t = tpl.make_template(system="Fe", composition={"Fe": 1}, dim=3,
                          n_atoms=3, nonce=5, base_id=base,
                          worker_address=WORKER)
    species, points = draw.expected_template_geometry(t)
    sha, rel = v301.dummy_blob(d, "fe3")
    seq = chain.next_seq(d)
    coinbase = chain.make_coinbase_outputs(seq, [
        {"value": consensus.REWARD_VALUE, "address": WORKER},
        {"value": consensus.COINBASE_VALUE - consensus.REWARD_VALUE,
         "address": ASSEMBLER}])
    path = chain.write_block(
        d, "Fe", 3, sha, rel, [coinbase],
        cp2k_version="test", cp2k_build="",
        cp2k_params=dict(consensus.CP2K_PROFILE),
        dft={"energy_ev": -2.0,
             "forces_ev_ang": [[0.0, 0.0, 0.0]] * 3,
             "geometry": points.tolist(), "species": species},
        nonce=5, dim=3, composition={"Fe": 1},
        template_hash=t["template_hash"], base=base, worker_address=WORKER)
    h2 = chain.read_block(path)[0]
    check("write_block derives Fe3 multiplicity 13",
          h2["multiplicity"] == 13, str(h2["multiplicity"]))
    check("Fe3 passes the header rules",
          chain.validate_header(h2, allowed_bases={base}) == [],
          chain.validate_header(h2, allowed_bases={base})[:3])
    report = chain.verify_chain(d)
    check("the Fe chain verifies", report["ok"], report["problems"][:3])

    for bad, why in ((1, "singlet"), (5, "another spin"), (13 + 2, "too high"),
                     (50, "above the electron count + 1")):
        broken = dict(h2, multiplicity=bad)
        broken["block_id"] = chain.block_id_of(broken)
        probs = chain.validate_header(broken, allowed_bases={base})
        check(f"Fe3 multiplicity {bad} ({why}) is refused",
              rc.has_code(probs, rc.BLOCK_MULTIPLICITY), probs[:2])

    print("--- Cu3 keeps the parity rule of the live chain ---")
    cu = os.path.join(tmp, "Cu")
    hc1, _ = v301.write_genesis(cu, name="Cu")
    hc2 = v301.append_block(cu, worker=WORKER, assembler=ASSEMBLER, name="Cu",
                            n=3, dim=3, nonce=7)
    check("a Cu3 block written without multiplicity gets 2",
          hc2["multiplicity"] == 2, str(hc2["multiplicity"]))
    broken = dict(hc2, multiplicity=1)
    broken["block_id"] = chain.block_id_of(broken)
    probs = chain.validate_header(broken, allowed_bases={hc1["block_id"]})
    check("a Cu3 singlet (wrong parity) is refused",
          rc.has_code(probs, rc.BLOCK_MULTIPLICITY), probs[:2])
    check("the Cu chain verifies", chain.verify_chain(cu)["ok"])


def main():
    """Run all checks; returns the process code."""
    print("--- deterministic multiplicity policy ---")
    tmp = tempfile.mkdtemp(prefix="multiplicity_policy_")
    try:
        catalogue_tests()
        rule_tests()
        acceptance_tests()
        header_tests(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
