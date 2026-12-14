"""State-file acceptance: the master re-runs CP2K and believes only its own run.

The master does NOT trust worker numbers:

    1. geometry - from the worker (the only thing it controls: atom count,
       finiteness, minimal distance);
    2. state syntax: size, Fortran record structure, nao/nspin/columns
       (format fixed by the probe test/probe_wfn.py);
    3. one CP2K run FROM this state in the MASTER task: element, pseudopotential,
       basis, cell, functional and geometry from the master config;
    4. cross-check: restart was read (no incompatibility warnings), file nao ==
       master system nao, columns == the sum of the per-spin occupied orbitals
       (33 for Cu3: 17 + 16, not nspin x n_occ), the state converges in
       RESTART_VERIFY_SCF steps;
    5. E, forces, gap, mag - from the master run (worker numbers are telemetry).

Everything the master-specific policy contributes arrives in `VerificationContext`
(translations, the quota pair, the inline size cap, the tolerance): the module
reads no config and no environment, so the same code runs in tests with a
stub CP2K and in the node.
"""

import contextlib
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

import numpy as np

from .. import chain as chain_mod
from ..chain import genesis as genesis_mod
from ..core import reasons as rc
from ..protocol import consensus
from ..worker import cp2k as cp2k_runner
from . import acceptance, taskqueue
from . import geometry as master_geometry
from . import states as state_files

# Expected nao per (element, n_atoms), learned from accepted states. A mismatch
# means another element or size before CP2K is started.
NAO_TOTAL: dict[tuple[str, int], int] = {}


def reset_nao() -> None:
    """Forget the learned nao table (tests, diagnostics)."""
    NAO_TOTAL.clear()


@dataclass(frozen=True)
class VerificationContext:
    """What the state check needs from the master, built at the call site.

    Instances are callable so they can be handed to `MasterContext.verify`:
    `verify(cfg, task, payload, issued=..., quota_kind=...)`.

    Attributes:
        tr: translate one message.
        trf: translate a template with placeholders.
        inline_max_bytes: cap for the legacy base64 state inside JSON.
        tol_energy_ev: tolerance of the telemetry comparison (worker claim vs run).
        quota_ok: acceptance quota check `(worker_id, kind) -> bool`; None skips it.
        quota_reason: the sentence to show when the quota refuses.
    """

    tr: Callable
    trf: Callable
    inline_max_bytes: int
    tol_energy_ev: float
    quota_ok: Optional[Callable] = None
    quota_reason: Optional[Callable] = None

    def __call__(self, cfg: dict, task: dict, payload: dict,
                 issued: dict | None = None,
                 quota_kind: str | None = None,
                 template: bool = False) -> dict:
        """Verify one submission (the shape `MasterContext.verify` expects).

        template=True is the v30.1 path: the size comes from the template and the
        quota row, not from the v17 stage, so the stage equality is not applied.
        Every other check (geometry, state, CP2K, tolerances) stays the same.
        """
        # The v30 path keeps the old call shape: tests and tools replace
        # verify_state_payload with a function that knows nothing about templates.
        if template:
            return verify_state_payload(cfg, task, payload, issued, quota_kind,
                                        ctx=self, template=True)
        return verify_state_payload(cfg, task, payload, issued, quota_kind,
                                    ctx=self)


def decode_inline(payload: dict, max_bytes: int) -> bytes | None:
    """Decode the submitted state from the payload (legacy inline path)."""
    return state_files.decode_wfn_b64(payload, max_bytes)


def stale_reason(cfg: dict, n_atoms: int, *, trf) -> str | None:
    """In schedule mode work of an old size is not accepted."""
    if not taskqueue.schedule_enabled(cfg):
        return None
    stage = taskqueue.stage_at_height(
        chain_mod.next_seq(cfg["output_dir"]) - 1, cfg)
    if int(n_atoms) != int(stage["n_atoms"]):
        return trf("stage {stage}: n={expected} - work for n={got} is no longer "
                   "accepted",
                   stage=stage["stage"], expected=stage["n_atoms"], got=n_atoms)
    return None


def same_geometry(coords: np.ndarray, species, issued: dict, *, trf) -> tuple[bool, str]:
    """Compare the submitted geometry with the one the master issued (no CP2K).

    The worker must not move atoms: it receives ready coordinates and must return
    them unchanged. Tolerance is only for JSON rounding (~1e-6 A).
    """
    ref = np.asarray(issued.get("coords") or issued.get("geometry") or [],
                     dtype=np.float64)
    if ref.shape != coords.shape:
        return False, trf("shape {got} != the issued {want}",
                          got=coords.shape, want=ref.shape)
    if not np.allclose(coords, ref, atol=master_geometry.GEOMETRY_MATCH_TOL,
                       rtol=0.0):
        shift = float(np.max(np.abs(coords - ref)))
        return False, trf("atoms moved by {shift:.3g} A", shift=shift)
    want = issued.get("species")
    if want and species is not None:
        if [str(s) for s in species] != [str(s) for s in want]:
            return False, trf("different species or atom order")
    return True, ""


def verify_state_payload(cfg: dict, task: dict, payload: dict,
                         issued: dict | None = None,
                         quota_kind: str | None = None, *,
                         ctx: VerificationContext,
                         template: bool = False) -> dict:
    """Verify a submitted state; returns the verdict dict (see module docstring)."""
    tr, trf = ctx.tr, ctx.trf
    t0 = time.perf_counter()
    struct_id = task.get("struct_id", "?")
    n_atoms = int(task["n_atoms"])

    def _fail(reason, code=rc.OK, **extra):
        res = {"valid": False, "reason": reason, "code": code,
               "elapsed": time.perf_counter() - t0}
        res.update(extra)
        print(f"  [Master] FAIL {struct_id}: {reason}")
        return res

    # Cap and stage - before geometry, numpy and CP2K: the size comes from the request.
    if not 1 <= n_atoms <= consensus.MAX_TASK_ATOMS:
        return _fail(trf("n_atoms {n} is outside the range 1..{max}",
                        n=n_atoms, max=consensus.MAX_TASK_ATOMS),
                    code=rc.N_ATOMS_OUT_OF_RANGE)
    if not template:
        stale = stale_reason(cfg, n_atoms, trf=trf)
        if stale:
            return _fail(stale)

    print(f"\n[Master] Verifying state '{struct_id}' (n_atoms={n_atoms})...")

    if not payload.get("geometry"):
        return _fail(tr("no geometry in the payload"))
    coords = np.asarray(payload["geometry"], dtype=np.float64)
    ok, reason = master_geometry.check_coords(
        coords, n_atoms, consensus.MIN_ATOM_DISTANCE_ANG)
    if not ok:
        return _fail(f"geometry rejected: {reason}")

    # The master issued the geometry itself (seed -> coordinates), so the worker
    # must compute exactly it. The ready path has no reference to compare with.
    if issued:
        same, why = same_geometry(coords, payload.get("species"), issued, trf=trf)
        if not same:
            return _fail(trf("geometry is not the one issued in the task: {why}",
                            why=why), code=rc.GEOMETRY_MISMATCH)

    cfg_species, species_why = acceptance.resolve_species(cfg, n_atoms, payload,
                                                          issued, tr, trf)
    if species_why:
        return _fail(species_why)
    run_cfg = dict(cfg)
    run_cfg["species"] = cfg_species

    max_bytes = consensus.max_state_bytes(n_atoms)
    workdir = tempfile.mkdtemp(prefix="wfn_recv_")
    try:
        # Inline base64 is the legacy path; the main one is a streamed upload that
        # stays where it is (no base64, no copy in memory).
        wfn_path, state_why = acceptance.state_file(
            decode_inline(payload, ctx.inline_max_bytes),
            state_files.incoming_path(cfg["output_dir"],
                                      payload.get("state_sha256")),
            max_bytes=max_bytes, workdir=workdir, tr=tr, trf=trf)
        if state_why:
            # A code, so the worker knows the master lost the state (it can
            # re-upload) instead of treating the result as invalid.
            return _fail(state_why, code=rc.BLOCK_STATE)
        if wfn_path is None:        # state_file() returns the pair or a refusal
            return _fail(tr("no state file"))

        # Commitment to EXACTLY the state being checked: the block must write
        # this file, not whatever is in the payload (audit 12, H-01).
        checked_sha256 = chain_mod.sha256_file(wfn_path)

        head = cp2k_runner.parse_wfn_header(wfn_path)
        if not head["ok"]:
            return _fail(trf("state syntax: {reason}", reason=head["reason"]))

        expected_nao = NAO_TOTAL.get((cfg["element"], n_atoms))
        if expected_nao and head["nao"] != expected_nao:
            return _fail(trf("nao={nao} does not match {element}x{n} "
                            "(expected {expected})",
                            nao=head["nao"], element=cfg["element"],
                            n=n_atoms, expected=expected_nao))

        # The acceptance quota is charged HERE - after all cheap checks and before
        # the CP2K run: it used to burn on garbage geometry (audit 13, H-1).
        if quota_kind and ctx.quota_ok is not None:
            w_id = str(payload.get("worker_id") or "")
            if not ctx.quota_ok(w_id, quota_kind):
                reason = ctx.quota_reason() if ctx.quota_reason else "quota"
                return _fail(reason, quota=True, code=rc.QUOTA)

        res = cp2k_runner.verify_state_from_wfn(
            coords, wfn_path, run_cfg,
            project=f"verify_{struct_id}",
        )
        if not res.get("ok"):
            return _fail(res.get("reason", tr("state not accepted")),
                        state={"submitted": head, "sysinfo": res.get("sysinfo"),
                               "scf": res.get("scf"), "restart": res.get("restart")})

        info = res.get("sysinfo") or {}
        nspin = info.get("nspin") or 2
        inconsistent = acceptance.restart_consistency(head, info, nspin, trf)
        if inconsistent:
            return _fail(inconsistent)

        canon = res.get("canonical") or {}
        if canon.get("ok") and canon.get("size") and canon["size"] != head["size"]:
            print(f"  [Master] ! master canonical wfn size ({canon['size']}) "
                  f"!= submitted ({head['size']})")

        if n_atoms:
            NAO_TOTAL[(cfg["element"], n_atoms)] = head["nao"]

        # The first COMPUTED block (legacy seq 1, or seq 2 after the special
        # genesis) is the composite task: the worker's per-element E_iso map is
        # checked against the master's own runs and written into the block.
        iso_map: dict | None = None
        e_iso: float | None = None
        if genesis_mod.first_computed(cfg):
            iso_map, iso_why = acceptance.check_isolated_atoms(
                cfg, payload.get("e_isolated_atom"), tol=ctx.tol_energy_ev)
            if iso_why:
                return _fail(iso_why)
            e_iso = acceptance.mean_iso(iso_map, cfg.get("composition") or {})
        else:
            e_iso = acceptance.e_iso_from_chain(chain_mod, cfg)
        e_bind = ((e_iso * n_atoms - float(res["energy_ev"])) / n_atoms
                  if e_iso is not None else None)
        acceptance.report_run(head, res, info, e_claim=payload.get("energy_ev"),
                              e_bind=e_bind, tol_energy_ev=ctx.tol_energy_ev,
                              scf_limit=cp2k_runner.RESTART_VERIFY_SCF)

        return acceptance.verdict_payload(res, head, info, issued,
                                          checked_sha256, e_iso, e_bind,
                                          time.perf_counter() - t0,
                                          e_iso_map=iso_map)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


class Busy(RuntimeError):
    """All verification slots are busy - the result is not accepted right now."""


class Slots:
    """Bounded verification slots: a busy master refuses at once instead of queueing.

    One slot is one CP2K run on this node. `resize` is the admin-API path
    (verify_max_concurrent): the limit is node policy, the book is the module's.
    """

    def __init__(self, limit: int) -> None:
        self._sem = threading.BoundedSemaphore(max(1, int(limit)))
        self.limit = max(1, int(limit))

    def resize(self, limit: int) -> None:
        """Apply a new limit (a smaller one is honest only for new runs)."""
        self.limit = max(1, int(limit))
        self._sem = threading.BoundedSemaphore(self.limit)

    @contextlib.contextmanager
    def take(self) -> Any:
        """Take a slot; if all are busy - `Busy` at once (no waiting)."""
        if not self._sem.acquire(blocking=False):
            raise Busy(f"master is busy verifying (at most {self.limit})")
        try:
            yield
        finally:
            self._sem.release()


_APP_SLOTS: "Slots | None" = None


def app_slots(limit: int | None = None) -> "Slots":
    """The single slot book of this master (the entry point sets the limit)."""
    global _APP_SLOTS
    if _APP_SLOTS is None:
        _APP_SLOTS = Slots(1 if limit is None else int(limit))
    return _APP_SLOTS
