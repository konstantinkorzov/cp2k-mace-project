"""Explicit context of the master's routes.

The routes still live in src/master/main.py and reach module-level objects there.
This object carries what a route needs, so a function moved to dftnet.master.*
keeps a stable signature and no hidden globals: config, state containers, the
chain handle, the queue lock, the busy flag and the callbacks that stay in main
(persistence, requeueing, catch-up, verification).
"""

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class MasterContext:
    """What a master route needs, passed in instead of reached globally."""

    cfg: dict
    state: Any
    chain: Any
    lock: Any
    busy: Any
    verify: Callable
    verify_slot: Callable
    verify_busy: type
    persist: Callable
    requeue_or_fail: Callable
    mark_completed: Callable
    catch_up: Callable
    task_timeout: Callable
    soft_kinds: tuple
    quota_ok: Callable
    quota_reason: Callable
    ready_binding: Callable
    http_error: Callable
    tr: Callable
    trf: Callable
