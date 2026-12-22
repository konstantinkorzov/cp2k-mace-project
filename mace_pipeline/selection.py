"""Dataset filtering and search planning: pure logic, no MACE/ASE import.

Kept apart from run_mace.py so the rules can be tested without torch:

  * which frames go to training - one spin state for the whole model, or one
    per cluster size when the ground state follows the electron parity;
  * which sizes the minimum search covers - the dataset itself plus a marked
    extrapolation band above it;
  * how many DIFFERENT minima a set of relaxed structures contains (energy
    within a tolerance and the same distance fingerprint = one minimum).
"""

DEFAULT_EXTRA_SIZES = 0
DEFAULT_MAX_N = 12

# Relaxed-cluster sanity limits, as a multiple of the pair's covalent-radii
# sum. The chain generator DRAWS bonds in consensus.BOND_RANGE (0.85, 2.0),
# but a relaxed physical minimum can sit slightly below 0.85 (Cu2 is 2.23 A
# = 0.845 of 2.64 A) and non-bonded atoms of a tetrahedron are further than
# 2.0 (diagonal 4.1 A). So the health check uses its own, wider limits:
# below 0.8*(ri+rj) is a collapsed short contact (the trained Cu7 model gave
# 1.90 A = 0.72 with a huge overbinding), above 1.5*(ri+rj) the pair is not a
# chemical bond (a disconnected set of atoms is not a cluster).
BOND_MIN_FACTOR = 0.8
BOND_MAX_FACTOR = 1.5


def _majority(counts: dict) -> int | None:
    """The most common value; a tie goes to the lower one (stable)."""
    if not counts:
        return None
    if len(counts) == 1:
        return next(iter(counts))
    return max(counts, key=lambda k: (counts[k], -k))


def _counts(frames: list[dict]) -> dict:
    """Multiplicity -> how many frames carry it (frames without it are skipped)."""
    out: dict[int, int] = {}
    for fr in frames:
        mult = fr.get("multiplicity")
        if mult is None:
            continue
        out[int(mult)] = out.get(int(mult), 0) + 1
    return out


def select_frames(frames: list[dict], multiplicity="auto", log=print) -> list[dict]:
    """Frames for training, filtered by spin state.

    "auto" keeps the most common multiplicity across the WHOLE set: one spin
    surface per model. That is right for one size and wrong for clusters whose
    ground state follows the electron parity - there it throws away whole
    sizes (Cu2/Cu4 singlet, Cu3/Cu5 doublet: "auto" kept only 3 and 5).

    "per_size" (the default in mace_pipeline/config.json) picks the most common
    multiplicity of EVERY size, so each size keeps its own physical ground
    state and the model sees 2..5 instead of 3..5. Frames without a
    multiplicity are kept (old data, nothing to decide on).

    An explicit number keeps only that spin state (a spin-specific model).
    """
    if multiplicity in (None, "auto", "Auto"):
        chosen = _majority(_counts(frames))
        if chosen is None:
            out = list(frames)
        else:
            out = [fr for fr in frames if fr.get("multiplicity") is not None
                   and int(fr["multiplicity"]) == chosen]
            dropped = len(frames) - len(out)
            if dropped:
                log(f"  ! multiplicity {_counts(frames)} -> using {chosen}, "
                    f"excluded {dropped} frames; use --multiplicity per_size "
                    f"to keep every size's ground state")
        log(f"  dataset frames: {len(out)} / {len(frames)} "
            f"(multiplicity={chosen if chosen is not None else 'any'})")
        return out
    if str(multiplicity).lower() in ("per_size", "per-size", "auto_per_size"):
        return _per_size(frames, log)
    chosen = int(multiplicity)
    out = [fr for fr in frames
           if fr.get("multiplicity") is not None
           and int(fr["multiplicity"]) == chosen]
    log(f"  dataset frames: {len(out)} / {len(frames)} (multiplicity={chosen})")
    return out


def _per_size(frames: list[dict], log=print) -> list[dict]:
    """Keep each size's own majority multiplicity (see select_frames)."""
    by_n: dict[int, list[dict]] = {}
    for fr in frames:
        by_n.setdefault(len(fr["geometry"]), []).append(fr)
    out: list[dict] = []
    for n in sorted(by_n):
        group = by_n[n]
        counts = _counts(group)
        chosen = _majority(counts)
        keep = [fr for fr in group
                if chosen is None or fr.get("multiplicity") is None
                or int(fr["multiplicity"]) == chosen]
        dropped = len(group) - len(keep)
        log(f"  n={n}: multiplicity {chosen if chosen is not None else 'any'} "
            f"{counts or ''} - {len(keep)} frames"
            + (f", excluded {dropped}" if dropped else ""))
        out.extend(keep)
    log(f"  dataset frames: {len(out)} / {len(frames)} (multiplicity=per_size)")
    return out


def search_sizes(frames: list[dict], search: dict | None = None,
                 log=print) -> list[int]:
    """Cluster sizes the minimum search covers.

    The dataset sizes come first, plus `extra_sizes` above the largest one
    (default 0: no extrapolation). MACE extrapolates badly outside the
    training sizes - a naive bond-graph start relaxes into a lower-energy
    collection of separate atoms - so sizes above the data are off unless the
    operator explicitly asks for them. A number or a list in `search.n_atoms`
    overrides the plan; `max_n` caps it so a typo in the config cannot ask for
    a 200-atom BFGS on a laptop.
    """
    search = search or {}
    data = sorted({len(fr["geometry"]) for fr in frames
                   if fr.get("geometry")})
    explicit = search.get("n_atoms", "auto")
    if isinstance(explicit, int):
        sizes = [int(explicit)]
    elif isinstance(explicit, (list, tuple)):
        sizes = sorted({int(x) for x in explicit if int(x) > 0})
    else:
        if not data:
            return []
        extra = max(0, int(search.get("extra_sizes", DEFAULT_EXTRA_SIZES)))
        cap = max(1, int(search.get("max_n", DEFAULT_MAX_N) or DEFAULT_MAX_N))
        lo = min(data)
        hi = min(data[-1] + extra, max(data[-1], cap))
        sizes = [n for n in range(lo, hi + 1) if n >= 2]
    if not sizes:
        return []
    top = data[-1] if data else 0
    extra_sizes = [n for n in sizes if n > top]
    if extra_sizes:
        log(f"  sizes: {sizes[0]}..{sizes[-1]} (dataset {data[0]}..{top}; "
            f"extrapolation: {extra_sizes})")
    else:
        log(f"  sizes: {sizes}")
    return sizes


def geometry_fingerprint(coords, grid: float = 0.05) -> str:
    """Rotation/translation invariant shape: sorted pairwise distances.

    Two relaxed structures of one minimum differ only by the frame and tiny
    numerical noise; a different isomer has another distance pattern even when
    its energy is close.
    """
    pts = [(float(x), float(y), float(z)) for x, y, z in coords]
    dists = []
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            d = ((pts[i][0] - pts[j][0]) ** 2
                 + (pts[i][1] - pts[j][1]) ** 2
                 + (pts[i][2] - pts[j][2]) ** 2) ** 0.5
            dists.append(round(d / grid) * grid)
    return ",".join(f"{d:.2f}" for d in sorted(dists))


def _radius(symbol: str, radii: dict | None) -> float | None:
    """Covalent radius of an element, None when it is not in the catalogue."""
    table = radii
    if table is None:
        try:
            from dftnet.core.elements import COVALENT_RADIUS
            table = COVALENT_RADIUS
        except Exception:  # noqa: BLE001 - the check is advisory only
            return None
    return table.get(str(symbol))


def cluster_health(coords, species=None, radii: dict | None = None) -> dict:
    """Physical sanity of a relaxed cluster: fragmentation and short contacts.

    The bond graph uses a chemical-bond window: a pair is bonded when
    0.8*(ri+rj) <= d <= 1.5*(ri+rj) (0.8 rejects a collapsed short contact,
    Cu2 at 2.23 A = 0.845 of the radii sum stays valid; 1.5 rejects separate
    atoms of a dissociated minimum). Every atom needs at least one bonded
    partner (a single connected component) and no pair may be closer than
    0.8*(ri+rj). A fragmented geometry is what MACE gives above the trained
    sizes (separate atoms); an over-short bond is a model collapse into a
    region the DFT frames never visited. Returns
    {sane, fragmented, too_close, min_dist, min_pair_factor, bonds}.
    """
    pts = [(float(x), float(y), float(z)) for x, y, z in coords]
    n = len(pts)
    if species is None or len(species) != n:
        species = ["Cu"] * n
    radii_list = [_radius(sym, radii) for sym in species]
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i, j):
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    bonds = 0
    too_close = False
    min_dist = float("inf")
    min_factor = float("inf")
    for i in range(n):
        for j in range(i + 1, n):
            d = ((pts[i][0] - pts[j][0]) ** 2
                 + (pts[i][1] - pts[j][1]) ** 2
                 + (pts[i][2] - pts[j][2]) ** 2) ** 0.5
            min_dist = min(min_dist, d)
            ri, rj = radii_list[i], radii_list[j]
            if ri is None or rj is None or ri + rj <= 0:
                continue
            factor = d / (ri + rj)
            min_factor = min(min_factor, factor)
            if factor < BOND_MIN_FACTOR:
                too_close = True
            elif factor <= BOND_MAX_FACTOR:
                bonds += 1
                union(i, j)
    components = len({find(i) for i in range(n)}) if n else 0
    fragmented = components > 1
    return {
        "sane": not fragmented and not too_close,
        "fragmented": fragmented,
        "too_close": too_close,
        "components": components,
        "bonds": bonds,
        "min_dist": None if min_dist == float("inf") else min_dist,
        "min_pair_factor": (None if min_factor == float("inf")
                            else min_factor),
    }


def distinct_minima(items, energy_tol: float = 0.005) -> list[tuple[float, str]]:
    """Distinct minima among relaxed structures: [(energy, fingerprint)].

    `items` is [(energy_ev, coords)]. Two structures are one minimum when the
    energies agree within `energy_tol` AND the shape fingerprint matches; the
    result is sorted by energy, so the second entry gives the gap to the next
    isomer (None when only one minimum was found).
    """
    minima: list[tuple[float, str]] = []
    for energy, coords in sorted(items, key=lambda x: float(x[0])):
        energy = float(energy)
        fp = geometry_fingerprint(coords)
        for ref_energy, ref_fp in minima:
            if abs(energy - ref_energy) <= energy_tol and fp == ref_fp:
                break
        else:
            minima.append((energy, fp))
    return minima
