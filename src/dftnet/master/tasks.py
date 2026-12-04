"""Task leases: expiry, attempts and returning tasks to the queue.

Policy over the AppState containers; the master passes its limits (lease,
hard timeout, attempt caps) and the failed-ids file on every call.

Counting:
  * a machine failure (OOM, SIGKILL, no CP2K) does not burn the attempt budget
    until max_soft - only real failures burn the task budget;
  * every counted failure re-issues the task with a NEW nonce: repeating a
    calculation that already failed is pointless and expensive;
  * after max_attempts the struct_id is banned (failed set + file).
"""

import os
import secrets
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..core import log


def mark_as_failed(struct_id: str, filepath: str | None) -> None:
    """Append a banned struct_id to the failed-ids file (one per line)."""
    if not filepath:
        return
    parent = os.path.dirname(filepath)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(filepath, "a", encoding="utf-8") as f:
        f.write(f"{struct_id}\n")


@dataclass(frozen=True)
class ExpiryPolicy:
    """When a task is lost, and what happens to it.

    One object instead of six arguments on every call: the watchdog, the routes
    and the tests get the same policy, and a half-wired call (one limit passed,
    another forgotten) is impossible. `timeout` is a callable, because the hard
    limit is read from config.json and may change on reload.
    """

    lease_sec: float
    timeout: Callable[[], float]
    failed_ids_file: str | None
    max_attempts: int
    max_soft: int
    trf: Callable[..., str]

    def expire(self, tasks: "TaskPolicy", now: float | None = None) -> list:
        """Expire the tasks of one book with this policy."""
        return tasks.expire(now, policy=self)


class TaskPolicy:
    """Leases and attempts for the tasks that are out at workers.

    The attempt policy (the failed-id file and the two caps) is bound once at
    construction: the entry point no longer passes three kwargs on every call,
    so the watchdog, the routes and the tests cannot be half-wired.
    """

    def __init__(self, state, *, failed_ids_file: str | None = None,
                 max_attempts: int = 5, max_soft: int = 20) -> None:
        self.state = state
        self.failed_ids_file = failed_ids_file
        self.max_attempts = int(max_attempts)
        self.max_soft = int(max_soft)

    # ---------------- lease ----------------

    def worker_last_seen(self, info: dict) -> float:
        """When the worker holding a task last showed signs of life."""
        rec = self.state.registered_workers.get(info["worker_id"]) or {}
        return max(float(rec.get("last_seen") or 0.0), float(info["time_sent"]))

    # ---------------- attempts ----------------

    def requeue_or_fail(self, task_data: dict, reason: str, *,
                        failed_ids_file: str | None = None,
                        max_attempts: int | None = None,
                        max_soft: int | None = None,
                        requeue_always: bool = False,
                        count_attempt: bool = True) -> None:
        """
        Returns the task to the queue or finally rejects it.
        Call only under task_queue_lock.

        count_attempt=False - the refusal came from the machine (OOM, SIGKILL,
        no CP2K), not from the geometry. Such refusals go to soft_failures with
        the max_soft cap.
        """
        state = self.state
        sid = task_data["struct_id"]
        failed_ids_file = (self.failed_ids_file if failed_ids_file is None
                           else failed_ids_file)
        max_attempts = self.max_attempts if max_attempts is None else max_attempts
        max_soft = self.max_soft if max_soft is None else max_soft

        if not count_attempt and not requeue_always:
            soft = int(task_data.get("soft_failures", 0)) + 1
            task_data["soft_failures"] = soft
            if soft < max_soft:
                # The next issue starts with ANOTHER geometry: nonce is part of
                # the seed. Repeating a failed run is pointless (C18).
                task_data["nonce"] = secrets.randbits(64)
                state.pending_tasks.append(task_data)
                log.event(f"[Master] <- {sid} returned to the queue without penalty "
                          f"(machine failure {soft}/{max_soft}): {reason}",
                          event="task.requeued", task=sid, soft=soft)
                return
            log.event(f"[Master] ! {sid}: soft refusals {soft} - cap reached, "
                      f"counting it as a normal attempt: {reason}",
                      event="task.soft_cap", level="warn", task=sid, soft=soft)

        task_data["attempts"] = int(task_data.get("attempts", 0)) + 1
        # Explicit (not random) geometry change on retry: the task references
        # its own nonce, and no future issue edit will make the network compute
        # the same diverging structure again.
        task_data["nonce"] = secrets.randbits(64)

        if not requeue_always and task_data["attempts"] >= max_attempts:
            state.failed_tasks.add(sid)
            mark_as_failed(sid, failed_ids_file)
            log.event(f"[Master] FAIL {sid} rejected finally after "
                      f"{task_data['attempts']} attempts: {reason}",
                      event="task.failed", level="warn", task=sid,
                      attempts=task_data["attempts"])
            return

        state.pending_tasks.append(task_data)
        log.event(f"[Master] <- {sid} returned to the queue "
                  f"(attempt {task_data['attempts']}/{max_attempts}, "
                  f"new geometry): {reason}",
                  event="task.requeued_attempt", task=sid,
                  attempts=task_data["attempts"])

    # ---------------- bulk return ----------------

    def requeue_worker(self, worker_id: str, reason: str, *,
                       failed_ids_file: str | None = None,
                       max_attempts: int | None = None,
                       max_soft: int | None = None) -> list:
        """Remove all tasks of the worker and return them (under task_queue_lock)."""
        state = self.state
        moved = [sid for sid, info in state.active_tasks.items()
                 if info["worker_id"] == worker_id]
        for sid in moved:
            info = state.active_tasks.pop(sid)
            log.event(f"[Master] <- {sid} taken from {worker_id}: {reason}",
                      event="task.reclaimed", task=sid, worker=worker_id)
            self.requeue_or_fail(info["task"], reason,
                                 failed_ids_file=failed_ids_file,
                                 max_attempts=max_attempts, max_soft=max_soft)
        return moved

    # ---------------- expiry ----------------

    def expire(self, now: float | None, *, policy: "ExpiryPolicy") -> list:
        """
        Returns tasks nobody can answer for any more:

            * the worker is silent longer than the lease (no heartbeat) -
              normal path; the task returns in ~3 minutes, not in a day;
            * a task hangs longer than the hard timeout - fallback safeguard.

        The limits and the file come in one `ExpiryPolicy` object: the master
        builds it once, so a test or the watchdog cannot pass half of the
        policy (TODO: `_expire_tasks` was exactly that half-wired wrapper).
        """
        state = self.state
        lease_sec = float(policy.lease_sec)
        timeout = float(policy.timeout())
        trf = policy.trf
        expired = []
        now = now if now is not None else time.time()
        with state.task_queue_lock:
            for sid, info in list(state.active_tasks.items()):
                silent = now - self.worker_last_seen(info)
                hard = now - info["time_sent"] > timeout
                if not hard and silent <= lease_sec:
                    continue
                state.active_tasks.pop(sid, None)
                reason = (trf("timeout {limit} s", limit=timeout) if hard
                          else trf("worker {wid} is silent for {silent} s",
                                   wid=info["worker_id"], silent=int(silent)))
                log.event(f"[Master Watchdog] Task {sid} (worker {info['worker_id']}): "
                          f"{reason} - returning to the queue",
                          event="task.watchdog", level="warn", task=sid,
                          worker=info["worker_id"])
                self.requeue_or_fail(info["task"], reason, requeue_always=hard,
                                     failed_ids_file=policy.failed_ids_file,
                                     max_attempts=policy.max_attempts,
                                     max_soft=policy.max_soft)
                expired.append(sid)
        return expired

_APP_POLICY: "TaskPolicy | None" = None


def app_policy(state: Any = None, **policy: Any) -> "TaskPolicy":
    """The single task book of this master (created on first use).

    The first caller (the entry point) supplies the node's attempt policy; the
    tests and the routes get the same object, so a limit changed in one place
    is the limit everywhere.
    """
    global _APP_POLICY
    if _APP_POLICY is None:
        if state is None:
            from .state import app_state
            state = app_state()
        _APP_POLICY = TaskPolicy(state, **policy)
    return _APP_POLICY

