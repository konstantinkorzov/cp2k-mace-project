#!/usr/bin/env python3
"""Atomic checkpoint state for the MACE pipeline with a backup copy.

The pipeline is long (training, BFGS/MD search per size, final CP2K per size).
Each finished stage is written atomically: a temporary file is fsynced and
renamed over the state, and the previous good state is kept as `.bak`. If the
process is killed or the container restarts, `load_state` falls back to the
backup and the pipeline continues from the last completed stage.
"""

import json
import os
import re
import time

STATE_VERSION = 1
BAK_SUFFIX = ".bak"


def safe_element(element) -> str:
    """A file-name-safe system name (same rule on the Python and panel sides)."""
    text = re.sub(r"[^A-Za-z0-9_.-]", "_", str(element or "system"))
    return text or "system"


def state_path(output_dir: str, element: str) -> str:
    return os.path.join(str(output_dir), f"mace_state_{safe_element(element)}.json")


def jsonable(value):
    """JSON-friendly copy: numpy scalars/arrays become plain Python values."""
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return jsonable(item())
        except Exception:  # noqa: BLE001 - fall through to tolist/str
            pass
    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        try:
            return jsonable(tolist())
        except Exception:  # noqa: BLE001
            pass
    return str(value)


def atomic_write_text(path: str, text: str) -> None:
    """Write via a fsynced temp file + rename (never a half-written file)."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}-{time.time_ns()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    os.replace(tmp, path)


def atomic_write_json(path: str, data) -> None:
    atomic_write_text(path, json.dumps(jsonable(data), ensure_ascii=False,
                                       indent=1, allow_nan=True))


def _copy_atomic(src: str, dst: str) -> None:
    with open(src, "rb") as f:
        data = f.read()
    parent = os.path.dirname(os.path.abspath(dst))
    os.makedirs(parent, exist_ok=True)
    tmp = f"{dst}.tmp-{os.getpid()}-{time.time_ns()}"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    os.replace(tmp, dst)


def save_state(path: str, state: dict) -> dict:
    """Atomically save state; keep the previous good file as `.bak`."""
    payload = dict(state)
    payload["version"] = STATE_VERSION
    payload["updated_at"] = time.time()
    text = json.dumps(jsonable(payload), ensure_ascii=False, indent=1,
                      allow_nan=True)
    if os.path.exists(path):
        try:
            _copy_atomic(path, path + BAK_SUFFIX)
        except OSError:
            pass
    atomic_write_text(path, text)
    return payload


def load_state(path: str):
    """(state, file) from the main state or its backup; (None, None) if none."""
    for cand in (path, path + BAK_SUFFIX):
        try:
            with open(cand, "r", encoding="utf-8") as f:
                data = json.load(f)
            if (isinstance(data, dict)
                    and int(data.get("version") or 0) == STATE_VERSION):
                if cand != path:
                    # Restore the main state from the backup as well.
                    try:
                        _copy_atomic(cand, path)
                    except OSError:
                        pass
                return data, cand
        except (OSError, ValueError, TypeError):
            continue
    return None, None


def remove_state(path: str) -> None:
    for cand in (path, path + BAK_SUFFIX):
        try:
            os.remove(cand)
        except OSError:
            pass
