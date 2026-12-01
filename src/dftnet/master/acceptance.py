"""Acceptance policy: what the master believes about a worker's result.

Work in this network is the pair (prev_id, nonce): it uniquely defines the
geometry via seed(prev_id, nonce). Ready frames are deduplicated by that pair
before any geometry is generated.

The master does not trust worker numbers: it re-runs CP2K from the submitted
state and takes E/forces/gap/mag only from its own run. The heavy part
(verify_state_payload) still lives in the master; pure helpers move here first.
"""

import os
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


def accepted_response(verdict: dict, block_info: dict, kept, *,
                      reason_if_no_block=None) -> dict:
    """The answer to a worker whose result went into a block.

    Both paths (ready and normal) report the same fields: the worker reads the
    height and the reward from here, and the panel shows the block name.
    """
    block = block_info.get("block")
    resp = {
        "status": "accepted",
        "kept": kept,
        "energy_ev": verdict.get("energy_ev"),
        "scf": (verdict.get("state") or {}).get("scf"),
        "block": os.path.basename(block) if block else None,
        "height": block_info.get("seq"),
        "coinbase_txid": block_info.get("coinbase_txid"),
        "reward_paid": bool(block_info.get("reward_paid")),
        "worker_share": block_info.get("worker_share"),
    }
    if not block and reason_if_no_block is not None:
        resp["reason"] = block_info.get("reason") or reason_if_no_block
    return resp


def failure_reason(data: dict, soft_kinds, tr) -> tuple[str, str]:
    """Reason and kind of a worker-reported failure.

    The kind decides whether the attempt budget burns: a machine failure (OOM,
    SIGKILL, no CP2K) is not the task's fault, and one weak worker must not
    blacklist work for the whole network. The text is capped because it goes to
    logs and to the task record.
    """
    raw = (data.get("message") or data.get("error_reason")
           or tr("worker reported a calculation error"))
    if not isinstance(raw, str):
        raw = tr("worker reported a calculation error")
    kind = data.get("reason_kind")
    kind = (kind if isinstance(kind, str) and kind in soft_kinds else "task")
    return raw[:300], kind
