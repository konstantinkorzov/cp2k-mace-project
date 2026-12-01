"""One log line per event, human-readable by default, NDJSON on demand.

Why this exists: a project maintained by an agent is debugged by reading logs
after the fact, so every line must say *what happened* (a stable `event` name)
and *to whom* (`worker`, `peer`, `task`, `code`) without parsing prose. A human
watching the console still gets the same sentence as before.

    log.event("[Master] OK ready result %s ...", event="submit.accept",
              worker=w_id, task=sid, code=0)

Two switches, read from the environment the same way `i18n.tr` reads CP2K_LANG:

    CP2K_LOG_JSON=1     NDJSON instead of the human sentence
    CP2K_LOG_LEVEL=warn hide debug/info lines (default: info)

`configure()` overrides both for tests and for entry points that read config
themselves; it is the only mutable state in this module.

Output never raises: a log call cannot fail a request, so serialisation
problems degrade to `str(field)` and a broken stream is ignored.
"""

import json
import os
import sys
import time
from typing import Any, Dict, Optional, TextIO

LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40}

# None means "ask the environment on every call", so a test can flip the switch
# with monkeypatch.setenv without reimporting the module.
_cfg: Dict[str, Optional[Any]] = {"json": None, "level": None, "stream": None, "clock": None}


def configure(json: Optional[bool] = None, level: Optional[str] = None,
              stream: Optional[TextIO] = None, clock: Optional[Any] = None) -> None:
    """Override environment switches; pass None to fall back to the environment.

    Args:
        json: True for NDJSON lines, False for human sentences.
        level: minimum level to print: debug, info, warn or error.
        stream: where to write; defaults to sys.stdout.
        clock: callable returning epoch seconds, for deterministic tests.
    """
    if level is not None and level not in LEVELS:
        raise ValueError(f"unknown level: {level!r}")
    _cfg["json"] = json
    _cfg["level"] = level
    _cfg["stream"] = stream
    _cfg["clock"] = clock


def _json_mode() -> bool:
    if _cfg["json"] is not None:
        return bool(_cfg["json"])
    return os.environ.get("CP2K_LOG_JSON", "").strip().lower() in ("1", "true", "yes", "on")


def _threshold() -> int:
    level = _cfg["level"]
    if level is None:
        level = os.environ.get("CP2K_LOG_LEVEL", "info").strip().lower() or "info"
    return LEVELS.get(level, LEVELS["info"])


def _stamp() -> str:
    clock = _cfg["clock"]
    seconds = clock() if clock is not None else time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(seconds)) + "Z"


def _safe(value: Any) -> Any:
    """JSON-friendly copy of a field: strings, numbers, bools and None only.

    A field whose __str__ fails must not swallow the whole line: it degrades to
    a marker, because losing the event is worse than losing one attribute.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    try:
        return str(value)
    except Exception:
        return "<unprintable>"


def event(message: str, event: str, *, level: str = "info", code: Optional[int] = None,
          **fields: Any) -> None:
    """Write one log line: the sentence by default, a JSON object in NDJSON mode.

    Args:
        message: the human sentence, already formatted (same text as before).
        event: stable dotted name of what happened, e.g. "submit.accept".
        level: debug, info, warn or error; lines below CP2K_LOG_LEVEL are dropped.
        code: optional reason code from dftnet/core/reasons.py.
        **fields: structured context - worker, peer, task, block, bytes, height.
    """
    if not event:
        raise ValueError("event name is required")
    if LEVELS.get(level, 0) < _threshold():
        return
    stream = _cfg["stream"] or sys.stdout
    try:
        if not _json_mode():
            print(message, file=stream)
            return
        record: Dict[str, Any] = {"ts": _stamp(), "level": level, "event": event}
        if code is not None:
            record["code"] = _safe(code)
        for key, value in fields.items():
            if value is not None:
                record[key] = _safe(value)
        record["msg"] = _safe(message)
        print(json.dumps(record, ensure_ascii=False), file=stream)
    except Exception:  # a log call must never take a request down
        return
