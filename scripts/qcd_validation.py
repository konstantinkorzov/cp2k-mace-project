#!/usr/bin/env python3
"""Compare final CP2K results on MACE minima with the Quantum Cluster Database.

Inputs:
  * QCD JSON (`data.json` from data_json(1).tar.gz): entries with
    element_symbol, n_atoms, energy_dft (E_cluster - sum E_atoms, eV),
    energy_relative, homo_lumo_gap, magnetic_moment, structure_xyz;
  * `mace_output/dft_final/<element>/final_summary.json` written by
    `mace_pipeline/final_dft_minima.py` (formation_per_atom_ev is
    (E_cluster - n E_atom)/n, same sign as QCD energy_dft/n);
  * the relaxed MACE minimum `<element>_best_n<n>.xyz` (for the MACE energy).

Run inside the container (needs only the standard library):

    python3 scripts/qcd_validation.py --qcd /tmp/ref_data/data_json/data.json
"""

import argparse
import glob
import json
import math
import os
import re
import statistics


def parse_qcd_xyz(text):
    """QCD structure_xyz -> list of [x, y, z] (first field is the atom count)."""
    parts = [p.strip() for p in str(text or "").split(";") if p.strip()]
    if not parts:
        return []
    try:
        n = int(parts[0])
    except ValueError:
        return []
    coords = []
    for atom in parts[1:]:
        if atom.lower().startswith("energy"):
            continue
        fields = atom.split()
        if len(fields) >= 4:
            try:
                coords.append([float(fields[1]), float(fields[2]), float(fields[3])])
            except ValueError:
                continue
        if len(coords) == n:
            break
    return coords


def pairwise(coords):
    """All pairwise distances (Å)."""
    out = []
    for i in range(len(coords)):
        for j in range(i + 1, len(coords)):
            a, b = coords[i], coords[j]
            out.append(math.sqrt(sum((a[k] - b[k]) ** 2 for k in range(3))))
    return out


def nearest_mean(coords):
    """Mean distance from each atom to its nearest neighbour (Å)."""
    if len(coords) < 2:
        return None
    best = []
    for i, a in enumerate(coords):
        da = [math.sqrt(sum((a[k] - b[k]) ** 2 for k in range(3)))
              for j, b in enumerate(coords) if i != j]
        best.append(min(da))
    return sum(best) / len(best)


def fingerprint_dist(a, b):
    """Mean absolute difference of sorted pairwise distances (Å)."""
    a = sorted(a)
    b = sorted(b)
    if not a or len(a) != len(b):
        return None
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def mace_energy_per_atom(mace_dir, element, n):
    """MACE energy per atom from the relaxed xyz comment line (if present)."""
    for pat in (f"{element}_best_n{n}.xyz", f"{element}_best_n{n}_isomers.xyz"):
        path = os.path.join(mace_dir, pat)
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as f:
            _count = f.readline()
            comment = f.readline()
        m = re.search(r"\benergy=([-\d.eE+]+)", comment)
        if m:
            try:
                return float(m.group(1))
            except ValueError:
                continue
    return None


def main(argv=None):
    """Build the QCD comparison table and optionally write Markdown/JSON."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--qcd", required=True, help="path to QCD data.json")
    ap.add_argument("--element", default="Cu")
    ap.add_argument("--sizes", default="3-7")
    ap.add_argument("--output-dir", default="mace_output")
    ap.add_argument("--summary", default=None)
    ap.add_argument("--md", default=None)
    ap.add_argument("--json", dest="json_out", default=None)
    args = ap.parse_args(argv)

    sizes = []
    for part in args.sizes.replace(" ", "").split(","):
        if "-" in part:
            a, b = part.split("-", 1)
            sizes.extend(range(int(a), int(b) + 1))
        elif part:
            sizes.append(int(part))
    sizes = sorted(set(sizes))

    summary_path = args.summary or os.path.join(
        args.output_dir, "dft_final", args.element, "final_summary.json")
    with open(summary_path, encoding="utf-8") as f:
        summary = json.load(f)

    print(f"reading QCD {args.qcd} ...", flush=True)
    with open(args.qcd, encoding="utf-8") as f:
        qcd = json.load(f)
    qcd_rows = [v for v in qcd.values()
                if isinstance(v, dict) and v.get("element_symbol") == args.element
                and str(v.get("n_atoms")).isdigit()
                and int(v["n_atoms"]) in sizes]

    rows = []
    for n in sizes:
        ours = summary.get(str(n)) or {}
        if not ours.get("ok"):
            rows.append({"n": n, "status": "missing final DFT"})
            continue
        cands = [v for v in qcd_rows if int(v["n_atoms"]) == n]
        if not cands:
            rows.append({"n": n, "status": "no QCD entries"})
            continue
        ground = min(cands, key=lambda v: float(v.get("energy_relative") or 0.0))
        q_bind_atom = -float(ground["energy_dft"]) / n
        q_coords = parse_qcd_xyz(ground.get("structure_xyz"))
        o_coords = ours.get("geometry") or []
        o_bind_atom = -float(ours["formation_per_atom_ev"])
        o_gap = ours.get("gap")
        q_gap = float(ground["homo_lumo_gap"])
        o_mag = abs(float(ours.get("mag") or 0.0))
        q_mag = abs(float(ground.get("magnetic_moment") or 0.0))
        op, qp = pairwise(o_coords), pairwise(q_coords)
        # closest QCD isomer of the same size (fingerprint distance, Å)
        nearest = None
        for cand in cands:
            ccoords = parse_qcd_xyz(cand.get("structure_xyz"))
            cdist = fingerprint_dist(op, pairwise(ccoords)) if op and ccoords else None
            if cdist is None:
                continue
            if nearest is None or cdist < nearest[0]:
                nearest = (cdist, cand)
        rows.append({
            "n": n,
            "status": "ok",
            "qcd_id": ground.get("cluster_id"),
            "qcd_bind_per_atom_ev": round(q_bind_atom, 4),
            "our_bind_per_atom_ev": round(o_bind_atom, 4),
            "delta_bind_per_atom_ev": round(o_bind_atom - q_bind_atom, 4),
            "qcd_gap_ev": round(q_gap, 4),
            "our_gap_ev": round(float(o_gap), 4) if o_gap is not None else None,
            "delta_gap_ev": (round(float(o_gap) - q_gap, 4)
                             if o_gap is not None else None),
            "qcd_mag_ub": round(q_mag, 3),
            "our_mag_ub": round(o_mag, 3),
            "qcd_nn_mean_ang": (round(nearest_mean(q_coords), 4)
                                if q_coords else None),
            "our_nn_mean_ang": (round(nearest_mean(o_coords), 4)
                                if o_coords else None),
            "fingerprint_dist_ang": (round(fingerprint_dist(op, qp), 4)
                                     if op and qp else None),
            "qcd_nearest_id": (nearest[1].get("cluster_id") if nearest else None),
            "qcd_nearest_fp_dist_ang": (round(nearest[0], 4) if nearest else None),
            "qcd_nearest_relative_ev": (round(float(nearest[1].get("energy_relative") or 0.0), 4)
                                        if nearest else None),
            "qcd_nearest_bind_per_atom_ev": (
                round(-float(nearest[1]["energy_dft"]) / n, 4) if nearest else None),
            "mace_e_per_atom_ev": (
                round(mace_energy_per_atom(args.output_dir, args.element, n) / n, 4)
                if mace_energy_per_atom(args.output_dir, args.element, n) is not None
                else None),
            "qcd_relative_isomers": len(cands),
        })

    # Markdown
    lines = [
        f"# QCD validation: {args.element} (final CP2K on MACE minima)",
        "",
        "QCD = Quantum Cluster Database (VASP, PBE/PAW, relaxed minima); "
        "ours = CP2K PBE-D3(BJ)/DZVP-MOLOPT-SR-GTH on the relaxed MACE minimum.",
        "Binding energy per atom is positive; QCD energy_dft is negative "
        "(E_cluster - sum E_atom).",
        "",
        "| n | QCD id | QCD bind/at | ours bind/at | Δ bind/at (eV) | "
        "QCD gap | our gap | Δ gap | QCD μ | our μ | QCD NN | our NN | "
        "nearest QCD id | nearest fp Δ (Å) | nearest ΔE_rel (eV) | nearest bind/at | "
        "MACE E/at |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        if r.get("status") != "ok":
            lines.append(f"| {r['n']} | — | — | — | — | — | — | — | — | — | — | — | — | — | — | — | {r.get('status')} |")
            continue
        lines.append(
            f"| {r['n']} | {r['qcd_id']} | {r['qcd_bind_per_atom_ev']:.4f} | "
            f"{r['our_bind_per_atom_ev']:.4f} | {r['delta_bind_per_atom_ev']:+.4f} | "
            f"{r['qcd_gap_ev']:.3f} | {r['our_gap_ev'] if r['our_gap_ev'] is not None else 'n/a'} | "
            f"{r['delta_gap_ev'] if r['delta_gap_ev'] is not None else 'n/a'} | "
            f"{r['qcd_mag_ub']:.2f} | {r['our_mag_ub']:.2f} | "
            f"{r['qcd_nn_mean_ang']} | {r['our_nn_mean_ang']} | "
            f"{r.get('qcd_nearest_id')} | {r.get('qcd_nearest_fp_dist_ang')} | "
            f"{r.get('qcd_nearest_relative_ev')} | {r.get('qcd_nearest_bind_per_atom_ev')} | "
            f"{r['mace_e_per_atom_ev'] if r['mace_e_per_atom_ev'] is not None else 'n/a'} |"
        )
    ok = [r for r in rows if r.get("status") == "ok"]
    if ok:
        db = [abs(r["delta_bind_per_atom_ev"]) for r in ok]
        dg = [abs(r["delta_gap_ev"]) for r in ok if r["delta_gap_ev"] is not None]
        lines += [
            "",
            f"Sizes compared: {len(ok)}; mean |Δ bind/atom| = {statistics.mean(db):.4f} eV"
            + (f"; mean |Δ gap| = {statistics.mean(dg):.3f} eV" if dg else ""),
            "Caveats: QCD VASP PBE/PAW (no D3, gamma-only), ours CP2K PBE-D3(BJ)/"
            "DZVP-MOLOPT-SR-GTH; QCD has no n=2; the MACE minimum is not a proven "
            "global minimum.",
        ]
    md = "\n".join(lines) + "\n"
    if args.md:
        os.makedirs(os.path.dirname(os.path.abspath(args.md)), exist_ok=True)
        with open(args.md, "w", encoding="utf-8") as f:
            f.write(md)
    else:
        print(md)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump({"element": args.element, "rows": rows}, f,
                      ensure_ascii=False, indent=2, sort_keys=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
