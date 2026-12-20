#!/usr/bin/env python3
"""Reading the chain for the wallet: outputs, values, transactions.

One pass over the blocks builds (output owners, values, transaction list); the
result is cached by (directory, height, head block_id), so a panel refresh does
not rescan the chain and a reorg invalidates the cache by itself. Nothing here
prints or mutates: views.py renders, core.py sends.
"""

import os
from typing import NamedTuple

from .. import chain
from ..chain import finality
from . import settings as wallet_settings

_scan_cache: dict[str, tuple] = {}


class OutputRef(NamedTuple):
    """One output in the scan index: who can spend it and how much."""

    owners: frozenset[str]
    value: int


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
    policy = wallet_settings.dft_finality()
    if policy == "off":
        bal = chain.balances(element_dir, addresses, confirmations).values()
        totals = {"available": 0, "pending": 0, "total": 0}
        for b in bal:
            for k in totals:
                totals[k] += int(b.get(k) or 0)
        return totals
    info = finality.finality_info(element_dir, element_dir, policy=policy)
    bal = finality.balances_final(
        element_dir, element_dir, addresses, confirmations,
        final_height=info["final_height"], enforce=(policy == "block")).values()
    totals = {"available": 0, "pending": 0, "awaiting_dft": 0, "total": 0}
    for b in bal:
        for k in totals:
            totals[k] += int(b.get(k) or 0)
    return totals




def _unique_warnings(warnings: list[dict]) -> list[dict]:
    """Report one unreadable block once: two passes may both see it."""
    seen, out = set(), []
    for w in warnings:
        key = (w.get("what"), w.get("seq"), w.get("txid"), w.get("vout"),
               w.get("error"))
        if key in seen:
            continue
        seen.add(key)
        out.append(w)
    return out


def _outputs_index(element_dir: str) -> tuple[dict[tuple[str, int], OutputRef],
                                                list[dict]]:
    """(txid, vout) -> (address, value) over all blocks, plus skipped blocks."""
    index: dict = {}
    warnings: list[dict] = []
    for b in chain.list_blocks(element_dir):
        try:
            txs = chain.read_block_txs(b["path"])
        except Exception as e:  # noqa: BLE001
            warnings.append(block_warning(b, e))
            continue
        for tx in txs:
            tid = tx.get("txid") or chain.txid_of(tx)
            for n, out in enumerate(tx.get("outputs", [])):
                # A typed ref, not a bare tuple: the consumers get owners and
                # value by name, and mypy catches a change of shape.
                owners = frozenset(chain.output_owners(out))
                index[(tid, n)] = OutputRef(owners, int(out.get("value") or 0))
    return index, warnings


def _tx_payload(tx: dict, index: dict[tuple[str, int], OutputRef],
                block: int | None,
                confirmations: int) -> dict:
    inputs: list[dict] = []
    total_in = 0.0
    for i in tx.get("inputs", []):
        if i.get("coinbase"):
            inputs.append({"coinbase": True, "address": None,
                           "value": None, "txid": None, "vout": None})
            continue
        key = (i.get("txid"), int(i.get("vout", -1)))
        ref = index.get(key)
        owners = ref.owners if ref is not None else frozenset()
        value = ref.value if ref is not None else None
        if value:
            total_in += value
        inputs.append({"coinbase": False,
                       "address": ", ".join(sorted(owners)) if owners else None,
                       "owners": sorted(owners), "value": value,
                       "txid": i.get("txid"), "vout": i.get("vout")})

    outputs: list[dict] = [{"vout": n,
                "address": (chain.primary_address(o.get("policy"))
                            or chain.policy_label(o.get("policy"))),
                "policy": chain.policy_label(o.get("policy")),
                "owners": sorted(chain.output_owners(o)),
                "value": int(o.get("value") or 0)}
               for n, o in enumerate(tx.get("outputs", []))]
    total_out = sum(o["value"] for o in outputs)

    fee = None
    if tx.get("type") != "coinbase" and total_in:
        fee = int(total_in - total_out)

    return {
        "ok": True, "block": block, "confirmations": confirmations,
        "mempool": block is None,
        "type": tx.get("type"),
        "txid": tx.get("txid") or chain.txid_of(tx),
        "fee": fee, "inputs": inputs, "outputs": outputs,
        "total_in": int(total_in), "total_out": int(total_out),
        "raw": {k: v for k, v in tx.items() if k != "_file"},
    }
