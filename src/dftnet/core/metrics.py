"""Append-only NDJSON metrics for measurements used in the papers.

Why this exists: a paper evaluation needs wall-clock times, SCF step counts
and outcomes that are easy to aggregate without parsing human log sentences.
Each record is one JSON object per line in `<output_dir>/metrics.jsonl`:

    {"ts": "2026-12-21T00:00:00Z", "ts_unix": 1797..., "event": "verify.result",
     "scope": "accept", "ok": false, "code": 4029, ...}

The writer is used by the master (acceptance, verification, block assembly);
the worker's SCF measurements live in `results/scf_stats.jsonl`, not here.
The writer never raises: a metrics failure must not fail a request or a block.
The path is passed by the caller (the module reads no config and no
environment); the file is opened for appending under a module lock so a
thread pool of verifiers cannot interleave one line through another.
Field values and line length are bounded and the file is rotated at
METRICS_MAX_BYTES, so attacker-controlled fields cannot exhaust the disk.
"""

import json
import math
import os
import threading
import time
from typing import Any

from . import log

METRICS_FILE = "metrics.jsonl"
# Rotate the active file at 32 MiB into metrics.jsonl.1 (one backup): the
# total metrics storage is bounded by ~64 MiB per node output directory.
METRICS_MAX_BYTES = 32 * 1024 * 1024
METRICS_MAX_STR = 256
METRICS_MAX_LINE_BYTES = 4096
_LOCK = threading.Lock()


def metrics_path(out_dir: str) -> str:
    """Path of the metrics file inside a node's output directory."""
    return os.path.join(out_dir, METRICS_FILE)


def _text(value: Any, limit: int = METRICS_MAX_STR) -> str:
    """Bounded UTF-8-safe text: lone surrogates become replacement chars."""
    try:
        text = value if isinstance(value, str) else str(value)
    except Exception:  # noqa: BLE001 - a metric field must never raise
        return "<unprintable>"
    text = text[:limit]
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = text.encode("utf-8", "replace").decode("utf-8")
    return text


def _safe(value: Any) -> Any:
    """JSON-friendly, bounded copy of one field (numbers, strings, bools, None)."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        if -10**18 <= value <= 10**18:
            return value
        return _text(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else _text(value, 64)
    if isinstance(value, str):
        return _text(value)
    return _text(value)


def record(out_dir: str, event: str, **fields: Any) -> bool:
    """Append one metric record to `<out_dir>/metrics.jsonl` (never raises).

    Args:
        out_dir: the master chain output directory (the worker's SCF numbers
            live in results/scf_stats.jsonl and are not written here); the
            caller passes it explicitly.
        event: stable name, e.g. "verify.result", "verify.peer", "block".
        **fields: numeric or string measurements; None fields are omitted.

    Returns:
        True when the line was written, False when the file is unavailable.
    """
    if not out_dir or not event:
        return False
    try:
        stamp = time.time()
        row: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp)),
            "ts_unix": round(stamp, 3),
            "event": _text(event),
        }
        for key, value in fields.items():
            if value is not None:
                row[_text(key, 64)] = _safe(value)
        line = json.dumps(row, ensure_ascii=False, sort_keys=True,
                          allow_nan=False)
        if len(line.encode("utf-8")) > METRICS_MAX_LINE_BYTES:
            row = {"ts": row["ts"], "ts_unix": row["ts_unix"],
                   "event": row["event"], "truncated": True}
            line = json.dumps(row, ensure_ascii=False, sort_keys=True,
                              allow_nan=False)
        path = metrics_path(out_dir)
        with _LOCK:
            os.makedirs(out_dir, exist_ok=True)
            try:
                rotate = os.path.exists(path) and os.path.getsize(path) >= int(
                    METRICS_MAX_BYTES)
            except OSError:
                rotate = False
            if rotate:
                backup = path + ".1"
                try:
                    os.replace(path, backup)
                except OSError:
                    with open(path, "w", encoding="utf-8"):
                        pass
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        return True
    except (OSError, ValueError, TypeError, UnicodeError) as e:
        # Metrics are diagnostics: a broken path must not fail the node.
        log.event(f"[Metrics] cannot write {event}: {e}",
                  event="metrics.write_failed", level="debug")
        return False
