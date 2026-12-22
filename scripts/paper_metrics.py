#!/usr/bin/env python3
"""Aggregate the measurements used in the paper from a node's files.

Stdlib only; run on the host or inside the container:

    python3 scripts/paper_metrics.py --results results --md paper/metrics_report.md
    python3 scripts/paper_metrics.py --results results --json paper/metrics.json

Inputs (all optional, missing ones are reported as n/a):
  * results/scf_stats.jsonl    worker full runs: scf.attempt / scf.result rows
                               (elapsed_sec, scf_steps, n_atoms, strategy, solver)
  * results/*/metrics.jsonl    master metrics written by dftnet.core.metrics:
                               verify.result (worker result acceptance),
                               verify.peer (block recomputation),
                               block (interval, size, work), submit (status)
  * results/*/blocks/*.zip     chain headers (seq, n_atoms, created_at,
                               geom_version, cp2k_params) - the fallback source
                               of chain statistics, independent of metrics.jsonl
  * results/*/blobs/<sha>.wfn  state blob sizes

The report is plain Markdown with the tables that go into Section VII
(Implementation and Preliminary Evaluation) of the conference paper.
"""

import argparse
import calendar
import glob
import json
import math
import os
import statistics
import time
import zipfile


def load_jsonl(path):
    """Read a JSONL/NDJSON file; malformed lines and non-files are skipped.

    A directory named metrics.jsonl or a non-UTF-8/binary file must not abort
    the whole report: such a source counts as empty (audit 2026-12-21, A-3).
    """
    rows = []
    if not os.path.isfile(path):
        return rows
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except (ValueError, OverflowError, RecursionError, TypeError):
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
    except OSError:
        return rows
    return rows


def stats(values):
    """count/min/mean/median/max of finite numeric values (None-safe)."""
    vals = []
    for v in values:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        try:
            f = float(v)
        except (OverflowError, ValueError):
            continue
        if math.isfinite(f):
            vals.append(f)
    vals.sort()
    if not vals:
        return {"count": 0, "min": None, "mean": None, "median": None,
                "max": None}
    mean = sum(vals) / len(vals)
    return {
        "count": len(vals),
        "min": round(vals[0], 3),
        "mean": round(mean, 3) if math.isfinite(mean) else None,
        "median": round(statistics.median(vals), 3),
        "max": round(vals[-1], 3),
    }


def _safe_int(value, default: int = 0, maximum: int | None = None) -> int:
    """Parse an untrusted integer field without raising on bad/huge values."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        result = value
    elif isinstance(value, float):
        if not math.isfinite(value):
            return default
        try:
            result = int(value)
        except (OverflowError, ValueError):
            return default
    elif isinstance(value, str):
        if not value or len(value) > 20:
            return default
        try:
            result = int(value)
        except (ValueError, OverflowError):
            return default
    else:
        return default
    if maximum is not None and (result < 0 or result > maximum):
        return default
    return result


def _n_key(value) -> int:
    """Sort key for n_atoms strings: non-numeric/huge keys sort as 0."""
    text = str(value)
    if not text.isdigit() or len(text) > 18:
        return 0
    try:
        return int(text)
    except ValueError:
        return 0


def _created_ts(value):
    """Parse a consensus block time ('YYYY-MM-DDTHH:MM:SSZ') to epoch seconds."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        try:
            result = int(value)
        except (OverflowError, ValueError):
            return None
        return result if abs(result) <= 10 ** 12 else None
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    try:
        return calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, OverflowError):
        return None


MAX_HEADER_BYTES = 1024 * 1024   # a hostile block header cannot exhaust RAM


def chain_blocks(results_dir):
    """Headers of every block of every system chain, ordered by seq per system."""
    out = []
    for blocks_dir in sorted(glob.glob(os.path.join(results_dir, "*", "blocks"))):
        system_dir = os.path.dirname(blocks_dir)
        rows = []
        for path in sorted(glob.glob(os.path.join(blocks_dir, "*.zip"))):
            try:
                with zipfile.ZipFile(path) as z:
                    info = z.getinfo("header.json")
                    if info.file_size > MAX_HEADER_BYTES:
                        continue
                    with z.open("header.json") as member:
                        raw = member.read(MAX_HEADER_BYTES + 1)
                    if len(raw) > MAX_HEADER_BYTES:
                        continue
                    header = json.loads(raw)
            except (OSError, KeyError, ValueError, TypeError,
                    AttributeError, OverflowError, EOFError,
                    zipfile.BadZipFile, RuntimeError, NotImplementedError):
                continue
            if not isinstance(header, dict):
                continue
            seq = _safe_int(header.get("seq"), 0, maximum=10 ** 9)
            if seq <= 1:
                continue            # genesis has no calculation
            n_atoms = _safe_int(header.get("n_atoms"), 0, maximum=10_000)
            profile = header.get("cp2k_params")
            profile = profile if isinstance(profile, dict) else {}
            sha = str(header.get("state_sha256") or "")
            if len(sha) > 128 or "/" in sha or "\\" in sha or ".." in sha:
                sha = ""
            blob = os.path.join(system_dir, "blobs", sha + ".wfn")
            try:
                blob_bytes = (os.path.getsize(blob)
                              if sha and os.path.exists(blob) else None)
            except OSError:
                blob_bytes = None
            rows.append({
                "seq": seq,
                "n_atoms": n_atoms,
                "work": n_atoms ** 3,
                "created_at": header.get("created_at"),
                "geom_version": header.get("geom_version"),
                "solver": str(profile.get("scf_solver") or "OT").upper(),
                "blob_bytes": blob_bytes,
            })
        rows.sort(key=lambda r: r["seq"])
        prev = None
        for row in rows:
            cur = _created_ts(row.get("created_at"))
            if prev is not None and cur is not None and cur >= prev:
                row["interval_sec"] = cur - prev
            prev = cur if cur is not None else prev
        out.extend(rows)
    return out


def summarize(results_dir):
    """Build the full paper metrics structure from a results directory."""
    scf = load_jsonl(os.path.join(results_dir, "scf_stats.jsonl"))
    master_metrics = []
    for path in sorted(glob.glob(os.path.join(results_dir, "*", "metrics.jsonl"))):
        master_metrics.extend(load_jsonl(path))

    blocks = chain_blocks(results_dir)
    worker_runs = [r for r in scf if r.get("event") == "scf.result"]
    worker_att = [r for r in scf if r.get("event") == "scf.attempt"]
    worker_conv = [r for r in worker_runs if r.get("outcome") == "converged"]

    verify_accept = [r for r in master_metrics if r.get("event") == "verify.result"]
    verify_peer = [r for r in master_metrics if r.get("event") == "verify.peer"]
    submit = [r for r in master_metrics if r.get("event") == "submit"]
    block_events = [r for r in master_metrics if r.get("event") == "block"]

    by_n_worker = {}
    for row in worker_conv:
        by_n_worker.setdefault(str(row.get("n_atoms")), []).append(row)

    by_n_verify = {}
    for row in verify_accept + verify_peer:
        if row.get("ok") and row.get("cp2k_sec") is not None:
            by_n_verify.setdefault(str(row.get("n_atoms")), []).append(row)

    sizes = {}
    for row in blocks:
        sizes[str(row["n_atoms"])] = sizes.get(str(row["n_atoms"]), 0) + 1

    submit_status = {}
    reject_codes = {}
    for row in submit:
        st = str(row.get("status") or "?")
        submit_status[st] = submit_status.get(st, 0) + 1
        if st not in ("queued", "accepted", "ok"):
            code = row.get("code")
            if code is not None:
                reject_codes[str(code)] = reject_codes.get(str(code), 0) + 1

    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "sources": {
            "scf_rows": len(scf),
            "master_metric_rows": len(master_metrics),
            "chain_blocks": len(blocks),
        },
        "chain": {
            "blocks": len(blocks),
            "sizes": sizes,
            "work_sum": sum(r["work"] for r in blocks),
            "interval_sec": stats([r.get("interval_sec") for r in blocks]),
            "blob_bytes": stats([r.get("blob_bytes") for r in blocks]),
            "n_atoms": stats([r["n_atoms"] for r in blocks]),
        },
        "worker": {
            "runs": len(worker_runs),
            "converged": len(worker_conv),
            "success_rate": (round(100.0 * len(worker_conv) / len(worker_runs), 1)
                             if worker_runs else None),
            "outcomes": _counts(worker_runs, "outcome"),
            "failure_reasons": _reason_counts(
                [r for r in worker_runs if r.get("outcome") != "converged"]),
            "elapsed_sec": stats([r.get("elapsed_sec") for r in worker_runs]),
            "converged_elapsed_sec": stats(
                [r.get("elapsed_sec") for r in worker_conv]),
            "attempts": stats([r.get("attempts") for r in worker_runs]),
            "by_n": {
                n: {
                    "runs": len(rows),
                    "converged": len([r for r in rows
                                     if r.get("outcome") == "converged"]),
                    # median/mean over converged runs only: a failed run that
                    # died after 50 s would otherwise flatter the full-run time
                    "converged_elapsed_sec": stats(
                        [r.get("elapsed_sec") for r in rows
                         if r.get("outcome") == "converged"]),
                    "elapsed_sec": stats([r.get("elapsed_sec") for r in rows]),
                } for n, rows in sorted(
                    {n: [r for r in worker_runs
                         if str(r.get("n_atoms")) == n]
                     for n in {str(r.get("n_atoms")) for r in worker_runs}}.items(),
                    key=lambda kv: _n_key(kv[0]))
            },
            "attempt_outcomes": _counts(worker_att, "outcome"),
            "attempt_strategies": _counts(worker_att, "strategy"),
        },
        "verify_accept": _verify_block(verify_accept),
        "verify_peer": _verify_block(verify_peer),
        "submit": {
            "total": len(submit),
            "status": submit_status,
            "reject_codes": reject_codes,
        },
        "block_events": {
            "count": len(block_events),
            "interval_sec": stats([r.get("interval_sec") for r in block_events]),
        },
        "overhead": _overhead(by_n_worker, by_n_verify),
    }


def _counts(rows, key):
    out = {}
    for row in rows:
        value = str(row.get(key) or "?")
        out[value] = out.get(value, 0) + 1
    return out


def _reason_counts(rows):
    """Count failure reasons with the CP2K log suffix trimmed."""
    out = {}
    for row in rows:
        text = str(row.get("reason") or "?").split(" (see log")[0][:120]
        out[text] = out.get(text, 0) + 1
    return out


def _is_system_failure(row):
    """A local machine failure (SIGKILL/OOM, timeout), not a physics verdict."""
    text = str(row.get("reason") or "").lower()
    return ("code -9" in text or "timeout" in text or "killed" in text
            or "out of memory" in text or text.startswith("system:"))


def _verify_block(rows):
    ok = sum(1 for r in rows if r.get("ok"))
    failed = [r for r in rows if not r.get("ok")]
    system = [r for r in failed if _is_system_failure(r)]
    judged = len(rows) - len(system)
    return {
        "runs": len(rows),
        "ok": ok,
        "success_rate": (round(100.0 * ok / len(rows), 1) if rows else None),
        "system_failures": len(system),
        "judged": judged,
        "success_rate_judged": (round(100.0 * ok / judged, 1)
                                if judged else None),
        "elapsed_sec": stats([r.get("elapsed_sec") for r in rows]),
        "cp2k_sec": stats([r.get("cp2k_sec") for r in rows
                           if r.get("cp2k_sec") is not None]),
        "ok_cp2k_sec": stats([r.get("cp2k_sec") for r in rows
                              if r.get("ok") and r.get("cp2k_sec") is not None]),
        "scf_steps": stats([r.get("scf_steps") for r in rows
                            if isinstance(r.get("scf_steps"), (int, float))]),
        "by_solver": {
            str(sv): {
                "runs": len([r for r in rows
                             if str(r.get("solver") or "OT") == sv]),
                "ok": len([r for r in rows
                           if str(r.get("solver") or "OT") == sv
                           and r.get("ok")]),
            }
            for sv in sorted({str(r.get("solver") or "OT") for r in rows})
        },
        "codes": _counts([r for r in rows if not r.get("ok")], "code"),
        "failure_reasons": _reason_counts(failed),
    }


def _overhead(by_n_worker, by_n_verify):
    """Median converged worker run vs median OK CP2K verification restart, per size."""
    out = {}
    for n, rows in sorted(by_n_worker.items(),
                          key=lambda kv: _n_key(kv[0])):
        full = stats([r.get("elapsed_sec") for r in rows])["median"]
        ver_rows = by_n_verify.get(n) or []
        ver = stats([r.get("cp2k_sec") for r in ver_rows])["median"]
        ratio = (round(ver / full, 4) if full and ver else None)
        out[n] = {"worker_median_sec": full,
                  "verify_median_sec": ver,
                  "ratio": ratio}
    return out


def _fmt(v, digits=1):
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:.{digits}f}"
    return str(v)


def _row(label, st, digits=1):
    return (f"| {label} | {st['count']} | {_fmt(st['min'], digits)} | "
            f"{_fmt(st['mean'], digits)} | {_fmt(st['median'], digits)} | "
            f"{_fmt(st['max'], digits)} |")


def render_markdown(data):
    """Render the report as Markdown tables ready to paste into the paper."""
    lines = [
        "# Paper metrics report",
        "",
        f"Generated: {data['generated_at']}  ",
        f"Inputs: {data['sources']['scf_rows']} SCF rows, "
        f"{data['sources']['master_metric_rows']} master metric rows, "
        f"{data['sources']['chain_blocks']} chain blocks.",
        "",
        "## Chain",
        "",
        f"- computed blocks: **{data['chain']['blocks']}**",
        f"- sizes (n_atoms -> blocks): **{data['chain']['sizes']}**",
        f"- verified work sum(n^3): **{data['chain']['work_sum']}**",
        "",
        "| Quantity | count | min | mean | median | max |",
        "|---|---|---|---|---|---|",
        _row("Block interval (s)", data["chain"]["interval_sec"]),
        _row("State blob size (bytes)", data["chain"]["blob_bytes"], 0),
        _row("Cluster size n_atoms", data["chain"]["n_atoms"], 2),
        "",
        "## Worker full runs (scf.result)",
        "",
        f"Runs: **{data['worker']['runs']}**, converged: "
        f"**{data['worker']['converged']}** "
        f"({_fmt(data['worker']['success_rate'])}%); outcomes: "
        f"`{data['worker']['outcomes']}`  ",
        f"Failure reasons: `{data['worker']['failure_reasons']}`",
        "",
        "| Quantity | count | min | mean | median | max |",
        "|---|---|---|---|---|---|",
        _row("Converged run wall time (s)",
             data["worker"]["converged_elapsed_sec"]),
        _row("All runs wall time (s)", data["worker"]["elapsed_sec"]),
        _row("Attempts per run", data["worker"]["attempts"], 2),
        "",
        "| n_atoms | runs | converged | conv. mean s | conv. median s | conv. max s |",
        "|---|---|---|---|---|---|",
    ]
    for n, st in data["worker"]["by_n"].items():
        el = st["converged_elapsed_sec"]
        lines.append(f"| {n} | {st['runs']} | {st['converged']} | "
                     f"{_fmt(el['mean'])} | {_fmt(el['median'])} | "
                     f"{_fmt(el['max'])} |")
    lines += [
        "",
        f"Attempt outcomes: `{data['worker']['attempt_outcomes']}`  ",
        f"Attempt strategies: `{data['worker']['attempt_strategies']}`",
        "",
        "## Master verification: worker result acceptance (verify.result)",
        "",
        f"Runs: **{data['verify_accept']['runs']}**, ok: "
        f"**{data['verify_accept']['ok']}** "
        f"({_fmt(data['verify_accept']['success_rate'])}%); system failures: "
        f"**{data['verify_accept']['system_failures']}**, judged success: "
        f"{_fmt(data['verify_accept']['success_rate_judged'])}%.",
        "",
        "| Quantity | count | min | mean | median | max |",
        "|---|---|---|---|---|---|",
        _row("Verify wall time (s)", data["verify_accept"]["elapsed_sec"]),
        _row("CP2K restart time (s)", data["verify_accept"]["cp2k_sec"]),
        _row("SCF steps to converge", data["verify_accept"]["scf_steps"], 2),
        "",
        f"By solver: `{data['verify_accept']['by_solver']}`  ",
        f"Failure codes: `{data['verify_accept']['codes']}`  ",
        f"Failure reasons: `{data['verify_accept']['failure_reasons']}`",
        "",
        "## Master verification: block recomputation (verify.peer)",
        "",
        f"Runs: **{data['verify_peer']['runs']}**, ok: "
        f"**{data['verify_peer']['ok']}** "
        f"({_fmt(data['verify_peer']['success_rate'])}%); system failures: "
        f"**{data['verify_peer']['system_failures']}**, judged success: "
        f"{_fmt(data['verify_peer']['success_rate_judged'])}%.",
        "",
        "| Quantity | count | min | mean | median | max |",
        "|---|---|---|---|---|---|",
        _row("Verify wall time (s)", data["verify_peer"]["elapsed_sec"]),
        _row("CP2K restart time (s)", data["verify_peer"]["cp2k_sec"]),
        _row("SCF steps to converge", data["verify_peer"]["scf_steps"], 2),
        "",
        f"By solver: `{data['verify_peer']['by_solver']}`  ",
        f"Failure codes: `{data['verify_peer']['codes']}`  ",
        f"Failure reasons: `{data['verify_peer']['failure_reasons']}`",
        "",
        "## Verification overhead per size",
        "",
        "Median CP2K restart time (OK verifications only) divided by median",
        "converged worker full-run time for the same n_atoms (different machines",
        "possible - state the hardware in the paper).",
        "",
        "| n_atoms | worker median s | verify median s | ratio |",
        "|---|---|---|---|",
    ]
    for n, st in data["overhead"].items():
        lines.append(f"| {n} | {_fmt(st['worker_median_sec'])} | "
                     f"{_fmt(st['verify_median_sec'])} | "
                     f"{_fmt(st['ratio'], 4)} |")
    lines += [
        "",
        "## Submissions (submit)",
        "",
        f"Total: **{data['submit']['total']}**; status: "
        f"`{data['submit']['status']}`  ",
        f"Rejection codes: `{data['submit']['reject_codes']}`",
        "",
    ]
    return "\n".join(lines)


def main(argv=None):
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--results", default="results",
                        help="results directory (default: results)")
    parser.add_argument("--md", default=None,
                        help="write the Markdown report here (default: stdout)")
    parser.add_argument("--json", dest="json_out", default=None,
                        help="also write the raw metrics as JSON")
    args = parser.parse_args(argv)

    data = summarize(args.results)
    report = render_markdown(data)
    if args.md:
        os.makedirs(os.path.dirname(os.path.abspath(args.md)), exist_ok=True)
        with open(args.md, "w", encoding="utf-8") as f:
            f.write(report)
    else:
        print(report)
    if args.json_out:
        try:
            text = json.dumps(data, ensure_ascii=False, indent=2,
                              sort_keys=True, allow_nan=False)
        except ValueError:
            text = json.dumps({}, ensure_ascii=False, indent=2,
                              sort_keys=True, allow_nan=False)
        with open(args.json_out, "w", encoding="utf-8") as f:
            f.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
