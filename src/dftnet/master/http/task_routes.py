"""Task issuing: what a worker receives when it asks for work.

The master builds the geometry itself (seed -> coordinates), so a worker cannot
choose what it computes and its result can be checked against the issued frame.
One task per worker at a time; lost workers and the hard timeout return the task
to the queue first. Policy (lease, timeouts, rate, stage schedule) stays in main
and arrives through TaskContext.
"""

import hashlib
import time
from typing import Any

from fastapi import HTTPException

from dftnet import chain as chain_mod
from dftnet.chain import genesis as genesis_mod
from dftnet.core import log
from dftnet.core.elements import get_potential
from dftnet.master import geometry as master_geometry
from dftnet.master import taskqueue
from dftnet.protocol import consensus

from .app import app


class TaskContext:
    """What the task routes need; wired once at start-up."""

    def __init__(self, *, cfg, state, lock, busy, auth_worker, expire_tasks,
                 task_timeout, queue, rate_limit, tr, trf,
                 syncing=None, head_verified=None, reclaim=None) -> None:
        self.cfg = cfg
        self.state = state
        self.lock = lock
        self.busy = busy
        self.syncing = syncing
        self.head_verified = head_verified
        self.auth_worker = auth_worker
        self.expire_tasks = expire_tasks
        self.reclaim = reclaim
        self.task_timeout = task_timeout
        self.queue = queue
        self.rate_limit = rate_limit
        self.tr = tr
        self.trf = trf


_CTX: Any = None


def use(ctx: TaskContext) -> None:
    """Bind the routes to the master (called from main at import)."""
    global _CTX
    _CTX = ctx


@app.get("/get-task")
def get_task(worker_id: str, session: str | None = None):
    with _CTX.lock:
        # Knowing worker_id is not enough: the number is public, the session is not
        _CTX.auth_worker(worker_id, session)
        if _CTX.cfg.get("enable_templates"):
            # v30.1-only node: the chain is built by templates, and a v30 task
            # block would be a second dataset generator on the same chain.
            return {"status": "empty", "reason": "templates_only"}

        if _CTX.state.paused:
            return {"status": "paused",
                    "message": _CTX.tr("master is paused: no tasks are issued")}
        if _CTX.busy.is_set():
            return {"status": "busy", "retry_after_sec": 5,
                    "message": _CTX.tr("master is assembling the chain - no tasks "
                                  "are issued")}
        if _CTX.syncing is not None and _CTX.syncing():
            return {"status": "busy", "retry_after_sec": 5,
                    "message": _CTX.tr("master is syncing with peers - no tasks "
                                  "are issued")}
        if _CTX.head_verified is not None and not _CTX.head_verified():
            return {"status": "busy", "retry_after_sec": 5,
                    "message": _CTX.tr("master is verifying the chain head - no "
                                  "tasks are issued")}

        # Stuck-task check (Watchdog): lost workers and the hard timeout
        now = time.time()
        _CTX.expire_tasks(now)
        limit = _CTX.task_timeout()

        # One task per worker: until it is submitted or times out, no new one
        for sid, info in list(_CTX.state.active_tasks.items()):
            if info["worker_id"] != worker_id:
                continue
            digest = (hashlib.sha256(session.encode()).hexdigest()
                      if session else None)
            if (digest and info.get("session_digest")
                    and info["session_digest"] != digest
                    and _CTX.reclaim is not None):
                # Another PROCESS with the same worker id (a restart that did not
                # reconnect, or two copies of one wallet): the task belongs to a
                # session that cannot answer it, while this process keeps the
                # worker heartbeat alive - so the lease never expires and the
                # task would block issuing for task_timeout_sec (2 h). Take it
                # back and issue fresh work to the caller.
                log.event(f"[Master] <- {sid} taken from {worker_id}: another "
                          f"session holds it (worker restarted)",
                          event="task.reclaimed_session", task=sid,
                          worker=worker_id)
                _CTX.reclaim(worker_id, _CTX.tr("worker restarted"))
                continue
            age = round(time.time() - info["time_sent"], 1)
            return {
                "status": "busy",
                "struct_id": sid,
                "age_sec": age,
                "retry_after_sec": max(0, int(limit - age)),
            }

        if not _CTX.state.pending_tasks and taskqueue.schedule_enabled(_CTX.cfg):
            # The stage is not finished yet (refusals/timeouts) - top up tasks of the same size
            stage = _CTX.queue.stage_now(_CTX.cfg)
            if stage["done"] < stage["blocks"]:
                _CTX.queue.refill(_CTX.cfg, stage, len(_CTX.state.registered_workers))

        if not _CTX.state.pending_tasks:
            return {"status": "empty", "message": _CTX.tr("no tasks available")}

        _CTX.rate_limit("task", worker_id)
        task = _CTX.state.pending_tasks.pop(0)
        struct_id = task["struct_id"]

        # The MASTER builds the geometry: the worker receives ready coordinates and
        # atom species. So closeness to the template/seed is verifiable
        # (see verify_state_payload) instead of trusting the worker.
        # Block dimension is set by height (v6): 3D, 2D, 3D, 2D...
        # It used to depend on a local task counter, and two masters issued
        # different dims at one height - impossible to check.
        height = chain_mod.next_seq(_CTX.cfg["output_dir"]) - 1
        task["dim"] = consensus.dim_for_height(
            height,
            _CTX.cfg.get("atom_diameter"),
            int(_CTX.cfg.get("formula_size") or 1),
            n_atoms=_CTX.queue.stage_now(_CTX.cfg)["n_atoms"])
        try:
            issued = master_geometry.issue_geometry(task, _CTX.cfg["output_dir"],
                                                    _CTX.cfg)
        except Exception as e:  # noqa: BLE001
            _CTX.state.pending_tasks.insert(0, task)
            log.event(f"[Master] FAIL could not build geometry for {struct_id}: {e}",
                      event="task.geometry_failed", level="error", task=struct_id)
            raise HTTPException(status_code=503,
                                detail=_CTX.trf("task geometry was not built: {err}",
                                           err=e))

        task_payload = {
            "struct_id": struct_id,
            "n_atoms": task["n_atoms"],
            "dim": task["dim"],
            "attempts": task.get("attempts", 0),
            # seed the master used to build the geometry (for reproducibility)
            "seed": issued["seed"],
            "nonce": issued["nonce"],
            "prev_id": issued["prev_id"],
            "geometry": issued["coords"],
            "species": issued["species"],
            "cfg": taskqueue.task_cfg_payload(_CTX.cfg),
        }
        # The first COMPUTED block (legacy seq 1, or seq 2 after the special
        # genesis) is composite: the worker also computes one isolated atom per
        # element; the master compares the values with its own runs.
        if genesis_mod.first_computed(_CTX.cfg):
            chem = _CTX.cfg.get("chemistry") or {}
            task_payload["isolated_atoms"] = [
                {"element": sym,
                 "potential": str((chem.get(sym) or {}).get("potential")
                                  or get_potential(sym))}
                for sym in (_CTX.cfg.get("composition") or {})]

        _CTX.state.active_tasks[struct_id] = {
            "task": task,
            "time_sent": now,
            "worker_id": worker_id,
            # Only the session that received the task may keep it: a different
            # session of the same worker id means the process was replaced.
            "session_digest": (hashlib.sha256(session.encode()).hexdigest()
                               if session else None),
            # reference for comparison: a different return means it is not our task
            "geometry": issued["coords"],
            "species": issued["species"],
            "seed": issued["seed"],
            "nonce": issued["nonce"],
            "prev_id": issued["prev_id"],
        }

        log.event(f"Worker [{worker_id}] got task {struct_id}: "
                  f"n={task['n_atoms']}, dim={task['dim']}, seed={issued['seed']}, "
                  f"element {_CTX.cfg['element']} ({_CTX.cfg['potential']})"
                  + f" | Queued: {len(_CTX.state.pending_tasks)} | At workers: {len(_CTX.state.active_tasks)}",
                  event="task.issued", worker=worker_id, task=struct_id,
                  n_atoms=task["n_atoms"], dim=task["dim"], seed=issued["seed"])
        return {"status": "ok", "task": task_payload}
