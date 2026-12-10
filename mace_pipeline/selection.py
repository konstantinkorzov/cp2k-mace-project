"""Dataset filtering and search planning: pure logic, no MACE/ASE import.

Kept apart from run_mace.py so the rules can be tested without torch:

  * which frames go to training - one spin state for the whole model, or one
    per cluster size when the ground state follows the electron parity;
  * which sizes the minimum search covers - the dataset itself plus a marked
    extrapolation band above it;
  * how many DIFFERENT minima a set of relaxed structures contains (energy
    within a tolerance and the same distance fingerprint = one minimum).
"""

DEFAULT_EXTRA_SIZES = 3
DEFAULT_MAX_N = 12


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
    (default 3): the model extrapolates there and the report says so. A
    number or a list in `search.n_atoms` overrides the plan; `max_n` caps it so
    a typo in the config cannot ask for a 200-atom BFGS on a laptop.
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
