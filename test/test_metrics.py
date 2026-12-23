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
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT, os.path.join(ROOT, "scripts")]

import paper_metrics  # noqa: E402

from dftnet.core import metrics  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.master import verification as ver  # noqa: E402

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

        # 1b. untrusted/oversized field values are bounded, non-finite floats too
        metrics.record(tmp, "unit.bounded", template_hash="a" * 100000,
                       n_atoms=10 ** 100, ratio=float("nan"))
        bounded = rows(metrics.metrics_path(tmp))[-1]
        check("long metric strings are truncated",
              isinstance(bounded.get("template_hash"), str)
              and len(bounded["template_hash"]) <= metrics.METRICS_MAX_STR,
              str(bounded)[:200])
        check("huge ints and non-finite floats are bounded",
              isinstance(bounded.get("n_atoms"), str)
              and len(bounded["n_atoms"]) <= metrics.METRICS_MAX_STR
              and bounded.get("ratio") == "nan", str(bounded)[:200])
        ok_sur = metrics.record(tmp, "unit.surrogate", text="\ud800bad")
        sur = rows(metrics.metrics_path(tmp))[-1]
        check("lone surrogate is sanitized and record never raises",
              ok_sur is True and isinstance(sur.get("text"), str),
              str(sur)[:200])

        # 1c. the metrics file rotates at the cap instead of growing forever
        rot = os.path.join(tmp, "rotate")
        old_max = metrics.METRICS_MAX_BYTES
        metrics.METRICS_MAX_BYTES = 300
        try:
            for i in range(20):
                metrics.record(rot, "unit.rot", pad="x" * 200, i=i)
            rpath = metrics.metrics_path(rot)
            check("metrics.jsonl rotates at the size cap",
                  os.path.exists(rpath + ".1") and os.path.exists(rpath)
                  and os.path.getsize(rpath)
                  < metrics.METRICS_MAX_BYTES + metrics.METRICS_MAX_LINE_BYTES,
                  (os.path.exists(rpath + ".1"),
                   os.path.getsize(rpath) if os.path.exists(rpath) else -1))
        finally:
            metrics.METRICS_MAX_BYTES = old_max

        # 1d. TemplateService.accept writes only validated identity fields
        from dftnet.master.template_service import TemplateService
        svc = object.__new__(TemplateService)
        svc.cfg = {"output_dir": os.path.join(tmp, "svc")}
        svc._accept_impl = lambda body, worker_id, **kw: {
            "status": "rejected", "code": rc.TEMPLATE_SHAPE}
        out_bad = svc.accept(
            {"template": {"template_hash": "a" * 200000,
                          "n_atoms": 10 ** 200}}, "w1")
        srows = rows(metrics.metrics_path(svc.cfg["output_dir"]))
        check("accept metrics ignore invalid untrusted identity",
              out_bad.get("status") == "rejected" and len(srows) == 1
              and srows[0].get("template_hash") is None
              and srows[0].get("n_atoms") is None, str(srows)[:300])
        good_hash = "ab" * 32
        svc.accept({"template": {"template_hash": good_hash,
                                "n_atoms": 4}}, "w1")
        srows = rows(metrics.metrics_path(svc.cfg["output_dir"]))
        check("accept metrics keep valid hash and n_atoms",
              len(srows) == 2 and srows[-1].get("template_hash") == good_hash
              and srows[-1].get("n_atoms") == 4, str(srows[-1]))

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
            f.write(json.dumps({"event": "verify.result", "ok": False,
                                "code": 4023, "n_atoms": 2,
                                "solver": "OT", "elapsed_sec": 6.0,
                                "cp2k_sec": 5.0,
                                "reason": "CP2K exited with code -9 before SCF "
                                          "convergence - the state was not verified "
                                          "(see log verify_x.out)"}) + "\n")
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
              data["verify_accept"]["runs"] == 3
              and data["verify_accept"]["ok"] == 1
              and data["verify_accept"]["success_rate"] == 33.3
              and data["verify_accept"]["system_failures"] == 1
              and data["verify_accept"]["judged"] == 2
              and data["verify_accept"]["success_rate_judged"] == 50.0
              and data["verify_accept"]["codes"] == {
                  str(rc.NOT_CONVERGED): 1, "4023": 1},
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
              and data["overhead"]["2"]["verify_median_sec"] == 6.0
              and data["overhead"]["2"]["ratio"] == 0.0545,
              str(data["overhead"].get("2")))
        md = paper_metrics.render_markdown(data)
        check("markdown report has sections",
              "## Worker full runs" in md and "## Verification overhead" in md
              and "| 2 | 110.0 | 6.0 | 0.0545 |" in md
              and "system failures: **1**" in md)

        # 5. malformed / huge / non-finite metrics never crash the aggregator
        bad = os.path.join(tmp, "badres")
        os.makedirs(os.path.join(bad, "Cu"), exist_ok=True)
        with open(os.path.join(bad, "scf_stats.jsonl"), "w",
                  encoding="utf-8") as f:
            f.write('{"event":"scf.result","n_atoms":2,"elapsed_sec":'
                    + "9" * 500 + '}\n')
            f.write('{"event":"scf.result","n_atoms":2,"elapsed_sec":NaN}\n')
            f.write(json.dumps({"event": "scf.result",
                                "n_atoms": "9" * 5000,
                                "elapsed_sec": 1.0}) + "\n")
            f.write('not json\n')
        with open(os.path.join(bad, "Cu", "metrics.jsonl"), "w",
                  encoding="utf-8") as f:
            f.write('{"event":"verify.result","ok":true,"n_atoms":2,'
                    '"elapsed_sec":' + "7" * 500 + '}\n')
            f.write('{"event":"submit","status":"rejected","code":'
                    + "8" * 500 + '}\n')
        blocks_dir = os.path.join(bad, "Cu", "blocks")
        os.makedirs(blocks_dir, exist_ok=True)
        for name, header in (
                ("2.zip", {"seq": "two"}),
                ("3.zip", {"seq": 3, "n_atoms": "8" * 5000,
                           "created_at": 1e400, "geom_version": 8,
                           "cp2k_params": {}})):
            with zipfile.ZipFile(os.path.join(blocks_dir, name), "w") as z:
                z.writestr("header.json", json.dumps(header))
        with open(os.path.join(blocks_dir, "4.zip"), "wb") as f:
            f.write(b"not a zip at all")
        with zipfile.ZipFile(os.path.join(blocks_dir, "5.zip"), "w") as z:
            big_pad = "x" * (paper_metrics.MAX_HEADER_BYTES + 100)
            z.writestr("header.json",
                       '{"seq":5,"n_atoms":2,"pad":"' + big_pad + '"}')
        data_bad = paper_metrics.summarize(bad)
        check("aggregator survives huge ints and NaN",
              data_bad["worker"]["runs"] == 3
              and data_bad["worker"]["elapsed_sec"]["count"] == 1
              and data_bad["verify_accept"]["runs"] == 1
              and data_bad["verify_accept"]["elapsed_sec"]["count"] == 0,
              str(data_bad["worker"]["elapsed_sec"]))
        check("chain headers with bad seq/created_at/n_atoms are skipped safely",
              data_bad["chain"]["blocks"] == 1,
              str(data_bad["chain"]))
        check("bad zip and oversized header.json are skipped safely",
              data_bad["chain"]["blocks"] == 1,
              str(data_bad["chain"]))
        json_out = os.path.join(tmp, "bad.json")
        md_out = os.path.join(tmp, "bad.md")
        rc_main = paper_metrics.main(["--results", bad, "--md", md_out,
                                      "--json", json_out])
        strict_text = open(json_out, encoding="utf-8").read()

        def _reject_constant(value):
            raise ValueError(value)

        try:
            parsed = json.loads(strict_text, parse_constant=_reject_constant)
            strict_ok = isinstance(parsed, dict)
        except ValueError:
            strict_ok = False
        check("--json output is strict JSON without NaN/Infinity",
              rc_main == 0 and strict_ok and "Infinity" not in strict_text,
              strict_text[:200])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\nTOTAL: {TOTAL} checks, {FAILED} failed")
    print("RESULT:", "PASS" if FAILED == 0 else "FAIL")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
