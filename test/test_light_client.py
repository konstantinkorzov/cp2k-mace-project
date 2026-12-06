#!/usr/bin/env python3
"""Light client against a locally built mini chain (no CP2K, no network).

Run: python3 test/test_light_client.py
"""

import json
import os
import shutil
import sys
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "mace_pipeline"))

from dftnet import chain  # noqa: E402
from dftnet.protocol import consensus, crypto  # noqa: E402
from dftnet.protocol.geometry import assign_species, generate_for_seed  # noqa: E402
from dftnet.protocol.hashing import geometry_seed  # noqa: E402

sys.path.insert(0, os.path.join(ROOT, "mace_pipeline", "light"))
import cache_frames  # noqa: E402
import client  # noqa: E402

RESULTS = []
DIAM = 2.56
COMP = {"Cu": 2}


def check(name, ok, extra=""):
    RESULTS.append(bool(ok))
    print(f"[{'OK ' if ok else 'FAIL'}] {name} {extra}")


def build_chain(element_dir, count=2):
    from dftnet.protocol import pq
    seed_key = bytes(range(32))
    pub = crypto.public_key_from_seed(seed_key)
    pq_pub = pq.public_from_seed(pq.seed_from_ed25519(seed_key))
    addr = crypto.address_v2_from_keys(pub, pq_pub)
    blobs = {}
    for _ in range(count):
        seq = chain.next_seq(element_dir)
        prev = chain.previous_hash(element_dir, seq)
        n_atoms = int(consensus.expected_n_atoms(seq - 1, sum(COMP.values())))
        dim = int(consensus.dim_for_height(seq - 1, DIAM, sum(COMP.values()),
                                           n_atoms=n_atoms))
        nonce = 1000 + seq
        seed = geometry_seed(prev, nonce)
        cfg = {"atom_diameter": DIAM, "composition": COMP}
        coords = generate_for_seed(seed, n_atoms, dim, cfg)
        species = assign_species(n_atoms, cfg, seed=seed)
        state = os.path.join(element_dir, f"state_{seq}.wfn")
        with open(state, "wb") as f:
            f.write(b"wfn-" + bytes([seq]) * 64)
        sha, rel = chain.store_blob(element_dir, state)
        with open(state, "rb") as f:
            blobs[sha] = f.read()
        dft = {
            "geometry": coords.tolist(),
            "species": [str(x) for x in species],
            "energy_ev": -10.0 * n_atoms,
            "forces_ev_ang": [[0.0, 0.0, 0.0]] * n_atoms,
            "charge": 0,
            "multiplicity": 1,
        }
        cb = chain.make_coinbase(seq, addr, chain.COINBASE_VALUE)
        chain.write_block(element_dir, "Cu", n_atoms, sha, rel, [cb], dft=dft,
                          nonce=nonce, dim=dim, atom_diameter=DIAM,
                          composition=COMP, charge=0, multiplicity=1,
                          cp2k_version="2024.3", cp2k_build="test-build",
                          cp2k_params=dict(consensus.CP2K_PROFILE))
    blocks = chain.list_blocks(element_dir)
    head = chain.read_block(blocks[-1]["path"])[0]["block_id"]
    return blocks, head, blobs


def serve(blocks, head, element="Cu", blobs=None):
    """(height, block, blob) fetchers over a local chain directory."""
    def fetch_height(_src):
        return {"element": element, "height": len(blocks), "head_sha256": head}

    def fetch_block(_src, seq):
        for b in blocks:
            if b["seq"] == seq:
                with open(b["path"], "rb") as f:
                    return f.read()
        return None

    def fetch_blob(_src, sha):
        return (blobs or {}).get(sha)
    return fetch_height, fetch_block, fetch_blob


def tamper(path):
    tmp = path + ".x"
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(tmp, "w") as dst:
        for name in src.namelist():
            data = src.read(name)
            if name == "dft.json":
                dft = json.loads(data)
                dft["energy_ev"] = -999.0
                data = json.dumps(dft).encode()
            dst.writestr(name, data)
    os.replace(tmp, path)


def main():
    tmp = tempfile.mkdtemp(prefix="light_")
    try:
        element_dir = os.path.join(tmp, "results", "Cu")
        os.makedirs(element_dir)
        blocks, head, blobs = build_chain(element_dir, 2)
        fh, fb, fblob = serve(blocks, head, blobs=blobs)

        cache = os.path.join(tmp, "cache")
        res = client.sync(["fake"], "Cu", cache, fetch_height=fh, fetch_block=fb,
                          fetch_blob=fblob)
        check("two blocks sync and verify", res["ok"] and res["height"] == 2, res)
        manifest = json.load(open(os.path.join(cache, "manifest.json"), encoding="utf-8"))
        check("manifest has both blocks",
              manifest.get("height") == 2 and len(manifest.get("blocks", {})) == 2)
        check("hash level marks physics unverified",
              all(b["physics_verified"] is False for b in manifest["blocks"].values()))

        calls = {"n": 0}
        def counting(_src, seq):
            calls["n"] += 1
            return fb(_src, seq)
        res2 = client.sync(["fake"], "Cu", cache, fetch_height=fh, fetch_block=counting,
                           fetch_blob=fblob)
        check("a second sync reuses the cache", res2["ok"] and calls["n"] == 0, calls)

        bad_dir = os.path.join(tmp, "bad", "Cu")
        os.makedirs(bad_dir)
        bad_blocks, bad_head, _bad_blobs = build_chain(bad_dir, 2)
        tamper(bad_blocks[1]["path"])
        fh2, fb2, _fblob2 = serve(bad_blocks, bad_head)
        cache2 = os.path.join(tmp, "cache2")
        res3 = client.sync(["fake"], "Cu", cache2, fetch_height=fh2, fetch_block=fb2)
        rejected = os.listdir(os.path.join(cache2, "rejected"))
        check("a tampered dft.json stops the sync",
              not res3["ok"] and res3["height"] == 1 and rejected, res3)
        m3 = json.load(open(os.path.join(cache2, "manifest.json"), encoding="utf-8"))
        check("the bad block is recorded with a reason",
              m3["blocks"]["2"]["status"] == "bad"
              and any("dft_sha256" in p for p in m3["blocks"]["2"]["problems"]),
              m3["blocks"]["2"]["problems"][:1])

        frames = cache_frames.load_cache_frames(cache, "Cu")
        check("cache frames carry geometry, species and energy",
              len(frames) == 2 and frames[0]["species"] == ["Cu", "Cu"]
              and frames[0]["energy"] < 0 and frames[0]["seq"] == 1, frames[:1])
        try:
            cache_frames.load_cache_frames(cache, "Cu", require_verified=True)
            check("require-verified refuses hash-only frames", False)
        except SystemExit as e:
            check("require-verified refuses hash-only frames", "кадров" in str(e), str(e)[:50])
        frames_bad = cache_frames.load_cache_frames(cache2, "Cu")
        check("rejected blocks never reach the dataset",
              len(frames_bad) == 1 and frames_bad[0]["seq"] == 1)

        def ok_verify(header, dft, wfn_path):
            return True, [], {"energy_ev": dft.get("energy_ev")}

        client.sync(["fake"], "Cu", cache, fetch_height=fh, fetch_block=fb,
                    fetch_blob=fblob, verify=ok_verify, verify_sample=2)
        m_ok = json.load(open(os.path.join(cache, "manifest.json"), encoding="utf-8"))
        check("--verify-sample marks sampled blocks as physics verified",
              m_ok.get("physics_checked") == 2
              and all(b["physics_verified"] for b in m_ok["blocks"].values()),
              m_ok.get("physics_checked"))
        frames_ok = cache_frames.load_cache_frames(cache, "Cu", require_verified=True)
        check("require-verified works after a successful sample",
              len(frames_ok) == 2)

        bad_cache = os.path.join(tmp, "cache_badverify")
        client.sync(["fake"], "Cu", bad_cache, fetch_height=fh, fetch_block=fb,
                    fetch_blob=fblob,
                    verify=lambda h, d, p: (False, ["energy does not match"], {}),
                    verify_sample=2)
        m_bad = json.load(open(os.path.join(bad_cache, "manifest.json"),
                               encoding="utf-8"))
        check("a failed recompute is recorded and not trusted",
              m_bad["physics_checked"] == 0
              and any("physics_problems" in b for b in m_bad["blocks"].values()),
              m_bad["blocks"]["1"])

        good = {"n_atoms": 2}
        dft0 = {"energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2}
        check("a matching recompute passes",
              client.compare_recompute(good, dft0, {
                  "energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2}) == (True, []))
        ok_e, why_e = client.compare_recompute(good, dft0, {
            "energy_ev": -1.5, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2})
        check("an energy mismatch is caught", not ok_e and any("energy" in p for p in why_e), why_e)
        ok_f, why_f = client.compare_recompute(good, dft0, {
            "energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0], [0.0, 0.0, 1.0]]})
        check("a force mismatch is caught", not ok_f and any("forces differ" in p for p in why_f), why_f)
        ok_s, why_s = client.compare_recompute(good, dft0, {"energy_ev": -1.0})
        check("missing forces in the recompute are caught",
              not ok_s and any("shape" in p for p in why_s), why_s)

        dft_props = {"energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                     "homo_lumo_gap_ev": 1.5, "magnetic_moment": 0.5}
        check("matching observables pass",
              client.compare_recompute(good, dft_props, {
                  "energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                  "gap": 1.5, "mag": 0.5}) == (True, []))
        ok_p, why_p = client.compare_recompute(good, dft_props, {
            "energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
            "gap": 1.8, "mag": 0.5})
        check("a gap mismatch is caught", not ok_p and any("homo_lumo_gap_ev" in x for x in why_p), why_p)
        ok_m, why_m = client.compare_recompute(good, dft_props, {
            "energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
            "gap": 1.5, "mag": 0.9})
        check("a magnetic moment mismatch is caught",
              not ok_m and any("magnetic_moment" in x for x in why_m), why_m)
        check("absent observables are skipped",
              client.compare_recompute(good, dft0, {
                  "energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2}) == (True, []))

        # partial sync must not prune: max_blocks is not a full view
        res_partial = client.sync(["fake"], "Cu", cache, fetch_height=fh,
                                  fetch_block=fb, fetch_blob=fblob, max_blocks=1)
        check("a partial sync does not prune", res_partial["pruned"] == [], res_partial)

        # a shorter chain (reorg) drops the blocks above the new head
        with open(blocks[0]["path"], "rb") as f:
            head1 = client.read_zip_bytes(f.read())[0]["block_id"]
        fh_short = lambda _s: {"element": "Cu", "height": 1,
                               "head_sha256": head1}
        def fb_short(_src, seq):
            return fb(_src, seq) if seq == 1 else None
        res_prune = client.sync(["fake"], "Cu", cache, fetch_height=fh_short,
                                fetch_block=fb_short, fetch_blob=fblob)
        m_prune = json.load(open(os.path.join(cache, "manifest.json"),
                                 encoding="utf-8"))
        check("a shorter chain drops blocks above the head",
              res_prune["pruned"] == [2]
              and m_prune["blocks"]["2"]["status"] == "stale"
              and not os.path.exists(os.path.join(cache, "blocks", "000002.zip")),
              res_prune.get("pruned"))
        check("stale frames never reach the dataset",
              len(cache_frames.load_cache_frames(cache, "Cu")) == 1)

        # a later full sync restores the missing block
        res_back = client.sync(["fake"], "Cu", cache, fetch_height=fh,
                               fetch_block=fb, fetch_blob=fblob)
        check("a later full sync restores the dropped block",
              res_back["ok"] and res_back["height"] == 2
              and os.path.exists(os.path.join(cache, "blocks", "000002.zip")))

        fh3 = lambda _s: {"element": "Fe", "height": 1, "head_sha256": head}
        res4 = client.sync(["fake"], "Cu", os.path.join(tmp, "cache3"),
                           fetch_height=fh3, fetch_block=fb)
        check("a source for another element is refused", not res4["ok"], res4)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    passed = sum(RESULTS)
    print("\n" + "=" * 60)
    print(f"TOTAL: {passed}/{len(RESULTS)} checks passed")
    print("=" * 60)
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
