#!/usr/bin/env python3
"""Runtime settings overlay: release defaults stay tracked, operator values in results/.

Run: python3 test/test_local_config_overlay.py
"""

import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from config_loader import Config  # noqa: E402
from dftnet.core import local_config  # noqa: E402
from dftnet.master import config_load  # noqa: E402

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
    tmp = tempfile.mkdtemp(prefix="cfg_overlay_")
    try:
        print("--- config.json defaults + results overlay ---")
        base = {
            "language": {"value": "en", "help": "release lang"},
            "system": {"value": {"name": "Fe", "composition": {"Fe": 1},
                                 "atom_diameter": 2.48}, "help": "sys help"},
            "cluster": {"value": {
                "limits": {"max_registered_workers": 200, "new_limit": 5},
                "help": {"limits": {"max_registered_workers": "release help"}},
            }, "help": "cluster help"},
            "new_release_key": {"value": 7, "help": "new"},
        }
        over = {
            "language": "ru",
            "system": {"name": "Cu", "composition": {"Cu": 1},
                       "atom_diameter": 2.56},
            "cluster": {"limits": {"max_registered_workers": 400}},
            "local_only": "keep",
        }
        merged = local_config.merge_config_doc(base, over)
        check("local values win and release help is kept",
              merged["language"]["value"] == "ru"
              and merged["language"]["help"] == "release lang"
              and merged["system"]["value"]["name"] == "Cu"
              and merged["system"]["value"]["composition"] == {"Cu": 1},
              merged)
        check("nested sections merge: local wins, release keys stay",
              merged["cluster"]["value"]["limits"] == {
                  "max_registered_workers": 400, "new_limit": 5}
              and merged["cluster"]["value"]["help"]["limits"]
              ["max_registered_workers"] == "release help")
        check("a new release key survives and a local-only key is kept",
              merged["new_release_key"]["value"] == 7
              and merged["local_only"]["value"] == "keep")

        base_path = os.path.join(tmp, "config.json")
        over_path = local_config.config_overlay_path(tmp)
        with open(base_path, "w", encoding="utf-8") as f:
            json.dump(base, f, indent=2)
        with open(over_path, "w", encoding="utf-8") as f:
            json.dump(over, f, indent=2)
        cfg = Config.load(base_path, over_path)
        check("Config.load applies the overlay over the release file",
              cfg["language"] == "ru" and cfg["system"]["name"] == "Cu"
              and cfg["new_release_key"] == 7
              and cfg.help("language") == "release lang")
        check("Config.load without an overlay reads the release file only",
              Config.load(base_path)["language"] == "en")

        print("--- master persist_value writes the overlay, not the tracked file ---")
        before = open(base_path, encoding="utf-8").read()
        config_load.persist_value(base_path, over_path, "language", "ru", lambda s: s)
        with open(over_path, encoding="utf-8") as f:
            written = json.load(f)
        check("persist_value changes only the overlay",
              open(base_path, encoding="utf-8").read() == before
              and written.get("language") == "ru", written)
        config_load.persist_value(base_path, over_path, "language", "en", lambda s: s)
        with open(over_path, encoding="utf-8") as f:
            written = json.load(f)
        check("a value returned to the release default is removed",
              "language" not in written, written)
        check("the master overlay path is results/config.local.json",
              config_load.overlay_path(tmp) == over_path)

        print("--- migration diff: sparse values vs the old release ---")
        migrated = local_config.migrate_docs(base, {
            **base,
            "system": {"value": {"name": "Cu", "composition": {"Cu": 1},
                                 "atom_diameter": 2.56},
                       "help": "old help must not leak"},
        })
        check("only the changed key is migrated, help is ignored",
              migrated == {"system": {"name": "Cu", "composition": {"Cu": 1},
                                      "atom_diameter": 2.56}}, migrated)
        check("an unchanged config migrates to an empty overlay",
              local_config.migrate_docs(base, base) == {})

        print("--- worker.json defaults + results overlay ---")
        wbase = {"cp2k": {"omp_threads": 0, "template_deadline_sec": 2700,
                          "new": 1}, "verbose_cp2k": True}
        wover_path = local_config.worker_overlay_path(tmp)
        wbase_path = os.path.join(tmp, "worker.json")
        with open(wbase_path, "w", encoding="utf-8") as f:
            json.dump(wbase, f)
        with open(wover_path, "w", encoding="utf-8") as f:
            json.dump({"cp2k": {"template_deadline_sec": 3600},
                       "verbose_cp2k": False}, f)
        wmerged = local_config.load_worker_doc(wbase_path, wover_path)
        check("worker overlay merges local keys with release keys (no base file)",
              wmerged == {"cp2k": {"omp_threads": 0,
                                   "template_deadline_sec": 3600, "new": 1},
                          "verbose_cp2k": False}, wmerged)

        from dftnet.worker import runner
        old_env = os.environ.get("WORKER_RESULTS_DIR")
        os.environ["WORKER_RESULTS_DIR"] = tmp
        try:
            loaded = runner.load_worker_config(wbase_path)
        finally:
            if old_env is None:
                os.environ.pop("WORKER_RESULTS_DIR", None)
            else:
                os.environ["WORKER_RESULTS_DIR"] = old_env
        check("the worker loader applies worker.local.json from results",
              loaded.get("cp2k", {}).get("template_deadline_sec") == 3600
              and loaded.get("cp2k", {}).get("omp_threads") == 0
              and loaded.get("verbose_cp2k") is False, loaded)

        print("--- invalid overlay values fail with SystemExit, not a traceback ---")
        bad_path = os.path.join(tmp, "bad_config.json")
        bad_over = os.path.join(tmp, "bad_overlay.json")
        with open(bad_path, "w", encoding="utf-8") as f:
            json.dump(base, f)
        with open(bad_over, "w", encoding="utf-8") as f:
            json.dump({"system": {"name": "Cu",
                                  "composition": {"Cu": "x"}}}, f)
        bad_cfg = Config.load(bad_path, bad_over)
        clean_exit = ""
        try:
            config_load.load(bad_cfg, tmp, tr=lambda s: s)
        except SystemExit as e:
            clean_exit = str(e)
        except Exception as e:  # noqa: BLE001
            clean_exit = "WRONG " + type(e).__name__ + ": " + str(e)
        check("a non-integer composition count raises SystemExit",
              clean_exit.startswith("system.composition:"), clean_exit)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
