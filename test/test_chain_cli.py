#!/usr/bin/env python3
"""The chain verifier CLI: `python3 -m dftnet.chain <element_dir>`.

It is the repair tool a person runs after a crash, and a step a CI job can use:
the report is JSON and the exit code says whether the chain is intact. The live
two-node run found that the report raised `TypeError: Object of type set is not
JSON serializable` on every call - `used_blobs` is a set - so the tool was
unusable outside Python.

No CP2K, no network. Run: python3 test/test_chain_cli.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet import chain  # noqa: E402
from dftnet.protocol import consensus, crypto, pq  # noqa: E402

RESULTS = []
_SEED = bytes(range(32))
ADDR = crypto.address_v2_from_keys(
    crypto.public_key_from_seed(_SEED),
    pq.public_from_seed(pq.seed_from_ed25519(_SEED)))


def check(name, ok, extra=""):
    RESULTS.append(bool(ok))
    print(f"[{'OK ' if ok else 'FAIL'}] {name} {extra}")


def _run(element_dir: str) -> tuple[int, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.join(ROOT, "src")
    proc = subprocess.run([sys.executable, "-m", "dftnet.chain", element_dir],
                          cwd=ROOT, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, timeout=120)
    return proc.returncode, proc.stdout or ""


def _chain(tmp: str) -> str:
    d = os.path.join(tmp, "Cu")
    os.makedirs(d, exist_ok=True)
    wfn = os.path.join(tmp, "s.wfn")
    with open(wfn, "wb") as f:
        f.write(b"x" * 1200)
    sha, rel = chain.store_blob(d, wfn)
    hdr = {"prev_id": chain.ZERO_HASH, "nonce": 1, "n_atoms": 2,
           "dim": consensus.dim_for_height(0), "atom_diameter": 2.56,
           "system": "Cu", "composition": {"Cu": 1}}
    chain.write_block(
        d, "Cu", 2, sha, rel,
        [chain.make_coinbase_outputs(1, [{"value": chain.COINBASE_VALUE,
                                          "address": ADDR}])],
        cp2k_version="audit", cp2k_build="",
        cp2k_params=dict(consensus.CP2K_PROFILE),
        dft={"energy_ev": -1.0, "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
             "geometry": chain.expected_geometry(hdr).tolist(),
             "species": ["Cu", "Cu"]},
        nonce=1, atom_diameter=2.56, composition={"Cu": 1})
    return d


def main():
    tmp = tempfile.mkdtemp(prefix="chain_cli_")
    try:
        d = _chain(tmp)
        code, out = _run(d)
        check("the CLI exits 0 on an intact chain", code == 0, out[-200:])
        try:
            report = json.loads(out)
        except ValueError as e:
            report = None
            check("the report is JSON", False, f"{e}: {out[:200]}")
        if report is not None:
            check("the report is JSON", True)
            check("the report carries ok/blocks/problems/used_blobs",
                  report.get("ok") is True and report.get("blocks") == 1
                  and report.get("problems") == []
                  and isinstance(report.get("used_blobs"), list),
                  sorted(report))
            check("used_blobs is a list of blob paths",
                  all(str(b).startswith("blobs/") for b in report["used_blobs"]))

        # Break the block: the exit code must say so, not only the text.
        block = os.path.join(d, "blocks", os.listdir(os.path.join(d, "blocks"))[0])
        with zipfile.ZipFile(block) as z:
            entries = {n: z.read(n) for n in z.namelist()}
        header = json.loads(entries["header.json"])
        header["nonce"] = int(header["nonce"]) + 1          # block_id no longer matches
        entries["header.json"] = json.dumps(header).encode()
        with zipfile.ZipFile(block, "w", compression=zipfile.ZIP_DEFLATED) as z:
            for name, data in entries.items():
                z.writestr(name, data)
        code, out = _run(d)
        check("the CLI exits 1 and reports problems on a broken chain",
              code == 1 and '"ok": false' in out, out[-200:])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    passed = sum(RESULTS)
    print("\n" + "=" * 60)
    print(f"TOTAL: {passed}/{len(RESULTS)} checks passed")
    print("=" * 60)
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
