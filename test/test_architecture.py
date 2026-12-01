#!/usr/bin/env python3
"""Architecture ratchet: the structure may only improve.

Fails when:
  * src/master/main.py grows;
  * a function in it becomes longer than the recorded maximum, or the number of
    functions over 150 lines grows;
  * the count of module-level aliases (`NAME = module.attr`) or one-line
    wrappers grows;
  * anything under src/dftnet imports the master entry point.

Baseline lives in test/architecture_baseline.json. Lower it after a successful
refactoring commit:

    python3 test/test_architecture.py --update
"""

import ast
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAIN = os.path.join(ROOT, "src", "master", "main.py")
PKG = os.path.join(ROOT, "src", "dftnet")
BASE = os.path.join(ROOT, "test", "architecture_baseline.json")
HARD_LIMIT = 150


def measure_main(path):
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src, path)
    aliases = wrappers = 0
    funcs = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name):
            v = node.value
            if isinstance(v, ast.Attribute) and isinstance(v.value, (ast.Name, ast.Attribute)):
                aliases += 1
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body = [b for b in node.body
                    if not (isinstance(b, ast.Expr) and isinstance(b.value, ast.Constant))]
            if len(body) == 1 and isinstance(body[0], ast.Return) \
                    and isinstance(body[0].value, ast.Call):
                wrappers += 1
            funcs.append(node.end_lineno - node.lineno + 1)
    return {
        "main_lines": len(src.splitlines()),
        "aliases": aliases,
        "wrappers": wrappers,
        "max_function_lines": max(funcs) if funcs else 0,
        "functions_over_150": sum(1 for n in funcs if n > HARD_LIMIT),
    }


def legacy_imports():
    bad = []
    for dp, _, names in os.walk(PKG):
        if "__pycache__" in dp:
            continue
        for n in names:
            if not n.endswith(".py"):
                continue
            path = os.path.join(dp, n)
            tree = ast.parse(open(path, encoding="utf-8").read(), path)
            for node in ast.walk(tree):
                mods = []
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                    mods = [node.module]
                for m in mods:
                    head = m.split(".")[0]
                    if head in ("main", "master"):
                        bad.append("%s imports %s" % (os.path.relpath(path, ROOT), m))
    return bad


def main(argv):
    cur = measure_main(MAIN)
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
    bad = legacy_imports()
    print("[%s] dftnet does not import the entry point %s" %
          ("OK " if not bad else "FAIL", bad[:2] if bad else ""))
    if bad:
        fails.extend(bad)
    print("RESULT:", "PASS" if not fails else "FAIL: " + "; ".join(fails[:3]))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
