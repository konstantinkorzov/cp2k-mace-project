"""Append-only NDJSON metrics for measurements used in the papers.

Why this exists: a paper evaluation needs wall-clock times, SCF step counts
and outcomes that are easy to aggregate without parsing human log sentences.
Each record is one JSON object per line in `<output_dir>/metrics.jsonl`:

    {"ts": "2026-12-21T00:00:00Z", "ts_unix": 1797..., "event": "verify.result",
     "scope": "accept", "ok": false, "code": 4029, ...}

The writer never raises: a metrics failure must not fail a request or a block.
The path is passed by the caller (the module reads no config and no
environment); the file is opened for appending under a module lock so a
thread pool of verifiers cannot interleave one line through another.
"""

import json
import os
import threading
import time
from typing import Any

from . import log

METRICS_FILE = "metrics.jsonl"
_LOCK = threading.Lock()


def metrics_path(out_dir: str) -> str:
    """Path of the metrics file inside a node's output directory."""
    return os.path.join(out_dir, METRICS_FILE)


def _safe(value: Any) -> Any:
    """JSON-friendly copy of one field: numbers, strings, bools, None or str."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def record(out_dir: str, event: str, **fields: Any) -> bool:
    """Append one metric record to `<out_dir>/metrics.jsonl` (never raises).

    Args:
        out_dir: the node output directory (the master chain directory or the
            worker results root); the caller passes it explicitly.
        event: stable name, e.g. "verify.result", "verify.peer", "block".
        **fields: numeric or string measurements; None fields are omitted.

    Returns:
        True when the line was written, False when the file is unavailable.
    """
    if not out_dir or not event:
        return False
    stamp = time.time()
    row: dict[str, Any] = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp)),
        "ts_unix": round(stamp, 3),
        "event": str(event),
    }
    for key, value in fields.items():
        if value is not None:
            row[key] = _safe(value)
    line = json.dumps(row, ensure_ascii=False, sort_keys=True)
    try:
        with _LOCK:
            os.makedirs(out_dir, exist_ok=True)
            with open(metrics_path(out_dir), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        return True
    except (OSError, ValueError) as e:
        # Metrics are diagnostics: a broken path must not fail the node.
        log.event(f"[Metrics] cannot write {event}: {e}",
                  event="metrics.write_failed", level="debug")
        return False
