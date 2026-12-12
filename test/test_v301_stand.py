#!/usr/bin/env python3
"""v30.1 stand: the work survives a new block; duplicates and old bases do not.

Offline: the master service is the real one (TemplateService + templates), the
verifier and the state file are fakes, the chain and the block writer are real.

Run: python3 test/test_v301_stand.py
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
from dftnet.master import templates as mt  # noqa: E402
from dftnet.master.states import incoming_dir  # noqa: E402
from dftnet.master.template_service import TemplateService  # noqa: E402
from dftnet.protocol import consensus, crypto, pq  # noqa: E402
from dftnet.protocol import geometry_v301 as draw  # noqa: E402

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


def blob(d: str, tag: str) -> tuple[str, str]:
    path = os.path.join(os.path.dirname(d), f"state-{tag}.wfn")
    with open(path, "wb") as f:
        f.write((tag.encode() * 200)[:4000])
    return chain.store_blob(d, path)


def block1(tmp: str) -> tuple[str, dict]:
    d = os.path.join(tmp, "Cu")
    os.makedirs(d)
    sha, rel = blob(d, "one")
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


def add_v30_block(d: str) -> None:
    sha, rel = blob(d, f"x{chain.next_seq(d)}")
    seq = chain.next_seq(d)
    dim = consensus.dim_for_height(seq - 1, 2.56, 1)
    hdr = {"prev_id": chain.previous_hash(d, seq), "nonce": seq, "n_atoms": 2,
           "dim": dim, "atom_diameter": 2.56, "system": "Cu",
           "composition": {"Cu": 1}}
    chain.write_block(
        d, "Cu", 2, sha, rel,
        [chain.make_coinbase_outputs(seq, [{"value": chain.COINBASE_VALUE,
                                            "address": ASSEMBLER}])],
        cp2k_version="audit", cp2k_build="",
        cp2k_params=dict(consensus.CP2K_PROFILE),
        dft={"energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
             "geometry": chain.expected_geometry(hdr).tolist(),
             "species": ["Cu", "Cu"]},
        nonce=seq, dim=dim, atom_diameter=2.56, composition={"Cu": 1})


def master(tmp: str) -> tuple[str, TemplateService, dict]:
    d, h1 = block1(tmp)
    sha = hashlib.sha256(b"v301-stand-state").hexdigest()
    os.makedirs(incoming_dir(d), exist_ok=True)
    with open(os.path.join(incoming_dir(d), f"{sha}.wfn"), "wb") as f:
        f.write(b"v301-stand-state")
    cfg = {"output_dir": d, "element": "Cu", "composition": {"Cu": 1},
           "charge": 0, "cp2k_version": "audit", "cp2k_build": "",
           "reward_address": ASSEMBLER}

    def rules() -> dict:
        height = chain.next_seq(d) - 1
        blocks = chain.list_blocks(d)
        return {"counts": chain.size_counts(d, height),
                "floor_n": chain.floor_n_at(d, height, 1),
                "formula_size": 1,
                "allowed_bases": {b["block_id"] for b in blocks[-10:]},
                "head_id": blocks[-1]["block_id"],
                "composition": {"Cu": 1}, "dim": 3,
                "known": mt.prefix_fingerprints(d)}

    def verify(result: dict) -> dict:
        return {"valid": True, "energy_ev": -2.0,
                "forces_ev_ang": [[0.0, 0.0, 0.0]] * len(result["species"]),
                "state_sha256": result["state_sha256"]}

    def assemble(item: dict):
        template = item["template"]
        return mblocks.write_template_block(
            cfg=cfg, chain_mod=chain, wallet=None, template=template,
            payload=item["result"], verdict=item["verdict"], tr=lambda s: s,
            inline_max_bytes=1 << 20,
            drain_mempool=lambda utxo, seq, conf: ([], 0),
            blob_mark_used=lambda rel: None,
            mempool_commit=lambda txs: None, master_reward=ASSEMBLER)

    svc = TemplateService(cfg=cfg, queue=mt.ResultQueue(), rules=rules,
                          verifier=verify, assemble=assemble, charge=0,
                          multiplicity_fn=lambda n: 1)
    return d, svc, cfg


def result_for(template: dict, sha: str) -> dict:
    species, points = draw.expected_template_geometry(template)
    return {"template": template, "geometry": points.tolist(),
            "species": species, "state_sha256": sha}


def main():
    tmp = tempfile.mkdtemp(prefix="v301_stand_")
    try:
        run(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


def run(tmp):
    print("--- a new block does not kill the work ---")
    d, svc, cfg = master(tmp)
    offered = svc.issue(WORKER, roll=0)
    template = offered["template"]
    base_id = template["base_id"]
    sha = os.listdir(incoming_dir(d))[0][:-4]

    # Another block appears while the worker is computing.
    add_v30_block(d)
    check("the chain moved past the template's base",
          chain.next_seq(d) == 3
          and chain.previous_hash(d, 2) == base_id)

    out = svc.accept(result_for(template, sha), "worker-1")
    check("the result is still accepted and becomes a block",
          out.get("status") == "queued"
          and [r["status"] for r in out.get("assembly") or []] == ["written"],
          out)
    last = chain.list_blocks(d)[-1]
    header = chain.read_block(last["path"])[0]
    check("the block is ordered against the old base",
          header.get("base") == base_id
          and header.get("template_hash") == template["template_hash"])
    block_dft = chain.read_block(last["path"])[1]
    check("the geometry is the draw of the template, not the new head's work",
          block_dft["geometry"]
          == draw.expected_template_geometry(template)[1].tolist())
    check("the full chain verifies", chain.verify_chain(d)["ok"],
          chain.verify_chain(d)["problems"][:3])

    print("--- a duplicate structure is refused ---")
    again = svc.accept(result_for(template, sha), "worker-2")
    refused = (again.get("status") == "duplicate"
               or rc.has_code(again.get("problems") or [], rc.TEMPLATE_DUPLICATE))
    check("the same structure cannot be sold twice", refused, again)

    print("--- a base that fell out of the window is refused ---")
    second = svc.issue(WORKER, roll=50)
    t2 = second["template"]
    for _ in range(10):
        add_v30_block(d)
    before = chain.next_seq(d)
    out = svc.accept(result_for(t2, sha), "worker-3")
    check("an 11-block-old base is not accepted",
          out.get("status") == "rejected"
          and rc.has_code(out.get("problems") or [], rc.TEMPLATE_BASE),
          out)
    check("nothing was written for it", chain.next_seq(d) == before)

    print("--- any master accepts (no task record) ---")
    third = svc.issue(WORKER, roll=50)
    check("a fresh offer is available after the drop",
          third.get("status") == "ok")


if __name__ == "__main__":
    sys.exit(main())
