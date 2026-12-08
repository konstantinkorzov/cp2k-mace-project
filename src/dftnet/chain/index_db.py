#!/usr/bin/env python3
"""The index connection, schema and meta counters.

The index is derived from block files: a corrupt index.db is deleted and
recreated, and the applied-height digest plus the UTXO count/sum invariants
live here. The UTXO application itself is in index_utxo.py.
"""

import hashlib
import os
import sqlite3
import time

INDEX_NAME = "index.db"
SCHEMA_VERSION = "2"
# ---------------------------------------------------------------- UTXO
ZERO_HASH = "0" * 64

def db_path(element_dir: str) -> str:
    return os.path.join(element_dir, INDEX_NAME)


# ---------------------------------------------------------------- schema
def _open_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA synchronous=NORMAL")
    with conn:
        conn.execute("CREATE TABLE IF NOT EXISTS meta("
                     "key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS blocks("
                     "name TEXT PRIMARY KEY, seq INTEGER NOT NULL, "
                     "system TEXT NOT NULL, n_atoms INTEGER NOT NULL, "
                     "block_id TEXT NOT NULL, sha256 TEXT NOT NULL, "
                     "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL)")
        conn.execute("CREATE INDEX IF NOT EXISTS blocks_seq ON blocks(seq)")
        conn.execute("CREATE TABLE IF NOT EXISTS utxo("
                     "txid TEXT NOT NULL, vout INTEGER NOT NULL, "
                     "value INTEGER NOT NULL, address TEXT NOT NULL, "
                     "policy TEXT NOT NULL DEFAULT '{}', "
                     "owners TEXT NOT NULL DEFAULT '[]', "
                     "height INTEGER NOT NULL, coinbase INTEGER NOT NULL DEFAULT 0, "
                     "PRIMARY KEY(txid, vout)) WITHOUT ROWID")
        conn.execute("CREATE INDEX IF NOT EXISTS utxo_address ON utxo(address)")
        row = conn.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
        if row is None:
            conn.execute("INSERT INTO meta(key, value) VALUES('schema', ?)",
                         (SCHEMA_VERSION,))
        elif str(row[0]) != SCHEMA_VERSION:
            # The index is derived: the schema changed - let _connect recreate.
            raise sqlite3.DatabaseError(
                f"index schema {row[0]} != {SCHEMA_VERSION}")
    return conn


def _connect(element_dir: str) -> sqlite3.Connection:
    """Connect to the index; a corrupt file is recreated.

    The fallback used to exist only in list_blocks: a corrupt index.db raised
    DatabaseError in utxo_view/utxo_set/balances, the node started but could
    neither accept a tx nor build a block (audit 13, M-1). The index is
    derived - deleting and recreating it is safe.
    """
    path = db_path(element_dir)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    try:
        return _open_db(path)
    except (sqlite3.DatabaseError, RuntimeError) as e:
        print(f"[Index] index corrupted ({e}) - recreating")
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(path + suffix)
            except OSError:
                pass
        return _open_db(path)



def _meta(conn) -> dict:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}


def _set_applied(conn, seq: int, block_id: str) -> None:
    """Remember up to which height UTXO is applied, plus a chained digest.

    applied_digest = H(...H(H(0||block_id_1)||block_id_2)...) over the applied
    blocks. Without it only the head was checked: replacing a middle block and
    recomputing its block_id gave wrong balances until a restart (audit 9, L2).
    """
    seq = int(seq)
    if seq <= 0:
        digest = ZERO_HASH
    else:
        prev = str(_meta(conn).get("applied_digest") or ZERO_HASH)
        digest = hashlib.sha256(bytes.fromhex(prev)
                                + bytes.fromhex(str(block_id))).hexdigest()
    for key, value in (("applied_seq", str(seq)),
                       ("applied_id", str(block_id)),
                       ("applied_digest", digest)):
        conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, value))


def _set_applied_digest(conn, seq: int, block_id: str, digest: str) -> None:
    """Set the applied height together with a digest computed elsewhere.

    Used when the UTXO table is installed from a snapshot: the digest must be
    the same chain `_set_applied` would build from blocks 1..seq, otherwise
    `_verify_applied_digest` decides the table is stale and rebuilds it.
    """
    for key, value in (("applied_seq", str(int(seq))),
                       ("applied_id", str(block_id)),
                       ("applied_digest", str(digest))):
        conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, value))


def _set_totals(conn, count: int, total: int) -> None:
    for key, value in (("utxo_count", str(int(count))),
                       ("utxo_sum", str(int(total)))):
        conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, value))


def _totals_add(conn, dn: int, ds: int) -> None:
    meta = _meta(conn)
    _set_totals(conn, int(meta.get("utxo_count") or 0) + int(dn),
                int(meta.get("utxo_sum") or 0) + int(ds))


def _utxo_totals(conn) -> tuple[int, int]:
    row = conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(value), 0) AS s "
                       "FROM utxo").fetchone()
    return int(row["n"]), int(row["s"])


def _totals_bad(conn) -> bool:
    """Logical UTXO corruption (rows deleted/replaced) - once per 30 s.

    The applied blocks did not change, so applied_digest says nothing, while
    balances are already wrong (audit 14, M-02). The count/sum invariant is
    cheap in SQLite and catches this without reading zips.
    """
    now = time.time()
    meta = _meta(conn)
    last = float(meta.get("utxo_checked_at") or 0)
    if now - last < 30:
        return False
    conn.execute("INSERT INTO meta(key, value) VALUES('utxo_checked_at', ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (str(now),))
    conn.commit()          # _ensure_synced will open BEGIN IMMEDIATE next
    if "utxo_count" not in meta:
        n, s = _utxo_totals(conn)
        _set_totals(conn, n, s)
        conn.commit()
        return False
    got = _utxo_totals(conn)
    want = (int(meta.get("utxo_count") or 0), int(meta.get("utxo_sum") or 0))
    if got != want:
        print(f"[Index] UTXO: invariant mismatch (index {want}, "
              f"table {got}) - rebuilding")
        return True
    return False


def _reset_utxo(conn) -> None:
    """Reset the UTXO table: the next _ensure_synced rebuilds it."""
    conn.execute("DELETE FROM utxo")
    _set_totals(conn, 0, 0)
    _set_applied(conn, 0, ZERO_HASH)


