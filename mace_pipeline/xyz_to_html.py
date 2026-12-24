#!/usr/bin/env python3
"""
Module for visualizing XYZ structures as interactive HTML (Three.js).
Builds a thumbnail gallery on top and a large 3D view below.
"""

import sys
import os
import re
import json
import html as html_lib
import numpy as np
from collections import Counter

# ---------- CONSTANTS ----------
ATOM_RADIUS = 1.2
ATOM_COLOR = "#B87333"
BACKGROUND_COLOR = "#1a1a2e"
GALLERY_BG = "#222233"

def read_all_structures(xyz_path):
    """Read all structures from extxyz."""
    structures = []
    with open(xyz_path, "r", encoding="utf-8", errors="replace") as f:
        while True:
            line = f.readline()
            if not line:
                break
            line = line.strip()
            if line == "":
                continue
            try:
                n_atoms = int(line)
            except ValueError:
                break
            
            comment = f.readline().rstrip("\n")
            
            energy_eV = None
            m = re.search(r"energy\s*=\s*(-?\d+\.?\d*(?:[eE][-+]?\d+)?)", comment)
            if m: energy_eV = float(m.group(1))

            # --- HOMO-LUMO gap ---
            gap_eV = None
            m = re.search(r"homo_lumo_gap\s*=\s*(-?\d+\.?\d*(?:[eE][-+]?\d+)?)", comment)
            if m: gap_eV = float(m.group(1))

            # --- Magnetic moment ---
            mag_moment = None
            m = re.search(r"magnetic_moment\s*=\s*(-?\d+\.?\d*(?:[eE][-+]?\d+)?)", comment)
            if m: mag_moment = float(m.group(1))

            # --- binding_energy_per_atom (if present) ---
            be_per_atom = None
            m = re.search(r"binding_energy_per_atom\s*=\s*(-?\d+\.?\d*(?:[eE][-+]?\d+)?)", comment)
            if m: be_per_atom = float(m.group(1))
            
            # Extract n_atoms and dim from the comment for the info panel
            m_n = re.search(r"n_atoms=(\d+)", comment)
            n_atoms_meta = int(m_n.group(1)) if m_n else n_atoms
            
            m_d = re.search(r"dim=(-?\d+)", comment)
            dim_meta = int(m_d.group(1)) if m_d else -1

            atoms = []
            for _ in range(n_atoms):
                parts = f.readline().split()
                atoms.append((parts[0], float(parts[1]), float(parts[2]), float(parts[3])))
            
            structures.append({
                "atoms": atoms,
                "energy": energy_eV,
                "gap": gap_eV,
                "mag": mag_moment,
                "be_per_atom": be_per_atom,
                "n_atoms": n_atoms_meta,
                "dim": dim_meta,
            })
    return structures

def compute_distances(atoms):
    coords = np.array([[x, y, z] for _, x, y, z in atoms])
    n = len(coords)
    if n == 2: return {"single": float(np.linalg.norm(coords[1] - coords[0]))}
    elif n > 2:
        dists = [float(np.linalg.norm(coords[i] - coords[j])) for i in range(n) for j in range(i+1, n)]
        return {"min": min(dists), "max": max(dists), "n_pairs": len(dists)}
    return {}

def _num(value, digits=3, dash="-"):
    """A number for the report table; anything unusable becomes a dash."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return dash
    if number != number or number in (float("inf"), float("-inf")):
        return dash
    return f"{number:.{digits}f}"


def _svg_energy_curve(summary, width=430, height=150):
    """E/n against n: the curve whose limit is the cohesive energy."""
    pts = [(s["n"], s["energy_per_atom"]) for s in summary
           if s.get("energy_per_atom") is not None and s.get("sane", True)]
    if len(pts) < 2:
        return ""
    pad_l, pad_r, pad_t, pad_b = 52, 12, 12, 24
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    lo, hi = min(ys), max(ys)
    if hi - lo < 1e-9:
        hi = lo + 1.0

    def px(n):
        span = max(1, max(xs) - min(xs))
        return pad_l + (n - min(xs)) / span * (width - pad_l - pad_r)

    def py(e):
        return pad_t + (hi - e) / (hi - lo) * (height - pad_t - pad_b)

    poly = " ".join(f"{px(n):.1f},{py(e):.1f}" for n, e in pts)
    dots = "".join(
        f"<circle cx='{px(n):.1f}' cy='{py(e):.1f}' r='3' fill='#ffcc66'/>"
        f"<text x='{px(n):.1f}' y='{height - 6}' fill='#889' font-size='10'"
        f" text-anchor='middle'>{n}</text>"
        for n, e in pts)
    axis = "".join(
        f"<text x='4' y='{py(e) + 3:.1f}' fill='#889' font-size='10'>{e:.2f}</text>"
        for e in (lo, (lo + hi) / 2, hi))
    return (f"<div><div class='cap'>E/n, eV - minimum per size</div>"
            f"<svg width='{width}' height='{height}' role='img'>"
            f"<line x1='{pad_l}' y1='{pad_t}' x2='{pad_l}'"
            f" y2='{height - pad_b}' stroke='#445'/>"
            f"{axis}<polyline points='{poly}' fill='none' stroke='#ffcc66'"
            f" stroke-width='1.6'/>{dots}</svg></div>")


def _svg_delta2(summary, width=430, height=120):
    """d2E = E(n+1) - 2E(n) + E(n-1), meV: peaks are the magic numbers."""
    pts = [(s["n"], s["delta2_ev"] * 1000.0) for s in summary
           if s.get("delta2_ev") is not None]
    if not pts:
        return ""
    pad_l, pad_r, pad_t, pad_b = 52, 12, 12, 24
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    lo, hi = min(0.0, min(ys)), max(0.0, max(ys))
    if hi - lo < 1e-9:
        hi = lo + 1.0

    def px(n):
        span = max(1, max(xs) - min(xs))
        return pad_l + (n - min(xs)) / span * (width - pad_l - pad_r)

    def py(value):
        return pad_t + (hi - value) / (hi - lo) * (height - pad_t - pad_b)

    zero = py(0.0)
    bars = ""
    for n, value in pts:
        x = px(n)
        w = max(2.0, (width - pad_l - pad_r) / (max(xs) - min(xs) + 2) * 0.5)
        y = py(value)
        color = "#8fd18f" if value > 0 else "#e07a7a"
        bars += (f"<rect x='{x - w / 2:.1f}' y='{min(y, zero):.1f}'"
                 f" width='{w:.1f}' height='{abs(zero - y):.1f}' fill='{color}'/>"
                 f"<text x='{x:.1f}' y='{height - 6}' fill='#889' font-size='10'"
                 f" text-anchor='middle'>{n}</text>")
    return (f"<div><div class='cap'>Δ²E, meV - peaks = magic sizes</div>"
            f"<svg width='{width}' height='{height}' role='img'>"
            f"<line x1='{pad_l}' y1='{zero:.1f}' x2='{width - pad_r}'"
            f" y2='{zero:.1f}' stroke='#556'/>"
            f"<text x='4' y='{zero + 3:.1f}' fill='#889' font-size='10'>0</text>"
            f"{bars}</svg></div>")


def _summary_block(summary, note=""):
    """The report above the gallery: one row per size, plus the two curves."""
    if not summary:
        return ""
    has_final = any(s.get("final_dft") for s in summary)
    final_head = ("<th>CP2K(min) E/n</th>"
                  "<th>MACE−CP2K(min), meV/atom</th>") if has_final else ""
    head = ("<tr><th class='l'>n</th><th>E, eV</th><th>E/n, eV</th>"
            "<th>d<sub>min</sub>, Å</th><th>f<sub>max</sub></th>"
            "<th>starts</th><th>minima</th><th>ΔE₂, meV</th>"
            "<th>Δ²E, meV</th><th>DFT E/n</th>"
            "<th>MACE−DFT, meV/atom</th>"
            + final_head +
            "<th>gap<sub>DFT</sub>, eV</th><th>μ<sub>DFT</sub>, μB</th>"
            "<th class='l'></th></tr>")
    rows = []
    for s in summary:
        dft = s.get("dft_best_per_atom")
        delta = None
        if dft is not None and s.get("energy_per_atom") is not None:
            delta = (s["energy_per_atom"] - dft) * 1000.0
        gap = s.get("second_gap_ev")
        d2 = s.get("delta2_ev")
        flags = []
        if s.get("extrapolated"):
            flags.append("<span class='flag-x'>extrapolation</span>")
        if s.get("model") == "foundation":
            flags.append("<span class='flag-x'>MACE-MP-0</span>")
        if s.get("converged") is False:
            flags.append("<span class='flag-x'>BFGS not converged</span>")
        for issue in (s.get("geometry_issues") or []):
            flags.append("<span class='flag-x'>"
                         + html_lib.escape(str(issue)) + "</span>")
        if s.get("final_error"):
            err = html_lib.escape(str(s.get("final_error") or ""))
            flags.append("<span class='flag-x' title='" + err
                         + "'>CP2K(min) failed - pre-MACE DFT shown</span>")
        elif s.get("final_attempted") and s.get("final_dft") \
                and not s.get("final_gap"):
            flags.append("<span class='flag-x'>CP2K(min) gap failed</span>")
        flag = " ".join(flags)
        # Electronic structure of the FINAL geometry (CP2K single point) when
        # computed; otherwise the best chain DFT frame of that size.
        dft_gap = s.get("final_gap")
        if dft_gap is None:
            dft_gap = s.get("dft_best_gap")
        dft_mag = s.get("final_mag")
        if dft_mag is None:
            dft_mag = s.get("dft_best_mag")
        final_cells = ""
        if has_final:
            fe = s.get("final_e_per_atom")
            mace_final = None
            if fe is not None and s.get("energy_per_atom") is not None:
                mace_final = (s["energy_per_atom"] - fe) * 1000.0
            final_cells = (f"<td>{_num(fe, 4)}</td>"
                           f"<td>{_num(mace_final, 1)}</td>")
        rows.append(
            "<tr>"
            f"<td class='l'>{s.get('n')}</td>"
            f"<td>{_num(s.get('energy'), 4)}</td>"
            f"<td>{_num(s.get('energy_per_atom'), 4)}</td>"
            f"<td>{_num(s.get('min_dist'), 3)}</td>"
            f"<td>{_num(s.get('fmax'), 3)}</td>"
            f"<td>{int(s.get('starts') or 0)}</td>"
            f"<td>{int(s.get('distinct') or 0)}</td>"
            f"<td>{_num(gap * 1000.0 if gap is not None else None, 1)}</td>"
            f"<td>{_num(d2 * 1000.0 if d2 is not None else None, 1)}</td>"
            f"<td>{_num(dft, 4)}</td>"
            f"<td>{_num(delta, 1)}</td>"
            + final_cells +
            f"<td>{_num(dft_gap, 3)}</td>"
            f"<td>{_num(dft_mag, 3)}</td>"
            f"<td class='l'>{flag}</td>"
            "</tr>")
    charts = _svg_energy_curve(summary) + _svg_delta2(summary)
    return (
        "<h3>Minima by size</h3>"
        + (f"<div class='note'>{html_lib.escape(str(note))}</div>"
           if note else "")
        + "<div class='note'>DFT E/n is the best chain frame of that size "
          "(the same energy scale as E). Gap and magnetic moment: final CP2K "
          "single point + gap pass on the BFGS minimum for every non-extrapolated "
          "size; if it fails, the best chain DFT frame from before MACE training "
          "is shown and the row is marked failed. MACE itself predicts only "
          "energy and forces. Extrapolated rows (n > dataset maximum) are "
          "relaxed with the foundation MACE-MP-0 model and have no final CP2K.</div>"
        + f"<table>{head}{''.join(rows)}</table>"
        + (f"<div class='charts'>{charts}</div>" if charts else "")
    )


def _svg_env_fractions(summary, width=430, height=150):
    """Stacked bars of ico/fcc/hcp/other atom fractions by size (diagnostic)."""
    rows = []
    for s in summary:
        a = s.get("analysis") or {}
        env = a.get("environments") or {}
        total = sum(int(env.get(k, 0)) for k in ("ico", "fcc", "hcp", "other"))
        if total > 0 and a.get("n_atoms"):
            rows.append((int(s.get("n")), env, total))
    if not rows:
        return ""
    colors = {"ico": "#ffcc66", "fcc": "#66b3ff", "hcp": "#8fd18f",
              "other": "#556677"}
    pad_l, pad_t, pad_b = 52, 12, 24
    span = width - pad_l - 12
    bar_w = max(8.0, span / (len(rows) * 1.6))
    xs = [pad_l + (i + 0.5) * span / len(rows) for i in range(len(rows))]
    bars = []
    for x, (n, env, total) in zip(xs, rows):
        y = height - pad_b
        for key in ("other", "hcp", "fcc", "ico"):
            frac = int(env.get(key, 0)) / total
            if frac <= 0:
                continue
            h = frac * (height - pad_t - pad_b)
            y -= h
            bars.append(f"<rect x='{x - bar_w / 2:.1f}' y='{y:.1f}' "
                        f"width='{bar_w:.1f}' height='{h:.1f}' "
                        f"fill='{colors[key]}'/>")
        bars.append(f"<text x='{x:.1f}' y='{height - 6}' fill='#889' "
                    f"font-size='10' text-anchor='middle'>{n}</text>")
    axis = (f"<line x1='{pad_l}' y1='{pad_t}' x2='{pad_l}' "
            f"y2='{height - pad_b}' stroke='#445'/>"
            + "".join(
                f"<text x='4' y='{height - pad_b - frac * (height - pad_t - pad_b) + 3:.1f}' "
                f"fill='#889' font-size='10'>{label}</text>"
                for frac, label in ((0.0, "0"), (0.5, "50%"), (1.0, "100%"))))
    legend = "".join(
        f"<span style='color:{colors[k]}; margin-right:8px'>&#9632; {k}</span>"
        for k in ("ico", "fcc", "hcp", "other"))
    return (f"<div><div class='cap'>Local environments, fraction of atoms "
            f"(diagnostic labels) {legend}</div>"
            f"<svg width='{width}' height='{height}' role='img'>"
            f"{axis}{''.join(bars)}</svg></div>")


def _analysis_block(summary, note=""):
    """Structure/diversity table (diagnostic labels, not search constraints)."""
    rows = []
    for s in summary:
        a = s.get("analysis") or {}
        if a.get("n_atoms"):
            rows.append((s, a))
    if not rows:
        return ""

    def dist(v, same):
        if v is None:
            return "-"
        return f"{float(v):.3f}" + ("*" if same else "")

    head = ("<tr><th class='l'>n</th><th>bonds</th><th>CN mean</th>"
            "<th>CN range</th><th>surface %</th>"
            "<th>ico/fcc/hcp/other (atoms)</th>"
            "<th>CNA fcc/hcp/ico/other (bonds)</th>"
            "<th>CSP norm</th><th>nearest chain, Å</th>"
            "<th>nearest ref, Å</th><th>isomers ΔE, eV</th>"
            "<th>shape</th></tr>")
    body = []
    for s, a in rows:
        env = a.get("environments") or {}
        cna = a.get("cna_by_class") or {}
        div = a.get("diversity") or {}
        iso = a.get("isomer_energy") or {}
        shape = "2D" if a.get("flat_2d") else "3D"
        if not a.get("connected", True):
            shape += " frag"
        iso_txt = (f"{int(iso.get('count') or 0)} / "
                   f"{_num(iso.get('energy_range'), 3)}"
                   if iso.get("count") else "-")
        body.append(
            "<tr>"
            f"<td class='l'>{s.get('n')}</td>"
            f"<td>{int(a.get('bonds') or 0)}</td>"
            f"<td>{_num(a.get('coordination_mean'), 2)}</td>"
            f"<td>{int(a.get('coordination_min') or 0)}-{int(a.get('coordination_max') or 0)}</td>"
            f"<td>{_num(100.0 * float(a.get('surface_fraction') or 0.0), 1)}</td>"
            f"<td>{int(env.get('ico', 0))}/{int(env.get('fcc', 0))}/"
            f"{int(env.get('hcp', 0))}/{int(env.get('other', 0))}</td>"
            f"<td>{int(cna.get('fcc', 0))}/{int(cna.get('hcp', 0))}/"
            f"{int(cna.get('ico', 0))}/{int(cna.get('other', 0))}</td>"
            f"<td>{_num(a.get('centrosymmetry_norm'), 4)}</td>"
            f"<td>{dist(div.get('nearest_chain_ang'), div.get('same_as_chain'))}</td>"
            f"<td>{dist(div.get('nearest_reference_ang'), div.get('same_as_reference'))}</td>"
            f"<td>{iso_txt}</td>"
            f"<td>{shape}</td>"
            "</tr>")
    chart = _svg_env_fractions(summary)
    return (
        "<h3>Structure and diversity (diagnostic)</h3>"
        "<div class='note'>Descriptive labels, not search constraints: "
        "bonds at 1.25*(r<sub>i</sub>+r<sub>j</sub>); surface = CN &lt; 12 for "
        "metals, else CN &lt; max CN; CNA signatures fcc=4,2,1, hcp=4,2,2, "
        "ico=5,5,*; CSP normalized by mean bond length squared; nearest = "
        "max pairwise-distance difference to consensus fingerprints "
        "(&lt;=0.1 Å = same structure, marked *); isomers = count / energy "
        "range of distinct relaxed isomers.</div>"
        + f"<table>{head}{''.join(body)}</table>"
        + (f"<div class='charts'>{chart}</div>" if chart else "")
    )


def generate_html(structures, output_path, summary=None, note=""):
    # DFT properties by size: the viewer shows one MACE minimum per size and
    # MACE has no electronic-structure head, so these come from the chain.
    summary_by_n = {}
    for row in (summary or []):
        try:
            summary_by_n[int(row.get("n"))] = row
        except (TypeError, ValueError):
            continue
    # Prepare data for JS
    js_structures = []
    for s in structures:
        atoms_list = [{"el": el, "x": x, "y": y, "z": z} for el, x, y, z in s["atoms"]]
        counts = Counter(el for el, _, _, _ in s["atoms"])
        formula = "".join(f"{el}{cnt}" for el, cnt in sorted(counts.items()))
        
        dists = compute_distances(s["atoms"])
        
        info_lines = [
            f"<b>Cluster:</b> {html_lib.escape(formula)}",
            f"<b>Atoms:</b> {s['n_atoms']}",
        ]
        # Show dim only when it is >= 0 (optimized structures may have -1)
        if s["dim"] >= 0:
            info_lines.append(f"<b>Dim (generation):</b> {s['dim']}D")

        if "single" in dists:
            pair_els = [el for el, _, _, _ in s["atoms"]]
            pair = (f"{pair_els[0]}-{pair_els[1]}"
                    if len(pair_els) == 2 else "Atom-atom")
            info_lines.append(f"<b>{html_lib.escape(pair)} distance:</b> "
                              f"{dists['single']:.4f} Å")
        elif "min" in dists:
            info_lines.append(f"<b>Min distance:</b> {dists['min']:.4f} Å")
            info_lines.append(f"<b>Max distance:</b> {dists['max']:.4f} Å")
            
        row = summary_by_n.get(s["n_atoms"], {})
        final_attempted = bool(row.get("final_attempted"))
        final_ok = bool(row.get("final_dft"))
        final_gap_missing = final_ok and row.get("final_gap") is None
        final_mag_missing = final_ok and row.get("final_mag") is None

        if s["energy"] is not None:
            info_lines.append(f"<b>Energy (MACE):</b> {s['energy']:.6f} eV")
        if row.get("final_e_per_atom") is not None:
            info_lines.append(
                f"<b>CP2K single point (same geometry):</b> "
                f"{row['final_e_per_atom']:.4f} eV/atom")
        if final_attempted and not final_ok:
            why = html_lib.escape(str(row.get("final_error") or "did not converge"))
            info_lines.append(
                "<b style='color:#ff9966;'>Final CP2K DFT on this BFGS "
                f"minimum failed:</b> {why}. Results below are taken from the "
                "DFT frame of the chain BEFORE MACE training (another geometry "
                "of this size).")
        elif final_gap_missing or final_mag_missing:
            why = []
            if final_gap_missing:
                why.append("gap: " + str(row.get("final_gap_error")
                                         or "not available"))
            if final_mag_missing:
                why.append("magnetic moment: not available")
            info_lines.append(
                "<b style='color:#ff9966;'>Final CP2K on this minimum is "
                f"incomplete:</b> {html_lib.escape('; '.join(why))}. The missing "
                "values are taken from the DFT frame of the chain BEFORE MACE "
                "training.")

        if s["be_per_atom"] is not None:
            info_lines.append(f"<b>Binding energy:</b> {s['be_per_atom']:.4f} eV/atom")

        if s["gap"] is not None:
            info_lines.append(f"<b>HOMO-LUMO gap:</b> {s['gap']:.4f} eV")
        elif row.get("final_gap") is not None:
            spin = ""
            ga = row.get("final_gap_alpha")
            gb = row.get("final_gap_beta")
            if ga is not None and gb is not None and abs(ga - gb) > 1e-3:
                spin = f" (α {ga:.3f}, β {gb:.3f})"
            info_lines.append(
                f"<b>HOMO-LUMO gap (CP2K on this minimum):</b> "
                f"{row['final_gap']:.4f} eV{spin}")
        else:
            dft_gap = row.get("dft_best_gap")
            if dft_gap is not None:
                spin = ""
                ga = row.get("dft_best_gap_alpha")
                gb = row.get("dft_best_gap_beta")
                if ga is not None and gb is not None and abs(ga - gb) > 1e-3:
                    spin = f" (α {ga:.3f}, β {gb:.3f})"
                info_lines.append(
                    f"<b>HOMO-LUMO gap (DFT before MACE, best frame of this "
                    f"size):</b> {dft_gap:.4f} eV{spin}")
            else:
                info_lines.append(
                    "<b>HOMO-LUMO gap:</b> <span style='color:#888;'>n/a</span>")

        if s["mag"] is not None:
            info_lines.append(f"<b>Magnetic moment:</b> {s['mag']:.4f} μB")
        elif row.get("final_mag") is not None:
            extra = ""
            if row.get("final_s2") is not None:
                extra = f" (S²={row['final_s2']:.3f})"
            info_lines.append(
                f"<b>Magnetic moment (CP2K on this minimum):</b> "
                f"{row['final_mag']:.4f} μB{extra}")
        else:
            dft_mag = row.get("dft_best_mag")
            if dft_mag is not None:
                info_lines.append(
                    f"<b>Magnetic moment (DFT before MACE, best frame of this "
                    f"size):</b> {dft_mag:.4f} μB")
            else:
                info_lines.append(
                    "<b>Magnetic moment:</b> <span style='color:#888;'>n/a</span>")

        for issue in (row.get("geometry_issues") or []):
            info_lines.append(
                "<b style='color:#ff9966;'>Geometry warning:</b> "
                + html_lib.escape(str(issue)))
        a = row.get("analysis") or {}
        if a.get("n_atoms"):
            env = a.get("environments") or {}
            cna = a.get("cna_by_class") or {}
            div = a.get("diversity") or {}
            iso = a.get("isomer_energy") or {}
            info_lines.append(
                f"<b>Coordination:</b> mean {float(a.get('coordination_mean') or 0):.2f} "
                f"({int(a.get('coordination_min') or 0)}-{int(a.get('coordination_max') or 0)}), "
                f"bonds {int(a.get('bonds') or 0)}")
            info_lines.append(
                f"<b>Surface fraction:</b> "
                f"{100.0 * float(a.get('surface_fraction') or 0):.1f}% "
                f"(CN &lt; {int(a.get('coord_bulk_reference') or 0)})")
            info_lines.append(
                "<b>Local environments (atoms):</b> "
                + " ".join(f"{k} {int(env.get(k, 0))}"
                           for k in ("ico", "fcc", "hcp", "other")))
            info_lines.append(
                "<b>Common-neighbor bonds:</b> "
                + " ".join(f"{k} {int(cna.get(k, 0))}"
                           for k in ("fcc", "hcp", "ico", "other")))
            info_lines.append(
                f"<b>Centrosymmetry (norm):</b> "
                f"{float(a.get('centrosymmetry_norm') or 0):.4f} "
                f"(CSP {float(a.get('centrosymmetry_ang2') or 0):.3f} Å²)")
            shape = "2D" if a.get("flat_2d") else "3D"
            info_lines.append(
                f"<b>Shape:</b> {shape}, connected: "
                f"{'yes' if a.get('connected', True) else 'no'}")
            if div.get("nearest_chain_ang") is not None:
                info_lines.append(
                    f"<b>Nearest chain fingerprint:</b> "
                    f"{float(div['nearest_chain_ang']):.3f} Å"
                    + (" (same structure)" if div.get("same_as_chain")
                       else " (novel)"))
            if div.get("nearest_reference_ang") is not None:
                info_lines.append(
                    f"<b>Nearest reference fingerprint:</b> "
                    f"{float(div['nearest_reference_ang']):.3f} Å"
                    + (" (same structure)" if div.get("same_as_reference")
                       else " (novel)"))
            if iso.get("count"):
                info_lines.append(
                    f"<b>Distinct isomers:</b> {int(iso['count'])}, "
                    f"ΔE range {_num(iso.get('energy_range'), 3)} eV")

        js_structures.append({
            "atoms": atoms_list,
            "formula": formula,
            "info_html": "<br>".join(info_lines)
        })

    # Safe inside <script>: escape only the script-closing and comment
    # delimiters (not every "</" in info_html), so "</script>" in a model
    # note or an atom label cannot end the script element.
    structures_json = json.dumps(js_structures)
    structures_json = re.sub(
        r"</script",
        lambda m: m.group(0)[:1] + "\\/" + m.group(0)[2:],
        structures_json, flags=re.IGNORECASE)
    structures_json = structures_json.replace("<!--", "\\u003c!--")
    summary_html = (_summary_block(summary or [], note)
                    + _analysis_block(summary or []))

    html = f"""<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <title>3D Cluster Viewer</title>
    <style>
        body {{ margin: 0; overflow: hidden; background-color: {BACKGROUND_COLOR}; font-family: Arial, sans-serif; display: flex; flex-direction: column; height: 100vh; }}
        
        /* Top gallery panel */
        #gallery-container {{
            height: 140px;
            background-color: {GALLERY_BG};
            display: flex;
            align-items: center;
            border-bottom: 2px solid #445566;
            position: relative;
            flex-shrink: 0;
        }}
        #gallery {{
            display: flex;
            overflow-x: auto;
            scroll-behavior: smooth;
            gap: 10px;
            padding: 10px;
            flex-grow: 1;
            scrollbar-width: none; 
        }}
        #gallery::-webkit-scrollbar {{ display: none; }}
        
        .thumb {{
            width: 100px; height: 100px;
            background: #111;
            border: 2px solid #445566;
            border-radius: 8px;
            cursor: pointer;
            flex-shrink: 0;
            position: relative;
            transition: border-color 0.2s;
            display: flex; justify-content: center; align-items: center;
        }}
        .thumb:hover {{ border-color: #88aaff; }}
        .thumb.active {{ border-color: #ffaa00; background: #222; }}
        .thumb-label {{
            position: absolute; bottom: 4px; left: 0; width: 100%;
            text-align: center; color: #aaa; font-size: 11px; font-weight: bold;
            pointer-events: none;
        }}
        
        /* Scroll buttons */
        .scroll-btn {{
            width: 40px; height: 100%;
            background: rgba(0,0,0,0.5);
            color: #fff; border: none; font-size: 24px; cursor: pointer;
            display: flex; justify-content: center; align-items: center;
            z-index: 10; flex-shrink: 0;
        }}
        .scroll-btn:hover {{ background: rgba(0,0,0,0.8); }}

        /* Main 3D view */
        #main-view {{
            flex-grow: 1;
            min-height: 0;
            position: relative;
            overflow: hidden;
        }}
        canvas {{ display: block; }}

        /* Info panel: readable and selectable text, not a pass-through overlay.
           pointer-events: auto lets the reader highlight values with the mouse
           (with pass-through events every click reached the canvas and text
           selection was impossible). */
        #panel {{
            position: absolute; top: 20px; right: 20px; width: 320px;
            max-height: calc(100% - 40px); overflow: auto;
            color: #ddd; font-size: 13px; background: rgba(0,0,0,0.7);
            padding: 15px; border-radius: 8px; line-height: 1.7;
            pointer-events: auto; user-select: text;
            -webkit-user-select: text; cursor: text;
            border: 1px solid #445566;
        }}
        #panel h3 {{ margin: 0 0 10px 0; color: #fff; font-size: 16px; border-bottom: 1px solid #555; padding-bottom: 6px; }}
        #panel .hint {{ color: #9ab; font-size: 12px; margin-top: 15px; border-top: 1px solid #333; padding-top: 10px; }}
        
        /* Reset button */
        #btn-reset {{
            position: absolute; bottom: 20px; left: 20px; z-index: 10;
            padding: 10px 16px; border-radius: 6px; background: rgba(30,40,60,0.9);
            color: #ddd; font-size: 14px; cursor: pointer; border: 1px solid #445566;
        }}
        #btn-reset:hover {{ background: rgba(60,80,110,0.95); color: #fff; }}
            /* Report: minima by size, E/n and Δ²E */
        #summary {{
            flex-shrink: 0; max-height: 34vh; overflow: auto;
            background: {GALLERY_BG}; border-bottom: 2px solid #445566;
            padding: 8px 12px; color: #ccd; font-size: 13px;
        }}
        #summary:empty {{ display: none; }}
        #summary h3 {{ margin: 0 0 6px; color: #ffcc66; font-size: 15px; }}
        #summary .note {{ color: #99a; font-size: 12px; margin-bottom: 6px; }}
        #summary table {{ border-collapse: collapse; width: 100%; }}
        #summary th, #summary td {{
            padding: 2px 6px; text-align: right; border-bottom: 1px solid #334;
            white-space: nowrap;
        }}
        #summary th {{ color: #9ab; font-weight: 600; }}
        #summary td.l, #summary th.l {{ text-align: left; }}
        #summary .flag-x {{ color: #ff9966; font-size: 11px; }}
        #summary .charts {{ display: flex; gap: 18px; margin-top: 8px; flex-wrap: wrap; }}
        #summary .charts > div {{ background: #1c1c2c; padding: 4px; border-radius: 6px; }}
        #summary .cap {{ color: #9ab; font-size: 12px; margin-bottom: 2px; }}
</style>
</head>
<body>
    <div id="summary">{summary_html}</div>

    <!-- Top gallery panel -->
    <div id="gallery-container">
        <button class="scroll-btn" id="scroll-left">&#10094;</button>
        <div id="gallery"></div>
        <button class="scroll-btn" id="scroll-right">&#10095;</button>
    </div>

    <!-- Main view -->
    <div id="main-view">
        <div id="panel">
            <h3>Info</h3>
            <div id="info-content">Select a structure</div>
            <div class="hint">
                <b>Controls:</b><br>
                LMB - rotate<br>
                Wheel - zoom<br>
                Double click - reset
            </div>
        </div>
        <button id="btn-reset">Reset camera</button>
    </div>

    <script type="importmap">
    {{ "imports": {{ "three": "https://unpkg.com/three@0.160.0/build/three.module.js" }} }}
    </script>
    <script type="module">
        import * as THREE from 'three';

        const structuresData = {structures_json};
        const ATOM_RADIUS = {ATOM_RADIUS};
        const ATOM_COLOR = '{ATOM_COLOR}';
        const BG_COLOR = '{BACKGROUND_COLOR}';

        // ==========================================
        // 1. Scene setup (main view)
        // ==========================================
        const scene = new THREE.Scene();
        scene.background = new THREE.Color(BG_COLOR);
        
        const container = document.getElementById('main-view');
        const camera = new THREE.PerspectiveCamera(45, container.clientWidth / container.clientHeight, 0.1, 2000);
        const renderer = new THREE.WebGLRenderer({{ antialias: true }});
        renderer.setSize(container.clientWidth, container.clientHeight);
        renderer.shadowMap.enabled = true;
        renderer.shadowMap.type = THREE.PCFSoftShadowMap;
        container.appendChild(renderer.domElement);

        scene.add(new THREE.AmbientLight(0xffffff, 0.6));
        const dirLight = new THREE.DirectionalLight(0xffffff, 1.2);
        dirLight.position.set(5, 10, 7);
        dirLight.castShadow = true;
        scene.add(dirLight);

        const moleculeGroup = new THREE.Group();
        moleculeGroup.rotation.order = 'YXZ'; 
        scene.add(moleculeGroup);

        const sphereGeo = new THREE.SphereGeometry(ATOM_RADIUS, 48, 48);
        const sphereMat = new THREE.MeshStandardMaterial({{ color: ATOM_COLOR, roughness: 0.4, metalness: 0.4 }});

        const DEFAULT_DISTANCE = 15;
        let zoomDistance = DEFAULT_DISTANCE;

        function updateCamera() {{
            const dir = new THREE.Vector3(0, 0.3, 1).normalize();
            camera.position.copy(dir.multiplyScalar(zoomDistance));
            camera.lookAt(0, 0, 0);
        }}
        updateCamera();

        // Clear the group and load a new molecule
        function loadStructure(index) {{
            while(moleculeGroup.children.length > 0) {{ 
                moleculeGroup.remove(moleculeGroup.children[0]); 
            }}
            
            const data = structuresData[index];
            const atoms = data.atoms;
            
            let cx = 0, cy = 0, cz = 0;
            atoms.forEach(a => {{ cx += a.x; cy += a.y; cz += a.z; }});
            cx /= atoms.length; cy /= atoms.length; cz /= atoms.length;

            atoms.forEach(atom => {{
                const sphere = new THREE.Mesh(sphereGeo, sphereMat.clone());
                sphere.position.set(atom.x - cx, atom.y - cy, atom.z - cz);
                sphere.castShadow = true;
                sphere.receiveShadow = true;
                moleculeGroup.add(sphere);
            }});

            document.getElementById('info-content').innerHTML = data.info_html;

            moleculeGroup.rotation.set(0, 0, 0);
            zoomDistance = DEFAULT_DISTANCE;
            updateCamera();

            document.querySelectorAll('.thumb').forEach(t => t.classList.remove('active'));
            document.querySelector(`.thumb[data-index="${{index}}"]`).classList.add('active');
        }}

        // Mouse controls
        const dom = renderer.domElement;
        let isDragging = false, lastX = 0, lastY = 0;
        dom.addEventListener('pointerdown', (e) => {{
            if (e.button === 0) {{ isDragging = true; lastX = e.clientX; lastY = e.clientY; dom.setPointerCapture(e.pointerId); }}
        }});
        dom.addEventListener('pointerup', (e) => {{
            if (e.button === 0) {{ isDragging = false; dom.releasePointerCapture(e.pointerId); }}
        }});
        dom.addEventListener('pointermove', (e) => {{
            if (!isDragging) return;
            const dx = e.clientX - lastX, dy = e.clientY - lastY;
            lastX = e.clientX; lastY = e.clientY;
            moleculeGroup.rotation.y += dx * 0.01;
            moleculeGroup.rotation.x += dy * 0.01;
        }});
        dom.addEventListener('wheel', (e) => {{
            e.preventDefault();
            zoomDistance *= (1 + e.deltaY * 0.001);
            zoomDistance = Math.max(5, Math.min(50, zoomDistance));
            updateCamera();
        }}, {{ passive: false }});
        dom.addEventListener('contextmenu', (e) => e.preventDefault());

        const resetAction = () => {{ 
            moleculeGroup.rotation.set(0, 0, 0); 
            zoomDistance = DEFAULT_DISTANCE; 
            updateCamera(); 
        }};
        dom.addEventListener('dblclick', resetAction);
        document.getElementById('btn-reset').onclick = resetAction;

        function animate() {{ 
            requestAnimationFrame(animate); 
            renderer.render(scene, camera); 
        }}
        animate();

        window.addEventListener('resize', () => {{
            const w = container.clientWidth;
            const h = container.clientHeight;
            camera.aspect = w / h;
            camera.updateProjectionMatrix();
            renderer.setSize(w, h);
        }});

        // ==========================================
        // 2. Thumbnails setup (gallery)
        // ==========================================
        const galleryDiv = document.getElementById('gallery');
        structuresData.forEach((data, index) => {{
            const thumb = document.createElement('div');
            thumb.className = 'thumb';
            thumb.dataset.index = index;
            
            const canvas2d = document.createElement('canvas');
            canvas2d.width = 100;
            canvas2d.height = 100;
            const ctx = canvas2d.getContext('2d');
            
            let cx = 0, cy = 0, cz = 0;
            data.atoms.forEach(a => {{ cx += a.x; cy += a.y; cz += a.z; }});
            cx /= data.atoms.length; cy /= data.atoms.length; cz /= data.atoms.length;
            
            let maxD = 0;
            data.atoms.forEach(a => {{
                const d = Math.sqrt((a.x-cx)**2 + (a.y-cy)**2 + (a.z-cz)**2);
                if (d > maxD) maxD = d;
            }});
            const scale = 40 / (maxD || 1);

            const sortedAtoms = [...data.atoms].sort((a, b) => a.z - b.z);
            sortedAtoms.forEach(a => {{
                const x = 50 + (a.x - cx) * scale;
                const y = 50 - (a.y - cy) * scale;
                const r = Math.max(3, ATOM_RADIUS * scale * 0.8);

                ctx.beginPath();
                ctx.arc(x, y, r, 0, Math.PI * 2);
                ctx.fillStyle = ATOM_COLOR;
                ctx.fill();
                ctx.strokeStyle = '#000';
                ctx.lineWidth = 1;
                ctx.stroke();
            }});
            
            thumb.appendChild(canvas2d);
            
            const label = document.createElement('div');
            label.className = 'thumb-label';
            label.innerText = data.formula;
            thumb.appendChild(label);

            thumb.onclick = () => loadStructure(index);
            galleryDiv.appendChild(thumb);
        }});

        document.getElementById('scroll-left').onclick = () => {{
            galleryDiv.scrollLeft -= 200;
        }};
        document.getElementById('scroll-right').onclick = () => {{
            galleryDiv.scrollLeft += 200;
        }};

        if (structuresData.length > 0) {{
            loadStructure(0);
        }}
    </script>
</body>
</html>
"""
    parent_dir = os.path.dirname(output_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    parent_dir = os.path.dirname(os.path.abspath(output_path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    tmp = f"{output_path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(html)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    os.replace(tmp, output_path)
    print(f"HTML saved: {output_path}")

# ---------- PUBLIC FUNCTION FOR IMPORT ----------
def structure_to_html(xyz_path: str, output_html: str = None,
                      summary=None, note: str = "") -> str:
    """Render the gallery; `summary` adds the per-size report table above it."""
    if output_html is None:
        base, _ = os.path.splitext(xyz_path)
        output_html = f"{base}.html"

    structures = read_all_structures(xyz_path)
    if not structures:
        raise ValueError(f"No structures found in {xyz_path}")

    generate_html(structures, output_html, summary=summary, note=note)
    return output_html

# ---------- STANDALONE SCRIPT ENTRY POINT ----------
if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python xyz_to_html.py input.xyz [output.html]")
        sys.exit(1)
    output_path = sys.argv[2] if len(sys.argv) > 2 else None
    structure_to_html(sys.argv[1], output_path)