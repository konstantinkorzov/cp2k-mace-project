"""The normal acceptance path of a submitted result.

The route (src/master/main.py::submit_result) validates the session and the
struct_id and dispatches; this module takes the task off the books, verifies the
payload, writes the files and answers the worker. Everything it needs comes in
MasterContext, so the module reaches no globals of the entry point.
"""

import json
import re
import traceback

import numpy as np

from .. import chain as chain_mod
from ..core import log
from ..core import reasons as rc
from ..protocol import consensus
from . import acceptance, verification
from . import geometry as master_geometry


def accept_normal(ctx, result, sid: str, w_id: str) -> dict:
    """The task was issued by this master: verify, write, answer.

    A busy master does not accept the work but also does not take the task away:
    it stays with the worker and returns to the queue on the task timeout.
    """
    lock, state = ctx.lock, ctx.state
    with lock:
        if sid not in state.active_tasks:
            log.event(f"[Master] Got a result for an unknown or expired task {sid} "
                      f"from worker {w_id}",
                      event="submit.unknown_task", level="warn", code=rc.STALE_TASK,
                      task=sid, worker=w_id)
            return {"status": "not_found"}
        info = state.active_tasks[sid]
        task_data = info["task"]

        # The master is building the chain: the work is not accepted, but the task is NOT
        # removed - it stays with the worker and returns to the queue on the task
        # timeout.
        if ctx.busy.is_set():
            log.event(f"[Master] busy syncing: {sid} stays with worker {w_id}, "
                      f"busy reply; will return on timeout {ctx.task_timeout()} s",
                      event="submit.busy", level="warn", task=sid, worker=w_id)
            return {"status": "busy", "reason": "master is syncing"}

        state.active_tasks.pop(sid)
        state.verifying_tasks.add(sid)
        if info["worker_id"] != w_id:
            # The task was issued to another worker - the result is not accepted
            state.verifying_tasks.discard(sid)
            ctx.requeue_or_fail(
                task_data, ctx.trf("result from a foreign worker {wid}", wid=w_id))
            log.event(f"[Master] FAIL {w_id} sent a result for task {sid}, "
                      f"issued to worker {info['worker_id']} - rejected",
                      event="submit.foreign_worker", level="warn",
                      task=sid, worker=w_id, issued_to=info["worker_id"])
            return {"status": "rejected", "reason": "worker mismatch"}

    try:
        # --- Chain head changed: the result would not be accepted anyway ---
        # The check is cheap and runs BEFORE the CP2K run.
        if info.get("prev_id"):
            tip = ctx.chain.previous_hash(ctx.cfg["output_dir"],
                                          ctx.chain.next_seq(ctx.cfg["output_dir"]))
            if info["prev_id"] != tip:
                with lock:
                    state.verifying_tasks.discard(sid)
                    ctx.requeue_or_fail(task_data, ctx.tr("the chain head changed"))
                return {"status": "rejected", "reason": "stale head"}

        # --- Calculation failure: return the task to the queue (or reject it) ---
        # The worker reports a reason (reason_kind). "system" is a machine failure
        # (OOM/SIGKILL, no CP2K, timeout): the task is not at fault, the attempt budget
        # is not burned. Otherwise one weak worker blacklists work for the whole network.
        if not result.success:
            data = result.data or {}
            reason, kind = acceptance.failure_reason(data, ctx.soft_kinds, ctx.tr)
            with lock:
                state.verifying_tasks.discard(sid)
                ctx.requeue_or_fail(task_data,
                                    f"worker failure ({kind}): {reason}",
                                    count_attempt=kind not in ctx.soft_kinds)
            return {"status": "rejected", "reason": reason, "reason_kind": kind}

        # --- Acceptance: by state file (-RESTART.wfn) only ---
        payload = dict(result.data or {})
        # See above: the request body must not change the author of the work.
        payload["worker_id"] = str(w_id)

        # The reference is the geometry the master issued (info), not the submitted one.
        # The comparison is cheap; only after it the last DFT steps run.
        task_data["_nonce"] = info.get("nonce", 0)
        try:
            with ctx.verify_slot():
                verdict = ctx.verify(ctx.cfg, task_data, payload,
                                     issued=info, quota_kind="normal")
        except ctx.verify_busy as busy:
            with lock:
                state.verifying_tasks.discard(sid)
                ctx.requeue_or_fail(task_data, ctx.tr("master is busy verifying"))
            return {"status": "busy", "reason": str(busy)}
        persist = ctx.persist

        # The network - before the lock: a hung peer must not hold the queue.
        cu = ctx.catch_up()

        with lock:
            state.verifying_tasks.discard(sid)
            if verdict["valid"]:
                # The head may have changed while verification ran (minutes to hours):
                # a block on the old prev_id cannot be built - return the task.
                tip = ctx.chain.previous_hash(ctx.cfg["output_dir"],
                                              ctx.chain.next_seq(ctx.cfg["output_dir"]))
                if info.get("prev_id") and info["prev_id"] != tip:
                    ctx.requeue_or_fail(
                        task_data, ctx.tr("the head changed during verification"))
                    return {"status": "rejected", "reason": "stale head"}
                block_info: dict = {}
                kept = persist(task_data, payload, verdict,
                               block_info=block_info, sync=cu)
                if not block_info.get("block"):
                    # No block - write_verified returns before the dataset record, so the
                    # frame is not written either, and the reward was not paid.
                    # Do not present it as accepted: the worker must see the work was not
                    # credited (audit 6, F7).
                    state.completed_tasks.discard(sid)
                    ctx.requeue_or_fail(task_data, ctx.trf(
                        "block not assembled: {reason}",
                        reason=block_info.get("reason")))
                    return {"status": "noblock", "kept": kept,
                            "reason": block_info.get("reason") or ctx.tr("block not assembled")}
                ctx.mark_completed(sid)
                log.event(f"[Master] OK worker [{w_id}] submitted result {sid}: "
                          f"verification passed ({kept})",
                          event="submit.accept", task=sid, worker=w_id)
                return acceptance.accepted_response(verdict, block_info, kept)

            # Verification failed - the result is NOT written
            log.event(f"[Master] FAIL worker [{w_id}] sent a result for {sid} that did "
                      f"not pass verification. NOT written to files.",
                      event="submit.verify_failed", level="warn", task=sid, worker=w_id,
                      code=verdict.get("code", rc.OK))
            ctx.requeue_or_fail(task_data, verdict["reason"])
            return {"status": "rejected", "reason": verdict["reason"],
                    "code": verdict.get("code", rc.OK)}

    except Exception as e:
        traceback.print_exc()
        with lock:
            state.verifying_tasks.discard(sid)
            ctx.requeue_or_fail(task_data, f"master verification error: {e}")
        return {"status": "error", "reason": str(e)}




def accept_ready(ctx, result, sid: str, w_id: str) -> dict:
    """Ready result: the worker computed work for another master's task.

    The frame must be work for the HEAD of this master: the pair (prev_id, nonce)
    defines the geometry, so dedup and quota run before the geometry is generated
    (audit-19, H-05). Everything comes in MasterContext: the ready binding and the
    quota windows are still assembled in main.
    """
    lock, state = ctx.lock, ctx.state
    if w_id not in state.registered_workers:
        raise ctx.http_error(400, ctx.tr("unknown worker - call "
                                         "/register-worker first"))
    if ctx.busy.is_set():
        return {"status": "busy", "reason": "master is syncing"}

    payload = dict(result.data or {})
    # worker_id comes only from the verified session: otherwise the request
    # body reassigns the reward and frame attribution to another worker.
    payload["worker_id"] = str(w_id)
    if sid in state.completed_tasks:
        return {"status": "accepted", "kept": "already", "energy_ev": None}

    # The frame must be work for the HEAD of this master: the pair (prev_id, nonce)
    # defines the geometry, and without this binding ready is any frame at the
    # master's expense that also cannot be put into a block.
    # Dedup and quota run BEFORE geometry generation (audit-19, H-05).
    key, key_why = acceptance.ready_key_from(payload, ctx.tr)
    if key_why:
        return {"status": "rejected", "reason": key_why,
                "code": rc.INVALID_PAYLOAD}
    if state.ready_seen_check(key):
        return {"status": "accepted", "kept": "already", "energy_ev": None}
    prev_reason = state.ready_rejection(key)
    if prev_reason:
        return {"status": "rejected", "reason": prev_reason}
    state.ready_mark(key)   # dedup (prev_id, nonce), not quota
    if not ctx.quota_ok(str(w_id), "ready"):
        state.ready_unmark(key)
        return {"status": "rejected", "reason": ctx.quota_reason(),
                "reason_kind": "quota", "code": rc.QUOTA}

    issued, task_data, why, why_code = ctx.ready_binding(payload, sid)
    if why:
        state.ready_unmark(key)
        log.event(f"[Master] FAIL ready result {sid} from {w_id}: {why}",
                  event="submit.ready_unbound", level="warn", task=sid, worker=w_id,
                  code=why_code)
        return {"status": "rejected", "reason": why, "code": why_code}

    payload["seed"] = issued["seed"]
    payload.setdefault("species", issued["species"])
    block_info: dict = {}
    state.verifying_tasks.add(sid)
    try:
        try:
            with ctx.verify_slot():
                # The quota was already charged above - before geometry generation.
                verdict = ctx.verify(ctx.cfg, task_data, payload,
                                     issued=issued, quota_kind=None)
        except ctx.verify_busy as busy:
            state.verifying_tasks.discard(sid)
            state.ready_unmark(key)     # the attempt did not happen - do not burn the quota
            return {"status": "busy", "reason": str(busy)}
        state.verifying_tasks.discard(sid)
        if not verdict["valid"]:
            # The refusal is proven by verification - no point repeating it: remember
            # the reason so a retry does not run CP2K and generation again.
            state.ready_reject(key, verdict["reason"])
            state.ready_unmark(key)
            log.event(f"[Master] FAIL ready result {sid} from {w_id} rejected: "
                      f"{verdict['reason']}",
                      event="submit.ready_rejected", level="warn", task=sid, worker=w_id,
                      code=verdict.get("code", rc.OK))
            return {"status": "rejected", "reason": verdict["reason"],
                    "code": verdict.get("code", rc.OK)}

        # The block is written under the same lock as the normal path: the head must not
        # move while verification runs (a CP2K run is minutes), and two threads must not
        # build two blocks at one height.
        cu = ctx.catch_up()          # network - before the lock
        with lock:
            tip = ctx.chain.previous_hash(ctx.cfg["output_dir"],
                                          ctx.chain.next_seq(ctx.cfg["output_dir"]))
            if tip != issued["prev_id"]:
                state.ready_unmark(key)
                log.event(f"[Master] FAIL ready result {sid}: the head moved, "
                          f"block not assembled",
                          event="submit.stale_head", level="warn", task=sid,
                          code=rc.HEAD_MISMATCH)
                return {"status": "stale",
                        "reason": ctx.tr("the master head changed during "
                                         "verification"),
                        "code": rc.HEAD_MISMATCH}
            kept = ctx.persist(task_data, payload, verdict,
                               block_info=block_info, sync=cu)
            has_block = bool(block_info.get("block"))
            if has_block:
                state.active_tasks.pop(sid, None)
                ctx.mark_completed(sid)

        if not has_block:
            # No block - the frame is not written, the task is not marked accepted:
            # the worker gets noblock and carries the work to another master
            # (audit 10, M2).
            state.ready_unmark(key)
            log.event(f"[Master] FAIL ready result {sid}: block not assembled - noblock",
                      event="submit.noblock", level="warn", task=sid, worker=w_id)
            return {"status": "noblock", "kept": kept,
                    "reason": block_info.get("reason") or ctx.tr("block not assembled")}

        log.event(f"[Master] OK ready result {sid} from {w_id} accepted ({kept}), "
                  f"block {block_info.get('block')}",
                  event="submit.accept_ready", task=sid, worker=w_id,
                  block=block_info.get("block"))
        return acceptance.accepted_response(
            verdict, block_info, kept,
            reason_if_no_block=ctx.tr("block not assembled"))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        state.verifying_tasks.discard(sid)
        if not block_info.get("block"):
            state.ready_unmark(key)     # no block - let the worker retry
        return {"status": "error", "reason": str(e)}


def tx_shape_problem(tx: dict, *, tr, trf) -> str | None:
    """Cheap check of the transaction SHAPE before reading the chain.

    validate_tx() needs the UTXO, and building it is the most expensive part of
    /tx/submit. Garbage (wrong type, no inputs, a string amount) is rejected
    here, before it reaches the disk.
    """
    if not isinstance(tx, dict):
        return tr("tx is not an object")
    # Known fields only: an 8 MB "pad" changes txid and inflates the block
    # (audit-11, F-01).
    shape = chain_mod.tx_shape_problems(tx)
    if shape:
        return "; ".join(shape[:2])
    if tx.get("type") != "transfer":
        return tr("transaction is not a transfer")
    inputs = tx.get("inputs")
    if not isinstance(inputs, list) or not inputs:
        return tr("no inputs")
    if len(inputs) > chain_mod.MAX_INPUTS_PER_TX:
        return trf("too many inputs ({n})", n=len(inputs))
    for i in inputs:
        if not isinstance(i, dict):
            return tr("input is not an object")
        tid = i.get("txid")
        if not isinstance(tid, str) or not re.fullmatch(r"[0-9a-f]{64}", tid):
            return tr("input txid is not 64 hex")
        if type(i.get("vout")) is not int or i["vout"] < 0:
            return tr("input vout is not an integer >= 0")
    # The tx body goes to the mempool and the block as is: an arbitrary
    # "padding" field of up to 8 MB inflated memory and mempool.json (audit-10, M3).
    try:
        size = len(json.dumps(tx, separators=(",", ":")))
    except (TypeError, ValueError):
        return tr("tx does not serialize")
    if size > chain_mod.MAX_TX_BYTES:
        return trf("tx is larger than {max} bytes ({size})",
                   max=chain_mod.MAX_TX_BYTES, size=size)
    outputs = tx.get("outputs")
    if not isinstance(outputs, list) or not outputs:
        return tr("no outputs")
    if len(outputs) > chain_mod.MAX_OUTPUTS_PER_TX:
        return trf("too many outputs ({n})", n=len(outputs))
    for o in outputs:
        if not isinstance(o, dict):
            return tr("output is not an object")
        if type(o.get("value")) is not int:
            return tr("output value is not an integer")
        policy_problems = chain_mod.policy_problems(o.get("policy"))
        if policy_problems:
            return policy_problems[0]
    return None


def ready_binding(payload: dict, sid: str, *, cfg: dict, chain, stage_now,
                  tr, trf) -> tuple:
    """Bind a ready result to the chain head (work is (prev_id, nonce)).

    Work in this network is the pair (prev_id, nonce): it uniquely defines the
    geometry via seed(prev_id, nonce). A ready frame is checked by the same
    rules as our own block: prev_id == master head, n_atoms by schedule,
    geometry == Generate(seed(prev_id, nonce)).

    Returns (issued, task_data, reason, code): `issued` is the reference for
    verify_state_payload, so the further checks are the normal path.
    """
    prev_id = str(payload.get("prev_id") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", prev_id):
        return None, None, tr("no prev_id (64 hex) in the ready result"), \
            rc.INVALID_PAYLOAD
    raw_nonce = payload.get("nonce")
    if isinstance(raw_nonce, bool) or not isinstance(raw_nonce, (int, str)):
        return None, None, tr("no nonce in the ready result"), \
            rc.INVALID_PAYLOAD
    try:
        nonce = int(raw_nonce)
    except (TypeError, ValueError):
        return None, None, tr("no nonce in the ready result"), \
            rc.INVALID_PAYLOAD
    if not 0 <= nonce < (1 << 64):
        return None, None, tr("nonce is outside the uint64 range"), \
            rc.INVALID_PAYLOAD
    try:
        n_atoms = int(payload.get("n_atoms") or 0)
    except (TypeError, ValueError):
        return None, None, tr("n_atoms is not a number"), \
            rc.INVALID_PAYLOAD
    if not 1 <= n_atoms <= consensus.MAX_TASK_ATOMS:
        return None, None, trf("n_atoms {n} is outside the range 1..{max}",
                               n=n_atoms, max=consensus.MAX_TASK_ATOMS), \
            rc.N_ATOMS_OUT_OF_RANGE
    # Dimension comes from height (consensus v6), not from the request body: the
    # worker sends geometry, and which one the network expects is decided by height.
    dim = consensus.dim_for_height(
        chain.next_seq(cfg["output_dir"]) - 1,
        cfg.get("atom_diameter"), int(cfg.get("formula_size") or 1),
        n_atoms=stage_now()["n_atoms"])
    geometry = payload.get("geometry")
    if not geometry:
        return None, None, tr("no geometry in the ready result"), \
            rc.INVALID_PAYLOAD
    if len(geometry) != n_atoms:
        return None, None, tr("geometry does not match n_atoms"), \
            rc.GEOMETRY_MISMATCH
    stale = verification.stale_reason(cfg, n_atoms, trf=trf)
    if stale:
        return None, None, stale, rc.STALE_TASK

    tip = chain.previous_hash(cfg["output_dir"],
                              chain.next_seq(cfg["output_dir"]))
    if prev_id != tip:
        return None, None, tr("prev_id does not match the master head: work "
                              "for an old head - look for a master with this "
                              "head"), rc.HEAD_MISMATCH

    try:
        issued = master_geometry.issue_geometry(
            {"n_atoms": n_atoms, "dim": dim, "nonce": nonce},
            cfg["output_dir"], cfg)
    except Exception as e:  # noqa: BLE001
        return None, None, trf("geometry for (prev_id, nonce) cannot be "
                               "built: {err}", err=e), rc.GEOMETRY_MISMATCH

    try:
        coords = np.asarray(geometry, dtype=np.float64)
    except (TypeError, ValueError):
        return None, None, tr("geometry cannot be converted to numbers"), \
            rc.GEOMETRY_MISMATCH
    same, why = verification.same_geometry(coords, payload.get("species"), issued,
                                           trf=trf)
    if not same:
        return None, None, trf("the ready frame is not from "
                               "seed(prev_id, nonce): {why}", why=why), \
            rc.GEOMETRY_MISMATCH

    task_data = {"struct_id": sid, "task_index": -1, "n_atoms": n_atoms,
                 "dim": dim, "attempts": 0, "_nonce": nonce}
    return issued, task_data, None, rc.OK
