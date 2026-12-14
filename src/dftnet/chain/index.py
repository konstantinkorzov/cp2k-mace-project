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

import json
import os
import sqlite3
import threading
import time

from ..protocol.block import SYSTEM_RE
from .files_views import utxo_set_files
from .index_db import _connect, _meta, db_path
from .index_utxo import _ensure_synced, _rebuild_to, _verify_applied_digest
from .index_utxo import install_snapshot as _install_snapshot
from .paths import blocks_dir, sha256_file
from .store import BLOCK_NAME_RE, _block_id_of_file
from .utxo import UtxoView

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
    try:
        return os.stat(blocks_dir(str(element_dir))).st_mtime_ns
    except OSError:
        return None


def invalidate(element_dir: str) -> None:
    """Forget the block list cache (after writing/removing/moving a file)."""
    key = os.path.abspath(str(element_dir))
    with _CACHE_LOCK:
        _CACHE.pop(key, None)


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


def _signature(path: str) -> tuple[str, int, str, str] | None:
    """(system, n_atoms, block_id, sha256) of a block; None - bad file name."""
    name = os.path.basename(path)
    m = BLOCK_NAME_RE.match(name)
    if not m or not SYSTEM_RE.match(m.group(2)):
        return None
    return (m.group(2), int(m.group(3)),
            _block_id_of_file(path), sha256_file(path))


def _from_files(element_dir: str) -> list[dict]:
    """Fallback path: read files as before the index existed."""
    d = blocks_dir(element_dir)
    if not os.path.isdir(d):
        return []
    out = []
    for name in os.listdir(d):
        m = BLOCK_NAME_RE.match(name)
        if not m or not SYSTEM_RE.match(m.group(2)):
            continue
        path = os.path.join(d, name)
        out.append({"seq": int(m.group(1)), "system": m.group(2),
                    "n_atoms": int(m.group(3)), "path": path, "name": name,
                    "sha256": sha256_file(path),
                    "block_id": _block_id_of_file(path)})
    out.sort(key=lambda b: b["seq"])
    return out


# ---------------------------------------------------------------- sync
def _sync(conn: sqlite3.Connection, element_dir: str,
          seen: dict[str, tuple[int, int]]) -> None:
    """Bring the blocks table in line with the files on disk."""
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
        d = blocks_dir(element_dir)
        for name in add + changed:
            path = os.path.join(d, name)
            sig = _signature(path)
            if sig is None:
                continue
            system, n_atoms, block_id, sha = sig
            m = BLOCK_NAME_RE.match(name)
            if m is None:
                continue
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
    d = blocks_dir(element_dir)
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
        base = utxo_set_files(element_dir, before_seq=int(before_seq))
        return UtxoView(element_dir, None, before_seq=before_seq, base=base)
    return UtxoView(element_dir, conn, before_seq=before_seq)


def utxo_applied_seq(element_dir: str) -> int:
    """How many blocks the UTXO table has replayed (0 with no usable index).

    Comes from the index metadata and never triggers a sync: the startup
    snapshot sync asks it before deciding whether a replay is even needed.
    """
    try:
        with _LOCK:
            conn = _connect(element_dir)
            try:
                return int(_meta(conn).get("applied_seq") or 0)
            finally:
                conn.close()
    except Exception:  # noqa: BLE001 - a missing index means "replay it"
        return 0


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


def install_utxo_snapshot(element_dir: str, seq: int, block_id: str,
                          entries) -> int:
    """Install a verified snapshot of height `seq` into the index.

    The block must be on disk and be the one the snapshot names; entries are
    assumed to be checked against its `utxo_root` by the caller
    (`chain.utxo_commit.apply_snapshot`). After this call the index is synced
    up to `seq`; the next view replays only the tail.
    """
    blocks = list_blocks(element_dir)
    seq = int(seq)
    if seq < 1 or seq > len(blocks):
        raise ValueError(f"no block {seq} on disk")
    if str(blocks[seq - 1]["block_id"]) != str(block_id):
        raise ValueError(f"block {seq} is not the snapshot block")
    with _LOCK:
        conn = _connect(element_dir)
        try:
            return _install_snapshot(conn, entries, seq, str(block_id))
        finally:
            conn.close()


def assert_parity(element_dir: str, repair: bool = True) -> dict:
    """Compare the UTXO index with a file recomputation - AS A SET, not a sum.

    Comparing COUNT/SUM misses an address substitution or a value swap: the
    aggregates match while coins belong to a foreign address (audit 8, M2).
    We compare the full set (txid, vout, value, address, policy, owners,
    height, coinbase).
    The recomputation is O(n), so it runs at startup, not per request.
    """
    files = utxo_set_files(element_dir)
    blocks = list_blocks(element_dir)
    with _LOCK:
        conn = _connect(element_dir)
        try:
            _ensure_synced(conn, blocks)
            got = {}
            for r in conn.execute("SELECT txid, vout, value, address, policy, "
                                  "owners, height, coinbase FROM utxo"):
                got[(r["txid"], int(r["vout"]))] = {
                    "value": int(r["value"]), "address": r["address"],
                    "policy": r["policy"], "owners": r["owners"],
                    "height": int(r["height"]), "coinbase": bool(r["coinbase"])}
        finally:
            conn.close()
    want = {k: {"value": int(v["value"]), "address": v["address"],
                "policy": json.dumps(v.get("policy") or {}, sort_keys=True),
                "owners": json.dumps(sorted(v.get("addresses") or []),
                                     sort_keys=True),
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
