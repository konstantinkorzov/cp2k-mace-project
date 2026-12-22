#!/usr/bin/env python3
"""Structure and diversity analysis for the MACE report (diagnostic only).

Nothing here constrains the search or generates structures: it describes the
structures that were already found, for ANY composition:
  * coordination numbers, bond count, connected components, 2D/3D PCA thickness;
  * surface/under-coordinated fraction (CN < 12 for metallic systems, otherwise
    CN < the maximum coordination observed in the structure);
  * common-neighbor analysis (Honeycutt-Andersen signatures) and local
    environment labels ico / fcc / hcp / other; labels appear only when the
    actual local topology matches the signature - no symmetry is imposed;
  * centrosymmetry (local inversion residual, normalized by the mean bond
    length squared);
  * novelty/diversity distances to the chain and a reference set using the
    consensus fingerprint (per element-pair sorted distances, NOVELTY_DELTA_ANG).

Pure functions (numpy + stdlib; dftnet imports are lazy).
"""

import math
from collections import Counter

import numpy as np

DEFAULT_BOND_FACTOR = 1.25


def _radii(species) -> list[float]:
    try:
        from dftnet.core.elements import COVALENT_RADIUS
    except Exception:  # noqa: BLE001
        COVALENT_RADIUS = {}
    out = []
    for sym in species:
        r = COVALENT_RADIUS.get(str(sym))
        out.append(float(r) if r else 1.0)
    return out


def build_bond_graph(coords, species, factor: float = DEFAULT_BOND_FACTOR):
    """Adjacency of bonded pairs (d <= factor*(r_i + r_j)) and distances."""
    pts = np.asarray(coords, dtype=float)
    n = len(pts)
    radii = _radii(species)
    adj = [set() for _ in range(n)]
    edges = []
    for i in range(n):
        for j in range(i + 1, n):
            d = float(np.linalg.norm(pts[i] - pts[j]))
            if d <= factor * (radii[i] + radii[j]) and d > 1e-8:
                adj[i].add(j)
                adj[j].add(i)
                edges.append((i, j, d))
    return adj, edges


def _components(adj) -> int:
    n = len(adj)
    seen = [False] * n
    comp = 0
    for i in range(n):
        if seen[i]:
            continue
        comp += 1
        stack = [i]
        seen[i] = True
        while stack:
            u = stack.pop()
            for v in adj[u]:
                if not seen[v]:
                    seen[v] = True
                    stack.append(v)
    return comp


def _longest_chain(common: set, adj) -> int:
    """Longest simple path (in bonds) in the subgraph of common neighbors."""
    if not common:
        return 0
    sub = {u: [v for v in common if v in adj[u]] for u in common}
    best = [0]

    def dfs(u, seen):
        if len(seen) - 1 > best[0]:
            best[0] = len(seen) - 1
        for v in sub[u]:
            if v not in seen:
                seen.add(v)
                dfs(v, seen)
                seen.remove(v)

    for u in common:
        dfs(u, {u})
    return best[0]


def cna_bonds(adj):
    """Honeycutt-Andersen common-neighbor signature per bond."""
    hist: Counter = Counter()
    sig_of_pair: dict = {}
    n = len(adj)
    for i in range(n):
        for j in adj[i]:
            if j <= i:
                continue
            common = (adj[i] & adj[j]) - {i, j}
            nb = 0
            common_list = list(common)
            for a in range(len(common_list)):
                for b in range(a + 1, len(common_list)):
                    if common_list[b] in adj[common_list[a]]:
                        nb += 1
            chain = _longest_chain(common, adj)
            sig = f"{len(common)},{nb},{chain}"
            sig_of_pair[(i, j)] = sig
            hist[sig] += 1
    return hist, sig_of_pair


def classify_cna_signature(signature: str) -> str:
    """Topological label of one CNA signature: fcc / hcp / ico / other.

    Standard signatures: fcc = 4,2,1; hcp = 4,2,2; icosahedral = 5,5,5.
    Anything else (surface, distorted, small clusters) stays 'other'.
    """
    parts = str(signature).split(",")
    if len(parts) != 3:
        return "other"
    try:
        nc, nb, chain = (int(x) for x in parts)
    except ValueError:
        return "other"
    if nc == 4 and nb == 2 and chain <= 1:
        return "fcc"
    if nc == 4 and nb == 2 and chain >= 2:
        return "hcp"
    if nc == 5 and nb >= 4 and chain >= 3:
        return "ico"
    return "other"


def _environments(adj, sig_of_pair: dict) -> dict:
    """Per-atom local environment from the majority of its bond signatures."""
    counts = {"ico": 0, "fcc": 0, "hcp": 0, "other": 0}
    per_atom = []
    for i in range(len(adj)):
        kinds = Counter()
        for j in adj[i]:
            key = (min(i, j), max(i, j))
            kinds[classify_cna_signature(sig_of_pair.get(key, ""))] += 1
        cn = len(adj[i])
        if cn == 0:
            env = "other"
        else:
            env, num = kinds.most_common(1)[0]
            # A real label needs a clear majority of the coordination shell.
            if env == "other" or num * 2 < cn:
                env = "other"
        counts[env] += 1
        per_atom.append(env)
    return counts, per_atom


def centrosymmetry(coords, adj) -> dict:
    """Local inversion residual: pair nearest-neighbour vectors oppositely.

    For each atom, greedily pair its neighbour vectors by the smallest
    |v_i + v_j|^2; the mean over atoms is `csp_ang2` (A^2), and the mean
    normalized by the squared mean bond length is `csp_norm`.
    """
    pts = np.asarray(coords, dtype=float)
    values = []
    norms = []
    for i in range(len(pts)):
        vecs = [pts[j] - pts[i] for j in adj[i]]
        if len(vecs) < 2:
            values.append(0.0)
            norms.append(0.0)
            continue
        mean_d2 = float(np.mean([float(np.dot(v, v)) for v in vecs]))
        if mean_d2 <= 0:
            values.append(0.0)
            norms.append(0.0)
            continue
        left = list(range(len(vecs)))
        total = 0.0
        pairs = 0
        while len(left) >= 2:
            best = None
            for a in range(len(left)):
                for b in range(a + 1, len(left)):
                    va, vb = vecs[left[a]], vecs[left[b]]
                    s = va + vb
                    val = float(np.dot(s, s))
                    if best is None or val < best[0]:
                        best = (val, left[a], left[b])
            val, a, b = best
            total += val
            pairs += 1
            left = [x for x in left if x not in (a, b)]
        csp = total / max(1, pairs)
        values.append(csp)
        norms.append(csp / mean_d2)
    return {
        "csp_ang2": float(np.mean(values)) if values else 0.0,
        "csp_norm": float(np.mean(norms)) if norms else 0.0,
        "csp_atoms_ang2": [float(v) for v in values],
    }


def analyze_structure(coords, species, factor: float = DEFAULT_BOND_FACTOR) -> dict:
    """Full descriptive analysis of one structure (any composition)."""
    pts = np.asarray(coords, dtype=float)
    n = len(pts)
    species = [str(s) for s in species]
    adj, edges = build_bond_graph(pts, species, factor)
    coord = [len(a) for a in adj]
    hist = Counter(coord)

    # 2D/3D via PCA thickness
    thickness = 0.0
    if n >= 2:
        centered = pts - pts.mean(axis=0)
        cov = centered.T @ centered / max(1, n)
        try:
            eig = np.linalg.eigvalsh(cov)
            thickness = float(2.0 * math.sqrt(max(0.0, eig[0])))
        except Exception:  # noqa: BLE001
            thickness = 0.0
    flat = thickness < 0.3

    try:
        from dftnet.protocol.chemistry import SystemChemistry
        metallic = bool(SystemChemistry(species).metallic)
    except Exception:  # noqa: BLE001
        metallic = len(set(species)) == 1
    if metallic:
        coord_bulk = 12
    else:
        coord_bulk = max(2, max(coord)) if coord else 2
    surface = sum(1 for c in coord if c < coord_bulk)
    surface_fraction = surface / n if n else 0.0

    cna, sig_of_pair = cna_bonds(adj)
    cna_by_class = {"fcc": 0, "hcp": 0, "ico": 0, "other": 0}
    for sig, cnt in cna.items():
        cna_by_class[classify_cna_signature(sig)] += int(cnt)
    env_counts, env_atoms = _environments(adj, sig_of_pair)
    csp = centrosymmetry(pts, adj)
    components = _components(adj)
    return {
        "n_atoms": n,
        "species": species,
        "bonds": len(edges),
        "coordination": coord,
        "coordination_mean": float(np.mean(coord)) if coord else 0.0,
        "coordination_min": min(coord) if coord else 0,
        "coordination_max": max(coord) if coord else 0,
        "coordination_histogram": {str(k): int(v) for k, v in sorted(hist.items())},
        "surface_atoms": int(surface),
        "surface_fraction": float(surface_fraction),
        "coord_bulk_reference": int(coord_bulk),
        "connected": components <= 1,
        "components": int(components),
        "thickness": thickness,
        "flat_2d": bool(flat),
        "cna": {str(k): int(v) for k, v in sorted(cna.items())},
        "cna_by_class": cna_by_class,
        "environments": env_counts,
        "environment_atoms": env_atoms,
        "ico_core_atoms": int(env_counts.get("ico", 0)),
        "fcc_hcp_atoms": int(env_counts.get("fcc", 0) + env_counts.get("hcp", 0)),
        "centrosymmetry_ang2": csp["csp_ang2"],
        "centrosymmetry_norm": csp["csp_norm"],
    }


# ============================================================
# Novelty / diversity via the consensus fingerprint
# ============================================================

def fingerprint_of(coords, species, charge: int = 0,
                   multiplicity: int = 0) -> dict:
    from dftnet.protocol import fingerprint
    return fingerprint.fingerprint_of(coords, species, int(charge),
                                      int(multiplicity))


def fingerprint_distance(a: dict | None, b: dict | None) -> float | None:
    """Max pair-distance difference between two compatible fingerprints (A)."""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return None
    for key in ("n_atoms", "composition", "pairs"):
        if key in ("n_atoms", "composition"):
            if a.get(key) != b.get(key):
                return None
    left = a.get("pairs") or {}
    right = b.get("pairs") or {}
    if set(left) != set(right):
        return None
    worst = 0.0
    for pair, lv in left.items():
        rv = right.get(pair) or []
        if len(lv) != len(rv):
            return None
        for x, y in zip(sorted(lv), sorted(rv)):
            worst = max(worst, abs(float(x) - float(y)))
    return worst


def nearest_distance(fp: dict, known: list[dict]):
    """(minimum fingerprint distance, index) to a list of known fingerprints."""
    best = None
    best_i = None
    for i, other in enumerate(known or []):
        d = fingerprint_distance(fp, other)
        if d is None:
            continue
        if best is None or d < best:
            best = d
            best_i = i
    return best, best_i


def novelty_metrics(fp: dict, chain_fps: list[dict],
                    reference_fps: list[dict] | None = None,
                    delta_ang: float | None = None) -> dict:
    """How far a structure is from the chain and the reference archive."""
    from dftnet.protocol import consensus
    delta = float(consensus.NOVELTY_DELTA_ANG if delta_ang is None else delta_ang)
    d_chain, _ = nearest_distance(fp, chain_fps or [])
    d_ref, _ = nearest_distance(fp, reference_fps or [])
    return {
        "nearest_chain_ang": d_chain,
        "same_as_chain": (d_chain is not None and d_chain <= delta),
        "nearest_reference_ang": d_ref,
        "same_as_reference": (d_ref is not None and d_ref <= delta),
        "novelty_delta_ang": delta,
    }


def isomer_summary(energies) -> dict:
    """Energy range of distinct isomers of one size (eV)."""
    vals = sorted(float(x) for x in (energies or []) if x is not None)
    if not vals:
        return {"count": 0, "energy_min": None, "energy_max": None,
                "energy_range": None}
    return {
        "count": len(vals),
        "energy_min": vals[0],
        "energy_max": vals[-1],
        "energy_range": vals[-1] - vals[0],
    }
