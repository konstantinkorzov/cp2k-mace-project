#!/usr/bin/env python3
"""Reading the masters for the panel: chain identity, mempool, liveness.

One address exists in every chain, so these helpers filter by element AND
forkid: unconfirmed transfers (and locked outputs) of another chain must not
leak into the selected wallet.
"""

import requests

from .. import chain


def _master_chain(url: str) -> dict | None:
    """Element and chain identity of the master, or None if it did not answer."""
    try:
        r = requests.get(url + "/chain/height", timeout=3)
        if r.status_code != 200:
            return None
        data = r.json() or {}
        return {"element": data.get("element"),
                "forkid": data.get("forkid")}
    except Exception:  # noqa: BLE001
        return None


def _mempool(masters: list[str] | None, element: str | None = None,
             forkid: str | None = None) -> dict:
    """
    Merged mempool of masters of ONE chain: txid -> tx.

    One address lives in every chain (Cu, Fe, Al2O3), so without the element
    filter unconfirmed transfers from the iron chain would land in the copper
    wallet - as if copper could be spent as iron. Since v18 the element name is
    not enough: two chains of Cu have their own genesis and their own UTXO, so a
    master of another forkid is skipped as well (audit 6e0b05f, M-01).
    """
    out = {}
    for url in masters or []:
        url = str(url).rstrip("/")
        if not url:
            continue
        if element is not None or forkid is not None:
            remote = _master_chain(url) or {}
            if element is not None and remote.get("element") not in (None, element):
                continue
            remote_id = remote.get("forkid")
            if forkid is not None and remote_id and remote_id != forkid:
                continue
        try:
            # full=1: the client is local (the panel on the same node), and
            # the master serves bodies only to a loopback client (audit 19,
            # M-06).
            r = requests.get(url + "/tx/mempool?full=1", timeout=5)
            if r.status_code != 200:
                continue
            for tx in (r.json().get("txs") or []):
                tid = tx.get("txid") or chain.txid_of(tx)
                out[tid] = tx
        except Exception:  # noqa: BLE001
            continue
    return out


def _mempool_rows(txs: dict, index: dict, addresses: set[str]) -> list[dict]:
    """Unconfirmed transactions touching wallet addresses."""
    rows = []
    for tid, tx in txs.items():
        received = sum(int(o.get("value") or 0)
                       for o in tx.get("outputs", [])
                       if chain.output_owners(o) & addresses)
        sent = 0.0
        total_in = 0.0
        for i in tx.get("inputs", []):
            if i.get("coinbase"):
                continue
            key = (i.get("txid"), int(i.get("vout", -1)))
            owners, value = index.get(key, (None, None))
            if value:
                total_in += value
            # owners is a set of addresses (scan._outputs_index); a legacy
            # single string is accepted too.
            if isinstance(owners, str):
                owners = {owners}
            if value and owners and (set(owners) & addresses):
                sent += value
        if not received and not sent:
            continue
        total_out = sum(int(o.get("value") or 0) for o in tx.get("outputs", []))
        rows.append({
            "block": None, "type": tx.get("type"), "txid": tid,
            "received": int(received), "sent": int(sent),
            "fee": int(max(0, total_in - total_out)),
            "confirmations": 0, "mempool": True,
        })
    rows.sort(key=lambda r: r["txid"])
    return rows


def _masters_info(masters: list[str] | None,
                  element: str | None = None) -> list[dict]:
    """Live masters of the selected chain (masters of other elements ignored)."""
    out = []
    for url in masters or []:
        url = str(url).rstrip("/")
        if not url:
            continue
        try:
            r = requests.get(url + "/chain/height", timeout=3)
            h = r.json() if r.status_code == 200 else None
            if element is not None and h and h.get("element") not in (None, element):
                continue
            out.append({"url": url, "ok": bool(h),
                        "height": (h or {}).get("height")})
        except Exception:  # noqa: BLE001
            out.append({"url": url, "ok": False, "height": None})
    return out




def locked_utxos(masters: list[str] | None,
                 element: str | None = None,
                 element_dir: str | None = None) -> set[tuple[str, int]]:
    """Outputs already spent in mempools: they must not be spent again."""
    locked = set()
    identity = chain.forkid(element_dir) if element_dir else None
    for tx in _mempool(masters, element, identity).values():
        for i in tx.get("inputs", []):
            if i.get("coinbase"):
                continue
            locked.add((i.get("txid"), int(i.get("vout", -1))))
    return locked


