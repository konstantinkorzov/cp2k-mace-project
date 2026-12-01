"""Acceptance policy: what the master believes about a worker's result.

Work in this network is the pair (prev_id, nonce): it uniquely defines the
geometry via seed(prev_id, nonce). Ready frames are deduplicated by that pair
before any geometry is generated.

The master does not trust worker numbers: it re-runs CP2K from the submitted
state and takes E/forces/gap/mag only from its own run. The heavy part
(verify_state_payload) still lives in the master; pure helpers move here first.
"""

import re

PREV_ID_RE = re.compile(r"[0-9a-f]{64}")


def effective_multiplicity(n_atoms: int, cfg: dict) -> int:
    """Multiplicity that actually went to CP2K.

    If the config has 0, CP2K picks it from electron parity (1 or 2).
    The actual value is written to the block so the dataset shows which
    spin state was computed: for one element it depends on n.
    """
    mult = int(cfg.get("multiplicity") or 0)
    if mult > 0:
        return mult
    unit = max(1, int(cfg.get("formula_size") or 1))
    electrons = (int(cfg.get("n_valence") or 0) * int(n_atoms) // unit
                 - int(cfg.get("charge") or 0))
    return 1 if electrons % 2 == 0 else 2


def ready_key(prev_id: str, nonce: int) -> str:
    return f"{prev_id}:{int(nonce)}"


def ready_key_from(payload: dict, tr):
    """Key (prev_id, nonce) from a ready result WITHOUT generating geometry.

    Dedup must run before generation: otherwise three identical requests
    produce three full generations (n=250 - 8 s, n=2000 - up to a minute) from
    a free key (audit 19, H-05). Returns (key, why).
    """
    prev_id = str(payload.get("prev_id") or "").strip().lower()
    if not PREV_ID_RE.fullmatch(prev_id):
        return None, tr("no prev_id (64 hex) in the ready result")
    try:
        nonce = int(payload.get("nonce"))
    except (TypeError, ValueError):
        return None, tr("no nonce in the ready result")
    if not 0 <= nonce < (1 << 64):
        return None, tr("nonce is outside the uint64 range")
    return ready_key(prev_id, nonce), None
