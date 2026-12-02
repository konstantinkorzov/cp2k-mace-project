#!/usr/bin/env python3
"""Light MACE client: fetch one element's chain and verify it by hashes only.

What it does:
  1. asks the masters for /chain/height and picks the highest head;
  2. downloads missing blocks (/chain/block/<seq>, a zip of tens of KB);
  3. verifies WITHOUT CP2K: header rules, prev_id chain, block_id, dft_sha256,
     tx_root, finite numbers, and geometry/species re-derived from
     seed(prev_id, nonce);
  4. keeps cache/blocks/<seq>.zip and a manifest.json with per-block facts and
     physics_verified=false (hash level does not prove E/F).

The state blob is not downloaded: training needs dft.json only. A later
--verify-sample mode will fetch blobs and recompute E/F locally.

    python3 mace_pipeline/light/client.py --master http://127.0.0.1:8000 --element Cu
"""

import argparse
import json
import os
import sys
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, SRC)

import numpy as np  # noqa: E402

from dftnet.protocol.block import validate_header  # noqa: E402
from dftnet.protocol.geometry import assign_species, expected_geometry  # noqa: E402
from dftnet.protocol.hashing import (  # noqa: E402
    ZERO_HASH, block_id_of, dft_sha256, geometry_seed, tx_root_of,
)
from dftnet.protocol.tx import dft_number_problems  # noqa: E402

GEOM_TOL = 1e-6
HEADER_NAME = "header.json"
DFT_NAME = "dft.json"


class HttpSource:
    """A master over HTTP (public read endpoints, rate limited by the node)."""

    def __init__(self, base: str, timeout: float = 20.0) -> None:
        self.base = base.rstrip("/")
        self.timeout = timeout

    def height(self) -> dict:
        import requests
        r = requests.get(self.base + "/chain/height", timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def block(self, seq: int) -> bytes | None:
        import requests
        r = requests.get(self.base + f"/chain/block/{int(seq)}", timeout=self.timeout)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.content


def read_zip_bytes(data: bytes) -> tuple[dict, dict, list[dict]]:
    """(header, dft, txs) from a block zip; only the three known member kinds."""
    import io
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = set(z.namelist())
        for required in (HEADER_NAME, DFT_NAME):
            if required not in names:
                raise ValueError(f"block has no {required}")
        header = json.loads(z.read(HEADER_NAME).decode("utf-8"))
        dft = json.loads(z.read(DFT_NAME).decode("utf-8"))
        txs = [json.loads(z.read(n).decode("utf-8"))
               for n in sorted(names) if n.startswith("tx-") and n.endswith(".json")]
    return header, dft, txs


def verify_block(header: dict, dft: dict, txs: list[dict], *,
                 expected_seq: int, expected_prev: str, element: str) -> list[str]:
    """Hash-level checks: nothing here needs CP2K."""
    problems = list(validate_header(header, expected_seq=expected_seq))
    if header.get("prev_id") != expected_prev:
        problems.append(f"prev_id {str(header.get('prev_id'))[:12]}... != local "
                        f"{str(expected_prev)[:12]}...")
    if header.get("system") != element:
        problems.append(f"system {header.get('system')!r} != {element!r}")
    if block_id_of(header) != header.get("block_id"):
        problems.append("block_id does not match the header content")
    if dft_sha256(dft) != header.get("dft_sha256"):
        problems.append("dft_sha256 does not match dft.json")
    if tx_root_of(txs) != header.get("tx_root"):
        problems.append("tx_root does not match the transactions")
    problems += dft_number_problems(dft)

    geometry = dft.get("geometry")
    n_atoms = int(header.get("n_atoms") or 0)
    try:
        expect = expected_geometry(header)
        got = np.asarray(geometry, dtype=float)
        if got.shape != expect.shape or not np.allclose(got, expect,
                                                        atol=GEOM_TOL, rtol=0.0):
            problems.append("geometry does not follow from seed(prev_id, nonce)")
    except Exception as e:  # noqa: BLE001
        problems.append(f"geometry cannot be reproduced: {e}")
    try:
        comp = header.get("composition") or {}
        want = assign_species(n_atoms, {"composition": comp},
                              seed=geometry_seed(
                                  str(header["prev_id"]), int(header["nonce"])))
        if [str(s) for s in (dft.get("species") or [])] != want:
            problems.append("species do not follow from seed(prev_id, nonce)")
    except Exception as e:  # noqa: BLE001
        problems.append(f"species cannot be reproduced: {e}")
    return problems


def _load_manifest(path: str, element: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    if data.get("element") != element:
        data = {"element": element, "height": 0, "head_sha256": ZERO_HASH,
                "blocks": {}, "sources": [], "updated_at": None}
    return data


def _save_manifest(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


def sync(sources: list, element: str, cache: str, *,
         fetch_height=None, fetch_block=None, max_blocks: int | None = None,
         delay: float = 0.0, log=print) -> dict:
    """Download and verify the chain of one element into a local cache."""
    fetch_height = fetch_height or (lambda src: src.height())
    fetch_block = fetch_block or (lambda src, seq: src.block(seq))

    heights = []
    for src in sources:
        try:
            info = fetch_height(src)
        except Exception as e:  # noqa: BLE001
            log(f"  ! {getattr(src, 'base', src)}: {e}")
            continue
        if info.get("element") != element:
            log(f"  ! {getattr(src, 'base', src)}: serves element "
                f"{info.get('element')!r}, not {element!r}")
            continue
        heights.append((int(info.get("height") or 0),
                        str(info.get("head_sha256") or ZERO_HASH), src))
    if not heights:
        return {"ok": False, "error": "no source answered for this element"}

    heights.sort(key=lambda x: x[0], reverse=True)
    height, head, src = heights[0]
    distinct = {h[1] for h in heights if h[0] == height}
    if len(distinct) > 1:
        log(f"  ! sources disagree on the head at height {height}: "
            f"{sorted(x[:12] for x in distinct)} - using the first, data may be stale")
    log(f"  source {getattr(src, 'base', 'local')}: height {height}, "
        f"head {head[:12]}...")

    os.makedirs(os.path.join(cache, "blocks"), exist_ok=True)
    os.makedirs(os.path.join(cache, "rejected"), exist_ok=True)
    manifest_path = os.path.join(cache, "manifest.json")
    manifest = _load_manifest(manifest_path, element)
    if manifest.get("head_sha256") != head and manifest.get("height") == height:
        log("  ! the head changed at the same height: re-verifying every cached block")

    prev = ZERO_HASH
    verified = 0
    stop = False
    limit = height if max_blocks is None else min(height, int(max_blocks))
    for seq in range(1, limit + 1):
        path = os.path.join(cache, "blocks", f"{seq:06d}.zip")
        data = None
        if os.path.exists(path):
            with open(path, "rb") as f:
                data = f.read()
        if data is None:
            try:
                data = fetch_block(src, seq)
            except Exception as e:  # noqa: BLE001
                log(f"  ! block {seq}: {e}")
                stop = True
                break
            if data is None:
                log(f"  ! block {seq}: the source has no such block")
                stop = True
                break
            if delay:
                time.sleep(delay)
        try:
            header, dft, txs = read_zip_bytes(data)
            problems = verify_block(header, dft, txs, expected_seq=seq,
                                    expected_prev=prev, element=element)
        except Exception as e:  # noqa: BLE001
            header, dft, problems = {}, {}, [f"unreadable: {e}"]
        if problems:
            bad = os.path.join(cache, "rejected", f"{seq:06d}.zip")
            with open(bad, "wb") as f:
                f.write(data)
            if os.path.exists(path):
                os.remove(path)
            manifest["blocks"][str(seq)] = {"status": "bad", "problems": problems[:3]}
            log(f"  ✗ block {seq}: {problems[0]}")
            stop = True
            break
        with open(path, "wb") as f:
            f.write(data)
        prev = str(header["block_id"])
        manifest["blocks"][str(seq)] = {
            "status": "ok",
            "file": f"blocks/{seq:06d}.zip",
            "block_id": prev,
            "prev_id": header.get("prev_id"),
            "dft_sha256": header.get("dft_sha256"),
            "n_atoms": header.get("n_atoms"),
            "multiplicity": dft.get("multiplicity"),
            "energy_ev": dft.get("energy_ev"),
            "physics_verified": False,   # hash level: E/F are not recomputed
        }
        verified += 1

    ok_chain = not stop and verified == limit
    manifest.update({
        "height": verified, "head_sha256": prev,
        "sources": [str(getattr(s, "base", s)) for s in sources],
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    _save_manifest(manifest_path, manifest)
    return {"ok": ok_chain, "height": verified, "head_sha256": prev,
            "cached": manifest_path, "rejected": os.path.join(cache, "rejected")}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Light client: one element's chain, hash checks only")
    ap.add_argument("--master", action="append", default=[],
                    help="http://host:port (repeatable); the default is 127.0.0.1:8000")
    ap.add_argument("--element", required=True, help="system slug, e.g. Cu or al2o3")
    ap.add_argument("--cache", default=os.path.join(HERE, "cache"))
    ap.add_argument("--max-blocks", type=int, default=None,
                    help="stop after N blocks (default: the whole chain)")
    ap.add_argument("--delay", type=float, default=0.2,
                    help="seconds between two block downloads (node rate limits)")
    args = ap.parse_args(argv)

    masters = args.master or ["http://127.0.0.1:8000"]
    sources = [HttpSource(m) for m in masters]
    res = sync(sources, args.element, args.cache, max_blocks=args.max_blocks,
               delay=args.delay)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
