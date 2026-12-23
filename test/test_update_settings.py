#!/usr/bin/env python3
"""Update keeps local panel settings without a dirty-tree refusal.

Covers scripts/merge_local_settings.py (the helper panel_update.sh calls after
checking out a release) and the dirty-tree handling in panel_update.sh.

Run: python3 test/test_update_settings.py
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
sys.path.insert(0, SCRIPTS)
import merge_local_settings as mls  # noqa: E402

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


def test_merge_config():
    print("--- config.json: release help/keys + local values ---")
    from dftnet.protocol import consensus
    full_release = dict(consensus.CP2K_PROFILE)
    full_local = dict(full_release, cutoff=700, box_padding=5,
                      min_cell_size=12, cell_max_factor=4,
                      dftd3_r_cutoff=15)
    release = {
        "language": {"value": "en", "help": "release help"},
        "template_geometry_version": {"value": 8, "help": "geom help"},
        "new_release_key": {"value": 7, "help": "new"},
        "cluster": {"value": {
            "limits": {"max_registered_workers": 200, "new_limit": 5},
            "execution": {"omp_threads": 0, "print_level": "LOW"},
            "help": {"limits": {"max_registered_workers": "new help"}},
        }, "help": "cluster help"},
        "cp2k_profile": {"value": full_release,
                         "help": "release profile help"},
    }
    local = {
        "language": {"value": "ru", "help": "old help"},
        "template_geometry_version": {"value": 8, "help": "old geom help"},
        "cluster": {"value": {
            "limits": {"max_registered_workers": 400},
            "execution": {"omp_threads": 4},
            "help": {"limits": {"max_registered_workers": "old help"}},
        }, "help": "old cluster help"},
        "cp2k_profile": {"value": full_local, "help": "old profile help"},
        "local_only_key": {"value": "keep", "help": "local"},
    }
    merged = mls.merge_config(release, local)
    check("local values win (language, geometry version)",
          merged["language"]["value"] == "ru"
          and merged["template_geometry_version"]["value"] == 8)
    check("release help texts win over stale local help",
          merged["language"]["help"] == "release help"
          and merged["cluster"]["help"] == "cluster help"
          and merged["cluster"]["value"]["help"]["limits"]
          ["max_registered_workers"] == "new help")
    check("a new release key survives",
          merged.get("new_release_key", {}).get("value") == 7)
    check("nested cluster values merge: local wins, new release keys kept",
          merged["cluster"]["value"]["limits"]["max_registered_workers"] == 400
          and merged["cluster"]["value"]["limits"]["new_limit"] == 5
          and merged["cluster"]["value"]["execution"]["omp_threads"] == 4
          and merged["cluster"]["value"]["execution"]["print_level"] == "LOW")
    prof = merged["cp2k_profile"]["value"]
    check("local profile choice (cutoff 700) wins",
          prof["cutoff"] == 700)
    check("integer spellings of float profile fields become canonical floats",
          all(type(prof[k]) is float and prof[k] == v for k, v in (
              ("box_padding", 5.0), ("min_cell_size", 12.0),
              ("cell_max_factor", 4.0), ("dftd3_r_cutoff", 15.0))),
          prof)
    from dftnet.protocol import consensus
    check("the merged profile passes profile_valid",
          consensus.profile_valid(prof) == [], consensus.profile_valid(prof))
    check("a local-only key is kept",
          merged.get("local_only_key", {}).get("value") == "keep")
    stale = dict(release)
    stale_local = dict(local)
    stale_local["cp2k_profile"] = {
        "value": dict(full_release, cutoff=400, box_padding=4.0),
        "help": "old"}
    stale_merged = mls.merge_config(stale, stale_local)
    stale_prof = stale_merged["cp2k_profile"]["value"]
    check("a stale local profile outside the v32 envelope falls back "
          "to the release profile",
          stale_prof["cutoff"] == full_release["cutoff"]
          and stale_prof["box_padding"] == full_release["box_padding"],
          stale_prof)


def test_merge_worker():
    print("--- worker.json: local values win, new release keys kept ---")
    release = {"cp2k": {"omp_threads": 0, "template_deadline_sec": 2700,
                        "max_scf": 200, "new_key": 1},
               "verbose_cp2k": True, "results_dir": "results"}
    local = {"cp2k": {"template_deadline_sec": 3600, "omp_threads": 0},
             "verbose_cp2k": False}
    merged = mls.merge_worker(release, local)
    check("local worker settings win",
          merged["cp2k"]["template_deadline_sec"] == 3600
          and merged["verbose_cp2k"] is False)
    check("new release worker keys and values are kept",
          merged["cp2k"]["new_key"] == 1 and merged["cp2k"]["max_scf"] == 200
          and merged["results_dir"] == "results")


def test_cli_roundtrip():
    print("--- CLI: merge onto the checked-out release files ---")
    tmp = tempfile.mkdtemp(prefix="merge-settings-")
    try:
        os.makedirs(os.path.join(tmp, "src"))
        release_cfg = {
            "language": {"value": "en", "help": "help"},
            "cp2k_profile": {"value": {"box_padding": 4.0, "cutoff": 400},
                             "help": "help"},
        }
        release_worker = {"cp2k": {"template_deadline_sec": 2700}, "new": 1}
        with open(os.path.join(tmp, "src", "config.json"), "w") as f:
            json.dump(release_cfg, f, indent=2)
        with open(os.path.join(tmp, "src", "worker.json"), "w") as f:
            json.dump(release_worker, f, indent=2)
        local_dir = os.path.join(tmp, "saved")
        os.makedirs(os.path.join(local_dir, "src"))
        with open(os.path.join(local_dir, "src", "config.json"), "w") as f:
            json.dump({"language": {"value": "ru", "help": "old"},
                       "cp2k_profile": {"value": {"box_padding": 4,
                                                  "cutoff": 400},
                                        "help": "old"}}, f)
        with open(os.path.join(local_dir, "src", "worker.json"), "w") as f:
            json.dump({"cp2k": {"template_deadline_sec": 3600}}, f)
        before_cfg = open(os.path.join(tmp, "src", "config.json"),
                          encoding="utf-8").read()
        before_wrk = open(os.path.join(tmp, "src", "worker.json"),
                          encoding="utf-8").read()
        proc = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS, "merge_local_settings.py"),
             "--release-root", tmp,
             "--local-config", os.path.join(local_dir, "src", "config.json"),
             "--local-worker", os.path.join(local_dir, "src", "worker.json")],
            cwd=ROOT, capture_output=True, text=True, timeout=60)
        check("the helper exits 0", proc.returncode == 0, proc.stderr)
        check("CLI leaves the tracked release files untouched",
              open(os.path.join(tmp, "src", "config.json"),
                   encoding="utf-8").read() == before_cfg
              and open(os.path.join(tmp, "src", "worker.json"),
                       encoding="utf-8").read() == before_wrk)
        with open(os.path.join(tmp, "results", "config.local.json"),
                  encoding="utf-8") as f:
            cfg_text = f.read()
        over = json.loads(cfg_text)
        check("CLI writes only the changed config key into the overlay",
              over == {"language": "ru"} and cfg_text.endswith("\n"),
              (over, cfg_text[:200]))
        with open(os.path.join(tmp, "results", "worker.local.json"),
                  encoding="utf-8") as f:
            wover = json.load(f)
        check("CLI writes the changed worker setting into its overlay",
              wover == {"cp2k": {"template_deadline_sec": 3600}}, wover)

        # With the OLD release base, a value equal to the old default is not
        # a local override: the new release default must apply.
        old_base = os.path.join(tmp, "old_config.json")
        with open(old_base, "w", encoding="utf-8") as f:
            json.dump({"language": {"value": "ru", "help": "old"},
                       "cp2k_profile": {"value": {"box_padding": 4,
                                                  "cutoff": 400},
                                        "help": "old"}}, f)
        old_worker = os.path.join(tmp, "old_worker.json")
        with open(old_worker, "w", encoding="utf-8") as f:
            json.dump({"cp2k": {"template_deadline_sec": 3600}}, f)
        proc2 = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS, "merge_local_settings.py"),
             "--release-root", tmp,
             "--local-config", os.path.join(local_dir, "src", "config.json"),
             "--local-worker", os.path.join(local_dir, "src", "worker.json"),
             "--base-config", old_base,
             "--base-worker", old_worker],
            cwd=ROOT, capture_output=True, text=True, timeout=60)
        check("the helper exits 0 with the old base", proc2.returncode == 0,
              proc2.stderr)
        with open(os.path.join(tmp, "results", "config.local.json"),
                  encoding="utf-8") as f:
            over2 = json.load(f)
        with open(os.path.join(tmp, "results", "worker.local.json"),
                  encoding="utf-8") as f:
            wover2 = json.load(f)
        check("a value equal to the old release base is not pinned in the overlay",
              over2 == {} and wover2 == {}, (over2, wover2))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_profile_message():
    print("--- CLI: stale_profile message matches profile_valid ---")
    from dftnet.protocol import consensus
    tmp = tempfile.mkdtemp(prefix="merge-msg-")
    try:
        src = os.path.join(ROOT, "src")
        for name, prof, expect_msg, expect_cut in (
                ("valid", dict(consensus.CP2K_PROFILE, cutoff=650), False, 650),
                ("stale", dict(consensus.CP2K_PROFILE, cutoff=400,
                               box_padding=4.0), True,
                 consensus.CP2K_PROFILE["cutoff"])):
            work = os.path.join(tmp, name)
            os.makedirs(os.path.join(work, "src"))
            shutil.copy(os.path.join(src, "config.json"),
                        os.path.join(work, "src", "config.json"))
            shutil.copy(os.path.join(src, "worker.json"),
                        os.path.join(work, "src", "worker.json"))
            loc = os.path.join(tmp, name + ".json")
            with open(loc, "w", encoding="utf-8") as f:
                json.dump({"cp2k_profile": {"value": prof}}, f)
            out = subprocess.run(
                [sys.executable,
                 os.path.join(SCRIPTS, "merge_local_settings.py"),
                 "--release-root", work, "--local-config", loc],
                capture_output=True, text=True)
            over_path = os.path.join(work, "results", "config.local.json")
            over = (json.load(open(over_path, encoding="utf-8"))
                    if os.path.exists(over_path) else {})
            if "cp2k_profile" in over:
                cut = over["cp2k_profile"]["cutoff"]
            else:
                release = json.load(open(
                    os.path.join(work, "src", "config.json"),
                    encoding="utf-8"))
                cut = release["cp2k_profile"]["value"]["cutoff"]
            merged = {"release_untouched": True}
            said = "outside the consensus envelope" in (out.stdout or "")
            check(f"CLI: {name} local profile reports stale={expect_msg} "
                  f"and keeps cutoff {expect_cut}",
                  out.returncode == 0 and said is expect_msg
                  and cut == expect_cut,
                  (out.returncode, out.stdout, cut))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_update_script():
    print("--- panel_update.sh knows the settings files ---")
    with io.open(os.path.join(SCRIPTS, "panel_update.sh"),
                 encoding="utf-8") as f:
        sh = f.read()
    check("the script lists config.json and worker.json as settings",
          'SETTINGS_FILES=("src/config.json" "src/worker.json")' in sh)
    check("it saves, cleans and merges them after checkout",
          'merge_local_settings.py' in sh
          and '--local-config "$SAVE_DIR/src/config.json"' in sh
          and 'local settings saved for merge' in sh)
    check("other dirty tracked files still refuse the update",
          'FOREIGN="$FOREIGN $f"' in sh
          and 'FAIL dirty tree ($FOREIGN)' in sh)


def main():
    test_merge_config()
    test_merge_worker()
    test_cli_roundtrip()
    test_profile_message()
    test_update_script()
    print()
    print(f"RESULT: {'PASS' if FAILED == 0 else 'FAIL'} ({TOTAL - FAILED}/{TOTAL})")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
