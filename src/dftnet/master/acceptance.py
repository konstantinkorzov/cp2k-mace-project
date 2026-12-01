"""Acceptance policy: what the master believes about a worker's result.

The master does not trust worker numbers: it re-runs CP2K from the submitted
state and takes E/forces/gap/mag only from its own run. The heavy part
(verify_state_payload) still lives in the master; pure helpers move here first.
"""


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
