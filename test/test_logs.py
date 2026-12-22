#!/usr/bin/env python3
"""Logging ratchet and the contract of `dftnet.core.log`.

Two things are checked.

1. Structure may only improve. `print()` calls in `src/` are counted and may not
   grow (baseline in test/logs_baseline.json); a module that already imports
   `dftnet.core.log` must not call `print()` at all, otherwise one area ends up
   with two styles and the NDJSON switch silently stops covering it. The same
   applies to silent exception handlers (`except` whose body is only
   `pass`/`continue`/`return None`): a failure that changes a decision must be
   logged or re-raised, and the count may only go down.
2. The sink behaves. Human mode prints the sentence unchanged, NDJSON mode emits
   one JSON object per line with event/level/code/fields, a level below the
   threshold is dropped, and a log call never raises.

Lower the baseline after a migration commit:

    python3 test/test_logs.py --update
"""

import ast
import io
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
BASE = os.path.join(ROOT, "test", "logs_baseline.json")

sys.path.insert(0, SRC)

from dftnet.core import log as applog  # noqa: E402  (needs SRC on the path)


def _imports_sink(tree):
    """True when the module already routes its output through the shared sink."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        if node.module.split(".")[-1] != "core":
            continue
        if any(alias.name == "log" for alias in node.names):
            return True
    return False


def _print_calls(tree):
    return [node for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "print"]


def _is_silent(handler):
    """True when a handler hides its exception completely."""
    for stmt in handler.body:
        if isinstance(stmt, (ast.Pass, ast.Continue)):
            continue
        if isinstance(stmt, ast.Return) and stmt.value is None:
            continue
        return False
    return True


def measure():
    """Count print() and silent except handlers in src/, and mixed modules."""
    total = 0
    silent = 0
    mixed = []
    for dirpath, _dirs, names in os.walk(SRC):
        if "__pycache__" in dirpath:
            continue
        for name in names:
            if not name.endswith(".py"):
                continue
            path = os.path.join(dirpath, name)
            tree = ast.parse(open(path, encoding="utf-8").read(), path)
            calls = _print_calls(tree)
            total += len(calls)
            silent += sum(1 for node in ast.walk(tree)
                          if isinstance(node, ast.ExceptHandler) and _is_silent(node))
            if calls and _imports_sink(tree):
                mixed.append("%s (%d)" % (os.path.relpath(path, ROOT), len(calls)))
    return {"prints": total, "silent_except": silent}, mixed


def check_sink():
    """Behaviour of the sink: sentences, NDJSON, levels, never raises."""
    fails = []

    def run(mode, **kw):
        stream = io.StringIO()
        applog.configure(json=mode, stream=stream, clock=lambda: 0.0, **kw)
        return stream

    try:
        stream = run(False)
        applog.event("plain sentence", event="test.plain")
        got = stream.getvalue()
        if got != "plain sentence\n":
            fails.append("human mode changed the sentence: %r" % got)

        stream = run(True)
        applog.event("json sentence", event="test.json", level="warn", code=1009,
                     worker="w1", peer=None, size=3)
        lines = stream.getvalue().splitlines()
        if len(lines) != 1:
            fails.append("json mode wrote %d lines" % len(lines))
        else:
            rec = json.loads(lines[0])
            want = {"ts": "1970-01-01T00:00:00Z", "level": "warn",
                    "event": "test.json", "code": 1009, "worker": "w1",
                    "size": 3, "msg": "json sentence"}
            if rec != want:
                fails.append("json record differs: %r" % (rec,))

        stream = run(True)
        applog.event("e", event="test.unicode", where="\u041a\u0443, \u043c\u0438\u0440")
        rec = json.loads(stream.getvalue())
        if rec.get("where") != "\u041a\u0443, \u043c\u0438\u0440":
            fails.append("non-ascii field mangled: %r" % (rec.get("where"),))

        stream = run(True)
        applog.event("e", event="test.obj", payload={"a": 1})
        rec = json.loads(stream.getvalue())
        if rec.get("payload") != "{'a': 1}":
            fails.append("non-serialisable field not stringified: %r" % (rec,))

        stream = run(False, level="warn")
        applog.event("dropped", event="test.info")
        applog.event("kept", event="test.warn", level="warn")
        if stream.getvalue().strip() != "kept":
            fails.append("level filter wrong: %r" % stream.getvalue())

        try:
            applog.configure(level="loud")
        except ValueError:
            pass
        else:
            fails.append("unknown level accepted")

        stream = run(True)

        class Broken:
            def __str__(self):
                raise RuntimeError("no repr for you")

        applog.event("still fine", event="test.broken", field=Broken())
        if not stream.getvalue().endswith("\n"):
            fails.append("a log call raised or wrote nothing")
    finally:
        applog.configure(json=None, level=None, stream=None, clock=None)

    if not fails:
        stream = io.StringIO()
        old = sys.stdout
        try:
            sys.stdout = stream
            applog.configure(json=None, level=None, stream=None, clock=None)
            os.environ.pop("CP2K_LOG_JSON", None)
            applog.event("from env", event="test.env")
        finally:
            sys.stdout = old
        if stream.getvalue() != "from env\n":
            fails.append("default mode is not the human sentence: %r"
                         % stream.getvalue())
    return fails


def main(argv):
    cur, mixed = measure()
    if "--update" in argv:
        json.dump(cur, open(BASE, "w", encoding="utf-8"), indent=2, sort_keys=True)
        print("baseline updated:", cur)
        return 0
    base = json.load(open(BASE, encoding="utf-8"))
    fails = []
    for key, cap in base.items():
        val = cur[key]
        mark = "OK " if val <= cap else "FAIL"
        print("[%s] %-20s %5d <= %5d" % (mark, key, val, cap))
        if val > cap:
            fails.append("%s %d > %d" % (key, val, cap))
    mark = "OK " if not mixed else "FAIL"
    print("[%s] no module mixes print() with the sink %s"
          % (mark, mixed[:3] if mixed else ""))
    if mixed:
        fails.append("print() next to the sink: " + ", ".join(mixed[:3]))

    sink_fails = check_sink()
    print("[%s] sink: sentence, NDJSON, levels, never raises%s"
          % ("OK " if not sink_fails else "FAIL",
             "" if not sink_fails else " - " + sink_fails[0]))
    fails.extend(sink_fails)
    print("RESULT:", "PASS" if not fails else "FAIL: " + "; ".join(fails[:3]))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
