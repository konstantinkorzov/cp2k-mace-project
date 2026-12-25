"""v30.1 master side: issue templates, accept results, keep the pending queue.

A template is an unsigned offer, so issuing one costs nothing and any master
may do it. The rules below are what keeps that free: a size must be open (the
quota counts results AND templates already issued), the drawn structure must
be new in the chain prefix and among the templates in flight, and the base must
be a recent ancestor.

Acceptance is the same in reverse and needs no task record: anyone may carry a
result for a template, so a result is checked against the template it names,
not against a local assignment. Nothing here reads config or the network: the
chain view, the verifier and the profile are passed on every call.
"""

import json
import os
import time

from .. import chain as chain_mod
from ..core import durable, log
from ..core import reasons as rc
from ..protocol import consensus, fingerprint
from ..protocol import geometry as draw
from ..protocol import template as job
from ..protocol.tx import SHA_RE, _is_finite_number

# How often the first open size is offered against the next two: the master
# policy, not consensus. Counts are per mille of a deterministic roll.
SIZE_POLICY_WEIGHTS = (50, 25, 25)

# Master-side split of each size quota between 2D and 3D: percent of the
# slots that go to 2D by atom count. Small and medium clusters are sampled
# evenly; large ones shift to 3D because a flat cluster needs a cell growing
# as sqrt(n) while a 3D one grows as n^(1/3). This is NOT consensus: the chain
# keeps one global quota per n (consensus.size_slots).
DIM2_SHARE_PERCENT = ((6, 50), (8, 40), (10 ** 9, 30))

# A queued result whose block writer keeps failing must not be re-fed to the
# assembler on every offer: after this many attempts (or this long) it is
# dropped with an event, so issue()/pump() stay fast and the cause is visible.
MAX_ASSEMBLY_ATTEMPTS = 5
ASSEMBLY_FAILURE_TTL_SEC = 1800

# element_dir -> (head id, head mtime, block count, fingerprints). One entry per
# chain: a fork or an append replaces it, so the cache cannot grow with the
# history (the old key-per-head kept a full list for every block ever seen).
_PREFIX_CACHE: dict[str, tuple] = {}


def counts_with_reserved(counts: dict | None,
                         reserved: dict | None) -> dict:
    """Size counts plus the slots held by templates already issued.

    The quota counts work that exists AND work that was promised: otherwise a
    master issues N templates at one size while the chain still shows one
    result, and all N results arrive at once.
    """
    out = {int(k): int(v) for k, v in (counts or {}).items() if int(v) > 0}
    for n, held in (reserved or {}).items():
        if int(held) > 0:
            out[int(n)] = out.get(int(n), 0) + int(held)
    return out


def size_quota_open(n_atoms: int, counts: dict | None,
                    formula_size: int = 1) -> bool:
    """Is the size still below its quota (counts already include reservations)?"""
    n = int(n_atoms)
    return int((counts or {}).get(n, 0)) < consensus.size_slots(
        n, max(1, int(formula_size)))


def open_sizes(floor_n: int, counts: dict | None, formula_size: int = 1,
               limit: int = 3) -> list[int]:
    """The first `limit` sizes at or above the floor whose quota is open.

    `floor_n` comes from the chain (`schedule.floor_n_at`): the v17 cadence sets
    the minimum and the quota lifts it when small sizes are exhausted. Only the
    floor, floor + step, floor + 2*step are candidates; a closed size is not
    skipped for a further one, because the floor is the network's decision.
    """
    step = max(1, int(formula_size))
    out: list[int] = []
    for k in range(max(0, int(limit))):
        n = int(floor_n) + k * step
        if n > consensus.V17_MAX_ATOMS:
            break
        if size_quota_open(n, counts, step):
            out.append(n)
    return out


def dim_share_2d(n_atoms: int) -> int:
    """Percent of the size quota the master leaves for 2D at this size."""
    n = int(n_atoms)
    for limit, share in DIM2_SHARE_PERCENT:
        if n <= limit:
            return int(share)
    return int(DIM2_SHARE_PERCENT[-1][1])


def dim_slots(n_atoms: int, dim: int, formula_size: int = 1) -> int:
    """How many slots of `dim` the master wants to issue at this size.

    The consensus quota `size_slots(n, formula)` is split by `dim_share_2d`:
    the 2D share and the 3D remainder always add up to that quota. Master
    policy only; consensus keeps one global quota per `n`.
    """
    total = consensus.size_slots(int(n_atoms), max(1, int(formula_size)))
    if total <= 0:
        return 0
    if int(dim) == 2:
        return max(1, (total * dim_share_2d(n_atoms) + 50) // 100)
    if int(dim) == 3:
        return total - max(1, (total * dim_share_2d(n_atoms) + 50) // 100)
    return 0


def dim_counts_with_reserved(counts: dict | None,
                             reserved: dict | None) -> dict:
    """{(n_atoms, dim): count} plus the slots held by offers in flight."""
    out = {(int(n), int(dim)): int(v)
           for (n, dim), v in (counts or {}).items() if int(v) > 0}
    for key, held in (reserved or {}).items():
        n, dim = key
        if int(held) > 0:
            pair = (int(n), int(dim))
            out[pair] = out.get(pair, 0) + int(held)
    return out


def dim_quota_open(n_atoms: int, dim: int, dim_counts: dict | None,
                   formula_size: int = 1) -> bool:
    """Is this (n, dim) still below its master-side share?"""
    d = int(dim)
    if d not in (2, 3):
        return False
    n = int(n_atoms)
    held = int((dim_counts or {}).get((n, d), 0))
    return held < dim_slots(n, d, formula_size)


def open_dims(n_atoms: int, dims, dim_counts: dict | None,
              formula_size: int = 1) -> list[int]:
    """Subspaces from `dims` still under their share, in the given order.

    The caller passes only the dims the node policy allows, preferred first
    (`TemplateService._template_dims`): explicit "3d" never lists 2D, so a
    full 3D share cannot turn into an undrawable 2D offer. An empty result
    means the caller skips this size even if the global size quota is open.
    """
    out: list[int] = []
    seen: set[int] = set()
    for raw in dims or ():
        dim = int(raw)
        if dim not in (2, 3) or dim in seen:
            continue
        seen.add(dim)
        if dim_quota_open(n_atoms, dim, dim_counts, formula_size):
            out.append(dim)
    return out


def pick_size(sizes: list[int], roll: int,
              weights: tuple = SIZE_POLICY_WEIGHTS) -> int | None:
    """Pick one of `sizes` by the policy weights and a deterministic roll.

    `roll` is 0..99 (the master derives it from the head and a nonce, so the
    choice is auditable and does not depend on local randomness). When fewer
    than three sizes are open, the weights are renormalised over what is left.
    """
    if not sizes:
        return None
    total = sum(int(w) for w in weights[:len(sizes)])
    if total <= 0:
        return sizes[0]
    r = int(roll) % total
    acc = 0
    for size, weight in zip(sizes, weights):
        acc += int(weight)
        if r < acc:
            return size
    return sizes[-1]


def choose_dim(*, policy: str, block_seq: int, n_atoms: int,
               atom_diameter: float | None,
               formula_size: int = 1,
               composition: dict | None = None,
               geom_version: int | None = None) -> int:
    """Which subspace a template of this size is drawn from.

    A node policy, not consensus: `dim` enters the template and its hash (so
    the worker reproduces the geometry) and peers accept 2D and 3D in one
    chain. "auto" follows the v30 schedule by the sequence number the block
    will take (`dim_for_height(seq - 1)`, exactly how a v30 block is checked:
    3D at seq 1, 2D at seq 2...) and falls back to 3D when a flat cluster of
    this size does not fit the CP2K cell; "3d" always draws 3D; "2d" draws 2D
    while the cell allows it and falls back to 3D beyond that - a flat cluster
    that does not fit is a cost explosion, not a policy.
    `block_seq` is the seq the new block will take (head seq + 1).
    """
    text = str(policy)
    if text == "3d":
        return 3
    if text not in consensus.DIM_POLICIES:
        raise ValueError(f"dim_policy {policy!r} is not one of "
                         f"{consensus.DIM_POLICIES}")
    fits = consensus.dim2_fits_cell(int(n_atoms), atom_diameter)
    chemistry_2d = True
    if (int(geom_version or 0) in (consensus.GEOM_VERSION_V8,
                                   consensus.GEOM_VERSION_V9)
            and composition and atom_diameter is not None):
        cfg = {"composition": dict(composition),
               "element": sorted(composition)[0],
               "atom_diameter": atom_diameter}
        chemistry_2d = draw.can_draw(int(n_atoms), 2, cfg,
                                     geom_version=int(geom_version or 0))
    if text == "2d":
        return 2 if fits and chemistry_2d else 3
    chosen = consensus.dim_for_height(int(block_seq) - 1, atom_diameter,
                                      int(formula_size or 1), int(n_atoms))
    if chosen == 2 and not chemistry_2d:
        return 3
    return chosen


def template_fingerprint(template: dict, charge: int = 0,
                         multiplicity: int = 1) -> dict:
    """Fingerprint of the structure a template draws (no CP2K, milliseconds)."""
    species, points = draw.expected_template_geometry(template)
    return fingerprint.fingerprint_of(points.tolist(), species,
                                      int(charge), int(multiplicity))


def issue_check(template: dict, *, counts: dict | None,
                floor_n: int, reserved: dict | None = None,
                formula_size: int = 1,
                allowed_bases: set[str] | None = None,
                known=(), charge: int = 0,
                multiplicity: int = 1) -> tuple[list[str], dict | None]:
    """Why this template must not be issued, plus its fingerprint when drawn.

    Returning the fingerprint avoids drawing and hashing an n=2000 template
    twice (once for the duplicate check, once before reserving the offer).
    """
    problems = list(job.template_shape_problems(template))
    if problems:
        return problems, None
    n_atoms = int(template["n_atoms"])
    base = template["base_id"]
    if allowed_bases is not None and base not in allowed_bases:
        problems.append(rc.problem(
            rc.TEMPLATE_BASE,
            f"template: base {str(base)[:12]}... is not an ancestor within "
            f"{consensus.TEMPLATE_WINDOW_BLOCKS} blocks"))
    merged = counts_with_reserved(counts, reserved)
    max_open = int(floor_n) + 2 * max(1, int(formula_size))
    if n_atoms < int(floor_n):
        problems.append(rc.problem(
            rc.QUOTA,
            f"template: n={n_atoms} is below the floor {floor_n}"))
    elif n_atoms > max_open:
        problems.append(rc.problem(
            rc.N_ATOMS_OUT_OF_RANGE,
            f"template: n={n_atoms} is above the offered size window "
            f"({floor_n}..{max_open})"))
    elif not size_quota_open(n_atoms, merged, formula_size):
        problems.append(rc.problem(
            rc.QUOTA,
            f"template: size {n_atoms} is closed (quota "
            f"{consensus.size_slots(n_atoms, max(1, int(formula_size)))})"))
    try:
        mine = template_fingerprint(template, charge, multiplicity)
    except (TypeError, ValueError, KeyError, OverflowError, RuntimeError) as e:
        problems.append(rc.problem(
            rc.BLOCK_GEOMETRY, f"template: the structure cannot be drawn: {e}"))
        return problems, None
    hit = fingerprint.duplicate_of(mine, list(known or ()))
    if hit is not None:
        problems.append(rc.problem(
            rc.TEMPLATE_DUPLICATE,
            f"template: n={n_atoms} draws a structure already known "
            f"(charge {mine['charge']}, multiplicity {mine['multiplicity']})"))
    return problems, mine


def issue_cheap_problems(template: dict, *, counts: dict | None,
                         floor_n: int, reserved: dict | None = None,
                         formula_size: int = 1,
                         allowed_bases: set[str] | None = None,
                         mine: dict | None = None,
                         known=(), charge: int = 0,
                         multiplicity: int = 1) -> list[str]:
    """Cheap part of issue_check: shape, base, quota, duplicate by `mine`.

    TemplateService calls this under its lock when the O(n^2) draw and
    fingerprint were already computed outside the lock (audit 2026-12-19
    round 3, A-2). It never draws geometry itself.
    """
    problems = list(job.template_shape_problems(template))
    if problems:
        return problems
    n_atoms = int(template["n_atoms"])
    base = template["base_id"]
    if allowed_bases is not None and base not in allowed_bases:
        problems.append(rc.problem(
            rc.TEMPLATE_BASE,
            f"template: base {str(base)[:12]}... is not an ancestor within "
            f"{consensus.TEMPLATE_WINDOW_BLOCKS} blocks"))
    merged = counts_with_reserved(counts, reserved)
    max_open = int(floor_n) + 2 * max(1, int(formula_size))
    if n_atoms < int(floor_n):
        problems.append(rc.problem(
            rc.QUOTA,
            f"template: n={n_atoms} is below the floor {floor_n}"))
    elif n_atoms > max_open:
        problems.append(rc.problem(
            rc.N_ATOMS_OUT_OF_RANGE,
            f"template: n={n_atoms} is above the offered size window "
            f"({floor_n}..{max_open})"))
    elif not size_quota_open(n_atoms, merged, formula_size):
        problems.append(rc.problem(
            rc.QUOTA,
            f"template: size {n_atoms} is closed (quota "
            f"{consensus.size_slots(n_atoms, max(1, int(formula_size)))})"))
    if mine is not None:
        hit = fingerprint.duplicate_of(mine, list(known or ()))
        if hit is not None:
            problems.append(rc.problem(
                rc.TEMPLATE_DUPLICATE,
                f"template: n={n_atoms} draws a structure already known "
                f"(charge {mine['charge']}, multiplicity {mine['multiplicity']})"))
    return problems


def issue_problems(template: dict, *, counts: dict | None,
                   floor_n: int, reserved: dict | None = None,
                   formula_size: int = 1,
                   allowed_bases: set[str] | None = None,
                   known=(), charge: int = 0,
                   multiplicity: int = 1) -> list[str]:
    """Why this template must not be issued ([] when it may)."""
    problems, _mine = issue_check(
        template, counts=counts, floor_n=floor_n, reserved=reserved,
        formula_size=formula_size, allowed_bases=allowed_bases, known=known,
        charge=charge, multiplicity=multiplicity)
    return problems


def result_shape_problems(result: dict) -> list[str]:
    """Body shape and template schema of one result; cheap, no geometry draw."""
    if not isinstance(result, dict):
        return [rc.problem(rc.TEMPLATE_SHAPE, "result is not an object")]
    template = result.get("template")
    if not isinstance(template, dict):
        return [rc.problem(rc.TEMPLATE_SHAPE,
                           "result: no template object")]
    problems = list(job.template_shape_problems(template))
    if problems:
        return problems
    state = result.get("state_sha256")
    if not isinstance(state, str) or not SHA_RE.match(state):
        problems.append(rc.problem(
            rc.TEMPLATE_SHAPE, "result: state_sha256 is not 64 hex"))
    geometry = result.get("geometry")
    species = result.get("species")
    if not isinstance(geometry, list) or not isinstance(species, list):
        problems.append(rc.problem(
            rc.TEMPLATE_SHAPE, "result: geometry and species must be lists"))
    # Worker claims are log-only, but malformed JSON types must be refused
    # BEFORE CP2K: a huge integer in energy_ev/e_isolated_atom otherwise
    # crashed report_run after the expensive SCF run (audit 2026-12-19, A-2).
    energy = result.get("energy_ev")
    if energy is not None and not _is_finite_number(energy):
        problems.append(rc.problem(
            rc.TEMPLATE_SHAPE, "result: energy_ev is not a finite number"))
    for key in ("energy_hartree", "gap", "mag"):
        value = result.get(key)
        if value is not None and not _is_finite_number(value):
            problems.append(rc.problem(
                rc.TEMPLATE_SHAPE,
                f"result: {key} is not a finite number"))
    props = result.get("props")
    if props is not None and not isinstance(props, dict):
        problems.append(rc.problem(
            rc.TEMPLATE_SHAPE, "result: props is not an object"))
    forces = result.get("forces_ev_ang")
    if forces is not None:
        if not isinstance(forces, list):
            problems.append(rc.problem(
                rc.TEMPLATE_SHAPE, "result: forces_ev_ang is not a list"))
        else:
            for idx, row in enumerate(forces):
                if (not isinstance(row, list) or len(row) != 3
                        or not all(_is_finite_number(x) for x in row)):
                    problems.append(rc.problem(
                        rc.TEMPLATE_SHAPE,
                        f"result: forces of atom {idx} are not 3 finite numbers"))
                    break
    iso = result.get("e_isolated_atom")
    if iso is not None:
        if not isinstance(iso, dict) or not iso:
            problems.append(rc.problem(
                rc.TEMPLATE_SHAPE,
                "result: e_isolated_atom is not a non-empty object"))
        else:
            for sym, value in iso.items():
                if not isinstance(sym, str) or not _is_finite_number(value):
                    problems.append(rc.problem(
                        rc.TEMPLATE_SHAPE,
                        f"result: e_isolated_atom[{sym!r}] is not a finite number"))
                    break
    return problems


def result_cheap_problems(result: dict, *, floor_n: int,
                          formula_size: int = 1,
                          allowed_bases: set[str] | None = None) -> list[str]:
    """Context gates before the O(n^2) geometry draw: base and size window."""
    template = result["template"]
    n_atoms = int(template["n_atoms"])
    base = template["base_id"]
    problems: list[str] = []
    if allowed_bases is not None and base not in allowed_bases:
        problems.append(rc.problem(
            rc.TEMPLATE_BASE,
            f"result: base {str(base)[:12]}... is not an ancestor within "
            f"{consensus.TEMPLATE_WINDOW_BLOCKS} blocks"))
    max_open = int(floor_n) + 2 * max(1, int(formula_size))
    if n_atoms > max_open:
        problems.append(rc.problem(
            rc.N_ATOMS_OUT_OF_RANGE,
            f"result: n={n_atoms} is above the offered size window "
            f"({floor_n}..{max_open})"))
    return problems


def result_geometry_problems(template: dict, geometry, species, *,
                             charge: int = 0,
                             multiplicity: int = 1) -> tuple[list[str], dict | None]:
    """The O(n^2) part: is the geometry the template draw, and its fingerprint.

    Kept separate so TemplateService runs it OUTSIDE its lock (audit 2026-12-18,
    B-4): a large n in the allowed window must not make `/get-template` busy.
    """
    problems = list(draw.template_geometry_problems(template, geometry,
                                                    species))
    if problems:
        return problems, None
    try:
        mine = fingerprint.fingerprint_of(geometry, species,
                                          int(charge), int(multiplicity))
    except (TypeError, ValueError, KeyError, OverflowError,
            RuntimeError) as e:
        return [rc.problem(rc.BLOCK_GEOMETRY,
                           f"result: no fingerprint: {e}")], None
    return [], mine


def result_context_problems(result: dict, mine: dict, *, counts: dict | None,
                            floor_n: int, formula_size: int = 1,
                            known=(), charge: int = 0,
                            multiplicity: int = 1) -> list[str]:
    """Duplicate/floor/quota rules after the fingerprint is known (cheap)."""
    template = result["template"]
    n_atoms = int(template["n_atoms"])
    # A structure that is already on the chain or in the queue is settled,
    # whatever the quota says NOW: accepting it may have advanced the floor
    # or closed its size, and a resubmission after a lost answer must get
    # "duplicate", not "n is below the floor" (seen live on 2026-12-16: the
    # worker retried a paid result for hours and never asked for new work).
    if fingerprint.duplicate_of(mine, list(known or ())) is not None:
        return [rc.problem(
            rc.TEMPLATE_DUPLICATE,
            f"result: n={n_atoms} is the structure already known (charge "
            f"{int(charge)}, multiplicity {int(multiplicity)})")]
    problems: list[str] = []
    if n_atoms < int(floor_n):
        problems.append(rc.problem(
            rc.QUOTA, f"result: n={n_atoms} is below the floor {floor_n}"))
    elif not size_quota_open(n_atoms, counts, formula_size):
        problems.append(rc.problem(
            rc.QUOTA,
            f"result: size {n_atoms} is closed (quota "
            f"{consensus.size_slots(n_atoms, max(1, int(formula_size)))})"))
    return problems


def result_accept_problems(result: dict, *, counts: dict | None,
                           floor_n: int, formula_size: int = 1,
                           allowed_bases: set[str] | None = None,
                           known=(), charge: int = 0,
                           multiplicity: int = 1) -> list[str]:
    """Why this result must not be queued ([] when it may be).

    The result carries its template, the drawn geometry, the species and the
    state hash; the CP2K verdict is the caller's step. Duplicates are checked
    against the chain prefix AND the queue, so two workers cannot sell one
    structure twice. Shape and cheap context gates run before the O(n^2)
    geometry draw.
    """
    problems = result_shape_problems(result)
    if problems:
        return problems
    problems = result_cheap_problems(
        result, floor_n=floor_n, formula_size=formula_size,
        allowed_bases=allowed_bases)
    if problems:
        return problems
    template = result["template"]
    geom_problems, mine = result_geometry_problems(
        template, result.get("geometry"), result.get("species"),
        charge=charge, multiplicity=multiplicity)
    if geom_problems:
        return geom_problems
    return result_context_problems(
        result, mine, counts=counts, floor_n=floor_n,
        formula_size=formula_size, known=known, charge=charge,
        multiplicity=multiplicity)


def prefix_fingerprints(element_dir: str) -> list[dict]:
    """Fingerprints of every computed block of the chain, cached by the head.

    The cache key is the head block id, its mtime and the block count: a reorg
    or an appended block rebuilds the list, a read-only request does not. A
    block that cannot be read is logged and skipped - it has no structure.
    """
    blocks = chain_mod.list_blocks(element_dir)
    if not blocks:
        return []
    last = blocks[-1]
    try:
        st = os.stat(last["path"])
    except OSError:
        st = None
    head_id = str(last["block_id"])
    if st is not None:
        cached = _PREFIX_CACHE.get(element_dir)
        if (cached is not None and cached[0] == head_id
                and cached[1] == st.st_mtime_ns and cached[2] == len(blocks)):
            return cached[3]
    out: list[dict] = []
    for b in blocks:
        try:
            header, dft, _txs, _names = chain_mod.read_block(b["path"])
        except Exception as e:  # noqa: BLE001 - a verdict, not a crash
            log.event(f"[Templates] block {b.get('name')} has no fingerprint: "
                      f"{type(e).__name__}: {e}",
                      event="template.prefix_skip", level="warn")
            continue
        geometry = dft.get("geometry")
        species = dft.get("species")
        if not isinstance(geometry, list) or not isinstance(species, list):
            continue
        out.append(fingerprint.fingerprint_of(
            geometry, species, header.get("charge", 0),
            header.get("multiplicity", 1)))
    if st is not None:
        _PREFIX_CACHE[element_dir] = (head_id, st.st_mtime_ns, len(blocks),
                                      out)
    return out


def accept_result(result: dict, *, counts: dict | None, floor_n: int,
                  formula_size: int = 1, allowed_bases: set[str] | None = None,
                  known=(), charge: int = 0, multiplicity: int = 1,
                  verify, queue: "ResultQueue") -> dict:
    """One result through the acceptance gate: rules, CP2K, the queue.

    `verify(result) -> verdict` is the master's own verifier: it runs CP2K from
    the submitted state and returns {"valid": bool, "reason": str, ...}. The
    verdict is what the block will carry, never the worker's claim.

    A refused result is not queued, and a queued one is still re-checked right
    before its block (`ready_for_block`): the chain moves while CP2K runs.
    """
    problems = result_accept_problems(
        result, counts=counts, floor_n=floor_n, formula_size=formula_size,
        allowed_bases=allowed_bases, known=known, charge=charge,
        multiplicity=multiplicity)
    if problems:
        return {"status": "rejected", "problems": problems,
                "code": rc.codes_of(problems)[0] if problems else rc.OK}
    # A duplicate of the queue is known before any CP2K run: refusing it here
    # costs one comparison instead of a full SCF the master would pay for.
    template = result["template"]
    mine = fingerprint.fingerprint_of(result["geometry"], result["species"],
                                      int(charge), int(multiplicity))
    if not fingerprint.is_novel(mine, queue.fingerprints()):
        return {"status": "duplicate", "code": rc.TEMPLATE_DUPLICATE,
                "template_hash": template["template_hash"]}
    verdict = verify(result) or {}
    if verdict.get("busy"):
        return {"status": "busy",
                "reason": str(verdict.get("reason") or "master is busy")}
    if not verdict.get("valid"):
        reason = str(verdict.get("reason") or "verification failed")
        return {"status": "rejected",
                "problems": [rc.problem(verdict.get("code") or rc.INVALID_PAYLOAD,
                                        reason)],
                "code": verdict.get("code") or rc.INVALID_PAYLOAD}
    if not queue.add(template, result, mine, verdict):
        return {"status": "duplicate", "code": rc.TEMPLATE_DUPLICATE}
    return {"status": "queued", "verdict": verdict,
            "template_hash": template["template_hash"]}


def ready_for_block(item: dict, *, counts: dict | None, floor_n: int,
                    formula_size: int = 1, allowed_bases: set[str] | None = None,
                    known=(), charge: int = 0, multiplicity: int = 1,
                    multiplicity_fn=None, mine: dict | None = None) -> list[str]:
    """Re-check a queued item right before it becomes a block.

    The rules were checked when the result arrived; by the time CP2K finished
    and the queue drained, the chain may have grown with the same structure or
    the base may have left the window. A duplicate written late is a free
    block, so the whole accept rule runs again; `known` must be the fresh
    prefix plus the queue WITHOUT this item (`ResultQueue.fingerprints(except_hash)`).
    """
    result = item.get("result") if isinstance(item, dict) else None
    template = item.get("template") if isinstance(item, dict) else None
    if not isinstance(result, dict) or not isinstance(template, dict):
        return [rc.problem(rc.TEMPLATE_SHAPE, "queue item: result or template "
                                              "is not an object")]
    shaped = dict(result)
    shaped.setdefault("template", template)
    # Multiplicity is a function of n: a batch of mixed sizes cannot share one.
    mult = int(multiplicity)
    if multiplicity_fn is not None:
        try:
            mult = int(multiplicity_fn(int(template.get("n_atoms") or 0)))
        except (TypeError, ValueError):
            mult = int(multiplicity)
    if isinstance(mine, dict) and mine:
        # The queued item already carries the fingerprint checked when it was
        # accepted; the template is immutable, so only cheap fresh context
        # rules are re-run here. No O(n^2) geometry draw under `pump()`'s lock
        # (audit 2026-12-19 round 4, F-4).
        problems = result_shape_problems(shaped)
        if problems:
            return problems
        problems = result_cheap_problems(
            shaped, floor_n=floor_n, formula_size=formula_size,
            allowed_bases=allowed_bases)
        if problems:
            return problems
        return result_context_problems(
            shaped, mine, counts=counts, floor_n=floor_n,
            formula_size=formula_size, known=known, charge=charge,
            multiplicity=mult)
    return result_accept_problems(
        shaped, counts=counts, floor_n=floor_n, formula_size=formula_size,
        allowed_bases=allowed_bases, known=known, charge=charge,
        multiplicity=mult)


def assemble_ready(queue: "ResultQueue", *, counts_fn, floor_n: int,
                   formula_size: int = 1, allowed_bases_fn, known_fn,
                   charge: int = 0, multiplicity: int = 1,
                   multiplicity_fn=None, floor_fn=None,
                   assemble) -> list[dict]:
    """Drain the queue and write only what is still valid.

    Every item is re-checked against the FRESH chain (`ready_for_block`) right
    before its block; an item that no longer passes - a duplicate that appeared
    while CP2K ran, a base that left the window, a size now closed - is dropped
    instead of written late. `counts_fn`/`known_fn`/`allowed_bases_fn` are read
    again after every written block, so a batch cannot overshoot a quota or
    write one structure twice. `assemble(item)` returns the block path or None.
    """
    results: list[dict] = []
    written: list[dict] = []
    keep: list[dict] = []
    drained = queue.drain()
    # The master's own worker goes first: a local result is trusted and does
    # not wait behind remote results in the same queue.
    drained.sort(key=lambda it: 0 if (isinstance(it, dict)
                                       and it.get("local")) else 1)
    for item in drained:
        template = (item or {}).get("template") or {}
        template_hash = str(template.get("template_hash") or "")
        # A queued item must carry the verdict of the CP2K run on ITS state:
        # an edited queue file cannot turn an unverified result into a block.
        verdict = item.get("verdict") if isinstance(item, dict) else None
        state = ((item.get("result") or {}).get("state_sha256")
                 if isinstance(item, dict) else None)
        if isinstance(item, dict) and verdict is None:
            # Light-accepted result still waits for its lazy CP2K verdict:
            # keep it queued, it must not block the other items.
            keep.append(item)
            results.append({"template_hash": template_hash,
                            "status": "pending"})
            continue
        if not isinstance(verdict, dict) or not verdict.get("valid"):
            results.append({"template_hash": template_hash,
                            "status": "dropped",
                            "problems": [rc.problem(
                                rc.INVALID_PAYLOAD,
                                "queue item: no valid CP2K verdict")]})
            continue
        if verdict.get("state_sha256") not in (None, state):
            results.append({"template_hash": template_hash,
                            "status": "dropped",
                            "problems": [rc.problem(
                                rc.BLOCK_STATE,
                                "queue item: the verdict is for another "
                                "state file")]})
            continue
        fresh_floor = int(floor_fn()) if floor_fn is not None else int(floor_n)
        stored = item.get("fingerprint") if isinstance(item, dict) else None
        problems = ready_for_block(
            item, counts=dict(counts_fn() or {}), floor_n=fresh_floor,
            formula_size=formula_size, allowed_bases=set(allowed_bases_fn()),
            known=list(known_fn()) + written, charge=charge,
            multiplicity=multiplicity, multiplicity_fn=multiplicity_fn,
            mine=stored if isinstance(stored, dict) else None)
        if problems:
            results.append({"template_hash": template_hash,
                            "status": "dropped", "problems": problems})
            continue
        path = assemble(item)
        if not path:
            # A writer failure is usually transient (the chain is locked, the
            # reward address is not set yet): the verified result goes back to
            # the queue instead of being lost after a paid CP2K run. But a
            # permanent cause must not feed the assembler forever: after
            # MAX_ASSEMBLY_ATTEMPTS (or the TTL) the item is dropped with an
            # event, so every offer does not re-run the whole queue.
            attempts = int(item.get("attempts") or 0) + 1
            failed_at = float(item.get("failed_at") or time.time())
            if (attempts >= MAX_ASSEMBLY_ATTEMPTS
                    or time.time() - failed_at > ASSEMBLY_FAILURE_TTL_SEC):
                log.event(f"[Templates] {template_hash[:12]}... is dropped: "
                          f"the block writer failed {attempts} time(s)",
                          event="template.queue_dropped", level="error",
                          attempts=attempts)
                results.append({"template_hash": template_hash,
                                "status": "dropped",
                                "problems": [rc.problem(
                                    rc.BLOCK_CHECK,
                                    f"queue item: the block writer failed "
                                    f"{attempts} time(s)")]})
                continue
            queue.add(item.get("template") or {}, item.get("result") or {},
                      item.get("fingerprint") or {},
                      item.get("verdict"), attempts=attempts,
                      failed_at=failed_at)
            results.append({"template_hash": template_hash,
                            "status": "failed"})
            continue
        written.append(item.get("fingerprint") or {})
        results.append({"template_hash": template_hash,
                        "status": "written", "block": path})
    for item in keep:
        queue.add(item.get("template") or {}, item.get("result") or {},
                  item.get("fingerprint") or {}, None,
                  attempts=int(item.get("attempts") or 0),
                  failed_at=item.get("failed_at"),
                  local=bool(item.get("local")))
    return results


class ResultQueue:
    """Accepted results waiting for a block, deduplicated by structure.

    Two submits of one template or two templates with one draw are one entry.
    With a `path` the queue is written atomically after every change: work that
    was already verified must survive a master restart, otherwise the CP2K run
    is paid for and lost.
    """

    SCHEMA = 1

    def __init__(self, path: str | None = None) -> None:
        self.path = str(path) if path else None
        self._items: dict[str, dict] = {}
        self._fingerprints: list[dict] = []
        if self.path:
            self._load()

    def __len__(self) -> int:
        return len(self._items)

    def items(self) -> list[dict]:
        """Queued results in arrival order (a read-only view)."""
        return list(self._items.values())

    def _save(self) -> None:
        """Write the queue atomically; a failed write must not stop the master."""
        path = self.path
        if not path:
            return
        payload = {"schema": self.SCHEMA,
                   "items": list(self._items.values())}
        tmp = path + ".tmp"
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
            durable.atomic_replace(tmp, path)
        except OSError as e:
            log.event(f"[Templates] the result queue is not saved: {e}",
                      event="template.queue_save_failed", level="error")

    def _quarantine(self, reason: str) -> None:
        """Keep a broken queue file instead of overwriting it on the next save.

        The queue holds results the master already paid CP2K to verify; a
        silent reset to empty would also let the next save destroy the only
        copy of the file (audit 2026-12-14, M-4). Renaming keeps it for a
        manual look and leaves the live path absent.
        """
        if not self.path:
            return
        try:
            broken = f"{self.path}.broken-{int(time.time())}"
            durable.atomic_replace(self.path, broken)
            log.event(f"[Templates] the result queue is {reason}; kept as "
                      f"{os.path.basename(broken)}",
                      event="template.queue_quarantined", level="error",
                      path=broken)
        except OSError as e:
            log.event(f"[Templates] the broken result queue cannot be kept: "
                      f"{e}", event="template.queue_quarantine_failed",
                      level="error")

    def _load(self) -> None:
        """Read a saved queue; a broken file is kept aside, not overwritten."""
        path = self.path
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, ValueError) as e:
            log.event(f"[Templates] the result queue is unreadable, starting "
                      f"empty: {e}", event="template.queue_broken", level="error")
            self._quarantine("unreadable")
            return
        if not isinstance(payload, dict) or payload.get("schema") != self.SCHEMA:
            log.event("[Templates] the result queue has another schema, "
                      "starting empty", event="template.queue_schema",
                      level="warn")
            self._quarantine("of another schema")
            return
        for item in payload.get("items") or []:
            if not isinstance(item, dict):
                continue
            template = item.get("template")
            fp = item.get("fingerprint")
            key = str((template or {}).get("template_hash") or "")
            if not key or not isinstance(fp, dict):
                continue
            if key in self._items:
                continue
            verdict = item.get("verdict")
            if not isinstance(verdict, dict):
                verdict = None
            # The verdict is the master's own CP2K run: without it a restart
            # would drop every accepted result (work paid for, no block).
            self._items[key] = {
                "template": template,
                "result": item.get("result"),
                "verdict": verdict,
                "fingerprint": fp,
                "attempts": int(item.get("attempts") or 0),
                "failed_at": item.get("failed_at"),
                "local": bool(item.get("local"))}
            self._fingerprints.append(fp)

    def fingerprints(self, except_hash: str | None = None) -> list[dict]:
        """Fingerprints of queued results (the queue side of the duplicate rule).

        `except_hash` leaves one item out: when the insertion of that item is
        re-checked, it must not be a duplicate of itself.
        """
        if except_hash is None:
            return list(self._fingerprints)
        skip = self._items.get(str(except_hash))
        if skip is None:
            return list(self._fingerprints)
        return [f for f in self._fingerprints
                if f is not skip["fingerprint"]]

    def add(self, template: dict, result: dict, fp: dict,
            verdict: dict | None = None, *, attempts: int = 0,
            failed_at: float | None = None, local: bool = False) -> bool:
        """Queue one accepted result with its CP2K verdict; False on a duplicate.

        `attempts`/`failed_at` carry the block-writer failure count across a
        retry, so one stuck item is dropped after a bounded number of tries.
        `local` marks the result of this node's own worker: such items are
        assembled first (the master prioritizes the worker of its computer).
        """
        key = str(template.get("template_hash") or "")
        if not key or key in self._items:
            return False
        if not fingerprint.is_novel(fp, self._fingerprints):
            return False
        self._items[key] = {"template": template, "result": result,
                            "verdict": verdict, "fingerprint": fp,
                            "attempts": int(attempts or 0),
                            "failed_at": failed_at,
                            "local": bool(local)}
        self._fingerprints.append(fp)
        self._save()
        return True

    def pop(self, template_hash: str) -> dict | None:
        """Remove and return one queued item (None when it is not there)."""
        item = self._items.pop(str(template_hash), None)
        if item is not None:
            self._fingerprints = [f for f in self._fingerprints
                                  if f is not item["fingerprint"]]
            self._save()
        return item

    def set_verdict(self, template_hash: str, verdict: dict) -> bool:
        """Attach the lazy CP2K verdict to a queued item; saves the queue."""
        item = self._items.get(str(template_hash))
        if item is None:
            return False
        item["verdict"] = dict(verdict) if isinstance(verdict, dict) else None
        self._save()
        return True

    def drain(self) -> list[dict]:
        """Take every queued result (the block writer gets them in order)."""
        items = list(self._items.values())
        self._items.clear()
        self._fingerprints.clear()
        self._save()
        return items
