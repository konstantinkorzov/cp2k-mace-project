#!/usr/bin/env python3
"""Operator controls of the MACE pipeline: pause and retry requests.

Pause is one flag file in the pipeline's output directory. The panel creates
it (`/api/mace/pause`); the pipeline waits at the next boundary (before a size,
a final CP2K run or a retry rung) and the running CP2K process is stopped with
SIGSTOP by the worker's run loop (cfg["pause_file"]). Removing the file
resumes the same process: nothing is lost, the checkpoint is not touched.

A retry request is a small JSON file (`mace_retry_<safe>.json`): the panel
runs one MACE pipeline at a time, so when one is already running it queues the
sizes to retry here and the running pipeline drains the queue in its final
CP2K stage. A retry started with nothing running reads the same requests.
"""

import json
import os
import time

from checkpoint import atomic_write_json, safe_element

PAUSE_PREFIX = "mace_pause_"
RETRY_PREFIX = "mace_retry_"
WAIT_POLL_SEC = 1.0


def pause_path(output_dir, element) -> str:
    """Flag file seen by the pipeline and by the panel (same name rule)."""
    safe = safe_element(element)
    return os.path.join(str(output_dir), f"{PAUSE_PREFIX}{safe}.flag")


def is_paused_path(path) -> bool:
    return bool(path) and os.path.exists(str(path))


def set_paused(output_dir, element, paused: bool) -> bool:
    """Create or remove the pause flag; returns whether pause is now active."""
    path = pause_path(output_dir, element)
    if paused:
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        atomic_write_json(path, {"paused": True, "at": time.time()})
    else:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
    return is_paused_path(path)


def wait_if_paused(path, log=print, poll: float = WAIT_POLL_SEC) -> float:
    """Block while the flag file exists; returns the seconds spent waiting.

    A pipeline that is stopped while paused leaves the flag in place on
    purpose: a restart must not silently ignore the operator's pause.
    """
    if not path:
        return 0.0
    waited = 0.0
    told = False
    while os.path.exists(str(path)):
        if not told:
            log("  paused: waiting for the panel to resume")
            told = True
        time.sleep(poll)
        waited += poll
    if told:
        log(f"  resumed after {int(waited)} s paused")
    return waited


def retry_path(output_dir, element) -> str:
    safe = safe_element(element)
    return os.path.join(str(output_dir), f"{RETRY_PREFIX}{safe}.json")


def _read_retry_sizes(path) -> list:
    try:
        with open(str(path), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return []
    raw = data.get("sizes") if isinstance(data, dict) else data
    out = []
    for item in (raw or []):
        try:
            n = int(item)
        except (TypeError, ValueError):
            continue
        if n > 0 and n not in out:
            out.append(n)
    return sorted(out)


def pending_retry_sizes(path) -> list:
    """Sizes waiting in the request queue, without removing the file."""
    return _read_retry_sizes(path)


def request_retry(output_dir, element, sizes) -> list:
    """Merge sizes into the retry queue; returns the whole queued list."""
    path = retry_path(output_dir, element)
    merged = sorted(set(_read_retry_sizes(path))
                    | {int(n) for n in (sizes or []) if int(n) > 0})
    atomic_write_json(path, {"sizes": merged, "at": time.time()})
    return merged


def clear_retry_requests(path) -> None:
    try:
        os.remove(str(path))
    except FileNotFoundError:
        pass


def take_retry_requests(path) -> list:
    """Take the queued sizes and remove the request file (one consumer)."""
    sizes = _read_retry_sizes(path)
    if os.path.exists(str(path)):
        clear_retry_requests(path)
    return sizes
