"""The normal acceptance path of a submitted result.

The route (src/master/main.py::submit_result) validates the session and the
struct_id and dispatches; this module takes the task off the books, verifies the
payload, writes the files and answers the worker. Everything it needs comes in
MasterContext, so the module reaches no globals of the entry point.
"""

import traceback

from ..core import reasons as rc
from . import acceptance


def accept_normal(ctx, result, sid: str, w_id: str) -> dict:
    """The task was issued by this master: verify, write, answer.

    A busy master does not accept the work but also does not take the task away:
    it stays with the worker and returns to the queue on the task timeout.
    """
    lock, state = ctx.lock, ctx.state
    with lock:
        if sid not in state.active_tasks:
            print(f"[Master] Got a result for an unknown or expired task {sid} from worker {w_id}")
            return {"status": "not_found"}
        info = state.active_tasks[sid]
        task_data = info["task"]

        # The master is building the chain: the work is not accepted, but the task is NOT
        # removed - it stays with the worker and returns to the queue on the task
        # timeout.
        if ctx.busy.is_set():
            print(f"[Master] busy syncing: {sid} stays with worker {w_id}, "
                  f"busy reply; will return on timeout {ctx.task_timeout()} s")
            return {"status": "busy", "reason": "master is syncing"}

        state.active_tasks.pop(sid)
        state.verifying_tasks.add(sid)
        if info["worker_id"] != w_id:
            # The task was issued to another worker - the result is not accepted
            state.verifying_tasks.discard(sid)
            ctx.requeue_or_fail(
                task_data, ctx.trf("result from a foreign worker {wid}", wid=w_id))
            print(f"[Master] FAIL {w_id} sent a result for task {sid}, "
                  f"issued to worker {info['worker_id']} - rejected")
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
                    # The frame is in the dataset, but there is no block - the reward was not paid.
                    # Do not present it as accepted: the worker must see the work was not credited
                    # (audit 6, F7).
                    state.completed_tasks.discard(sid)
                    ctx.requeue_or_fail(task_data, ctx.trf(
                        "block not assembled: {reason}",
                        reason=block_info.get("reason")))
                    return {"status": "noblock", "kept": kept,
                            "reason": block_info.get("reason") or ctx.tr("block not assembled")}
                ctx.mark_completed(sid)
                print(f"[Master] OK worker [{w_id}] submitted result {sid}: "
                      f"verification passed ({kept})")
                return acceptance.accepted_response(verdict, block_info, kept)

            # Verification failed - the result is NOT written
            print(f"[Master] FAIL worker [{w_id}] sent a result for {sid} that did "
                  f"not pass verification. NOT written to files.")
            ctx.requeue_or_fail(task_data, verdict["reason"])
            return {"status": "rejected", "reason": verdict["reason"],
                    "code": verdict.get("code", rc.OK)}

    except Exception as e:
        traceback.print_exc()
        with lock:
            state.verifying_tasks.discard(sid)
            ctx.requeue_or_fail(task_data, f"master verification error: {e}")
        return {"status": "error", "reason": str(e)}

