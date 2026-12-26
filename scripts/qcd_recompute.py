#!/usr/bin/env python3
"""Recompute QCD cluster structures with the CP2K consensus profile.

Separates the method/basis offset from the isomer search: the same QCD
geometries (n=3..7 for Cu) are evaluated with the chain profile
(PBE-D3(BJ), DZVP-MOLOPT-SR-GTH, 600 Ry, OT) and the spin multiplicity taken
from the QCD magnetic moment (so the electronic state is like-for-like).

Output: `<out-dir>/<element>_<n>_<index>.json` per structure plus
`summary.json`; a resumed run skips the clusters already marked ok.

Run inside the container:

    python3 scripts/qcd_recompute.py --element Cu --sizes 3-7 \
        --workers 2 --threads 3 --timeout 3600
"""

import argparse
import concurrent.futures
import json
import os
import re
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
MACE_DIR = os.path.join(ROOT, "mace_pipeline")
sys.path.insert(0, SRC)
sys.path.insert(0, MACE_DIR)

from final_dft import worker_cfg  # noqa: E402
from dftnet.worker import cp2k as cp2k_worker  # noqa: E402

_LOCK = threading.Lock()


def parse_qcd_xyz(text):
    """QCD structure_xyz -> [[x, y, z], ...] (the first field is the count)."""
    parts = [p.strip() for p in str(text or "").split(";") if p.strip()]
    if not parts:
        return []
    try:
        want = int(parts[0])
    except ValueError:
        return []
    out = []
    for atom in parts[1:]:
        if atom.lower().startswith("energy"):
            continue
        fields = atom.split()
        if len(fields) >= 4:
            try:
                out.append([float(fields[1]), float(fields[2]), float(fields[3])])
            except ValueError:
                continue
        if len(out) == want:
            break
    return out


def multiplicity_from_mag(value) -> int:
    """2S+1 from the QCD magnetic moment (0 -> 1, 1 -> 2, 2 -> 3 ...)."""
    try:
        s = int(round(abs(float(value or 0.0))))
    except (TypeError, ValueError):
        s = 0
    return max(1, s + 1)


def iso_map_from_chain(results_dir: str, element: str) -> dict:
    """Isolated-atom reference energies from the chain DFT blocks."""
    import glob
    import zipfile
    out: dict = {}
    for path in sorted(glob.glob(os.path.join(results_dir, element, "blocks", "*.zip"))):
        try:
            with zipfile.ZipFile(path) as z:
                dft = json.loads(z.read("dft.json"))
        except (OSError, KeyError, ValueError, zipfile.BadZipFile):
            continue
        per = dft.get("e_isolated_atom_map")
        if isinstance(per, dict) and per:
            for k, v in per.items():
                out.setdefault(str(k), float(v))
        elif dft.get("e_isolated_atom_ev") is not None:
            out.setdefault(str(element), float(dft["e_isolated_atom_ev"]))
        if out:
            break
    return out


def safe_id(cluster_id: str) -> str:
    """File-name-safe cluster id (Cu/4/1 -> Cu_4_1)."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(cluster_id))


def write_json(path: str, data) -> None:
    """Atomic JSON write (a killed run leaves a valid file or none)."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def run_one(row: dict, args, iso: dict, log) -> dict:
    """One QCD structure: consensus single point, CG retry on SCF failure."""
    cid = str(row.get("cluster_id"))
    n = int(row["n_atoms"])
    element = str(row.get("element_symbol") or args.element)
    species = [element] * n
    out_path = os.path.join(args.out_dir, safe_id(cid) + ".json")
    if not args.force and os.path.exists(out_path):
        try:
            with open(out_path, encoding="utf-8") as f:
                old = json.load(f)
            if old.get("ok"):
                return old
        except (OSError, ValueError):
            pass
    coords = parse_qcd_xyz(row.get("structure_xyz"))
    if len(coords) != n:
        return {"cluster_id": cid, "n_atoms": n, "ok": False, "error": "bad xyz"}
    mult = multiplicity_from_mag(row.get("magnetic_moment"))
    cfg = worker_cfg(element, species, mult, args.out_dir,
                     timeout_sec=int(args.timeout), charge=0)
    cfg["omp_threads"] = int(args.threads)
    cfg["quiet"] = True
    t0 = time.time()
    res = cp2k_worker.run_dft_for_single_structure(
        coords, n, 3, f"qcd_{safe_id(cid)}", cfg,
        force_recompute=True, save_wfn=False)
    retry = False
    if res.get("error") or res.get("scf_converged") is False:
        retry = True
        cfg2 = dict(cfg)
        cfg2.update({"ot_minimizer": "CG",
                     "ot_preconditioner": "FULL_SINGLE_INVERSE",
                     "max_scf": 300})
        res = cp2k_worker.run_dft_for_single_structure(
            coords, n, 3, f"qcd_{safe_id(cid)}_cg", cfg2,
            force_recompute=True, save_wfn=False)
    ok = (not res.get("error") and res.get("energy_ev") is not None
          and res.get("scf_converged", True) is not False)
    energy = float(res["energy_ev"]) if ok else None
    e_iso = iso.get(element)
    formation = ((energy - n * float(e_iso)) / n
                 if ok and e_iso is not None else None)
    data = {
        "cluster_id": cid, "n_atoms": n, "element": element,
        "multiplicity": mult,
        "ok": bool(ok),
        "energy_ev": energy,
        "formation_per_atom_ev": formation,
        "binding_per_atom_ev": (round(-formation, 6) if formation is not None else None),
        "qcd_energy_dft": float(row.get("energy_dft") or 0.0),
        "qcd_energy_relative": float(row.get("energy_relative") or 0.0),
        "qcd_gap": float(row.get("homo_lumo_gap") or 0.0),
        "qcd_magnetic_moment": float(row.get("magnetic_moment") or 0.0),
        "scf_steps": res.get("scf_steps"),
        "scf_converged": res.get("scf_converged"),
        "retry_cg": retry,
        "error": (None if ok else str(res.get("reason") or res.get("message") or res.get("rc"))),
        "elapsed_sec": res.get("elapsed"),
        "wall_sec": round(time.time() - t0, 1),
        "geometry": coords,
    }
    write_json(out_path, data)
    log(f"{cid}: ok={data['ok']} bind/at={data['binding_per_atom_ev']} "
        f"steps={data['scf_steps']} retry={retry} dt={data['wall_sec']}s "
        f"{data.get('error') or ''}")
    return data


def main(argv=None) -> int:
    """Run the QCD recomputation batch."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--qcd", default=os.path.join(ROOT, "paper", "qcd_small.json"),
                    help="QCD slice JSON (keys Cu/Fe/Ag -> list of entries)")
    ap.add_argument("--element", default="Cu")
    ap.add_argument("--sizes", default="3-7")
    ap.add_argument("--results-dir", default=os.path.join(ROOT, "results"))
    ap.add_argument("--out-dir", default=os.path.join(ROOT, "mace_output", "qcd_recompute"))
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--threads", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=3600)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)

    sizes = []
    for part in str(args.sizes).replace(" ", "").split(","):
        if "-" in part:
            a, b = part.split("-", 1)
            sizes.extend(range(int(a), int(b) + 1))
        elif part:
            sizes.append(int(part))
    sizes = sorted(set(sizes))
    args.out_dir = os.path.join(args.out_dir, str(args.element))

    with open(args.qcd, encoding="utf-8") as f:
        qcd = json.load(f)
    rows = [v for v in qcd.get(args.element, [])
            if v.get("element_symbol") == args.element
            and str(v.get("n_atoms")).isdigit()
            and int(v["n_atoms"]) in sizes]
    rows.sort(key=lambda v: (int(v["n_atoms"]), float(v.get("energy_relative") or 0.0)))
    iso = iso_map_from_chain(args.results_dir, args.element)
    print(f"QCD {args.element} n={sizes}: {len(rows)} structures, workers={args.workers}, "
          f"threads={args.threads}, iso_map={iso}", flush=True)
    os.makedirs(args.out_dir, exist_ok=True)
    summary_path = os.path.join(args.out_dir, "summary.json")
    summary = {}
    if os.path.exists(summary_path):
        try:
            with open(summary_path, encoding="utf-8") as f:
                summary = json.load(f)
        except (OSError, ValueError):
            summary = {}
    # Rebuild the index from the per-cluster files: a killed or concurrent run
    # may have overwritten summary.json while the per-cluster results survive.
    import glob
    own = re.compile(rf"^{re.escape(str(args.element))}_\d+_\d+\.json$")
    for path in glob.glob(os.path.join(args.out_dir, "*.json")):
        if not own.match(os.path.basename(path)):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        cid = str(data.get("cluster_id") or "")
        if cid and data.get("n_atoms") is not None:
            summary[cid] = data
    write_json(summary_path, summary)

    def _log(msg: str) -> None:
        print(time.strftime("%H:%M:%S"), msg, flush=True)

    def _one(row: dict) -> dict:
        try:
            return run_one(row, args, iso, _log)
        except Exception as e:  # noqa: BLE001 - one structure must not stop the batch
            return {"cluster_id": row.get("cluster_id"), "ok": False,
                    "error": f"{type(e).__name__}: {e}"}

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(args.workers))) as pool:
        futures = [pool.submit(_one, row) for row in rows]
        for fut in concurrent.futures.as_completed(futures):
            data = fut.result()
            cid = str(data.get("cluster_id"))
            with _LOCK:
                summary[cid] = data
                write_json(summary_path, summary)
    ok = sum(1 for v in summary.values() if v.get("ok"))
    print(f"done: {ok}/{len(summary)} ok; summary {summary_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
