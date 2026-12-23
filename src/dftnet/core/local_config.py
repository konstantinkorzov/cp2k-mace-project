#!/usr/bin/env python3
"""Runtime settings overlay: tracked defaults + operator values in results/.

`src/config.json` and `src/worker.json` are tracked files: they hold the
release defaults and the help texts. Operator changes (the panel, the master's
admin API, an element preset) used to be written into those files, which made
the working tree dirty and could conflict with a signed-tag update.

Now the runtime values live in `<results>/config.local.json` and
`<results>/worker.local.json` (results is git-ignored):

  * config overlay: {key: value} at the top level; dict sections (`system`,
    `cluster`, ...) merge recursively, release help texts always win and new
    release keys stay visible;
  * worker overlay: a plain object merged recursively (local keys win);
  * a setting returned to the release default is removed from the overlay;
  * the tracked files stay clean and updates never touch the local settings.

The overlay is local node state, like `results/peers.json`: peers never read
it, it only feeds this node's master/panel/worker config after the merge.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

CONFIG_OVERLAY = "config.local.json"
WORKER_OVERLAY = "worker.local.json"


def config_overlay_path(results_root: str) -> str:
    """Path of the runtime config overlay in one results root."""
    return os.path.join(str(results_root), CONFIG_OVERLAY)


def worker_overlay_path(results_root: str) -> str:
    """Path of the runtime worker overlay in one results root."""
    return os.path.join(str(results_root), WORKER_OVERLAY)


def default_results_root(project_root: str) -> str:
    """The results root of a node: WORKER_RESULTS_DIR/RESULTS_DIR or default."""
    env = (os.environ.get("WORKER_RESULTS_DIR")
           or os.environ.get("RESULTS_DIR") or "").strip()
    if env:
        return env if os.path.isabs(env) else os.path.join(project_root, env)
    return os.path.join(str(project_root), "results")


def read_json(path: str | None) -> dict | None:
    """Read a JSON object; None when missing, unreadable or not an object."""
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_json(path: str, doc: dict) -> None:
    """Write JSON atomically (2-space, trailing newline), keeping its owner."""
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, indent=2, ensure_ascii=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    try:                       # the panel runs as root in the container
        st = os.stat(path)
        os.chown(tmp, st.st_uid, st.st_gid)
    except OSError:
        pass
    os.replace(tmp, path)


def merge_values(base, local):
    """Overlay a local value on a release value (dicts merge, local wins).

    A `help` key inside a nested section stays from the release.
    """
    if isinstance(base, dict) and isinstance(local, dict):
        out = {}
        for key, value in base.items():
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


def values_equal(a, b) -> bool:
    """Deep JSON equality (dict order does not matter)."""
    if isinstance(a, dict) and isinstance(b, dict):
        return (set(a) == set(b)
                and all(values_equal(a[k], b[k]) for k in a))
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(
            values_equal(x, y) for x, y in zip(a, b))
    if type(a) is bool or type(b) is bool:
        return type(a) is type(b) and a == b
    return a == b


def _entry_value(entry):
    """The value of a {value, help} config entry, or a flat value as is."""
    if (isinstance(entry, dict) and "value" in entry
            and set(entry) <= {"value", "help"}):
        return entry["value"]
    return entry


def is_config_entry(entry) -> bool:
    """Is this entry in the {value, help} config.json format?"""
    return (isinstance(entry, dict) and "value" in entry and "help" in entry
            and len(entry) <= 3)


# Sections whose release defaults should merge with a local override: new
# release limits/keys survive next to the operator's values. Other values are
# replaced whole: a map such as system.composition must not keep the old
# element's keys ({Fe: 1} + {Cu: 1} must stay {Cu: 1}, not both).
MERGE_SECTIONS = ("cluster",)


def merge_config_doc(base_doc: dict, overlay_values: dict | None) -> dict:
    """Release config document + overlay values -> merged {value, help} doc."""
    overlay = overlay_values if isinstance(overlay_values, dict) else {}
    out: dict = {}
    for key, entry in (base_doc or {}).items():
        if is_config_entry(entry):
            value = entry["value"]
            if key in overlay:
                value = (merge_values(value, overlay[key])
                         if key in MERGE_SECTIONS else overlay[key])
            out[key] = {"value": value, "help": entry["help"]}
        elif key in overlay:
            out[key] = overlay[key]
        else:
            out[key] = entry
    for key, value in overlay.items():
        if key not in out:
            out[key] = {"value": value, "help": "local override"}
    return out


def config_values_from_doc(doc: dict) -> tuple[dict, dict]:
    """(values, helps) from a config document, same rules as Config.load."""
    values: dict = {}
    helps: dict = {}
    for key, entry in (doc or {}).items():
        if is_config_entry(entry):
            values[key] = entry["value"]
            helps[key] = entry["help"]
        else:
            values[key] = entry
    return values, helps


def load_config_doc(base_path: str, overlay_path: str | None) -> dict:
    """Base config document overlaid with the runtime values."""
    base = read_json(base_path) or {}
    overlay = read_json(overlay_path) if overlay_path else None
    return merge_config_doc(base, overlay)


def load_worker_doc(base_path: str | None, overlay_path: str | None) -> dict:
    """Base worker.json overlaid with the runtime worker values."""
    base = read_json(base_path) if base_path else None
    overlay = read_json(overlay_path) if overlay_path else None
    if base is None and overlay is None:
        return {}
    return merge_values(base or {}, overlay or {})


def diff_values(base, current):
    """Sparse local override of `current` against `base` (None if equal)."""
    if values_equal(base, current):
        return None, False
    if isinstance(base, dict) and isinstance(current, dict):
        out: dict = {}
        for key, value in current.items():
            if key == "help" and key in base:
                continue
            if key in base:
                sub, changed = diff_values(base[key], value)
                if changed:
                    out[key] = sub
            else:
                out[key] = value
        return out, True
    return current, True


def migrate_docs(base_doc: dict | None, current_doc: dict | None
                 ) -> dict:
    """Overlay values that turn the base document into the current one.

    The whole top-level value is stored for a changed key (not a nested
    diff): maps such as system.composition must be replaced, not merged, and
    a section listed in MERGE_SECTIONS still deep-merges with the release.
    """
    base_doc = base_doc if isinstance(base_doc, dict) else {}
    current_doc = current_doc if isinstance(current_doc, dict) else {}
    out: dict = {}
    for key, current in current_doc.items():
        base_val = _entry_value(base_doc.get(key))
        cur_val = _entry_value(current)
        if not values_equal(base_val, cur_val):
            out[key] = cur_val
    # A key removed locally from the release defaults is not expressible by
    # an overlay; the release default stays (the file is not a full copy).
    return out


def write_overlay(path: str, values: dict) -> None:
    """Persist overlay values (empty dict when every setting is default)."""
    write_json(path, values if isinstance(values, dict) else {})


def set_overlay_value(path: str, key: str, value,
                      base_doc: dict | None = None) -> dict:
    """Set one runtime setting relative to the release default.

    When the value equals the release default the key is removed from the
    overlay, so a later release default change is picked up.
    """
    overlay = read_json(path) or {}
    if base_doc is not None and key in base_doc:
        if values_equal(_entry_value(base_doc[key]), value):
            overlay.pop(key, None)
        else:
            overlay[key] = value
    else:
        overlay[key] = value
    write_overlay(path, overlay)
    return overlay
