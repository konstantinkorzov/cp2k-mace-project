#!/usr/bin/env python3
"""Metrics sink, the verify.result record and the paper report aggregator.

Offline: no CP2K, no HTTP. `dftnet.core.metrics.record` appends one NDJSON line
per event to `<out_dir>/metrics.jsonl`; `scripts/paper_metrics.py` summarizes
those lines, the worker scf_stats.jsonl and the chain blocks.

Run: python3 test/test_metrics.py
"""

import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT, os.path.join(ROOT, "scripts")]

from dftnet.core import metrics  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.master import verification as ver  # noqa: E402

import paper_metrics  # noqa: E402

TOTAL = 0
FAILED = 0


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def rows(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def main():
    tmp = tempfile.mkdtemp(prefix="metrics_test_")
    try:
        # 1. one JSON object per line, fields kept, None skipped, extras stringified
        ok1 = metrics.record(tmp, "unit.event", n=3, ratio=0.5, flag=True,
                             skipped=None, extra={"a": 1})
        ok2 = metrics.record(tmp, "unit.event2", n=4)
        lines = rows(metrics.metrics_path(tmp))
        check("record returns True", ok1 and ok2)
        check("two lines appended", len(lines) == 2, str(len(lines)))
        first = lines[0]
        check("event and fields kept",
              first.get("event") == "unit.event" and first.get("n") == 3
              and first.get("ratio") == 0.5 and first.get("flag") is True,
              str(first))
        check("None field omitted", "skipped" not in first)
        check("non-JSON field stringified", first.get("extra") == "{'a': 1}")
        check("timestamp present",
              isinstance(first.get("ts"), str) and first["ts"].endswith("Z")
              and isinstance(first.get("ts_unix"), float))

        # 2. a broken output path never raises
        blocker = os.path.join(tmp, "blocker")
        with open(blocker, "w", encoding="utf-8") as f:
            f.write("x")
        try:
            bad = metrics.record(blocker, "unit.broken", n=1)
            raised = False
        except Exception as e:  # noqa: BLE001
            bad, raised = None, e
        check("broken path returns False without raising", bad is False and not raised)

        # 3. an early verification refusal still records a verify.result line
        out_dir = os.path.join(tmp, "Cu")
        cfg = {"output_dir": out_dir, "element": "Cu", "scf_solver": "OT",
               "composition": {"Cu": 1}}
        ctx = ver.VerificationContext(tr=lambda s: s,
                                      trf=lambda s, **k: s,
                                      inline_max_bytes=1024,
                                      tol_energy_ev=0.05)
        res = ver.verify_state_payload(
            cfg, {"struct_id": "tdeadbeef0000", "n_atoms": 0},
            {"geometry": []}, None, None, ctx=ctx)
        check("out-of-range refusal keeps its code",
              res.get("valid") is False
              and res.get("code") == rc.N_ATOMS_OUT_OF_RANGE, str(res))
        vrows = [r for r in rows(metrics.metrics_path(out_dir))
                 if r.get("event") == "verify.result"]
        check("verify.result recorded", len(vrows) == 1, str(vrows))
        v = vrows[0] if vrows else {}
        check("verify.result fields",
              v.get("ok") is False and v.get("scope") == "accept"
              and v.get("code") == rc.N_ATOMS_OUT_OF_RANGE
              and v.get("n_atoms") == 0 and v.get("solver") == "OT"
              and isinstance(v.get("elapsed_sec"), float), str(v))

        # 4. the aggregator reads worker, master and chain inputs
        agg = os.path.join(tmp, "results")
        os.makedirs(os.path.join(agg, "Cu"), exist_ok=True)
        with open(os.path.join(agg, "scf_stats.jsonl"), "w", encoding="utf-8") as f:
            for n, el in ((2, 100.0), (2, 120.0), (4, 400.0)):
                f.write(json.dumps({"event": "scf.result", "n_atoms": n,
                                    "outcome": "converged", "attempts": 1,
                                    "elapsed_sec": el, "solver": "OT"}) + "\n")
            f.write(json.dumps({"event": "scf.attempt", "n_atoms": 2,
                                "strategy": "baseline", "outcome": "converged",
                                "elapsed_sec": 100.0, "scf_steps": 12}) + "\n")
        with open(os.path.join(agg, "Cu", "metrics.jsonl"), "w",
                  encoding="utf-8") as f:
            f.write(json.dumps({"event": "verify.result", "ok": True, "code": 0,
                                "n_atoms": 2, "solver": "OT",
                                "elapsed_sec": 8.0, "cp2k_sec": 6.0,
                                "scf_steps": 2}) + "\n")
            f.write(json.dumps({"event": "verify.result", "ok": False,
                                "code": rc.NOT_CONVERGED, "n_atoms": 2,
                                "solver": "OT", "elapsed_sec": 9.0,
                                "cp2k_sec": 7.0}) + "\n")
            f.write(json.dumps({"event": "verify.peer", "ok": True, "seq": 7,
                                "n_atoms": 4, "solver": "SMEAR",
                                "elapsed_sec": 20.0, "cp2k_sec": 18.0,
                                "scf_steps": 4}) + "\n")
            f.write(json.dumps({"event": "submit", "status": "queued",
                                "n_atoms": 2}) + "\n")
            f.write(json.dumps({"event": "submit", "status": "rejected",
                                "code": rc.TEMPLATE_DUPLICATE,
                                "n_atoms": 2}) + "\n")
        data = paper_metrics.summarize(agg)
        check("chain section empty without blocks",
              data["chain"]["blocks"] == 0)
        check("worker section summarized",
              data["worker"]["runs"] == 3 and data["worker"]["converged"] == 3
              and data["worker"]["elapsed_sec"]["median"] == 120.0
              and data["worker"]["by_n"]["2"]["runs"] == 2,
              str(data["worker"]["elapsed_sec"]))
        check("verify.result section summarized",
              data["verify_accept"]["runs"] == 2
              and data["verify_accept"]["ok"] == 1
              and data["verify_accept"]["success_rate"] == 50.0
              and data["verify_accept"]["codes"] == {str(rc.NOT_CONVERGED): 1},
              str(data["verify_accept"]))
        check("verify.peer section summarized",
              data["verify_peer"]["runs"] == 1
              and data["verify_peer"]["by_solver"]["SMEAR"]["ok"] == 1,
              str(data["verify_peer"]))
        check("submit section summarized",
              data["submit"]["total"] == 2
              and data["submit"]["status"] == {"queued": 1, "rejected": 1},
              str(data["submit"]))
        check("overhead ratio for n=2",
              data["overhead"]["2"]["worker_median_sec"] == 110.0
              and data["overhead"]["2"]["verify_median_sec"] == 6.5
              and data["overhead"]["2"]["ratio"] == 0.0591,
              str(data["overhead"].get("2")))
        md = paper_metrics.render_markdown(data)
        check("markdown report has sections",
              "## Worker full runs" in md and "## Verification overhead" in md
              and "| 2 | 110.0 | 6.5 | 0.0591 |" in md)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\nTOTAL: {TOTAL} checks, {FAILED} failed")
    print("RESULT:", "PASS" if FAILED == 0 else "FAIL")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
