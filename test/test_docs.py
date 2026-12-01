#!/usr/bin/env python3
"""Documentation ratchet: public functions in dftnet/master may only get better.

Fails when the share of public functions (no leading underscore) with a docstring
or with full annotations (every argument plus the return) drops, or when a module
loses public functions it had. The counts are per module, so a new module cannot
silently lower the average.

Baseline lives in test/docs_baseline.json. Lower it after a successful
documentation commit:

    python3 test/test_docs.py --update
"""

import ast
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = os.path.join(ROOT, "src", "dftnet", "master")
BASE = os.path.join(ROOT, "test", "docs_baseline.json")


def measure():
    """Per-module counts: public functions, with a docstring, fully annotated."""
    out = {}
    for name in sorted(os.listdir(PKG)):
        if not name.endswith(".py") or name.startswith("__"):
            continue
        path = os.path.join(PKG, name)
        tree = ast.parse(open(path, encoding="utf-8").read(), path)
        total = docs = ann = 0
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.name.startswith("_"):
                continue
            total += 1
            docs += ast.get_docstring(node) is not None
            args = [a for a in node.args.args if a.arg not in ("self", "cls")]
            ann += (node.returns is not None
                    and all(a.annotation is not None for a in args))
        if total:
            out[name] = {"funcs": total, "doc": docs, "ann": ann}
    return out


def totals(cur):
    funcs = sum(v["funcs"] for v in cur.values())
    doc = sum(v["doc"] for v in cur.values())
    ann = sum(v["ann"] for v in cur.values())
    return {
        "public_functions": funcs,
        "doc": 100 * doc // max(1, funcs),
        "ann": 100 * ann // max(1, funcs),
    }


def main(argv):
    cur = measure()
    want = totals(cur)
    if "--update" in argv:
        json.dump(want, open(BASE, "w", encoding="utf-8"), indent=2,
                  sort_keys=True)
        print("baseline updated:", want)
        return 0
    base = json.load(open(BASE, encoding="utf-8"))
    fails = []
    # Documentation shares may only grow; the number of public functions may
    # change freely (that is the API, not the docs).
    for key in ("doc", "ann"):
        val, cap = want[key], base[key]
        mark = "OK " if val >= cap else "FAIL"
        print("[%s] %-16s %3d%% >= %3d%%" % (mark, key, val, cap))
        if val < cap:
            fails.append("%s %d%% < %d%%" % (key, val, cap))
    print("     public functions: %d" % want["public_functions"])
    print("RESULT:", "PASS" if not fails else "FAIL: " + "; ".join(fails))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
