"""Local money finality: coins this node itself has CP2K-verified.

NOT consensus and NOT a block/UTXO rule. The UTXO set is the same on every
master; this module only answers, for THIS node, which UTXOs are backed by a
contiguous chain of locally verified blocks (its own `dft_status.json`).

A UTXO is final for the local wallet when its creating block and the ancestry
from the genesis up to that block passed CP2K on this node: the verified tip
(`verified_prefix`) is the last height with no gap below it. Anything above it
is "confirmed in a block, DFT not verified" - the wallet must not credit or
spend it while the local policy is `block`.

`dft_status.json` is written by the master (master/dft_status.py); this module
reads the plain JSON so the wallet does not import the master package.
"""

import json
import os

from ..protocol.consensus import COINBASE_MATURITY, DEFAULT_CONFIRMATIONS
from .queries import list_blocks, next_seq, utxo_set

STATUS_NAME = "dft_status.json"
POLICIES = ("block", "warn", "off")


def status_path(element_dir: str) -> str:
    """Where the local verification status of this chain lives."""
    return os.path.join(str(element_dir), STATUS_NAME)


def load_status(element_dir: str) -> dict | None:
    """The {seq: {block_id, verified, ...}} map, or None without a status file.

    A missing/broken file is not "everything verified": the caller treats only
    the rule-verified genesis as final (conservative local policy).
    """
    path = status_path(element_dir)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return None
    blocks = raw.get("blocks") if isinstance(raw, dict) else None
    if not isinstance(blocks, dict):
        return None
    return {str(k): dict(v) for k, v in blocks.items() if isinstance(v, dict)}


def verified_prefix(blocks: list[dict], status: dict | None) -> int:
    """Highest height such that every block 1..h is verified on this node.

    Genesis (seq 1) has no DFT result: it is verified by the fixed rule. A
    record counts only for the exact `block_id` of the current chain: a record
    left by a reorged block never verifies its replacement. The first gap
    stops the prefix; later verified blocks do not jump over it (ancestry).

    Finality follows the local `verified` decision of `dft_status.json`: a
    check-pointed prefix (`source="checkpoint"`) and an operator-trusted
    master's CP2K claim (`source="trusted:<ip>"`) both record verified=True
    as explicit local trust decisions and therefore count as final for the
    wallet. This is intentionally broader than `DftStatus.cp2k_verified()`,
    which only reports blocks this node recomputed itself (and is what the
    external X-CP2K-Verified claim advertises). See CONSENSUS.md "Wallet
    finality".
    """
    if not blocks:
        return 0
    first_seq = int(blocks[0].get("seq") or 0)
    final = 1 if first_seq == 1 else 0
    if status is None:
        return final
    for b in blocks:
        seq = int(b.get("seq") or 0)
        if seq <= final:
            continue
        if seq == 1:
            final = 1
            continue
        rec = status.get(str(seq)) or {}
        if rec.get("verified") is True and str(rec.get("block_id") or "") == \
                str(b.get("block_id") or ""):
            final = seq
        else:
            break
    return final


def finality_info(element_dir: str, view_dir: str | None = None, *,
                  policy: str = "block") -> dict:
    """Local finality report for the wallet/panel (never raises on a chain)."""
    where = str(view_dir or element_dir)
    try:
        blocks = list_blocks(where)
    except Exception:  # noqa: BLE001 - an unreadable chain is no finality
        blocks = []
    head = int(blocks[-1]["seq"]) if blocks else 0
    status = load_status(element_dir)
    final = verified_prefix(blocks, status)
    return {
        "policy": str(policy if policy in POLICIES else "block"),
        "status_file": status is not None,
        "head": head,
        "final_height": final,
        "unverified_ahead": max(0, head - final),
    }


def balances_final(element_dir: str, view_dir: str | None,
                   addresses: set[str] | None = None,
                   confirmations: int = DEFAULT_CONFIRMATIONS, *,
                   final_height: int | None = None,
                   enforce: bool = True) -> dict:
    """Balances split by confirmations AND local DFT finality.

    Per address: `available` (spendable now), `pending` (waiting for
    confirmations or maturity), `awaiting_dft` (confirmed but above the locally
    verified height), `total`. With `enforce=False` awaiting-dft coins stay in
    `available` (policy `warn`); with `enforce=True` (`block`) they do not.
    """
    where = str(view_dir or element_dir)
    if final_height is None:
        blocks = list_blocks(where)
        final_height = verified_prefix(blocks, load_status(element_dir))
    height = next_seq(where)
    result: dict[str, dict] = {}
    for _key, info in utxo_set(where).items():
        owners = set(info.get("addresses") or [])
        if not owners and info.get("address"):
            owners = {info["address"]}
        if not owners:
            continue
        if addresses is not None and not (owners & addresses):
            continue
        need = (COINBASE_MATURITY if info.get("coinbase")
                else max(0, int(confirmations)))
        confirmed = int(info["height"]) + need <= height
        dft_ok = int(info["height"]) <= int(final_height)
        value = int(info["value"])
        for addr in owners:
            rec = result.setdefault(addr, {
                "available": 0, "pending": 0, "awaiting_dft": 0, "total": 0})
            rec["total"] += value
            if not confirmed:
                rec["pending"] += value
            elif dft_ok or not enforce:
                rec["available"] += value
                if not dft_ok:
                    rec["awaiting_dft"] += value
            else:
                rec["awaiting_dft"] += value
    return result
