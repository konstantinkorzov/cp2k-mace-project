#!/usr/bin/env python3
"""Merge operator-local settings over a freshly checked-out release.

The panel saves `src/config.json` and `src/worker.json` in place (both are
tracked files), so a node that ever changed a setting has a dirty working tree
and `git checkout <tag>` in panel_update.sh refuses. panel_update.sh saves the
dirty settings files aside, cleans them for the checkout, and calls this helper
to overlay the saved settings on the new release without losing new fields or
help texts from the release.

    python3 scripts/merge_local_settings.py --release-root ROOT \
        [--local-config OLD_CONFIG] [--local-worker OLD_WORKER]

* config.json entries are `{value, help}`: the release keeps its key set and
  help texts, a local `value` wins (recursively for dict sections such as
  `system` or `cluster`; nested `help` text stays from the release). The
  `cp2k_profile` value is normalised with `consensus.normalize_profile`, so an
  integer spelling (`4` instead of `4.0`) can never leak back as a
  non-canonical profile.
* worker.json is a plain object: local keys win recursively, new release keys
  are kept.
* A missing local file is ignored. Files are written as 2-space JSON with a
  trailing newline (the repository spelling).
"""

from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "src"))

from dftnet.protocol import consensus  # noqa: E402


def merge_values(release, local):
    """Overlay local settings on a release value (dicts merge, local wins)."""
    if isinstance(release, dict) and isinstance(local, dict):
        out = {}
        for key, value in release.items():
            if key == "help":
                out[key] = value
            elif key in local:
                out[key] = merge_values(value, local[key])
            else:
                out[key] = value
        for key, value in local.items():
            if key not in out:
                out[key] = value
        return out
    return local


def merge_config(release: dict, local: dict) -> dict:
    """Release keys/help + operator values (release order is kept)."""
    out = {}
    for key, entry in release.items():
        if not isinstance(local, dict) or key not in local:
            out[key] = entry
            continue
        loc = local[key]
        if (isinstance(entry, dict) and "value" in entry and "help" in entry
                and isinstance(loc, dict) and "value" in loc):
            merged = dict(entry)
            merged["value"] = merge_values(entry.get("value"), loc.get("value"))
            out[key] = merged
        else:
            out[key] = loc
    if isinstance(local, dict):
        for key, entry in local.items():
            if key not in out:
                out[key] = entry
    profile = out.get("cp2k_profile")
    if isinstance(profile, dict) and isinstance(profile.get("value"), dict):
        profile["value"] = consensus.normalize_profile(profile["value"])
        if consensus.profile_valid(profile["value"]):
            # A saved local profile from an older fork (for example cutoff
            # 400 / padding 4 of v31) is outside the v32 envelope; keep the
            # release default instead of breaking template issue on this node.
            release_profile = (release.get("cp2k_profile") or {}).get("value")
            if isinstance(release_profile, dict):
                profile["value"] = dict(release_profile)
    return out


def merge_worker(release: dict, local: dict) -> dict:
    """Plain worker settings: local keys win recursively."""
    return merge_values(release, local)


def _read(path: str) -> dict | None:
    if not path or not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else None


def _write(path: str, doc: dict) -> None:
    tmp = path + ".merge.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-root", default=ROOT)
    parser.add_argument("--local-config", default="")
    parser.add_argument("--local-worker", default="")
    args = parser.parse_args(argv)
    root = os.path.abspath(args.release_root)
    changed: list[str] = []
    cfg_path = os.path.join(root, "src", "config.json")
    loc_cfg = _read(args.local_config)
    rel_cfg = _read(cfg_path)
    if loc_cfg is not None and rel_cfg is not None:
        stale_profile = False
        local_profile = ((loc_cfg.get("cp2k_profile") or {}).get("value")
                         if isinstance(loc_cfg.get("cp2k_profile"), dict) else None)
        if isinstance(local_profile, dict):
            # profile_valid returns the list of problems: [] means valid.
            stale_profile = bool(consensus.profile_valid(
                consensus.normalize_profile(local_profile)))
        _write(cfg_path, merge_config(rel_cfg, loc_cfg))
        changed.append("src/config.json")
        if stale_profile:
            print("local cp2k_profile is outside the consensus envelope - "
                  "the release default profile is used")
    wrk_path = os.path.join(root, "src", "worker.json")
    loc_wrk = _read(args.local_worker)
    rel_wrk = _read(wrk_path)
    if loc_wrk is not None and rel_wrk is not None:
        _write(wrk_path, merge_worker(rel_wrk, loc_wrk))
        changed.append("src/worker.json")
    print("local settings merged: " + (", ".join(changed) if changed else "none"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
