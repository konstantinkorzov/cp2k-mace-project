"""Frames from the light client's cache, in the shape run_mace expects.

The cache holds verified block zips and a manifest; here they become the same
dicts `read_blocks` produces (geometry, energy, forces, species, multiplicity,
seed, plus what E_form needs). Only blocks with status "ok" are used.

Trust note: at the hash level E/F are not recomputed, so frames carry
physics_verified=false in the manifest. `require_verified=True` keeps only
blocks whose physics was checked (the --verify-sample mode, later); by default
everything verified by hashes is used, and the caller is told how many frames
that is.
"""

import json
import os

import client


def load_cache_frames(cache: str, element: str, *, require_verified: bool = False,
                      log=print) -> list[dict]:
    """Frames of one element from cache/manifest.json + cache/blocks/*.zip."""
    path = os.path.join(cache, "manifest.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    except (OSError, ValueError) as e:
        raise SystemExit(f"cannot read the cache ({path}): {e}")
    if manifest.get("element") != element:
        raise SystemExit(f"cache element {manifest.get('element')!r}, "
                         f"but {element!r} was requested")

    frames: list[dict] = []
    skipped_verified = 0
    for seq_str, info in sorted(manifest.get("blocks", {}).items(),
                                key=lambda kv: int(kv[0])):
        if info.get("status") != "ok":
            continue
        if require_verified and not info.get("physics_verified"):
            skipped_verified += 1
            continue
        rel = info.get("file") or f"blocks/{int(seq_str):06d}.zip"
        try:
            with open(os.path.join(cache, rel), "rb") as f:
                header, dft, _txs = client.read_zip_bytes(f.read())
        except Exception as e:  # noqa: BLE001
            log(f"  ! block {seq_str}: unreadable ({e})")
            continue
        geometry = dft.get("geometry")
        energy = dft.get("energy_ev")
        if not geometry or energy is None:
            continue
        frames.append({
            "geometry": geometry,
            "energy": float(energy),
            "forces": dft.get("forces_ev_ang"),
            "species": dft.get("species"),
            "composition": header.get("composition"),
            "charge": header.get("charge", dft.get("charge")),
            "dim": header.get("dim"),
            "system": header.get("system"),
            "multiplicity": dft.get("multiplicity"),
            "seed": dft.get("geometry_seed"),
            "seq": int(seq_str),
            "binding_per_atom": dft.get("e_binding_per_atom_ev"),
            "e_iso_map": dft.get("e_isolated_atom"),
            "physics_verified": bool(info.get("physics_verified")),
        })
    if not frames:
        raise SystemExit("no frames with geometry/energy in the cache")
    if require_verified and skipped_verified:
        log(f"  ! --require-verified: skipped {skipped_verified} unverified blocks")
    verified = sum(1 for fr in frames if fr["physics_verified"])
    log(f"  cache frames: {len(frames)} (physics verified: {verified})")
    return frames
