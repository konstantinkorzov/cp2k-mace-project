#!/usr/bin/env python3
"""Applying transactions to the UTXO table and keeping it in sync.

All functions take an open connection: the caller (index.py) holds the global
lock, so read-compare-write is atomic across the process. A rebuild is the
fallback whenever the applied height, the chained digest or the count/sum
invariant says the table no longer matches the files.
"""

import hashlib
import json
import os

from ..protocol.hashing import txid_of
from ..protocol.tx import policy_addresses, primary_address
from .files_views import BROKEN_BLOCKS
from .index_db import (
    ZERO_HASH,
    _meta,
    _reset_utxo,
    _set_applied,
    _set_applied_digest,
    _set_totals,
    _totals_add,
    _totals_bad,
)
from .store import read_block_txs


def _verify_applied_digest(conn) -> None:
    """Catch replacement of ANY applied block, not only the head.

    applied_id checks only the last block: replacing a block in the middle
    (and recomputing its block_id) yields wrong balances until restart
    (audit 9, L2). The cost is O(n) row hashing, and only when files on disk
    changed (called from _sync).
    """
    applied = int(_meta(conn).get("applied_seq") or 0)
    if applied <= 0:
        return
    want = str(_meta(conn).get("applied_digest") or "")
    if not want:
        _reset_utxo(conn)          # old-format index: rebuild once
        return
    rows = conn.execute("SELECT seq, block_id FROM blocks WHERE seq <= ? "
                        "ORDER BY seq", (applied,)).fetchall()
    if len(rows) != applied or [int(r["seq"]) for r in rows] != list(range(1, applied + 1)):
        _reset_utxo(conn)
        return
    digest = ZERO_HASH
    for r in rows:
        digest = hashlib.sha256(bytes.fromhex(digest)
                                + bytes.fromhex(str(r["block_id"]))).hexdigest()
    if digest != want:
        print("[Index] UTXO: applied blocks changed - rebuilding")
        _reset_utxo(conn)


_SQLITE_INT_MAX = 2 ** 63 - 1


def _row_of(out: dict) -> tuple[int, str, str, str] | None:
    if not isinstance(out, dict):
        return None
    value = out.get("value")
    # A value outside INT64 must not make the index raise before the consensus
    # check (audit 7, I2): store 0, the block will be rejected by the limit
    # anyway.
    value = value if (type(value) is int and 0 <= value <= _SQLITE_INT_MAX) else 0
    policy = out.get("policy")
    if not isinstance(policy, dict):
        policy = {}
    try:
        addr = primary_address(policy)
        owners = sorted(policy_addresses(policy))
    except Exception:  # noqa: BLE001
        addr, owners = "", []
    return (value, addr, json.dumps(policy, sort_keys=True),
            json.dumps(owners, sort_keys=True))


def _apply_tx(conn, tx: dict, height: int) -> tuple[int, int]:
    """Apply a transaction to utxo and return (dcount, dsum)."""
    if not isinstance(tx, dict):
        return 0, 0
    tid = tx.get("txid") or txid_of(tx)
    dn = ds = 0
    if tx.get("type") != "coinbase":
        for i in tx.get("inputs") or []:
            try:
                vout = int(i.get("vout", -1))
            except (TypeError, ValueError):
                vout = -1
            key = (str(i.get("txid") or ""), vout)
            row = conn.execute("SELECT value FROM utxo WHERE txid=? AND vout=?",
                               key).fetchone()
            if row is not None:
                dn -= 1
                ds -= int(row["value"])
            conn.execute("DELETE FROM utxo WHERE txid=? AND vout=?", key)
    is_cb = 1 if tx.get("type") == "coinbase" else 0
    for vout, out in enumerate(tx.get("outputs") or []):
        row = _row_of(out)
        if row is None:
            continue
        value, addr, policy_json, owners_json = row
        exists = conn.execute("SELECT 1 FROM utxo WHERE txid=? AND vout=?",
                              (tid, vout)).fetchone()
        if exists is None:
            dn += 1
        ds += value
        conn.execute("INSERT OR REPLACE INTO utxo"
                     "(txid, vout, value, address, policy, owners, height, coinbase) "
                     "VALUES(?,?,?,?,?,?,?,?)",
                     (tid, vout, value, addr, policy_json, owners_json,
                      int(height), is_cb))
    return dn, ds


def install_snapshot(conn, entries, seq: int, block_id: str) -> int:
    """Replace the UTXO table with a verified snapshot (one transaction).

    `entries` are ((txid, vout), record) pairs already checked against the
    header root. The applied digest is recomputed from the blocks table, so the
    index accepts the installed set as "synced up to seq" and only replays the
    tail. Returns the number of rows written.
    """
    seq = int(seq)
    digest = ZERO_HASH
    rows = conn.execute("SELECT block_id FROM blocks WHERE seq <= ? ORDER BY seq",
                        (seq,)).fetchall()
    if len(rows) != seq:
        raise ValueError(f"snapshot height {seq} but {len(rows)} blocks on disk")
    for row in rows:
        digest = hashlib.sha256(bytes.fromhex(digest)
                                + bytes.fromhex(str(row["block_id"]))).hexdigest()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM utxo")
        count = total = 0
        for (txid, vout), item in entries:
            row = _row_of(item if isinstance(item, dict) else {})
            if row is None:
                continue
            value, addr, policy_json, owners_json = row
            conn.execute(
                "INSERT OR REPLACE INTO utxo"
                "(txid, vout, value, address, policy, owners, height, coinbase) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (str(txid), int(vout), value, addr, policy_json, owners_json,
                 int(item.get("height") or 0),
                 1 if item.get("coinbase") else 0))
            count += 1
            total += value
        _set_totals(conn, count, total)
        _set_applied_digest(conn, seq, block_id, digest)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return count


def _apply_block(conn, path: str, seq: int, block_id: str) -> None:
    try:
        txs = read_block_txs(path)
    except Exception as e:  # noqa: BLE001
        # A broken block must not silently drop out of UTXO: the master must
        # refuse to build new blocks on a wrong view.
        BROKEN_BLOCKS.add(path)
        print(f"[Index] FAIL block {os.path.basename(path)} is unreadable ({e}) - "
              f"new blocks cannot be built, verify_chain/recovery needed")
        txs = []
    dn = ds = 0
    for tx in txs:
        a, b = _apply_tx(conn, tx, seq)
        dn += a
        ds += b
    _totals_add(conn, dn, ds)
    _set_applied(conn, seq, block_id)


def _check_readable(blocks: list[dict]) -> None:
    """Integrity check when block numbering already has holes.

    In a healthy chain this path never runs (it is O(n) in zip reads): it is
    called only when heights are not 1..N, i.e. UTXO cannot be trusted anyway.
    """
    for b in blocks:
        try:
            read_block_txs(b["path"])
        except Exception as e:  # noqa: BLE001
            BROKEN_BLOCKS.add(b["path"])
            print(f"[Index] FAIL block {b['name']} is unreadable ({e})")


def _rebuild_to(conn, blocks: list[dict], upto_seq: int) -> None:
    """Full UTXO rebuild up to upto_seq (rare path)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM utxo")
        _set_totals(conn, 0, 0)
        _set_applied(conn, 0, ZERO_HASH)
        for b in blocks:
            if b["seq"] > int(upto_seq):
                continue
            _apply_block(conn, b["path"], b["seq"], b["block_id"])
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _ensure_synced(conn, blocks: list[dict]) -> None:
    """Catch UTXO up with the chain, or rebuild on any mismatch."""
    seqs = [b["seq"] for b in blocks]
    if seqs != list(range(1, len(blocks) + 1)):
        # hole/duplicate height: incremental application is impossible
        _check_readable(blocks)
        _rebuild_to(conn, blocks, len(blocks))
        return
    applied_seq, applied_id = (int(_meta(conn).get("applied_seq") or 0),
                               str(_meta(conn).get("applied_id") or ZERO_HASH))
    if applied_seq > len(blocks):
        _rebuild_to(conn, blocks, len(blocks))
        return
    if applied_seq:
        cur = blocks[applied_seq - 1]
        if cur["block_id"] != applied_id:
            _rebuild_to(conn, blocks, len(blocks))
            return
    # Logical table corruption (rows deleted/replaced) changes neither
    # applied_id nor digest - caught by the count/sum invariant (audit 14,
    # M-02).
    if _totals_bad(conn):
        _rebuild_to(conn, blocks, len(blocks))
        return
    tail = blocks[applied_seq:]
    if not tail:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        for b in tail:
            _apply_block(conn, b["path"], b["seq"], b["block_id"])
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


