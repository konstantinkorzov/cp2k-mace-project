#!/usr/bin/env python3
"""Reading the chain for the wallet: outputs, values, transactions.

One pass over the blocks builds (output owners, values, transaction list); the
result is cached by (directory, height, head block_id), so a panel refresh does
not rescan the chain and a reorg invalidates the cache by itself. Nothing here
prints or mutates: views.py renders, core.py sends.
"""

import os

from .. import chain

_scan_cache: dict[str, tuple] = {}


def block_warning(block: dict, err: BaseException) -> dict:
    """One unreadable block as a JSON warning for the panel.

    A skipped block used to be invisible: the balance was quietly computed
    without it. The panel now gets the fact and the reason next to the data.
    """
    return {"what": "block", "seq": block.get("seq"),
            "block": block.get("name"),
            "error": f"{type(err).__name__}: {err}"}


def _scan(element_dir: str):
    """One pass over blocks: output addresses, values, transactions.

    The wallet used to read ALL blocks on every page refresh (audit 19, M-06).
    The cache is keyed by (directory, height, head block_id): the head changes
    once per block, so repeated panel requests are free, and a reorg changes
    block_id and the cache rebuilds itself.
    """
    blocks = chain.list_blocks(element_dir)
    tip = blocks[-1]["seq"] if blocks else 0
    head = blocks[-1]["block_id"] if blocks else ""
    key = os.path.abspath(str(element_dir))
    cached = _scan_cache.get(key)
    if cached and cached[0] == tip and cached[1] == head:
        return cached

    addr_map, values, entries = {}, {}, []
    warnings: list[dict] = []
    for b in blocks:
        try:
            txs = chain.read_block_txs(b["path"])
        except Exception as e:  # noqa: BLE001
            warnings.append(block_warning(b, e))
            continue
        for tx in txs:
            tid = tx.get("txid") or chain.txid_of(tx)
            for vout, o in enumerate(tx.get("outputs", [])):
                try:
                    owners = chain.output_owners(o)
                    values[(tid, vout)] = int(o["value"])
                except (KeyError, TypeError, ValueError) as e:
                    warnings.append({"what": "output", "seq": b["seq"],
                                     "txid": tid, "vout": vout,
                                     "error": f"{type(e).__name__}: {e}"})
                    continue
                addr_map[(tid, vout)] = owners
            entries.append((b["seq"], tx, tid))
    cached = (tip, head, addr_map, values, entries, warnings)
    _scan_cache[key] = cached
    if len(_scan_cache) > 16:
        # Directories of temporary chains (tests, reorg) must not pile up.
        for k in list(_scan_cache):
            if len(_scan_cache) <= 8:
                break
            if k != key:
                _scan_cache.pop(k, None)
    return cached


def _address_map(element_dir: str) -> dict:
    """(txid, vout) -> address over all blocks (to see whose inputs these are)."""
    return dict(_scan(element_dir)[2])


def scan_warnings(element_dir: str) -> list[dict]:
    """Blocks/outputs the last scan had to skip, for the JSON view."""
    return list(_scan(element_dir)[5])


def _transactions(element_dir: str, addresses: set[str]) -> list[dict]:
    tip, _head, addr_map, values, entries, _warnings = _scan(element_dir)
    rows = []
    for seq, tx, tid in entries:
        received = sum(
            o["value"] for o in tx.get("outputs", [])
            if chain.output_owners(o) & addresses)
        sent = 0
        for i in tx.get("inputs", []):
            if i.get("coinbase"):
                continue
            if (addr_map.get((i["txid"], int(i["vout"]))) or set()) & addresses:
                sent += values.get((i["txid"], int(i["vout"])), 0)
        fee = 0
        if tx.get("type") != "coinbase":
            total_in = sum(values.get((i["txid"], int(i["vout"])), 0)
                           for i in tx.get("inputs", []) if not i.get("coinbase"))
            total_out = sum(o["value"] for o in tx.get("outputs", []))
            fee = int(total_in - total_out)
        if received or sent:
            rows.append({
                "block": seq, "type": tx.get("type"), "txid": tid,
                "received": received, "sent": sent, "fee": fee,
                "confirmations": max(0, tip - seq + 1),
            })
    rows.sort(key=lambda r: (r["block"], r["type"]))
    return rows


def _output_value(element_dir: str, txid: str, vout: int) -> int:
    return int(_scan(element_dir)[3].get((txid, int(vout)), 0))



def _totals(element_dir: str, addresses: set[str], confirmations: int) -> dict:
    totals = {"available": 0, "pending": 0, "total": 0}
    for b in chain.balances(element_dir, addresses, confirmations).values():
        for k in totals:
            totals[k] += int(b.get(k) or 0)
    return totals


