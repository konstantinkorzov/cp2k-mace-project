#!/usr/bin/env python3
"""v30.1 block assembly: one verified template result becomes the next block.

Offline (no CP2K): the verdict is injected, the state is a dummy file placed
where /submit-state would leave it. Checks the block header, the template
fields, the coinbase split and that the full verifier accepts the result.

Run: python3 test/test_v301_assembly.py
"""

import hashlib
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet import chain  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.master import blocks as mblocks  # noqa: E402
from dftnet.master import states  # noqa: E402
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


def chain_block1(tmp: str) -> tuple[str, dict]:
    d = os.path.join(tmp, "Cu")
    os.makedirs(d)
    sha, rel = dummy_blob(d, "one")
    hdr = {"prev_id": chain.ZERO_HASH, "nonce": 1, "n_atoms": 2,
           "dim": consensus.dim_for_height(0), "atom_diameter": 2.56,
           "system": "Cu", "composition": {"Cu": 1}}
    path = chain.write_block(
        d, "Cu", 2, sha, rel,
        [chain.make_coinbase_outputs(1, [{"value": chain.COINBASE_VALUE,
                                          "address": ASSEMBLER}])],
        cp2k_version="audit", cp2k_build="",
        cp2k_params=dict(consensus.CP2K_PROFILE),
        dft={"energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
             "geometry": chain.expected_geometry(hdr).tolist(),
             "species": ["Cu", "Cu"]},
        nonce=1, atom_diameter=2.56, composition={"Cu": 1})
    return d, chain.read_block(path)[0]


def incoming_state(d: str, tag: str) -> str:
    """Place a dummy state where /submit-state leaves it; returns its sha256."""
    data = (tag.encode() * 900)[:4000]
    sha = hashlib.sha256(data).hexdigest()
    path = os.path.join(states.incoming_dir(d), f"{sha}.wfn")
    with open(path, "wb") as f:
        f.write(data)
    return sha


def config(d: str) -> dict:
    return {"output_dir": d, "element": "Cu", "composition": {"Cu": 1},
            "charge": 0, "cp2k_version": "audit", "cp2k_build": "",
            "reward_address": ASSEMBLER}


def assemble(d: str, template: dict, sha: str, *, multiplicity: int = 1):
    species, points = draw.expected_template_geometry(template)
    payload = {"geometry": points.tolist(), "species": species,
               "state_sha256": sha}
    verdict = {"energy_ev": -2.0,
               "forces_ev_ang": [[0.0, 0.0, 0.0]] * int(template["n_atoms"]),
               "state_sha256": sha}
    info: dict = {}
    path = mblocks.write_template_block(
        cfg=config(d), chain_mod=chain, wallet=None, template=template,
        payload=payload, verdict=verdict, info=info, tr=lambda s: s,
        inline_max_bytes=1 << 20,
        drain_mempool=lambda utxo, seq, confs: ([], 0),
        blob_mark_used=lambda rel: None,
        mempool_commit=lambda txs: None, master_reward=ASSEMBLER)
    return path, info


def template_for(base_id: str, *, n_atoms: int = 3, nonce: int = 21,
                 worker: str = WORKER, composition: dict | None = None) -> dict:
    return tpl.make_template(system="Cu", composition=composition or {"Cu": 1},
                             dim=3, n_atoms=n_atoms, nonce=nonce,
                             base_id=base_id, worker_address=worker)


def assembly_tests(tmp: str):
    print("--- one verified result becomes a block ---")
    d, h1 = chain_block1(tmp)
    sha = incoming_state(d, "two")
    template = template_for(h1["block_id"])
    path, info = assemble(d, template, sha)
    check("the block is written", path is not None and info.get("block") == path,
          info.get("reason"))
    header = chain.read_block(path)[0]
    check("the header carries the template",
          header.get("template_hash") == template["template_hash"]
          and header.get("base") == h1["block_id"]
          and header.get("worker_address") == WORKER)
    check("the state of the result is the stored blob",
          header.get("state_sha256") == sha)
    check("the diameter is derived from the draw",
          header.get("atom_diameter")
          == consensus.canonical_diameter_text(draw.draw_diameter(
              draw.expected_header_geometry(header))))
    problems = chain.validate_header(header, allowed_bases={h1["block_id"]})
    check("the assembled header passes its own rules", problems == [], problems[:3])
    report = chain.verify_chain(d)
    check("the chain verifies with the assembled block", report["ok"],
          report["problems"][:3])

    txs = chain.read_block(path)[2]
    coinbase = [t for t in txs if t.get("type") == "coinbase"][0]
    outputs = coinbase["outputs"]
    paid = [o for o in outputs
            if WORKER in chain.policy_addresses(o.get("policy"))]
    check("the worker is paid exactly 25M",
          len(paid) == 1 and paid[0]["value"] == consensus.REWARD_VALUE)
    check("the assembler gets the remainder",
          sum(o["value"] for o in outputs if o not in paid)
          == consensus.COINBASE_VALUE - consensus.REWARD_VALUE)
    check("the block reports the reward", info.get("reward_paid") is True)
    return d, h1


def refusal_tests(tmp: str):
    print("--- assembly refuses what acceptance would refuse ---")
    d, h1 = chain_block1(tmp)
    sha = incoming_state(d, "three")

    other = template_for(h1["block_id"], n_atoms=2, nonce=31,
                         composition={"Cu": 2})
    path, info = assemble(d, other, sha)
    check("another composition than the chain is refused",
          path is None and "composition" in str(info.get("reason")))
    check("nothing was written for the refusal",
          chain.next_seq(d) == 2)

    stale = template_for("ef" * 32, nonce=32)
    path, info = assemble(d, stale, sha)
    check("a base outside the chain window is refused",
          path is None and "base" in str(info.get("reason")).lower())

    bad_pay = template_for(h1["block_id"], nonce=33, worker="nope")
    path, info = assemble(d, bad_pay, sha)
    check("an unpayable template address is refused",
          path is None and "payable" in str(info.get("reason")).lower())

    missing = template_for(h1["block_id"], nonce=34)
    path, info = assemble(d, missing, "00" * 32)
    check("a result without its state file is refused",
          path is None and info.get("reason"))


def main():
    tmp = tempfile.mkdtemp(prefix="v301_assembly_")
    try:
        assembly_tests(os.path.join(tmp, "a"))
        refusal_tests(os.path.join(tmp, "b"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
