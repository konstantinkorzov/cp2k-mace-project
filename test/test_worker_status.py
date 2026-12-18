#!/usr/bin/env python3
"""A worker tells the panel which system it computes right now.

A worker has no port: the panel cannot ask it, and the master that issued the
task may be behind NAT or an admin token. So the worker writes
``logs/workers/status/<pid>.json`` on every state change, and the panel reads it
by the pid it shows on the card. Covered here:
  * the file appears on creation, keyed by this pid;
  * ``working()`` records element, task and master, state=working;
  * ``idle()`` drops the live task fields, keeps the last element, and writes
    only on the transition (a polling worker does not rewrite it every 3 s);
  * ``clear()`` removes the file;
  * a stale file of a dead pid is pruned, a live one is kept.

No network, no CP2K. Run: python3 test/test_worker_status.py
"""

import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.worker import status as worker_status  # noqa: E402

TOTAL = 0
FAILED = 0


def check(name, cond, detail=""):
    """One assertion with a readable line."""
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def read(path):
    """Parse the status file."""
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def test_transitions():
    """starting -> working -> idle -> clear, with the last element kept."""
    print("--- the file follows the worker's state")
    with tempfile.TemporaryDirectory() as root:
        st = worker_status.WorkerStatus(root, "worker1")
        check("the path is keyed by this pid",
              st.path == os.path.join(root, "logs", "workers", "status",
                                      f"{os.getpid()}.json"), st.path)
        data = read(st.path)
        check("it starts with this pid and name",
              data.get("pid") == os.getpid() and data.get("name") == "worker1",
              data)
        check("and says starting", data.get("state") == "starting", data)

        st.working(element="Cu", potential="GTH-PBE-q11", n_atoms=5, dim=3,
                   struct_id="t00042", master="http://127.0.0.1:8000",
                   started_at=123.0)
        data = read(st.path)
        check("working: element, task and master are on disk",
              data.get("state") == "working" and data.get("element") == "Cu"
              and data.get("struct_id") == "t00042" and data.get("n_atoms") == 5,
              data)

        st.idle()
        data = read(st.path)
        check("idle: the live task fields are gone",
              data.get("state") == "idle" and "element" not in data
              and "struct_id" not in data, data)
        check("idle: the last element and task stay for the card",
              data.get("last_element") == "Cu"
              and data.get("last_struct_id") == "t00042", data)

        before = read(st.path)
        time.sleep(0.02)
        st.idle()
        after = read(st.path)
        check("a second idle does not rewrite the file",
              before.get("updated_at") == after.get("updated_at"),
              (before.get("updated_at"), after.get("updated_at")))

        st.working(element="Au", n_atoms=2, struct_id="t00043")
        st.idle()
        check("the NEXT task replaces the last element",
              read(st.path).get("last_element") == "Au", read(st.path))

        st.clear()
        check("clear() removes the file", not os.path.exists(st.path))


def test_prune():
    """Old files of dead pids go away; fresh files and live pids stay."""
    print("--- stale files of dead pids are pruned")
    with tempfile.TemporaryDirectory() as root:
        where = worker_status.status_dir(root)
        os.makedirs(where)
        dead_old = os.path.join(where, "999999.json")
        dead_fresh = os.path.join(where, "999998.json")
        live_old = os.path.join(where, "1.json")     # init: alive
        for path, age in ((dead_old, worker_status.STALE_SEC + 60),
                          (dead_fresh, 0),
                          (live_old, worker_status.STALE_SEC + 60)):
            with open(path, "w", encoding="utf-8") as f:
                f.write("{}")
            ts = time.time() - age
            os.utime(path, (ts, ts))
        st = worker_status.WorkerStatus(root, "worker2")
        check("a dead pid's stale file is removed", not os.path.exists(dead_old))
        check("a fresh file is kept", os.path.exists(dead_fresh))
        check("a live pid's file is kept even when old",
              os.path.exists(live_old))
        st.clear()


def test_runner_binding():
    """The status object must not share a name the submit block rebinds.

    A name check keeps the WorkerStatus object apart from the master's answer
    without running the network loop: the template worker names it `wstatus`
    and calls idle/working/clear on it.
    """
    import ast
    path = os.path.join(ROOT, "src", "worker", "template_worker.py")
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), path)
    main_fn = next(n for n in tree.body
                   if isinstance(n, ast.FunctionDef) and n.name == "main")
    names = set()
    for node in ast.walk(main_fn):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            func = node.value.func
            called = getattr(func, "attr", None) or getattr(func, "id", "")
            if called == "WorkerStatus":
                names |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    check("main creates exactly one WorkerStatus", len(names) == 1, names)
    name = next(iter(names), "")
    stores = [n.lineno for n in ast.walk(main_fn)
              if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
              and n.id == name]
    check("nothing else rebinds that name in the loop", len(stores) == 1,
          stores)
    called = {n.func.attr for n in ast.walk(main_fn)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
              and isinstance(n.func.value, ast.Name)
              and n.func.value.id == name}
    check("the loop calls idle/working/clear on it",
          {"idle", "working", "clear"} <= called, called)
    with open(path, encoding="utf-8") as f:
        source = f.read()
    check("working() records the master that offered the task, not every master",
          "task_master" in source and "master=source" in source
          and 'master=", ".join(masters)' not in source,
          "template_worker.py must pass runner.task_master")


def main():
    """Run the checks; the exit code is the verdict."""
    test_transitions()
    test_prune()
    test_runner_binding()
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
