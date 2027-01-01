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
import os
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

import numpy as np

from .. import chain as chain_mod
from ..chain import genesis as genesis_mod
from ..core import metrics
from ..core import reasons as rc
from ..protocol import consensus, geometry
from ..worker import cp2k as cp2k_runner
from . import acceptance
from . import memory as memory_mod
from . import states as state_files
from . import verify_cancel


def master_verify_cp2k(coords, raw_wfn, run_cfg, *, project="master_state", **kw):
    """The master's CP2K verification with its log kept for the panel.

    results/<element>/master_cp2k/<project>.out is rewritten by every run, so
    the Master tab's CP2K log shows the SCF steps of the verifier live (the
    scratch workdir is still removed after the run).
    """
    out_dir = str((run_cfg or {}).get("output_dir") or "")
    live_dir = (os.path.join(out_dir, cp2k_runner.MASTER_LIVE_DIR)
                if out_dir else None)
    if "cancel" not in kw:
        # A block verification runs inside verify_cancel.scope(block_id): the
        # CP2K child is killed when a trusted master's claim marks it verified.
        kw["cancel"] = verify_cancel.current()
    return cp2k_runner.verify_state_from_wfn(
        coords, raw_wfn, run_cfg, project=project, live_dir=live_dir, **kw)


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
        quota_refund: `(worker_id, kind, since, until) -> bool` returns the
            acceptance token charged for an attempt when the master's own
            CP2K fails (OOM/SIGKILL, timeout) - that is not a verdict on the
            block and must not cost the worker its hourly quota.
        memory_probe: zero-argument callable returning free RAM bytes (None -
            the system probe `memory.available_bytes`); a node without the
            headroom for the run answers busy before the quota is charged.
    """

    tr: Callable
    trf: Callable
    inline_max_bytes: int
    tol_energy_ev: float
    quota_ok: Optional[Callable] = None
    quota_reason: Optional[Callable] = None
    quota_refund: Optional[Callable] = None
    memory_probe: Optional[Callable] = None

    def __call__(self, cfg: dict, task: dict, payload: dict,
                 issued: dict | None = None,
                 quota_kind: str | None = None) -> dict:
        """Verify one template result (geometry, state, CP2K, tolerances).

        The size comes from the template and the quota row; there is no stage
        equality because a v30.1 chain has no task schedule.
        """
        return verify_state_payload(cfg, task, payload, issued, quota_kind,
                                    ctx=self)


def decode_inline(payload: dict, max_bytes: int) -> bytes | None:
    """Decode the submitted state from the payload (legacy inline path)."""
    return state_files.decode_wfn_b64(payload, max_bytes)


def verify_state_payload(cfg: dict, task: dict, payload: dict,
                         issued: dict | None = None,
                         quota_kind: str | None = None, *,
                         ctx: VerificationContext) -> dict:
    """Verify a submitted state; returns the verdict dict (see module docstring)."""
    tr, trf = ctx.tr, ctx.trf
    t0 = time.perf_counter()
    struct_id = task.get("struct_id", "?")
    n_atoms = int(task["n_atoms"])
    out_dir = str(cfg.get("output_dir") or "")
    solver = str(cfg.get("scf_solver") or "OT").upper()
    # Paper metrics: filled as the verification advances, so a refusal at any
    # stage still records how far it went and how long it took.
    seen: dict = {}

    def _metric(ok: bool, code: int, reason: str = "") -> None:
        metrics.record(out_dir, "verify.result", scope="accept", ok=ok,
                       code=int(code), struct_id=str(struct_id),
                       n_atoms=n_atoms, solver=solver,
                       reason=(reason[:200] or None),
                       elapsed_sec=round(time.perf_counter() - t0, 3),
                       **seen)

    def _fail(reason, code=rc.INVALID_PAYLOAD, **extra):
        res = {"valid": False, "reason": reason, "code": code,
               "elapsed": time.perf_counter() - t0}
        res.update(extra)
        _metric(False, code, str(reason))
        print(f"  [Master] FAIL {struct_id}: {reason}")
        return res

    # Cap - before geometry, numpy and CP2K: the size comes from the request.
    if not 1 <= n_atoms <= consensus.MAX_TASK_ATOMS:
        return _fail(trf("n_atoms {n} is outside the range 1..{max}",
                        n=n_atoms, max=consensus.MAX_TASK_ATOMS),
                    code=rc.N_ATOMS_OUT_OF_RANGE)

    print(f"\n[Master] Verifying state '{struct_id}' (n_atoms={n_atoms})...")

    if not payload.get("geometry"):
        return _fail(tr("no geometry in the payload"),
                    code=rc.GEOMETRY_MISMATCH)
    try:
        coords = np.asarray(payload["geometry"], dtype=np.float64)
    except (TypeError, ValueError, OverflowError) as e:
        return _fail(f"geometry rejected: {e}",
                     code=rc.GEOMETRY_MISMATCH)
    ok, reason = geometry.check_coords(
        coords, n_atoms, consensus.MIN_ATOM_DISTANCE_ANG)
    if not ok:
        return _fail(f"geometry rejected: {reason}",
                    code=rc.GEOMETRY_MISMATCH)

    cfg_species, species_why = acceptance.resolve_species(cfg, n_atoms, payload,
                                                          issued, tr, trf)
    if species_why:
        return _fail(species_why, code=rc.DFT_SPECIES)
    run_cfg = dict(cfg)
    run_cfg["species"] = cfg_species

    # Free RAM first: a verification next to the node's own worker CP2K went
    # over the limit on 8 GB nodes and the kernel killed one of the two runs
    # (live 2026-12-21). No headroom -> busy, before the quota is charged and
    # before any state file is unpacked.
    mem_ok, mem_need, mem_free = memory_mod.fits(
        n_atoms, run_cfg.get("cutoff"), ctx.memory_probe)
    if not mem_ok:
        return {"valid": False, "busy": True,
                "reason": trf("not enough free memory to verify: {free} MB "
                              "free, {need} MB needed",
                              free=max(0, int(mem_free or 0)) // (1024 * 1024),
                              need=int(mem_need) // (1024 * 1024)),
                "elapsed": time.perf_counter() - t0}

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
            # re-upload); an oversized state is a final refusal, not a retry.
            return _fail(state_why,
                         code=getattr(state_why, "code", rc.BLOCK_STATE)
                         or rc.BLOCK_STATE)
        if wfn_path is None:        # state_file() returns the pair or a refusal
            return _fail(tr("no state file"), code=rc.BLOCK_STATE)

        # Commitment to EXACTLY the state being checked: the block must write
        # this file, not whatever is in the payload (audit 12, H-01).
        checked_sha256 = chain_mod.sha256_file(wfn_path)

        head = cp2k_runner.parse_wfn_header(wfn_path)
        if not head["ok"]:
            return _fail(trf("state syntax: {reason}", reason=head["reason"]),
                        code=rc.STATE_SYNTAX)
        seen["state_bytes"] = head.get("size")
        seen["nao"] = head.get("nao")

        expected_nao = NAO_TOTAL.get((cfg["element"], n_atoms))
        if expected_nao and head["nao"] != expected_nao:
            return _fail(trf("nao={nao} does not match {element}x{n} "
                            "(expected {expected})",
                            nao=head["nao"], element=cfg["element"],
                            n=n_atoms, expected=expected_nao),
                        code=rc.NAO_MISMATCH)

        # The acceptance quota is charged HERE - after all cheap checks and before
        # the CP2K run: it used to burn on garbage geometry (audit 13, H-1).
        charged = None
        w_id = str(payload.get("worker_id") or "")
        if quota_kind and ctx.quota_ok is not None:
            charge_from = time.time()
            if not ctx.quota_ok(w_id, quota_kind):
                reason = ctx.quota_reason() if ctx.quota_reason else "quota"
                return _fail(reason, quota=True, code=rc.QUOTA)
            charged = (charge_from, time.time())

        t_cp2k = time.perf_counter()
        res = master_verify_cp2k(
            coords, wfn_path, run_cfg,
            project=f"verify_{struct_id}",
            compute_gap=True,
        )
        seen["cp2k_sec"] = round(time.perf_counter() - t_cp2k, 3)
        scf_res = res.get("scf") if isinstance(res.get("scf"), dict) else {}
        seen["scf_steps"] = scf_res.get("steps", res.get("scf_steps"))
        seen["scf_converged"] = (bool(res.get("scf_converged"))
                                 if res.get("scf_converged") is not None
                                 else scf_res.get("converged"))
        if not res.get("ok"):
            restart = res.get("restart") or {}
            if res.get("system"):
                # A local machine failure (OOM/SIGKILL, timeout, CP2K missing)
                # is not a verdict on the block: the answer is busy (503) and
                # the acceptance token charged above is returned. A foreign
                # worker is a "new key" with 2/hour until its first accepted
                # block here - two OOM kills used to burn the whole hour and
                # its next honest attempt got QUOTA (live 2026-12-21).
                verdict = _fail(
                    res.get("reason") or tr("state not accepted"),
                    code=rc.BLOCK_STATE,
                    state={"submitted": head, "sysinfo": res.get("sysinfo"),
                           "scf": res.get("scf"), "restart": res.get("restart")})
                verdict["busy"] = True
                if charged is not None and ctx.quota_refund is not None:
                    try:
                        ctx.quota_refund(w_id, quota_kind,
                                         charged[0], charged[1])
                    except Exception as e:  # noqa: BLE001 - keep the busy verdict
                        _metric(False, rc.BLOCK_STATE,
                                f"quota refund failed: {e}")
                return verdict
            if res.get("boundary_warning"):
                code = rc.GEOMETRY_MISMATCH
            elif restart.get("warnings") or (
                    restart.get("configured") and not restart.get("read_ok")):
                code = rc.STATE_SYNTAX
            else:
                code = rc.NOT_CONVERGED
            return _fail(res.get("reason", tr("state not accepted")),
                        code=code,
                        state={"submitted": head, "sysinfo": res.get("sysinfo"),
                               "scf": res.get("scf"), "restart": res.get("restart")})

        info = res.get("sysinfo") or {}
        nspin = info.get("nspin") or 2
        smear_added = 0
        if str(run_cfg.get("scf_solver") or "OT").upper() == "SMEAR":
            smear_added = int(float(run_cfg.get("added_mos") or 0))
        inconsistent = acceptance.restart_consistency(
            head, info, nspin, trf, added_mos=smear_added)
        if inconsistent:
            code = (rc.NAO_MISMATCH if "nao" in str(inconsistent).lower()
                    else rc.STATE_SYNTAX)
            return _fail(inconsistent, code=code)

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
                return _fail(iso_why, code=rc.DFT_BINDING)
            e_iso = acceptance.mean_iso(iso_map, cfg.get("composition") or {})
        else:
            e_iso = acceptance.e_iso_from_chain(chain_mod, cfg)
        e_bind = ((e_iso * n_atoms - float(res["energy_ev"])) / n_atoms
                  if e_iso is not None else None)
        acceptance.report_run(head, res, info, e_claim=payload.get("energy_ev"),
                              e_bind=e_bind, tol_energy_ev=ctx.tol_energy_ev,
                              scf_limit=cp2k_runner.restart_verify_steps(run_cfg))

        verdict = acceptance.verdict_payload(res, head, info, issued,
                                             checked_sha256, e_iso, e_bind,
                                             time.perf_counter() - t0,
                                             e_iso_map=iso_map)
        _metric(True, 0)
        return verdict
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

    def has_free(self) -> bool:
        """Is at least one verification slot free right now (no blocking)?"""
        if not self._sem.acquire(blocking=False):
            return False
        self._sem.release()
        return True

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
