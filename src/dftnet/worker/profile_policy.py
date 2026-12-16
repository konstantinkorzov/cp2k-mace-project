#!/usr/bin/env python3
"""Worker-local policy for the CP2K profile carried by a v3 template.

Consensus decides whether a profile may enter the chain (profile_valid); the
worker decides whether THIS machine is willing to run it. The checks are
local settings only (worker.json cp2k.* or WORKER_* env) and never change the
template: a rejected profile is simply not run (the template is left to
expire and the master may issue another one).
"""

import os


def _number(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def local_limits(worker_cfg: dict | None = None) -> dict:
    """Read the local limits: env beats worker.json cp2k.*, 0 - no limit."""
    cfg = worker_cfg if isinstance(worker_cfg, dict) else {}
    cp2k = cfg.get("cp2k") if isinstance(cfg.get("cp2k"), dict) else {}

    def pick(env: str, key: str, default=0.0) -> float:
        raw = os.environ.get(env)
        if raw in (None, ""):
            raw = cp2k.get(key)
        if raw in (None, ""):
            return float(default)
        return _number(raw, default)

    raw_min = os.environ.get("WORKER_ALLOWED_MINIMIZERS")
    if raw_min is None:
        raw_min = cp2k.get("allowed_minimizers") or ""
    minimizers = tuple(x.strip().upper() for x in
                       str(raw_min).replace(";", ",").split(",") if x.strip())
    return {
        "max_cutoff": int(pick("WORKER_MAX_CUTOFF", "max_cutoff", 0)),
        "max_box_padding": pick("WORKER_MAX_BOX_PADDING",
                                "max_box_padding", 0.0),
        "max_min_cell_size": pick("WORKER_MAX_MIN_CELL",
                                  "max_min_cell_size", 0.0),
        "max_profile_scf": int(pick("WORKER_MAX_PROFILE_SCF",
                                    "max_profile_scf", 0)),
        "allowed_minimizers": minimizers,
    }


def profile_problems(template: dict, *, limits: dict | None = None,
                     worker_cfg: dict | None = None) -> list[str]:
    """Why this worker refuses to run the template profile ([] - accepts)."""
    if not isinstance(template, dict):
        return []
    params = template.get("cp2k_params")
    if not isinstance(params, dict):
        return []          # malformed template: nothing this policy can add
    lim = limits if isinstance(limits, dict) else local_limits(worker_cfg)
    bad: list[str] = []
    if lim.get("max_cutoff") and params.get("cutoff", 0) > lim["max_cutoff"]:
        bad.append(f"cutoff {params.get('cutoff')} > local limit "
                   f"{lim['max_cutoff']}")
    if (lim.get("max_box_padding")
            and _number(params.get("box_padding")) > lim["max_box_padding"]):
        bad.append(f"box_padding {params.get('box_padding')} > local limit "
                   f"{lim['max_box_padding']}")
    if (lim.get("max_min_cell_size")
            and _number(params.get("min_cell_size")) > lim["max_min_cell_size"]):
        bad.append(f"min_cell_size {params.get('min_cell_size')} > local limit "
                   f"{lim['max_min_cell_size']}")
    if (lim.get("max_profile_scf")
            and int(params.get("max_scf") or 0) > lim["max_profile_scf"]):
        bad.append(f"max_scf {params.get('max_scf')} > local limit "
                   f"{lim['max_profile_scf']}")
    allowed = lim.get("allowed_minimizers") or ()
    if allowed and str(params.get("ot_minimizer") or "").upper() not in allowed:
        bad.append(f"minimizer {params.get('ot_minimizer')!r} is not in the "
                   f"local allowlist {list(allowed)}")
    return bad


def make_check(worker_cfg: dict | None = None):
    """A `check(template) -> [reasons]` closure for TemplateClient."""
    limits = local_limits(worker_cfg)

    def check(template: dict) -> list[str]:
        return profile_problems(template, limits=limits)

    return check
