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
import gzip
import hashlib
import json
import os
import random
import sys
import time
import zipfile
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, SRC)

import numpy as np  # noqa: E402

from dftnet.protocol.block import validate_header  # noqa: E402
from dftnet.protocol.consensus import Schedule, V17_TARGET_SEC  # noqa: E402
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
        base = str(base).strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            base = "http://" + base
        self.base = base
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

    def blob(self, sha: str) -> bytes | None:
        import requests
        r = requests.get(self.base + f"/chain/blob/{sha}", timeout=self.timeout)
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


def _iso_sec(text) -> int | None:
    """created_at (canonical ISO 8601 UTC) as epoch seconds, or None."""
    try:
        return int(datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ")
                   .replace(tzinfo=timezone.utc).timestamp())
    except (TypeError, ValueError):
        return None


def verify_block(header: dict, dft: dict, txs: list[dict], *,
                 expected_seq: int, expected_prev: str, element: str,
                 expected_n_atoms: int | None = None) -> list[str]:
    """Hash-level checks: nothing here needs CP2K.

    `expected_n_atoms` comes from the v17 schedule built over the verified
    prefix; without it validate_header falls back to the v16 staircase and
    rejects a legitimate post-bootstrap block (audit H-01).
    """
    problems = list(validate_header(header, expected_seq=expected_seq,
                                    expected_n_atoms=expected_n_atoms))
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


# Same tolerance the master uses for peer blocks (eV/Å per component).
FORCE_TOL_EV_ANG = 0.02
# Observables the recompute can compare; the values are the master's
# PEER_TOL_* (main.py). A block that lacks a field, or a recompute that does
# not produce it, is not a reason to distrust the block (old format).
PROP_TOLERANCES = {
    "homo_lumo_gap_ev": 0.01,     # eV
    "magnetic_moment": 0.05,      # μB
    "ip_koopmans_ev": 0.01,
    "ea_koopmans_ev": 0.01,
    "homo_ev": 0.01,
    "lumo_ev": 0.01,
    "dipole_total_debye": 0.01,   # D
    "max_force_ev_ang": FORCE_TOL_EV_ANG,
    "rms_force_ev_ang": FORCE_TOL_EV_ANG,
}


def compare_recompute(header: dict, dft: dict, res: dict,
                      *, force_tol: float = FORCE_TOL_EV_ANG) -> tuple[bool, list[str]]:
    """Energy and forces of a block against a local recompute (pure)."""
    from dftnet.protocol import consensus as cons

    problems: list[str] = []
    n = int(header.get("n_atoms") or 1)
    want_e, got_e = dft.get("energy_ev"), res.get("energy_ev")
    try:
        tol = cons.peer_tol_energy_ev(n)
        if abs(float(want_e) - float(got_e)) > tol:
            problems.append(f"energy {float(want_e):.6f} != recompute "
                            f"{float(got_e):.6f} (tol {tol})")
    except (TypeError, ValueError):
        problems.append("energy is not comparable")

    want_f, got_f = dft.get("forces_ev_ang"), res.get("forces_ev_ang")
    if want_f is not None:
        try:
            a = np.asarray(want_f, dtype=float)
            b = np.asarray(got_f, dtype=float)
            if a.shape != b.shape or a.shape != (n, 3):
                problems.append(f"forces shape {a.shape} / {b.shape} != ({n}, 3)")
            else:
                diff = float(np.max(np.abs(a - b))) if a.size else 0.0
                if not np.isfinite(diff):
                    problems.append("forces are not finite")
                elif diff > force_tol:
                    problems.append(f"forces differ by {diff:.4f} eV/A "
                                    f"> tol {force_tol}")
        except (TypeError, ValueError):
            problems.append("forces are not numbers")

    mine = dict(res.get("props") or {})
    mine.setdefault("homo_lumo_gap_ev", res.get("gap"))
    mine.setdefault("magnetic_moment", res.get("mag"))
    for key, tol in PROP_TOLERANCES.items():
        claimed = dft.get(key)
        got = mine.get(key)
        if claimed is None or got is None:
            continue
        try:
            if abs(float(claimed) - float(got)) > tol:
                problems.append(f"{key} {float(claimed):.4f} != recompute "
                                f"{float(got):.4f} (tol {tol})")
        except (TypeError, ValueError):
            problems.append(f"{key} is not comparable")
    return (not problems), problems


class LocalVerifier:
    """Recount E/F of one block with a local CP2K (run inside the image).

    The run config is rebuilt from the header (composition, chemistry, charge,
    multiplicity, the network profile) - the same inputs the master used, so no
    master config file is needed. Energy only: forces and observables are the
    next step.
    """

    def __init__(self, cp2k_cmd: str = "cp2k", timeout: int = 600) -> None:
        self.cp2k_cmd = cp2k_cmd
        self.timeout = timeout

    def __call__(self, header: dict, dft: dict, wfn_path: str):
        from dftnet.protocol import consensus as cons
        from dftnet.worker import cp2k as runner

        cfg = dict(cons.PROFILE if hasattr(cons, "PROFILE") else cons.CP2K_PROFILE)
        cfg.update({
            "element": str(header.get("system")),
            "composition": header.get("composition") or {},
            "chemistry": header.get("chemistry") or {},
            "charge": int(header.get("charge") or 0),
            "multiplicity": int(header.get("multiplicity") or 1),
            "species": dft.get("species"),
            "atom_diameter": float(str(header.get("atom_diameter"))),
            "cp2k_cmd": self.cp2k_cmd,
            "cp2k_timeout_sec": self.timeout,
        })
        res = runner.verify_state_from_wfn(dft.get("geometry"), wfn_path, cfg,
                                           project="light_check")
        if not res.get("ok"):
            return False, [f"CP2K: {res.get('reason')}"], res
        ok, problems = compare_recompute(header, dft, res)
        return ok, problems, res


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
         fetch_height=None, fetch_block=None, fetch_blob=None,
         verify=None, verify_sample: int = 0,
         max_blocks: int | None = None, delay: float = 0.0, log=print) -> dict:
    """Download and verify the chain of one element into a local cache."""
    fetch_height = fetch_height or (lambda src: src.height())
    fetch_block = fetch_block or (lambda src, seq: src.block(seq))
    fetch_blob = fetch_blob or (lambda src, sha: getattr(src, "blob", lambda _s: None)(sha))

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
    schedule = None
    last_time = 0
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
            if schedule is None:
                comp = header.get("composition") or {}
                unit = sum(v for v in comp.values()
                           if isinstance(v, int) and not isinstance(v, bool) and v > 0)
                schedule = Schedule(unit or 1)
            problems = verify_block(header, dft, txs, expected_seq=seq,
                                    expected_prev=prev, element=element,
                                    expected_n_atoms=schedule.n_at(seq - 1))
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
        stamp = _iso_sec(header.get("created_at"))
        if stamp is None:
            # The header is validated as ISO; this is a safety net for a
            # hand-made block: keep the schedule monotone instead of crashing.
            stamp = last_time + V17_TARGET_SEC
        schedule.record(stamp, int(header.get("n_atoms") or 0))
        last_time = stamp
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

    sampled = 0
    if verify is not None and verify_sample > 0 and not stop:
        seqs = [int(s) for s, b in manifest["blocks"].items()
                if b.get("status") == "ok"]
        picks = sorted(random.Random(2026).sample(
            seqs, min(int(verify_sample), len(seqs))))
        for seq in picks:
            info = manifest["blocks"][str(seq)]
            try:
                with open(os.path.join(cache, info["file"]), "rb") as f:
                    header, dft, _txs = read_zip_bytes(f.read())
            except Exception as e:  # noqa: BLE001
                info["physics_problems"] = [f"block unreadable: {e}"]
                continue
            sha = str(header.get("state_sha256") or "")
            try:
                data = fetch_blob(src, sha) if fetch_blob else None
            except Exception as e:  # noqa: BLE001
                info["physics_problems"] = [f"blob: {e}"]
                continue
            if not data:
                info["physics_problems"] = ["the source has no state blob"]
                continue
            if data[:2] == b"\x1f\x8b":
                try:
                    data = gzip.decompress(data)
                except OSError:
                    pass
            if hashlib.sha256(data).hexdigest() != sha:
                info["physics_problems"] = ["state blob sha256 mismatch"]
                continue
            os.makedirs(os.path.join(cache, "blobs"), exist_ok=True)
            wfn = os.path.join(cache, "blobs", f"{sha}.wfn")
            with open(wfn, "wb") as f:
                f.write(data)
            ok, why, res = verify(header, dft, wfn)
            if ok:
                info["physics_verified"] = True
                info["recomputed"] = {"energy_ev": (res or {}).get("energy_ev")}
                sampled += 1
            else:
                info["physics_problems"] = list(why)[:3]
            log(f"  {'✓' if ok else '✗'} block {seq}: "
                f"{'E/F recomputed' if ok else (list(why) or ['mismatch'])[0]}")
        manifest["physics_checked"] = sampled
        _save_manifest(manifest_path, manifest)

    ok_chain = not stop and verified == limit
    pruned: list[int] = []
    if ok_chain and max_blocks is None and verified == height:
        # Full sync confirmed the canonical height: anything higher is not in
        # the chain any more (reorg or a shorter chain). Drop it from the cache
        # so the dataset cannot train on frames that left the chain.
        for key in list(manifest["blocks"]):
            seq = int(key)
            if seq <= verified:
                continue
            path = os.path.join(cache, "blocks", f"{seq:06d}.zip")
            if os.path.exists(path):
                os.remove(path)
            manifest["blocks"][key] = {"status": "stale",
                                       "reason": "not in the current chain"}
            pruned.append(seq)
        if pruned:
            log(f"  ! reorg: {len(pruned)} block(s) above the new head dropped "
                f"({', '.join(str(x) for x in sorted(pruned))})")
    manifest.update({
        "height": verified, "head_sha256": prev,
        "sources": [str(getattr(s, "base", s)) for s in sources],
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    _save_manifest(manifest_path, manifest)
    return {"ok": ok_chain, "height": verified, "head_sha256": prev,
            "pruned": sorted(pruned),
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
    ap.add_argument("--verify-sample", type=int, default=0,
                    help="recompute E/F for N random blocks with a local CP2K "
                         "(needs cp2k in PATH; blobs are downloaded)")
    ap.add_argument("--cp2k", default="cp2k", help="CP2K command for --verify-sample")
    ap.add_argument("--cp2k-timeout", type=int, default=600)
    args = ap.parse_args(argv)

    masters = args.master or ["http://127.0.0.1:8000"]
    sources = [HttpSource(m) for m in masters]
    verifier = None
    if args.verify_sample > 0:
        verifier = LocalVerifier(args.cp2k, args.cp2k_timeout)
    res = sync(sources, args.element, args.cache, max_blocks=args.max_blocks,
               delay=args.delay, verify=verifier,
               verify_sample=args.verify_sample)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
