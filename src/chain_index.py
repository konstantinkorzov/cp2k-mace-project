#!/usr/bin/env python3
"""
SQLite chain index (stdlib, no external dependencies).

Why: `chain.list_blocks()` used to read every zip block and compute the sha256
of every file on EVERY call - O(chain size x block size). Now it is a SELECT,
and a file is read once: when the block appears or changes (size/mtime).

The source of truth is still the FILES. The index is derived: it can be
deleted and rebuilt, and on any SQLite error the data is taken from files
directly (see _from_files), so an unavailable index does not break the node.

Why SQLite rather than LevelDB/LMDB (as in Bitcoin): we have hundreds of
thousands of rows and need transactions, aggregates (balances per address) and
selection by seq - exactly SQL. A native KV library would require building for
every platform and would give nothing at our scale.
"""

import hashlib
import json
import os
import sqlite3
import threading
import time

INDEX_NAME = "index.db"
SCHEMA_VERSION = "2"

# One lock for all index operations in the process: SQLite serializes writes
# itself, but we also need "read-compare-write" to be atomic.
_LOCK = threading.RLock()

# Block list cache: list_blocks is called on EVERY next_seq/previous_hash/
# _local_head, and used to run a scandir of the whole directory, BEGIN
# IMMEDIATE and SELECT * under the global lock (audit 19, H-02). Files change
# only through our own process (write_block/block acceptance/reorg), so the
# cache is invalidated explicitly; the TTL is a safeguard against outside
# edits.
_CACHE: dict[str, tuple[float, int | None, list[dict], dict[int, dict]]] = {}
_CACHE_TTL = 2.0
# Only large chains are cached: a small one is read in milliseconds anyway, and
# tests and admin operations edit block files directly (rewriting a zip) - for
# them the behaviour must stay "file is truth" without delay.
_CACHE_MIN_BLOCKS = 200
_CACHE_LOCK = threading.Lock()


def _dir_sig(element_dir: str) -> int | None:
    import chain
    try:
        return os.stat(chain.blocks_dir(str(element_dir))).st_mtime_ns
    except OSError:
        return None


def invalidate(element_dir: str) -> None:
    """Forget the block list cache (after writing/removing/moving a file)."""
    key = os.path.abspath(str(element_dir))
    with _CACHE_LOCK:
        _CACHE.pop(key, None)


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


# ---------------------------------------------------------------- files
def _scan(directory: str) -> dict[str, tuple[int, int]]:
    """name -> (size, mtime_ns) for files that look like blocks."""
    out = {}
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if not entry.is_file() or not entry.name.endswith(".zip"):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                out[entry.name] = (int(st.st_size), int(st.st_mtime_ns))
    except OSError:
        return {}
    return out


def _signature(chain, path: str) -> tuple[str, int, str, str] | None:
    """(system, n_atoms, block_id, sha256) of a block; None - bad file name."""
    name = os.path.basename(path)
    m = chain.BLOCK_NAME_RE.match(name)
    if not m or not chain.SYSTEM_RE.match(m.group(2)):
        return None
    return (m.group(2), int(m.group(3)),
            chain._block_id_of_file(path), chain.sha256_file(path))


def _from_files(element_dir: str) -> list[dict]:
    """Fallback path: read files as before the index existed."""
    import chain

    d = chain.blocks_dir(element_dir)
    if not os.path.isdir(d):
        return []
    out = []
    for name in os.listdir(d):
        m = chain.BLOCK_NAME_RE.match(name)
        if not m or not chain.SYSTEM_RE.match(m.group(2)):
            continue
        path = os.path.join(d, name)
        out.append({"seq": int(m.group(1)), "system": m.group(2),
                    "n_atoms": int(m.group(3)), "path": path, "name": name,
                    "sha256": chain.sha256_file(path),
                    "block_id": chain._block_id_of_file(path)})
    out.sort(key=lambda b: b["seq"])
    return out


# ---------------------------------------------------------------- sync
def _sync(conn: sqlite3.Connection, element_dir: str,
          seen: dict[str, tuple[int, int]]) -> None:
    """Bring the blocks table in line with the files on disk."""
    import chain

    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = {r["name"]: r for r in conn.execute("SELECT * FROM blocks")}
        add = [n for n in seen if n not in rows]
        gone = [n for n in rows if n not in seen]
        changed = [n for n in seen
                   if n in rows and (rows[n]["size"] != seen[n][0]
                                     or rows[n]["mtime_ns"] != seen[n][1])]
        for name in gone + changed:
            conn.execute("DELETE FROM blocks WHERE name=?", (name,))
        d = chain.blocks_dir(element_dir)
        for name in add + changed:
            path = os.path.join(d, name)
            sig = _signature(chain, path)
            if sig is None:
                continue
            system, n_atoms, block_id, sha = sig
            m = chain.BLOCK_NAME_RE.match(name)
            conn.execute(
                "INSERT OR REPLACE INTO blocks"
                "(name, seq, system, n_atoms, block_id, sha256, size, mtime_ns)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (name, int(m.group(1)), system, n_atoms, block_id, sha,
                 seen[name][0], seen[name][1]))
        if add or gone or changed:
            # Files changed - only now does it make sense to verify the applied
            # part of UTXO: swapping a block in the middle does not change the
            # head.
            _verify_applied_digest(conn)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def list_blocks(element_dir: str) -> list[dict]:
    """Block list (ascending seq) - like chain.list_blocks().

    Returns the cached list when fresh: at 100k blocks the old path (scandir +
    SELECT *) cost ~1.3 s per request and held the write lock (audit 19, H-02).
    The list is immutable: the caller copies it if it is going to modify it.
    """
    key = os.path.abspath(str(element_dir))
    now = time.time()
    sig = _dir_sig(key)
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] <= _CACHE_TTL and hit[1] == sig:
            return hit[2]
    blocks = _list_blocks_compute(element_dir)
    if len(blocks) >= _CACHE_MIN_BLOCKS:
        by_seq = {b["seq"]: b for b in blocks}
        with _CACHE_LOCK:
            _CACHE[key] = (time.time(), sig, blocks, by_seq)
    return blocks


def block_by_seq(element_dir: str, seq: int) -> dict | None:
    """Block by number in O(1) - without scanning the list."""
    key = os.path.abspath(str(element_dir))
    now = time.time()
    sig = _dir_sig(key)
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] <= _CACHE_TTL and hit[1] == sig:
            return hit[3].get(int(seq))
    blocks = list_blocks(element_dir)
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit:
            return hit[3].get(int(seq))
    # A small chain is not cached - search the list (already read).
    want = int(seq)
    for b in blocks:
        if b["seq"] == want:
            return b
    return None


def head_block(element_dir: str) -> dict | None:
    """Last block or None."""
    blocks = list_blocks(element_dir)
    return blocks[-1] if blocks else None


def _list_blocks_compute(element_dir: str) -> list[dict]:
    """Full path: reconcile the index with files (scandir + SQLite)."""
    import chain

    d = chain.blocks_dir(element_dir)
    if not os.path.isdir(d):
        return []
    seen = _scan(d)
    try:
        with _LOCK:
            conn = _connect(element_dir)
            try:
                _sync(conn, element_dir, seen)
                rows = [dict(r) for r in
                        conn.execute("SELECT * FROM blocks ORDER BY seq, name")]
            finally:
                conn.close()
        out = [{"seq": r["seq"], "system": r["system"], "n_atoms": r["n_atoms"],
                "path": os.path.join(d, r["name"]), "name": r["name"],
                "sha256": r["sha256"], "block_id": r["block_id"]}
               for r in rows]
        return out
    except Exception as e:  # noqa: BLE001
        print(f"[Index] ! index unavailable ({type(e).__name__}: {e}) - "
              f"reading blocks directly")
        return _from_files(element_dir)


def rebuild(element_dir: str) -> dict:
    """Delete index.db and build it again. Returns {blocks: N}."""
    path = db_path(element_dir)
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(path + suffix)
        except OSError:
            pass
    rows = list_blocks(element_dir)
    invalidate(element_dir)
    return {"blocks": len(rows)}


# ---------------------------------------------------------------- UTXO
ZERO_HASH = "0" * 64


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


def _entry_of(row) -> dict:
    """Index row -> UTXO entry (policy/owners from JSON columns)."""
    try:
        policy = json.loads(row["policy"]) if row["policy"] else {}
    except (ValueError, TypeError):
        policy = {}
    try:
        owners = json.loads(row["owners"]) if row["owners"] else []
    except (ValueError, TypeError):
        owners = []
    return {
        "value": int(row["value"]),
        "address": str(row["address"] or ""),
        "addresses": [str(a) for a in owners] if isinstance(owners, list) else [],
        "policy": policy if isinstance(policy, dict) else {},
        "height": int(row["height"]),
        "coinbase": bool(row["coinbase"]),
    }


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
        from chain import policy_addresses, primary_address
        addr = primary_address(policy)
        owners = sorted(policy_addresses(policy))
    except Exception:  # noqa: BLE001
        addr, owners = "", []
    return (value, addr, json.dumps(policy, sort_keys=True),
            json.dumps(owners, sort_keys=True))


def _apply_tx(conn, tx: dict, height: int) -> tuple[int, int]:
    """Apply a transaction to utxo and return (dcount, dsum)."""
    import chain

    if not isinstance(tx, dict):
        return 0, 0
    tid = tx.get("txid") or chain.txid_of(tx)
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


def _apply_block(conn, path: str, seq: int, block_id: str) -> None:
    import chain

    try:
        txs = chain.read_block_txs(path)
    except Exception as e:  # noqa: BLE001
        # A broken block must not silently drop out of UTXO: the master must
        # refuse to build new blocks on a wrong view.
        chain.BROKEN_BLOCKS.add(path)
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
    import chain

    for b in blocks:
        try:
            chain.read_block_txs(b["path"])
        except Exception as e:  # noqa: BLE001
            chain.BROKEN_BLOCKS.add(b["path"])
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


class UtxoView:
    """Lazy UTXO: read from the index by key, changes go to an overlay.

    Replaces a whole-chain dictionary where individual lookups are needed
    (transaction input checks, block assembly). Full materialization
    (items/len/iter) remains for the wallet and balances.
    """

    def __init__(self, element_dir: str, conn, before_seq=None, parent=None,
                 base: dict | None = None):
        self.element_dir = element_dir
        self._conn = conn
        self._parent = parent
        # base is a ready snapshot (dict). Needed for the "previous height"
        # state: rebuilding the shared index table under an open view drops
        # outputs for other views silently (audit 6, F5).
        self._base = base
        self._overlay: dict[tuple, dict | None] = {}
        self.before_seq = before_seq
        self._owns = parent is None and conn is not None

    # --- reading
    def _row(self, key):
        key = (str(key[0]), int(key[1]))
        if key in self._overlay:
            return self._overlay[key]
        if self._parent is not None:
            return self._parent._row(key)
        if self._base is not None:
            return self._base.get(key)
        cur = self._conn.execute(
            "SELECT value, address, policy, owners, height, coinbase FROM utxo "
            "WHERE txid=? AND vout=?", key)
        row = cur.fetchone()
        return _entry_of(row) if row else None

    def get(self, key, default=None):
        row = self._row(key)
        return default if row is None else row

    def __contains__(self, key):
        return self._row(key) is not None

    def __getitem__(self, key):
        row = self._row(key)
        if row is None:
            raise KeyError(key)
        return row

    def pop(self, key, *default):
        row = self._row(key)
        if row is None:
            if default:
                return default[0]
            raise KeyError(key)
        self._overlay[(str(key[0]), int(key[1]))] = None
        return row

    def __setitem__(self, key, row):
        self._overlay[(str(key[0]), int(key[1]))] = dict(row)

    def child(self) -> "UtxoView":
        """A separate change layer on top of this view (snapshot for a run)."""
        return UtxoView(self.element_dir, self._conn, self.before_seq, parent=self)

    # --- full materialization
    def _material(self) -> dict:
        if self._parent is not None:
            base = self._parent._material()
        elif self._base is not None:
            base = dict(self._base)
        else:
            base = {}
        if self._parent is None and self._base is None:
            for r in self._conn.execute("SELECT txid, vout, value, address, "
                                        "policy, owners, height, coinbase FROM utxo"):
                base[(r["txid"], int(r["vout"]))] = _entry_of(r)
        for key, row in self._overlay.items():
            if row is None:
                base.pop(key, None)
            else:
                base[key] = row
        return base

    def items(self):
        return self._material().items()

    def values(self):
        return self._material().values()

    def keys(self):
        return self._material().keys()

    def __len__(self):
        return len(self._material())

    def __iter__(self):
        return iter(self._material())

    def close(self) -> None:
        if self._owns:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass

    def __del__(self):
        self.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def utxo_view(element_dir: str, before_seq: int | None = None) -> UtxoView:
    """A view of UTXO. before_seq - the state BEFORE the block at that height.

    The "previous height" state is built from FILES into a separate snapshot:
    this used to call `_rebuild_to`, which deleted and rebuilt the shared
    table, so any already open view silently lost outputs (audit 6, F5).
    """
    blocks = list_blocks(element_dir)
    with _LOCK:
        conn = _connect(element_dir)
        try:
            _ensure_synced(conn, blocks)
            applied = int(_meta(conn).get("applied_seq") or 0)
            need_past = before_seq is not None and int(before_seq) - 1 < applied
        except Exception:
            conn.close()
            raise
    if need_past:
        conn.close()
        import chain
        base = chain.utxo_set_files(element_dir, before_seq=int(before_seq))
        return UtxoView(element_dir, None, before_seq=before_seq, base=base)
    return UtxoView(element_dir, conn, before_seq=before_seq)


def rebuild_utxo(element_dir: str) -> int:
    """Full rebuild of the UTXO table from block files."""
    blocks = list_blocks(element_dir)
    with _LOCK:
        conn = _connect(element_dir)
        try:
            _rebuild_to(conn, blocks, len(blocks))
        finally:
            conn.close()
    return len(blocks)


def assert_parity(element_dir: str, repair: bool = True) -> dict:
    """Compare the UTXO index with a file recomputation - AS A SET, not a sum.

    Comparing COUNT/SUM misses an address substitution or a value swap: the
    aggregates match while coins belong to a foreign address (audit 8, M2).
    We compare the full set (txid, vout, value, address, height, coinbase).
    The recomputation is O(n), so it runs at startup, not per request.
    """
    import chain

    files = chain.utxo_set_files(element_dir)
    blocks = list_blocks(element_dir)
    with _LOCK:
        conn = _connect(element_dir)
        try:
            _ensure_synced(conn, blocks)
            got = {}
            for r in conn.execute("SELECT txid, vout, value, address, height, "
                                  "coinbase FROM utxo"):
                got[(r["txid"], int(r["vout"]))] = {
                    "value": int(r["value"]), "address": r["address"],
                    "height": int(r["height"]), "coinbase": bool(r["coinbase"])}
        finally:
            conn.close()
    want = {k: {"value": int(v["value"]), "address": v["address"],
                "height": int(v["height"]), "coinbase": bool(v["coinbase"])}
            for k, v in files.items()}
    info = {"ok": got == want, "index_count": len(got), "files_count": len(want)}
    if not info["ok"]:
        diff = set(got) ^ set(want)
        info["reason"] = (f"index {len(got)} entries != files {len(want)}"
                          + (f", keys differ: {len(diff)}" if diff else
                             ", values differ"))
        if repair:
            rebuild_utxo(element_dir)
            info["rebuilt"] = True
    return info


def balances_by_address(element_dir: str) -> dict[str, int]:
    """Sums per address in one SQL aggregate (for the wallet/panel)."""
    blocks = list_blocks(element_dir)
    with _LOCK:
        conn = _connect(element_dir)
        try:
            _ensure_synced(conn, blocks)
            # A balance belongs to every owner of the policy (m_of_n/timelock
            # list several addresses). JSON1 is available in stdlib SQLite.
            rows = conn.execute(
                "SELECT owner.value AS address, SUM(u.value) AS total "
                "FROM utxo u, json_each(u.owners) AS owner "
                "GROUP BY owner.value").fetchall()
            return {r["address"]: int(r["total"]) for r in rows}
        finally:
            conn.close()
