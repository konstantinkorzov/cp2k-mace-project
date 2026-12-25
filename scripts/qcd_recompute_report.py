#!/usr/bin/env python3
"""Report the same-geometry QCD recomputation (scripts/qcd_recompute.py).

Reads `<out-dir>/<element>/summary.json` and prints, per size:
  * the mean/median binding-energy offset (our CP2K profile minus QCD
    VASP/PBE/PAW) in eV/atom;
  * relative isomer energies: our (E - lowest of this size) vs QCD
    energy_relative, MAE and Spearman rank correlation;
  * per-isomer table lines.

Run: python3 scripts/qcd_recompute_report.py \
        --summary mace_output/qcd_recompute/Cu/summary.json \
        --md paper/qcd_recompute_report.md
"""

import argparse
import json
import statistics


def ranks(values):
    """Average ranks (1-based) for ties."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    out = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        r = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            out[order[k]] = r
        i = j + 1
    return out


def spearman(xs, ys):
    """Spearman rank correlation (1.0 when both sequences are identical monotone)."""
    if len(xs) < 3:
        return None
    rx, ry = ranks(xs), ranks(ys)
    mx, my = statistics.mean(rx), statistics.mean(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = (sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry)) ** 0.5
    return (num / den) if den else None


def main(argv=None):
    """Build the report from the recomputation summary."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--summary", default="mace_output/qcd_recompute/Cu/summary.json")
    ap.add_argument("--md", default=None)
    ap.add_argument("--json", dest="json_out", default=None)
    args = ap.parse_args(argv)
    with open(args.summary, encoding="utf-8") as f:
        summary = json.load(f)
    rows = [v for v in summary.values() if isinstance(v, dict) and v.get("ok")]
    by_n = {}
    for row in rows:
        by_n.setdefault(int(row["n_atoms"]), []).append(row)

    lines = ["# QCD same-geometry recomputation", "",
             "Our CP2K PBE-D3(BJ)/DZVP-MOLOPT-SR-GTH single points on QCD structures "
             "(multiplicity from the QCD magnetic moment) vs QCD VASP PBE/PAW.", ""]
    result = {}
    for n in sorted(by_n):
        group = by_n[n]
        ours_min = min(float(r["formation_per_atom_ev"]) for r in group)
        d_bind = []
        rel_ours, rel_qcd = [], []
        for r in group:
            qcd_bind = -float(r["qcd_energy_dft"]) / n
            ours_bind = float(r["binding_per_atom_ev"])
            d_bind.append(ours_bind - qcd_bind)
            rel_ours.append((float(r["formation_per_atom_ev"]) - ours_min) * n)
            rel_qcd.append(float(r["qcd_energy_relative"]))
        mae_rel = statistics.mean(abs(a - b) for a, b in zip(rel_ours, rel_qcd))
        rho = spearman(rel_ours, rel_qcd)
        result[str(n)] = {
            "isomers": len(group),
            "delta_bind_mean_ev": round(statistics.mean(d_bind), 4),
            "delta_bind_min_ev": round(min(d_bind), 4),
            "delta_bind_max_ev": round(max(d_bind), 4),
            "relative_mae_ev": round(mae_rel, 4),
            "spearman": (round(rho, 3) if rho is not None else None),
            "retries_cg": sum(1 for r in group if r.get("retry_cg")),
        }
        lines += [f"## n={n}", "",
                  f"isomers: {len(group)}; offset bind/atom: "
                  f"mean {statistics.mean(d_bind):+.4f}, min {min(d_bind):+.4f}, "
                  f"max {max(d_bind):+.4f} eV; relative-energy MAE {mae_rel:.4f} eV; "
                  f"Spearman {rho if rho is None else round(rho, 3)}", "",
                  "| cluster | mult | ours bind/at | QCD bind/at | Δ bind/at | "
                  "our rel E | QCD rel E | retry |",
                  "|---|---|---|---|---|---|---|---|"]
        for r in sorted(group, key=lambda x: float(x["qcd_energy_relative"])):
            qcd_bind = -float(r["qcd_energy_dft"]) / n
            our_rel = (float(r["formation_per_atom_ev"]) - ours_min) * n
            lines.append(
                f"| {r['cluster_id']} | {r.get('multiplicity')} | "
                f"{float(r['binding_per_atom_ev']):.4f} | {qcd_bind:.4f} | "
                f"{float(r['binding_per_atom_ev']) - qcd_bind:+.4f} | "
                f"{our_rel:.3f} | {float(r['qcd_energy_relative']):.3f} | "
                f"{'CG' if r.get('retry_cg') else ''} |")
        lines.append("")
    md = "\n".join(lines) + "\n"
    if args.md:
        with open(args.md, "w", encoding="utf-8") as f:
            f.write(md)
    else:
        print(md)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2, sort_keys=True)
    print("summary:", json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
