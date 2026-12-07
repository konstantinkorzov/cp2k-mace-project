"""UTXO views computed from block FILES (no SQLite index).

This is the independent path: an error in the derived index must be caught by a
recomputation that does not use it.
"""

import os
from typing import Any

from ..protocol.hashing import txid_of
from ..protocol.tx import SHA_RE, policy_addresses, primary_address
from .paths import blocks_dir
from .store import BLOCK_NAME_RE, read_block_txs

BROKEN_BLOCKS: set[str] = set()


def _input_key(item) -> tuple[str, int] | None:
    """Input key (txid, vout) or None if the fields are malformed.

    `vout: null` in a block used to raise TypeError instead of a verdict (audit 7, M1).
    """
    if not isinstance(item, dict):
        return None
    tid, vout = item.get("txid"), item.get("vout")
    if not isinstance(tid, str) or not SHA_RE.match(tid):
        return None
    if type(vout) is not int or vout < 0:
        return None
    return (tid, vout)


def blocks_on_disk(element_dir: str) -> list[dict]:
    """Blocks from the FILES in blocks/, without the SQLite index.

    Needed for independent verification: `utxo_set_files` used to take the block
    list from the index, so a corrupted index made the "independent" recomputation
    walk the same wrong list (audit 9, L3).
    """
    out: list[dict] = []
    try:
        entries = os.scandir(blocks_dir(element_dir))
    except OSError:
        return out
    with entries:
        for entry in entries:
            try:
                if not entry.is_file():
                    continue
            except OSError:
                continue
            m = BLOCK_NAME_RE.match(entry.name)
            if not m:
                continue
            out.append({"seq": int(m.group(1)), "system": m.group(2),
                        "n_atoms": int(m.group(3)),
                        "path": os.path.join(blocks_dir(element_dir), entry.name),
                        "name": entry.name})
    out.sort(key=lambda b: (b["seq"], b["name"]))
    return out


def utxo_set_files(element_dir: str, before_seq: int | None = None) -> dict:
    """The same UTXO, recomputed ONLY from block files.

    Needed for independent verification and parity mode: the index is derived,
    and an error in it must be caught by someone who does not use it. Therefore
    the block list here comes from the directory (blocks_on_disk), not the index.
    """
    utxo: dict[Any, Any] = {}
    for b in blocks_on_disk(element_dir):
        if before_seq is not None and b["seq"] >= int(before_seq):
            break
        try:
            txs = read_block_txs(b["path"])
        except Exception as e:  # noqa: BLE001
            BROKEN_BLOCKS.add(b["path"])
            print(f"[Chain] FAIL block {b['name']} is unreadable ({e}) - "
                  f"new blocks cannot be built, verify_chain/recovery needed")
            continue
        for tx in txs:
            txid = tx.get("txid") or txid_of(tx)
            if tx.get("type") != "coinbase":
                for i in tx.get("inputs", []):
                    key = _input_key(i)
                    if key is not None:
                        utxo.pop(key, None)
            for vout, out in enumerate(tx.get("outputs") or []):
                if not isinstance(out, dict):
                    continue
                policy = out.get("policy")
                utxo[(txid, vout)] = {
                    "value": out.get("value") if type(out.get("value")) is int else 0,
                    "address": primary_address(policy),
                    "addresses": sorted(policy_addresses(policy)),
                    "policy": policy if isinstance(policy, dict) else {},
                    "height": b["seq"],
                    "coinbase": tx.get("type") == "coinbase",
                }
    return utxo
