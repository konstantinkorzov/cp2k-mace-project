#!/usr/bin/env python3
"""Regression tests for the audit findings of 2026-12-21 (HEAD a98674d).

A-2: a JSON-legal lone surrogate (or any value without canonical bytes) in
     dft.json must become a coded verification problem, not UnicodeEncodeError /
     WireError escaping `_dft_problems`.
A-3: paper_metrics.load_jsonl must treat a directory named metrics.jsonl and a
     non-UTF-8 file as an empty source instead of aborting the report.
A-4: a damaged "at" field in the local wallet mempool cache must be dropped,
     not crash `_load_cache` (which fails the whole wallet panel closed).
A-1: mypy and silent-except ratchets are checked by test_types/test_logs.

Run: python3 test/test_audit_2026_12_21.py
"""

import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT, os.path.join(ROOT, "scripts")]

import paper_metrics  # noqa: E402

from dftnet.chain.verify import _dft_problems  # noqa: E402
from dftnet.protocol import wire  # noqa: E402
from dftnet.wallet import remote  # noqa: E402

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


def main():
    # --- A-2: wire rejects lone surrogates with WireError -------------------
    for label, value in (("str value", "\ud800"),
                         ("map key", {"\ud800": 1}),
                         ("nested", {"a": ["ok", {"b": "\udcff"}]})):
        try:
            wire.encode(value)
            raised, name = False, ""
        except wire.WireError as e:
            raised, name = True, type(e).__name__
        except Exception as e:  # noqa: BLE001
            raised, name = False, type(e).__name__
        check(f"wire.encode({label}) raises WireError", raised, name)
    check("wire still encodes plain UTF-8",
          wire.encode("caf\u00e9").startswith(b"\x05"))

    # --- A-2: _dft_problems returns a coded problem, never raises -----------
    header = {"n_atoms": 1, "charge": 0, "multiplicity": 1, "seq": 2,
              "dft_sha256": "0" * 64}
    dft = {"system": "\ud800", "energy_ev": 1.0,
           "geometry": [[0.0, 0.0, 0.0]],
           "forces_ev_ang": [[0.0, 0.0, 0.0]]}
    try:
        problems = _dft_problems(header, dft, deep=False)
        ok = (isinstance(problems, list) and problems
              and any("cannot be hashed" in str(p) for p in problems))
        detail = str(problems)
    except Exception as e:  # noqa: BLE001
        ok, detail = False, f"raised {type(e).__name__}: {e}"
    check("_dft_problems: surrogate in dft.json -> coded problem", ok, detail)

    # A non-JSON Python value (set) must also be a problem, not WireError.
    dft_set = {"energy_ev": 1.0, "geometry": [[0.0, 0.0, 0.0]],
               "forces_ev_ang": [[0.0, 0.0, 0.0]], "x": {1}}
    try:
        problems = _dft_problems(header, dft_set, deep=False)
        ok = any("cannot be hashed" in str(p) for p in problems)
        detail = str(problems)
    except Exception as e:  # noqa: BLE001
        ok, detail = False, f"raised {type(e).__name__}: {e}"
    check("_dft_problems: unhashable value -> coded problem", ok, detail)

    # Normal dft.json still hashes and reports a mismatch only when it differs.
    good = {"energy_ev": 1.0, "geometry": [[0.0, 0.0, 0.0]],
            "forces_ev_ang": [[0.0, 0.0, 0.0]]}
    header_good = dict(header, dft_sha256="0" * 64)
    problems = _dft_problems(header_good, good, deep=False)
    check("_dft_problems: valid dft only reports a hash mismatch",
          any("dft_sha256 does not match" in str(p) for p in problems)
          and not any("cannot be hashed" in str(p) for p in problems),
          str(problems))

    # --- A-3: paper_metrics.load_jsonl tolerates non-files and bad bytes ----
    tmp = tempfile.mkdtemp(prefix="audit_2026_12_21_")
    try:
        d = os.path.join(tmp, "metrics.jsonl")
        os.makedirs(d)
        check("load_jsonl(directory) -> []", paper_metrics.load_jsonl(d) == [])

        bad = os.path.join(tmp, "scf_stats.jsonl")
        with open(bad, "wb") as f:
            f.write(b"\xff\xfe\x00binary junk\n")
        try:
            rows = paper_metrics.load_jsonl(bad)
            check("load_jsonl(non-UTF-8) -> [] without raising", rows == [],
                  repr(rows))
        except Exception as e:  # noqa: BLE001
            check("load_jsonl(non-UTF-8) -> [] without raising", False,
                  f"{type(e).__name__}: {e}")

        goodp = os.path.join(tmp, "good.jsonl")
        with open(goodp, "w", encoding="utf-8") as f:
            f.write('{"event": "scf.result", "n_atoms": 3}\n\nnot json\n')
        rows = paper_metrics.load_jsonl(goodp)
        check("load_jsonl(good) keeps valid lines only",
              rows == [{"event": "scf.result", "n_atoms": 3}], repr(rows))
        check("load_jsonl(missing) -> []",
              paper_metrics.load_jsonl(os.path.join(tmp, "nope")) == [])
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)

    # --- A-4: damaged "at" in wallet mempool cache is dropped --------------
    tmp = tempfile.mkdtemp(prefix="audit_cache_")
    try:
        now = time.time()
        path = os.path.join(tmp, "mempool.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "txs": {
                "good": {"tx": {"a": 1}, "at": now},
                "str": {"tx": {"a": 1}, "at": "x"},
                "list": {"tx": {"a": 1}, "at": [1]},
                "inf": {"tx": {"a": 1}, "at": 1e999},
                "old": {"tx": {"a": 1}, "at": now - 2 * remote.CACHE_TTL_SEC},
                "badtx": {"tx": "not a dict", "at": now},
            }}, f)
        try:
            cache = remote._load_cache(path)
            ok = (set(cache) == {"good"}
                  and cache["good"]["tx"] == {"a": 1})
            detail = repr(cache)
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"{type(e).__name__}: {e}"
        check("_load_cache drops bad/expired records and keeps good", ok,
              detail)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)

    # --- A-4: malformed mempool rows never break the wallet view ------------
    try:
        txs = {
            "t1": {"inputs": [{"txid": [1], "vout": 0}],
                   "outputs": [{"value": "bad"}]},
            "t2": "not a dict",
            "t3": {"inputs": [{"txid": "a", "vout": "x"}],
                   "outputs": [{"value": 5}]},
        }
        rows = remote._mempool_rows(txs, {}, set())
        ok = isinstance(rows, list)
        detail = repr(rows)
    except Exception as e:  # noqa: BLE001
        ok, detail = False, f"{type(e).__name__}: {e}"
    check("_mempool_rows skips hostile rows without raising", ok, detail)

    print(f"\n{TOTAL - FAILED}/{TOTAL} passed")
    if FAILED:
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
