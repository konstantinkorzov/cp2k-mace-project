#!/usr/bin/env python3
"""Move operator-local settings into results/*.local.json overlays.

Run once on a node whose tracked src/config.json / src/worker.json differ
from the release in git (for example the element switched from Fe to Cu):
the operator values are written as sparse overrides into
<results>/config.local.json and <results>/worker.local.json, and the tracked
files can then be restored with `git checkout -- src/config.json
src/worker.json` (the update script does that on the next signed-tag update).

Standalone on purpose: it runs on a node BEFORE the release with the overlay
support is checked out, so it imports only the standard library.

    python3 scripts/migrate_local_overlay.py [--root ROOT] [--results-root DIR] [--apply]

Without --apply it only prints what would be written.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys


def read_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def entry_value(entry):
    if (isinstance(entry, dict) and "value" in entry
            and set(entry) <= {"value", "help"}):
        return entry["value"]
    return entry


def values_equal(a, b) -> bool:
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a) == set(b) and all(values_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(
            values_equal(x, y) for x, y in zip(a, b))
    if type(a) is bool or type(b) is bool:
        return type(a) is type(b) and a == b
    return a == b


def diff_values(base, current):
    if values_equal(base, current):
        return None, False
    if isinstance(base, dict) and isinstance(current, dict):
        out = {}
        for key, value in current.items():
            if key == "help" and key in base:
                continue
            if key in base:
                sub, changed = diff_values(base[key], value)
                if changed:
                    out[key] = sub
            else:
                out[key] = value
        return out, True
    return current, True


def migrate_docs(base_doc, current_doc) -> dict:
    base_doc = base_doc if isinstance(base_doc, dict) else {}
    current_doc = current_doc if isinstance(current_doc, dict) else {}
    out = {}
    for key, current in current_doc.items():
        base_val = entry_value(base_doc.get(key))
        cur_val = entry_value(current)
        if not values_equal(base_val, cur_val):
            out[key] = cur_val
    return out


def git_show(root: str, ref_path: str):
    try:
        r = subprocess.run(
            ["git", "-C", root, "-c", f"safe.directory={root}",
             "show", ref_path],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def write_overlay(path: str, doc: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    owner = None
    try:
        st = os.stat(path)
        owner = (st.st_uid, st.st_gid)
    except OSError:
        try:
            st = os.stat(os.path.dirname(path))
            owner = (st.st_uid, st.st_gid)
        except OSError:
            owner = None
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, indent=2, ensure_ascii=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    if owner is not None:
        try:
            os.chown(tmp, owner[0], owner[1])
        except OSError:
            pass
    os.replace(tmp, path)


def main(argv=None) -> int:
    default_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=default_root)
    ap.add_argument("--results-root", default="")
    ap.add_argument("--ref", default="HEAD")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    root = os.path.abspath(args.root)
    results_root = (os.path.abspath(args.results_root) if args.results_root
                    else os.path.join(root, "results"))
    plan = []
    for name, file_name, overlay in (
            ("config", "src/config.json", "config.local.json"),
            ("worker", "src/worker.json", "worker.local.json")):
        rel = f"{args.ref}:{file_name}"
        base = git_show(root, rel)
        current = read_json(os.path.join(root, file_name))
        if base is None or current is None:
            print(f"SKIP {name}: base ({rel}) or {file_name} is not readable")
            continue
        over = migrate_docs(base, current)
        print(f"{name}: {len(over)} override key(s): "
              + (", ".join(sorted(over)) or "none"))
        if over:
            print(json.dumps(over, ensure_ascii=False, indent=2)[:2000])
        plan.append((os.path.join(results_root, overlay), over))
    if not args.apply:
        print("dry run: pass --apply to write the overlays")
        return 0
    for path, over in plan:
        if over or os.path.exists(path):
            write_overlay(path, over)
            print(f"wrote {path}" + ("" if over else " (empty overlay)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
