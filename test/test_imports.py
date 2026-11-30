#!/usr/bin/env python3
"""Import-boundary checks for the layered `dftnet` package.

Rules:
  * `dftnet.core` imports only `dftnet.core` (plus the standard library);
  * `dftnet.protocol` imports only `dftnet.core` and `dftnet.protocol`;
  * no `dftnet` module imports the legacy top-level project modules
    (`chain`, `consensus`, `wire`, `crypto`, `reasons`, `money`, `main`, ...);
  * there are no import cycles inside `dftnet`.

No CP2K is needed. Run from the project root:
    python3 test/test_imports.py
"""

import ast
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
PKG = os.path.join(SRC, "dftnet")

LAYER = {
    "dftnet.core": 0,
    "dftnet.protocol": 1,
    "dftnet.chain": 2,
    "dftnet.transport": 2,
    "dftnet.wallet": 3,
    "dftnet.worker": 4,
    "dftnet.master": 4,
}
LEGACY = {
    "chain", "chain_index", "consensus", "crypto", "wire", "reasons", "money",
    "cp2k_runner", "structure_generator", "config_loader", "archive_maker",
    "identity", "secure", "secure_http", "secure_client", "netpolicy",
    "main", "worker", "worker_stub", "wallet", "wallet_store", "webwallet",
}
RESULTS = []


def check(name, ok, extra=""):
    RESULTS.append((name, bool(ok), extra))
    print(f"[{'OK ' if ok else 'FAIL'}] {name} {extra}")


def module_name(path):
    rel = os.path.relpath(path, SRC).replace(os.sep, "/")
    if rel.endswith(".py"):
        rel = rel[:-3]
    parts = [p for p in rel.split("/") if p]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def imports_of(path):
    tree = ast.parse(open(path, encoding="utf-8").read(), path)
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                out.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                continue  # relative imports stay inside the package
            if node.module:
                out.add(node.module)
    return out


def layer_of(name):
    best = None
    for prefix, idx in LAYER.items():
        if name == prefix or name.startswith(prefix + "."):
            if best is None or len(prefix) > len(best[0]):
                best = (prefix, idx)
    return best[1] if best else None


def main():
    if not os.path.isdir(PKG):
        print("dftnet package not found:", PKG)
        return 1

    modules = {}
    for dirpath, _, names in os.walk(PKG):
        for n in names:
            if n.endswith(".py"):
                path = os.path.join(dirpath, n)
                modules[module_name(path)] = path
    check("dftnet package found", bool(modules), f"{len(modules)} modules")

    bad = []
    graph = {}
    for name, path in sorted(modules.items()):
        deps = set()
        for target in imports_of(path):
            if target in LEGACY:
                bad.append(f"{name} imports legacy {target}")
            idx = layer_of(target)
            if idx is None:
                continue
            deps.add(target)
            me = layer_of(name)
            if me is not None and idx > me:
                bad.append(f"{name} (layer {me}) imports {target} (layer {idx})")
        graph[name] = deps
    check("no legacy/top-layer imports", not bad, "; ".join(bad[:3]))

    # Cycle detection (DFS).
    WHITE, GREY, BLACK = 0, 1, 2
    colour = {m: WHITE for m in graph}
    cycles = []

    def visit(m, stack):
        colour[m] = GREY
        for d in graph.get(m, ()):
            if d in colour and colour[d] == GREY:
                cycles.append(" -> ".join(stack + [d]))
            elif d in colour and colour[d] == WHITE:
                visit(d, stack + [d])
        colour[m] = BLACK

    for m in sorted(graph):
        if colour[m] == WHITE:
            visit(m, [m])
    check("no import cycles", not cycles, cycles[0] if cycles else "")

    # The public layers must be importable without side effects.
    sys.path.insert(0, SRC)
    try:
        import dftnet.core.money  # noqa: F401
        import dftnet.core.reasons  # noqa: F401
        import dftnet.protocol.consensus  # noqa: F401
        import dftnet.protocol.crypto  # noqa: F401
        import dftnet.protocol.wire  # noqa: F401
        ok = True
        why = ""
    except Exception as e:  # noqa: BLE001
        ok, why = False, str(e)
    check("public layers import cleanly", ok, why)

    # The 2D cube formula lives in protocol (pure) and in the generator
    # (legacy); they must not drift apart.
    try:
        from dftnet.protocol import geometry as structure_generator
        from dftnet.protocol import consensus
        bad = [n for n in (2, 55, 300, 2000)
               if abs(consensus.dim2_box_side(n, 2.56)
                      - structure_generator.box_side(
                          n, 2, {"atom_diameter": 2.56})) > 1e-9]
        ok, why = not bad, str(bad)
    except Exception as e:  # noqa: BLE001
        ok, why = False, str(e)
    check("2D cube formula matches the generator", ok, why)

    failed = [r for r in RESULTS if not r[1]]
    print(f"\nTOTAL: {len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("FAILED: " + "; ".join(name for name, _, _ in failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
