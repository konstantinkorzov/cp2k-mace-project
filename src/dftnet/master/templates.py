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

from .. import chain as chain_mod
from ..core import log
from ..core import reasons as rc
from ..protocol import consensus, fingerprint
from ..protocol import geometry_v301 as draw
from ..protocol import template as job
from ..protocol.tx import SHA_RE

# How often the first open size is offered against the next two: the master
# policy, not consensus. Counts are per mille of a deterministic roll.
SIZE_POLICY_WEIGHTS = (50, 25, 25)

_PREFIX_CACHE: dict[tuple, list] = {}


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


def template_fingerprint(template: dict, charge: int = 0,
                         multiplicity: int = 1) -> dict:
    """Fingerprint of the structure a template draws (no CP2K, milliseconds)."""
    species, points = draw.expected_template_geometry(template)
    return fingerprint.fingerprint_of(points.tolist(), species,
                                      int(charge), int(multiplicity))


def issue_problems(template: dict, *, counts: dict | None,
                   floor_n: int, reserved: dict | None = None,
                   formula_size: int = 1,
                   allowed_bases: set[str] | None = None,
                   known=(), charge: int = 0,
                   multiplicity: int = 1) -> list[str]:
    """Why this template must not be issued ([] when it may).

    `known` is the chain prefix plus the templates already in flight: their
    fingerprints and this template's draw decide the duplicate rule before any
    work is handed out. `allowed_bases` is the set of block ids of the last
    TEMPLATE_WINDOW_BLOCKS blocks.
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
    if n_atoms < int(floor_n):
        problems.append(rc.problem(
            rc.QUOTA,
            f"template: n={n_atoms} is below the floor {floor_n}"))
    elif not size_quota_open(n_atoms, merged, formula_size):
        problems.append(rc.problem(
            rc.QUOTA,
            f"template: size {n_atoms} is closed (quota "
            f"{consensus.size_slots(n_atoms, max(1, int(formula_size)))})"))
    try:
        mine = template_fingerprint(template, charge, multiplicity)
    except (TypeError, ValueError, KeyError) as e:
        problems.append(rc.problem(
            rc.BLOCK_GEOMETRY, f"template: the structure cannot be drawn: {e}"))
        return problems
    hit = fingerprint.duplicate_of(mine, list(known or ()))
    if hit is not None:
        problems.append(rc.problem(
            rc.TEMPLATE_DUPLICATE,
            f"template: n={n_atoms} draws a structure already known "
            f"(charge {mine['charge']}, multiplicity {mine['multiplicity']})"))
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
    structure twice.
    """
    if not isinstance(result, dict):
        return [rc.problem(rc.TEMPLATE_SHAPE, "result is not an object")]
    template = result.get("template")
    if not isinstance(template, dict):
        return [rc.problem(rc.TEMPLATE_SHAPE,
                           "result: no template object")]
    problems = list(job.template_shape_problems(template))
    if problems:
        return problems
    n_atoms = int(template["n_atoms"])
    base = template["base_id"]
    if allowed_bases is not None and base not in allowed_bases:
        problems.append(rc.problem(
            rc.TEMPLATE_BASE,
            f"result: base {str(base)[:12]}... is not an ancestor within "
            f"{consensus.TEMPLATE_WINDOW_BLOCKS} blocks"))
    if n_atoms < int(floor_n):
        problems.append(rc.problem(
            rc.QUOTA, f"result: n={n_atoms} is below the floor {floor_n}"))
    elif not size_quota_open(n_atoms, counts, formula_size):
        problems.append(rc.problem(
            rc.QUOTA,
            f"result: size {n_atoms} is closed (quota "
            f"{consensus.size_slots(n_atoms, max(1, int(formula_size)))})"))
    state = result.get("state_sha256")
    if not isinstance(state, str) or not SHA_RE.match(state):
        problems.append(rc.problem(
            rc.TEMPLATE_SHAPE, "result: state_sha256 is not 64 hex"))
    geometry = result.get("geometry")
    species = result.get("species")
    if not isinstance(geometry, list) or not isinstance(species, list):
        problems.append(rc.problem(
            rc.TEMPLATE_SHAPE, "result: geometry and species must be lists"))
        return problems
    problems.extend(draw.template_geometry_problems(template, geometry,
                                                    species))
    if problems:
        return problems
    try:
        mine = fingerprint.fingerprint_of(geometry, species,
                                          int(charge), int(multiplicity))
    except (TypeError, ValueError, KeyError) as e:
        problems.append(rc.problem(
            rc.BLOCK_GEOMETRY, f"result: no fingerprint: {e}"))
        return problems
    if fingerprint.duplicate_of(mine, list(known or ())) is not None:
        problems.append(rc.problem(
            rc.TEMPLATE_DUPLICATE,
            f"result: n={n_atoms} is the structure already known (charge "
            f"{int(charge)}, multiplicity {int(multiplicity)})"))
    return problems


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
    key = None
    try:
        st = os.stat(last["path"])
    except OSError:
        st = None
    if st is not None:
        key = (element_dir, str(last["block_id"]), st.st_mtime_ns, len(blocks))
        cached = _PREFIX_CACHE.get(key)
        if cached is not None:
            return cached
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
    if key is not None:
        _PREFIX_CACHE[key] = out
    return out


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
            os.replace(tmp, path)
        except OSError as e:
            log.event(f"[Templates] the result queue is not saved: {e}",
                      event="template.queue_save_failed", level="error")

    def _load(self) -> None:
        """Read a saved queue; a broken file starts empty (logged, not fatal)."""
        path = self.path
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, ValueError) as e:
            log.event(f"[Templates] the result queue is unreadable, starting "
                      f"empty: {e}", event="template.queue_broken", level="error")
            return
        if not isinstance(payload, dict) or payload.get("schema") != self.SCHEMA:
            log.event("[Templates] the result queue has another schema, "
                      "starting empty", event="template.queue_schema",
                      level="warn")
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
            self._items[key] = {"template": template,
                                "result": item.get("result"),
                                "fingerprint": fp}
            self._fingerprints.append(fp)

    def fingerprints(self) -> list[dict]:
        """Fingerprints of queued results (the queue side of the duplicate rule)."""
        return list(self._fingerprints)

    def add(self, template: dict, result: dict, fp: dict) -> bool:
        """Queue one accepted result; False when it is a duplicate."""
        key = str(template.get("template_hash") or "")
        if not key or key in self._items:
            return False
        if not fingerprint.is_novel(fp, self._fingerprints):
            return False
        self._items[key] = {"template": template, "result": result,
                            "fingerprint": fp}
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

    def drain(self) -> list[dict]:
        """Take every queued result (the block writer gets them in order)."""
        items = list(self._items.values())
        self._items.clear()
        self._fingerprints.clear()
        self._save()
        return items
