"""Red warnings for the panel: what this master cannot do on this node.

Local policy only, never consensus. The `/admin/status` route ships these
warnings and the panel shows them as a red banner above the tabs:

* low_memory - the node's RAM is below one verification run of the largest
  recent block (a 23-atom Cu block at 600 Ry needs ~10 GB peak RSS; an 8 GB
  node fails with OOM/timeout forever, live 2027-01-01 on 94.249);
* wait_trust - block(s) gave up local CP2K after repeated system failures and
  now wait for a CP2K claim of a trusted master (config.json ->
  trusted_masters); without such masters the chain stays unverified here.
"""

from __future__ import annotations

from .. import chain as chain_mod
from . import memory as memory_mod
from . import trusted_masters as trusted_mod

# Only the recent blocks matter: the current task sizes, not an ancient small
# block on a chain that grew to 23-atom Cu clusters.
RECENT_FOR_MEMORY = 40


def _blocks(cfg: dict) -> list[dict]:
    try:
        return chain_mod.list_blocks(str(cfg.get("output_dir") or ""))
    except Exception:  # noqa: BLE001 - no chain yet is not a warning
        return []


def low_memory_warning(cfg: dict, blocks: list[dict] | None = None,
                       capacity_probe=None) -> dict | None:
    """Panel warning when the node RAM is too small for current verifications."""
    if blocks is None:
        blocks = _blocks(cfg)
    recent = list(blocks or [])[-RECENT_FOR_MEMORY:]
    n_max = max((int(b.get("n_atoms") or 0) for b in recent), default=0)
    return memory_mod.low_memory_warning(
        n_max, cfg.get("cutoff"), capacity_probe=capacity_probe)


def wait_trust_warning(cfg: dict, status, blocks: list[dict] | None = None
                       ) -> dict | None:
    """Panel warning about blocks that wait for a trusted master's CP2K claim."""
    if status is None or blocks is None:
        return None
    seqs = status.waiting_trust_seqs(blocks)
    if not seqs:
        return None
    fails = max((int((status.get(s) or {}).get("system_failures") or 0)
                 for s in seqs), default=0)
    listed = ", ".join(str(s) for s in seqs[:12])
    if len(seqs) > 12:
        listed += ", ..."
    trusted = trusted_mod.normalise((cfg or {}).get("trusted_masters"))
    if trusted:
        text = ("Block(s) {seqs} failed local CP2K verification {n} time(s) "
                "with a system error (OOM/timeout): CP2K is not retried for "
                "them; waiting for a CP2K claim from a trusted master.")
    else:
        text = ("Block(s) {seqs} failed local CP2K verification {n} time(s) "
                "with a system error (OOM/timeout): CP2K is not retried for "
                "them; waiting for a CP2K claim from a trusted master, but no "
                "trusted masters are configured (config.json -> "
                "trusted_masters).")
    return {"id": "wait_trust", "level": "error", "text": text,
            "vars": {"seqs": listed, "n": fails}}


def master_warnings(cfg: dict, status=None, blocks: list[dict] | None = None,
                    capacity_probe=None) -> list[dict]:
    """All red warnings of the running master (the panel banner)."""
    if blocks is None:
        blocks = _blocks(cfg)
    out: list[dict] = []
    low = low_memory_warning(cfg, blocks, capacity_probe=capacity_probe)
    if low:
        out.append(low)
    wait = wait_trust_warning(cfg, status, blocks)
    if wait:
        out.append(wait)
    return out
