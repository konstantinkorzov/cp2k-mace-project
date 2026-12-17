#!/usr/bin/env python3
"""GEOM_VERSION 8 dispatch: v2 templates, v8 blocks, v7 blocks untouched.

No CP2K: geometry is generated (milliseconds), the blob is a dummy file, and
the block/verify path is exercised through the real chain modules.

Run: python3 test/test_geometry_v8_dispatch.py
"""

import hashlib
import os
import shutil
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

import _v301_chain as v301  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.master import blocks as mblocks  # noqa: E402
from dftnet.master import states  # noqa: E402
from dftnet.master.template_service import TemplateService  # noqa: E402
from dftnet.protocol import (  # noqa: E402
    consensus,
    crypto,
    geometry,  # noqa: E402
    pq,
)
from dftnet.protocol import geometry_v8 as g8  # noqa: E402
from dftnet.protocol import geometry_v301 as g7  # noqa: E402
from dftnet.protocol import template as tpl  # noqa: E402
from dftnet.worker.cp2k_input import resolve_cell_size  # noqa: E402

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
BASE = "a" * 64


def make_template(geom_version=None, **changes):
    fields = {
        "system": "Cu", "composition": {"Cu": 1}, "dim": 3,
        "n_atoms": 3, "nonce": 17, "base_id": BASE,
        "worker_address": WORKER,
    }
    fields.update(changes)
    return tpl.make_template(geom_version=geom_version, **fields)


def dummy_blob(element_dir: str, tag: str) -> tuple[str, str]:
    path = os.path.join(os.path.dirname(element_dir), f"state-{tag}.wfn")
    with open(path, "wb") as f:
        f.write((tag.encode() * 128)[:1200])
    return chain.store_blob(element_dir, path)


def incoming_state(d: str, tag: str) -> str:
    data = (tag.encode() * 900)[:4000]
    sha = hashlib.sha256(data).hexdigest()
    path = os.path.join(states.incoming_dir(d), f"{sha}.wfn")
    with open(path, "wb") as f:
        f.write(data)
    return sha


def main():
    tmp = tempfile.mkdtemp(prefix="v8dispatch-")
    try:
        print("--- 1. one template format with geom_version 7/8/9 and profile ---")
        check("consensus accepts template geom versions 7, 8 and 9",
              consensus.TEMPLATE_GEOMETRY_VERSIONS == (7, 8, 9))
        t7 = make_template()
        t7b = make_template(7)
        t8 = make_template(8)
        check("default template is version 3 with geom_version 7",
              t7["version"] == 3 and t7["geom_version"] == 7
              and isinstance(t7.get("cp2k_params"), dict))
        check("explicit 7 equals the default template",
              t7 == t7b and t7["template_hash"] == t7b["template_hash"])
        check("v8 template keeps version 3 with geom_version 8",
              t8["version"] == tpl.TEMPLATE_VERSION
              and t8["geom_version"] == 8)
        check("every template carries the full profile field set",
              set(t8) == tpl.TEMPLATE_FIELDS)
        check("v8 template hash differs from v7", t8["template_hash"] != t7["template_hash"])
        check("both templates pass the shape check",
              tpl.template_shape_problems(t7) == []
              and tpl.template_shape_problems(t8) == [],
              (tpl.template_shape_problems(t7)[:1], tpl.template_shape_problems(t8)[:1]))
        bad = dict(t8, geom_version=10)
        bad["template_hash"] = tpl.template_hash_of(bad)
        check("an unsupported geom_version is refused",
              bool(tpl.template_shape_problems(bad)))
        missing = dict(t8)
        missing.pop("geom_version")
        missing["template_hash"] = tpl.template_hash_of(missing)
        check("a template without geom_version is refused",
              bool(tpl.template_shape_problems(missing)))
        try:
            make_template(10)
            ref = False
        except ValueError:
            ref = True
        check("make_template refuses an unsupported geometry version", ref)
        check("template_geometry_version reads 7 and 8",
              tpl.template_geometry_version(t7) == 7
              and tpl.template_geometry_version(t8) == 8)
        header8 = {"geom_version": 8, "system": t8["system"],
                   "composition": t8["composition"], "dim": t8["dim"],
                   "n_atoms": t8["n_atoms"], "nonce": t8["nonce"],
                   "base": t8["base_id"], "worker_address": t8["worker_address"],
                   "cp2k_params": dict(t8["cp2k_params"]),
                   "template_hash": t8["template_hash"]}
        header7 = {"geom_version": 7, "system": t7["system"],
                   "composition": t7["composition"], "dim": t7["dim"],
                   "n_atoms": t7["n_atoms"], "nonce": t7["nonce"],
                   "base": t7["base_id"], "worker_address": t7["worker_address"],
                   "cp2k_params": dict(t7["cp2k_params"]),
                   "template_hash": t7["template_hash"]}
        check("template_from_header round-trips the v8 template",
              tpl.template_from_header(header8) == t8)
        check("template_from_header round-trips the v7 template",
              tpl.template_from_header(header7) == t7)

        print("--- 2. geometry dispatcher by version ---")
        check("module 7 is geometry_v301", geometry.module_for(7) is g7)
        check("module 8 is geometry_v8", geometry.module_for(8) is g8)
        try:
            geometry.module_for(5)
            ref = False
        except ValueError:
            ref = True
        check("module_for refuses any other version", ref)
        sp7, pts7 = geometry.expected_template_geometry(t7)
        sp8, pts8 = geometry.expected_template_geometry(t8)
        w_sp8, w_pts8 = g8.expected_template_geometry(t8)
        w_sp7, w_pts7 = g7.expected_template_geometry(t7)
        check("v8 template draw uses geometry_v8",
              sp8 == w_sp8 and (pts8 == w_pts8).all())
        check("v7 template draw still uses geometry_v301",
              sp7 == w_sp7 and (pts7 == w_pts7).all())
        check("v8 draw is compact (cell <= 15.5 A for Cu3)",
              resolve_cell_size(pts8, g8._template_cfg(t8)) <= 15.5,
              resolve_cell_size(pts8, g8._template_cfg(t8)))
        check("the valid v8 draw passes the template geometry check",
              geometry.template_geometry_problems(t8, pts8.tolist(), sp8) == [])
        moved = pts8.copy()
        moved[0, 0] += 0.3
        check("a moved v8 atom is refused",
              bool(geometry.template_geometry_problems(t8, moved.tolist(), sp8)))
        check("the valid v7 draw still passes its check",
              geometry.template_geometry_problems(t7, pts7.tolist(), sp7) == [])

        print("--- 3. a v8 template block writes and verifies ---")
        d = os.path.join(tmp, "Cu")
        h1, _cfg = v301.write_genesis(d, name="Cu")
        sha, rel = dummy_blob(d, "v8one")
        tblock = make_template(8, nonce=101, n_atoms=3, dim=3,
                               base_id=h1["block_id"])
        species, points = geometry.expected_template_geometry(tblock)
        coinbase = [{"value": consensus.REWARD_VALUE, "address": WORKER},
                    {"value": consensus.COINBASE_VALUE - consensus.REWARD_VALUE,
                     "address": ASSEMBLER}]
        path = chain.write_block(
            d, "Cu", 3, sha, rel,
            [chain.make_coinbase_outputs(2, coinbase)],
            cp2k_version="test", cp2k_build="",
            cp2k_params=dict(consensus.CP2K_PROFILE),
            dft={"energy_ev": -2.0,
                 "forces_ev_ang": [[0.0, 0.0, 0.0]] * 3,
                 "geometry": points.tolist(), "species": species},
            nonce=101, dim=3, composition={"Cu": 1},
            template_hash=tblock["template_hash"], base=h1["block_id"],
            worker_address=WORKER, geom_version=8)
        h2 = chain.read_block(path)[0]
        check("the v8 block header carries geom_version 8",
              h2.get("geom_version") == 8)
        check("the v8 header passes the header rules",
              chain.validate_header(h2, allowed_bases={h1["block_id"]}) == [],
              chain.validate_header(h2, allowed_bases={h1["block_id"]})[:3])
        check("the v8 header geometry dispatches to geometry_v8",
              (geometry.geometry_for_header(h2) == points).all()
              and geometry.species_for_header(h2) == species)
        report = chain.verify_chain(d)
        check("the v8 chain verifies in full", report["ok"],
              report["problems"][:3])
        old = dict(h2, geom_version=7)
        old["block_id"] = chain.block_id_of(old)
        probs = chain.validate_header(old, allowed_bases={h1["block_id"]})
        check("a v8 template hash under geom_version 7 is refused",
              rc.has_code(probs, rc.TEMPLATE_HASH), probs[:3])
        wild = dict(h2, geom_version=9)
        wild["block_id"] = chain.block_id_of(wild)
        probs = chain.validate_header(wild, allowed_bases={h1["block_id"]})
        check("a v8 template hash under geom_version 9 is refused",
              rc.has_code(probs, rc.TEMPLATE_HASH), probs[:3])
        wild10 = dict(h2, geom_version=10)
        wild10["block_id"] = chain.block_id_of(wild10)
        probs = chain.validate_header(wild10, allowed_bases={h1["block_id"]})
        check("an unsupported geom_version 10 is refused",
              rc.has_code(probs, rc.BLOCK_HEADER_FIELDS), probs[:3])

        d2 = os.path.join(tmp, "Cu2")
        h1b, _ = v301.write_genesis(d2, name="Cu")
        sha2, rel2 = dummy_blob(d2, "v8bad")
        moved_pts = points.copy()
        moved_pts[0, 0] += 0.25
        try:
            chain.write_block(
                d2, "Cu", 3, sha2, rel2,
                [chain.make_coinbase_outputs(2, coinbase)],
                cp2k_version="test", cp2k_build="",
                cp2k_params=dict(consensus.CP2K_PROFILE),
                dft={"energy_ev": -2.0,
                     "forces_ev_ang": [[0.0, 0.0, 0.0]] * 3,
                     "geometry": moved_pts.tolist(), "species": species},
                nonce=101, dim=3, composition={"Cu": 1},
                template_hash=tblock["template_hash"], base=h1b["block_id"],
                worker_address=WORKER, geom_version=8)
            moved_refused = False
        except ValueError as e:
            moved_refused = "not the draw" in str(e)
        check("write_block refuses a v8 block with a moved geometry",
              moved_refused)

        print("--- 4. master assembly writes geom_version 8 ---")
        d3 = os.path.join(tmp, "asm", "Cu")
        h1c, _ = v301.write_genesis(d3, name="Cu")
        sha3 = incoming_state(d3, "v8assembly")
        template3 = make_template(8, nonce=55, n_atoms=3, dim=3,
                                  base_id=h1c["block_id"])
        sp3, pts3 = geometry.expected_template_geometry(template3)
        cfg = {"output_dir": d3, "element": "Cu", "composition": {"Cu": 1},
               "charge": 0, "cp2k_version": "audit", "cp2k_build": "",
               "reward_address": ASSEMBLER}
        info = {}
        path3 = mblocks.write_template_block(
            cfg=cfg, chain_mod=chain, wallet=None, template=template3,
            payload={"geometry": pts3.tolist(), "species": sp3,
                     "state_sha256": sha3},
            verdict={"energy_ev": -2.0,
                     "forces_ev_ang": [[0.0, 0.0, 0.0]] * 3,
                     "state_sha256": sha3},
            info=info, tr=lambda s: s, inline_max_bytes=1 << 20,
            drain_mempool=lambda utxo, seq, confs: ([], 0),
            blob_mark_used=lambda rel: None,
            mempool_commit=lambda txs: None, master_reward=ASSEMBLER)
        check("the v8 template block is assembled",
              path3 is not None and info.get("block") == path3,
              info.get("reason"))
        if path3 is not None:
            h3 = chain.read_block(path3)[0]
            check("the assembled v8 block has geom_version 8",
                  h3.get("geom_version") == 8)
            check("the assembled v8 header passes the header rules",
                  chain.validate_header(h3, allowed_bases={h1c["block_id"]}) == [],
                  chain.validate_header(h3, allowed_bases={h1c["block_id"]})[:3])
            rep3 = chain.verify_chain(d3)
            check("the assembled v8 chain verifies", rep3["ok"],
                  rep3["problems"][:3])
        else:
            check("the assembled v8 block has geom_version 8", False)
            check("the assembled v8 header passes the header rules", False)
            check("the assembled v8 chain verifies", False)

        print("--- 5. service geometry version setting ---")
        check("service defaults to 8",
              TemplateService.geometry_version(
                  types.SimpleNamespace(cfg={})) == 8)
        check("service issues 7 when configured",
              TemplateService.geometry_version(
                  types.SimpleNamespace(
                      cfg={"template_geometry_version": 7})) == 7)
        check("service issues 9 when configured",
              TemplateService.geometry_version(
                  types.SimpleNamespace(
                      cfg={"template_geometry_version": 9})) == 9)
        check("service falls back to 8 for an unknown value",
              TemplateService.geometry_version(
                  types.SimpleNamespace(
                      cfg={"template_geometry_version": 99})) == 8)

        print()
        print(f"RESULT: {'PASS' if FAILED == 0 else 'FAIL'} "
              f"({TOTAL - FAILED}/{TOTAL})")
        return 1 if FAILED else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
