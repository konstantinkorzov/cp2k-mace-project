"""Local block explorer for the web panel: transactions, blocks and addresses.

The chain lives in files; the explorer keeps a small SQLite index next to them
(`<results>/explorer.db`) so a lookup is a few indexed queries instead of
unpacking every block. The index is incremental: a query re-reads only blocks
whose (seq, block_id) is new or changed, and drops blocks gone after a reorg.

The panel calls this module through `src/explorer/explorer.py`; the answer is
one JSON object on stdout. No network, no wallet password, no consensus rules
are re-checked here - this is a read-only view of the canonical chain files.
"""

import argparse
import fcntl
import json
import os
import re
import sqlite3
import sys
import time

from . import chain
from .core import log
from .protocol.block import parse_block_time
from .protocol.hashing import txid_of
from .protocol.tx import policy_addresses, primary_address

SCHEMA_VERSION = "1"
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS blocks(
    system TEXT NOT NULL,
    seq INTEGER NOT NULL,
    block_id TEXT NOT NULL,
    prev_id TEXT,
    created_at TEXT,
    created_at_sec INTEGER,
    n_atoms INTEGER,
    dim INTEGER,
    worker_address TEXT,
    template_hash TEXT,
    base TEXT,
    tx_count INTEGER,
    energy_ev REAL,
    PRIMARY KEY(system, seq)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_blocks_id ON blocks(block_id);
CREATE TABLE IF NOT EXISTS transactions(
    system TEXT NOT NULL,
    txid TEXT NOT NULL,
    block_seq INTEGER NOT NULL,
    block_id TEXT,
    tx_index INTEGER,
    tx_type TEXT,
    forkid TEXT,
    fee INTEGER,
    total_in INTEGER,
    total_out INTEGER,
    raw TEXT,
    PRIMARY KEY(system, txid)
);
CREATE INDEX IF NOT EXISTS idx_tx_id ON transactions(txid);
CREATE INDEX IF NOT EXISTS idx_tx_block ON transactions(system, block_seq, tx_index);
CREATE TABLE IF NOT EXISTS tx_inputs(
    system TEXT NOT NULL,
    txid TEXT NOT NULL,
    idx INTEGER NOT NULL,
    prev_txid TEXT,
    prev_vout INTEGER,
    coinbase TEXT,
    PRIMARY KEY(system, txid, idx)
);
CREATE INDEX IF NOT EXISTS idx_inputs_prev ON tx_inputs(prev_txid, prev_vout);
CREATE TABLE IF NOT EXISTS tx_outputs(
    system TEXT NOT NULL,
    txid TEXT NOT NULL,
    vout INTEGER NOT NULL,
    value INTEGER NOT NULL,
    address TEXT,
    policy_type TEXT,
    policy_json TEXT,
    addresses TEXT,
    PRIMARY KEY(system, txid, vout)
);
CREATE INDEX IF NOT EXISTS idx_outputs_addr ON tx_outputs(address);
CREATE TABLE IF NOT EXISTS output_addresses(
    system TEXT NOT NULL,
    txid TEXT NOT NULL,
    vout INTEGER NOT NULL,
    address TEXT NOT NULL,
    PRIMARY KEY(system, txid, vout, address)
);
CREATE INDEX IF NOT EXISTS idx_oaddr ON output_addresses(address, system);
"""

HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
DIGITS = re.compile(r"^[0-9]{1,12}$")
SYSTEM_RE = re.compile(r"^[A-Za-z0-9_.+-]{1,64}$")
_KEYS = ("blocks", "transactions", "tx_inputs", "tx_outputs",
         "output_addresses", "meta")


class _FileLock:
    """Serialise index sync/query across panel helper processes."""

    def __init__(self, path: str) -> None:
        self._fh = open(path, "a+")

    def __enter__(self) -> "_FileLock":
        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        self._fh.close()


def _emit(payload: dict) -> None:
    """One JSON answer of the CLI (stdout only)."""
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _default_root() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(os.path.dirname(os.path.dirname(here)), "results")


def _system_arg(system: str | None) -> str | None:
    """Validated chain (system) name; empty means all chains."""
    name = str(system or "").strip()
    if not name:
        return None
    if not SYSTEM_RE.match(name) or name in (".", ".."):
        raise ValueError(f"invalid chain name: {name!r}")
    return name


def _default_system() -> str:
    """The chain of this node from src/config.json (system.name)."""
    here = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.dirname(os.path.dirname(here))
    try:
        with open(os.path.join(repo, "src", "config.json"),
                  encoding="utf-8") as f:
            cfg = json.load(f)
        sysv = cfg.get("system")
        if isinstance(sysv, dict) and "value" in sysv:
            sysv = sysv.get("value")
        name = str((sysv or {}).get("name") or "").strip() \
            if isinstance(sysv, dict) else ""
        if name and SYSTEM_RE.match(name) and name not in (".", ".."):
            return name
    except (OSError, ValueError):
        return "Cu"
    return "Cu"


def _blocks_height(where: str) -> int:
    try:
        if not os.path.isdir(os.path.join(where, "blocks")):
            return 0
        return max(0, int(chain.next_seq(where)) - 1)
    except Exception:  # noqa: BLE001 - a broken directory is "empty"
        return 0


def _chain_view_dir(root: str, system: str, local: str | None = None) -> str:
    """The freshest trusted copy of one chain.

    The wallet keeps its own view in results/.wallet/chain/<system>, synced
    from reachable masters; results/<system> is the local master's copy that
    freezes when the master is stopped. Use the view when it is longer and of
    the same genesis, otherwise the local chain (audit feedback: Explorer
    showed Cu at 528 while the wallet already had 100+ more blocks).
    """
    local = local or os.path.join(root, system)
    view = os.path.join(root, ".wallet", "chain", system)
    vh = _blocks_height(view)
    lh = _blocks_height(local)
    if vh <= 0 or vh <= lh:
        return local
    try:
        lf = chain.forkid(local) if lh else None
        vf = chain.forkid(view)
    except Exception:  # noqa: BLE001
        return local
    if lf and vf and lf != vf:
        return local
    return view


def _chain_dir_for(root: str, system: str,
                   masters: list[str] | None = None,
                   *, refresh: bool = False) -> str:
    """Directory to read one chain from, optionally refreshed from masters."""
    local = os.path.join(root, system)
    if refresh and masters:
        try:
            from .wallet import sync as wallet_sync
            report = wallet_sync.ensure_view(root, system, list(masters),
                                             local_dir=local)
            where = str(report.get("dir") or "")
            if report.get("ok") and where:
                # A cached/empty view must never hide the local chain.
                if _blocks_height(where) > 0 and _blocks_height(where) >= int(
                        report.get("height") or 0):
                    return where
        except Exception:  # noqa: BLE001 - the local chain is the fallback
            return _chain_view_dir(root, system, local)
    return _chain_view_dir(root, system, local)


def _masters_by_system(masters: list[str] | None,
                       root: str) -> dict[str, list[str]]:
    """{system: [master URL]} from one /chain/height probe per master.

    A master serves ONE chain (its element). Probing once here keeps
    `chains` from asking every master about every element (a dead
    master costs one timeout, not one per element).
    """
    out: dict[str, list[str]] = {}
    if not masters:
        return out
    try:
        from .wallet import transport as wallet_transport
    except Exception:  # noqa: BLE001
        return out
    for url in masters:
        u = str(url or "").strip().rstrip("/")
        if not u:
            continue
        try:
            r = wallet_transport.get(u + "/chain/height", timeout=4,
                                     root=root)
            if r.status_code != 200:
                continue
            info = r.json() or {}
            element = str(info.get("element") or "")
            if (element and SYSTEM_RE.match(element)
                    and element not in (".", "..")):
                out.setdefault(element, []).append(u)
        except Exception as e:  # noqa: BLE001 - unreachable master
            log.event(f"explorer: master {u} did not answer: {e}",
                      event="explorer.master_probe", level="debug",
                      url=u)
            continue
    return out


def chains(results_root: str, masters: list[str] | None = None,
           *, refresh: bool = True) -> dict:
    """Chains (systems) available under results, with their display height.

    With `masters` the wallet chain view of every chain a master serves
    is refreshed first (the same independent view as the wallet), so a
    stopped local master no longer freezes the Explorer heights.
    """
    root = os.path.abspath(results_root or _default_root())
    names = []
    seen = set()
    for name, _dir in discover_chains(root):
        names.append(name)
        seen.add(name)
    view_root = os.path.join(root, ".wallet", "chain")
    try:
        view_names = sorted(os.listdir(view_root))
    except OSError:
        view_names = []
    for name in view_names:
        if (name.startswith(".") or name in seen
                or not os.path.isdir(os.path.join(view_root, name, "blocks"))):
            continue
        names.append(name)
        seen.add(name)
    served = _masters_by_system(masters, root) if (refresh and masters) else {}
    for name in sorted(served):
        if name not in seen:
            names.append(name)
            seen.add(name)
    out = []
    for name in sorted(names):
        local = os.path.join(root, name)
        m_for = list(served.get(name) or [])
        if refresh and m_for:
            where = _chain_dir_for(root, name, m_for, refresh=True)
        else:
            where = _chain_view_dir(root, name, local)
        out.append({"name": name, "height": _blocks_height(where)})
    return {"ok": True, "kind": "chains",
            "element": _default_system(), "chains": out}


def discover_chains(results_root: str) -> list:
    """[(system, element_dir)] for every chain directory under results."""
    out = []
    try:
        names = sorted(os.listdir(results_root))
    except OSError:
        return out
    for name in names:
        if name.startswith("."):
            continue
        d = os.path.join(results_root, name)
        if os.path.isdir(os.path.join(d, "blocks")):
            out.append((name, d))
    return out


def _init_schema(con: sqlite3.Connection) -> None:
    try:
        row = con.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
    except sqlite3.Error:
        row = None
    if row is not None and str(row[0]) == SCHEMA_VERSION:
        return
    for table in _KEYS:
        con.execute(f"DROP TABLE IF EXISTS {table}")
    con.executescript(SCHEMA_SQL)
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema', ?)",
                (SCHEMA_VERSION,))
    con.commit()


def open_index(db_path: str) -> sqlite3.Connection:
    """Open (and create/upgrade) the explorer database."""
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    con = sqlite3.connect(db_path, timeout=20.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=15000")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    _init_schema(con)
    return con


def _delete_block(con: sqlite3.Connection, system: str, seq: int) -> None:
    txids = [str(r[0]) for r in con.execute(
        "SELECT txid FROM transactions WHERE system=? AND block_seq=?",
        (system, int(seq)))]
    con.execute("DELETE FROM blocks WHERE system=? AND seq=?",
                (system, int(seq)))
    for txid in txids:
        con.execute("DELETE FROM output_addresses WHERE system=? AND txid=?",
                    (system, txid))
        con.execute("DELETE FROM tx_outputs WHERE system=? AND txid=?",
                    (system, txid))
        con.execute("DELETE FROM tx_inputs WHERE system=? AND txid=?",
                    (system, txid))
        con.execute("DELETE FROM transactions WHERE system=? AND txid=?",
                    (system, txid))


def _delete_system(con: sqlite3.Connection, system: str) -> None:
    for table in ("output_addresses", "tx_outputs", "tx_inputs",
                  "transactions", "blocks"):
        con.execute(f"DELETE FROM {table} WHERE system=?", (system,))


def _policy_fields(policy) -> tuple:
    """(primary_address, owners, policy_type, policy_json, addresses_json)."""
    if not isinstance(policy, dict):
        return "", [], "", "{}", "[]"
    owners = sorted(str(a) for a in policy_addresses(policy))
    primary = str(primary_address(policy) or "")
    if not primary and len(owners) == 1:
        primary = owners[0]
    ptype = str(policy.get("type") or "")
    return (primary, owners, ptype,
            json.dumps(policy, ensure_ascii=False, separators=(",", ":")),
            json.dumps(owners, ensure_ascii=False))


def _index_block(con: sqlite3.Connection, system: str, blk: dict) -> None:
    """Read one block file and write its rows to the index."""
    hdr, dft, txs, _names = chain.read_block(blk["path"])
    seq = int(hdr.get("seq", blk.get("seq", 0)))
    block_id = str(hdr.get("block_id") or blk.get("block_id") or "")
    created_at = str(hdr.get("created_at") or "")
    created_sec = parse_block_time(created_at)
    d = dft if isinstance(dft, dict) else {}
    energy = d.get("energy_ev")
    if not isinstance(energy, (int, float)) or isinstance(energy, bool):
        energy = None
    con.execute(
        "INSERT OR REPLACE INTO blocks(system, seq, block_id, prev_id, "
        "created_at, created_at_sec, n_atoms, dim, worker_address, "
        "template_hash, base, tx_count, energy_ev) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (system, seq, block_id, str(hdr.get("prev_id") or ""),
         created_at, int(created_sec) if created_sec is not None else None,
         int(hdr.get("n_atoms") or 0), int(hdr.get("dim") or 0),
         str(hdr.get("worker_address") or ""),
         str(hdr.get("template_hash") or ""), str(hdr.get("base") or ""),
         len(txs or []), energy))
    for tx_pos, tx in enumerate(txs or []):
        if not isinstance(tx, dict):
            continue
        txid = tx.get("txid")
        if not isinstance(txid, str) or not txid:
            txid = txid_of(tx)
        ttype = str(tx.get("type") or "")
        ins = tx.get("inputs") if isinstance(tx.get("inputs"), list) else []
        outs = tx.get("outputs") if isinstance(tx.get("outputs"), list) else []
        total_out = 0
        for out in outs:
            if isinstance(out, dict) and type(out.get("value")) is int:
                total_out += int(out["value"])
        total_in = None
        fee = None
        if ttype != "coinbase":
            values = []
            complete = True
            for inp in ins:
                if not isinstance(inp, dict):
                    complete = False
                    continue
                ptid, pvout = inp.get("txid"), inp.get("vout")
                if not isinstance(ptid, str) or type(pvout) is not int:
                    complete = False
                    continue
                prev = con.execute(
                    "SELECT value FROM tx_outputs WHERE txid=? AND vout=?",
                    (ptid, pvout)).fetchone()
                if prev is None:
                    complete = False
                    continue
                values.append(int(prev[0]))
            if complete and len(values) == len(ins):
                total_in = sum(values)
                fee = total_in - total_out
        for vout, out in enumerate(outs):
            if not isinstance(out, dict):
                continue
            value = int(out["value"]) if type(out.get("value")) is int else 0
            primary, owners, ptype, pjson, ajson = _policy_fields(
                out.get("policy"))
            con.execute(
                "INSERT OR REPLACE INTO tx_outputs(system, txid, vout, value, "
                "address, policy_type, policy_json, addresses) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (system, txid, vout, value, primary, ptype, pjson, ajson))
            for addr in owners:
                con.execute(
                    "INSERT OR REPLACE INTO output_addresses(system, txid, "
                    "vout, address) VALUES(?,?,?,?)",
                    (system, txid, vout, addr))
        for idx, inp in enumerate(ins):
            if not isinstance(inp, dict):
                continue
            coinbase = inp.get("coinbase")
            if coinbase is not None:
                con.execute(
                    "INSERT OR REPLACE INTO tx_inputs(system, txid, idx, "
                    "prev_txid, prev_vout, coinbase) VALUES(?,?,?,?,?,?)",
                    (system, txid, idx, None, None, str(coinbase)))
            else:
                ptid, pvout = inp.get("txid"), inp.get("vout")
                con.execute(
                    "INSERT OR REPLACE INTO tx_inputs(system, txid, idx, "
                    "prev_txid, prev_vout, coinbase) VALUES(?,?,?,?,?,?)",
                    (system, txid, idx,
                     ptid if isinstance(ptid, str) else None,
                     int(pvout) if type(pvout) is int else None, None))
        con.execute(
            "INSERT OR REPLACE INTO transactions(system, txid, block_seq, "
            "block_id, tx_index, tx_type, forkid, fee, total_in, total_out, "
            "raw) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (system, txid, seq, block_id, tx_pos, ttype,
             str(tx.get("forkid") or ""), fee, total_in, total_out,
             json.dumps(tx, ensure_ascii=False, separators=(",", ":"))))


def sync_index(con: sqlite3.Connection, results_root: str,
               dir_overrides: dict | None = None) -> dict:
    """Bring the SQLite index in line with the block files (incremental).

    `dir_overrides` maps a system to the directory to index for it (the
    wallet's synced chain view instead of the local master copy); other
    systems keep their results/<system> directories.
    """
    found = discover_chains(results_root)
    overrides = dict(dir_overrides or {})
    chains = [(name, overrides.pop(name, d)) for name, d in found]
    for name, d in sorted(overrides.items()):
        if os.path.isdir(os.path.join(d, "blocks")):
            chains.append((name, d))
    present = {name for name, _dir in chains}
    for row in con.execute("SELECT DISTINCT system FROM blocks").fetchall():
        system = str(row[0])
        if system not in present:
            _delete_system(con, system)
    added = 0
    removed = 0
    for system, element_dir in chains:
        blocks = chain.list_blocks(element_dir)
        current = {}
        for blk in blocks:
            seq = int(blk["seq"])
            current[seq] = str(blk.get("block_id") or "")
        existing = {int(r["seq"]): str(r["block_id"]) for r in con.execute(
            "SELECT seq, block_id FROM blocks WHERE system=?", (system,))}
        for seq in list(existing):
            if current.get(seq) != existing[seq]:
                _delete_block(con, system, seq)
                removed += 1
        for blk in blocks:
            seq = int(blk["seq"])
            bid = str(blk.get("block_id") or "")
            if existing.get(seq) == bid:
                continue
            _delete_block(con, system, seq)
            _index_block(con, system, blk)
            added += 1
    con.commit()
    return {"systems": [name for name, _dir in chains],
            "added": added, "removed": removed}


def _head(con: sqlite3.Connection, system: str) -> int:
    row = con.execute("SELECT COALESCE(MAX(seq), 0) FROM blocks WHERE system=?",
                      (system,)).fetchone()
    return int(row[0] or 0)


def _block_dict(con: sqlite3.Connection, row: sqlite3.Row) -> dict:
    system = str(row["system"])
    seq = int(row["seq"])
    return {
        "system": system,
        "seq": seq,
        "height": seq,
        "block_id": str(row["block_id"] or ""),
        "prev_id": str(row["prev_id"] or ""),
        "created_at": str(row["created_at"] or ""),
        "created_at_sec": row["created_at_sec"],
        "n_atoms": int(row["n_atoms"] or 0),
        "dim": int(row["dim"] or 0),
        "worker_address": str(row["worker_address"] or ""),
        "template_hash": str(row["template_hash"] or ""),
        "base": str(row["base"] or ""),
        "energy_ev": row["energy_ev"],
        "tx_count": int(row["tx_count"] or 0),
        "confirmations": max(0, _head(con, system) - seq + 1),
    }


def _block_result(con: sqlite3.Connection, row: sqlite3.Row,
                  query: str) -> dict:
    block = _block_dict(con, row)
    txs = []
    for t in con.execute(
            "SELECT txid, tx_type, total_out, fee, tx_index FROM transactions "
            "WHERE system=? AND block_seq=? ORDER BY tx_index",
            (block["system"], block["seq"])):
        txs.append({
            "txid": str(t["txid"]),
            "type": str(t["tx_type"] or ""),
            "total_out": int(t["total_out"]) if t["total_out"] is not None else None,
            "fee": int(t["fee"]) if t["fee"] is not None else None,
        })
    return {"kind": "block", "query": query, "block": block, "txs": txs}


def _tx_result(con: sqlite3.Connection, row: sqlite3.Row,
               query: str) -> dict:
    system = str(row["system"])
    txid = str(row["txid"])
    block_row = con.execute(
        "SELECT * FROM blocks WHERE system=? AND seq=?",
        (system, int(row["block_seq"]))).fetchone()
    block = _block_dict(con, block_row) if block_row is not None else None
    inputs = []
    for inp in con.execute(
            "SELECT * FROM tx_inputs WHERE system=? AND txid=? ORDER BY idx",
            (system, txid)):
        if inp["coinbase"] is not None:
            inputs.append({"coinbase": str(inp["coinbase"])})
            continue
        prev = con.execute(
            "SELECT value, address, addresses FROM tx_outputs "
            "WHERE system=? AND txid=? AND vout=?",
            (system, inp["prev_txid"], inp["prev_vout"])).fetchone()
        if prev is None:
            prev = con.execute(
                "SELECT value, address, addresses FROM tx_outputs "
                "WHERE txid=? AND vout=? LIMIT 1",
                (inp["prev_txid"], inp["prev_vout"])).fetchone()
        owners = json.loads(prev["addresses"]) if prev and prev["addresses"] else []
        address = str(prev["address"] or "") if prev is not None else ""
        if not address and len(owners) == 1:
            address = owners[0]
        inputs.append({
            "txid": inp["prev_txid"],
            "vout": inp["prev_vout"],
            "value": int(prev["value"]) if prev is not None else None,
            "address": address,
            "addresses": owners,
        })
    outputs = []
    for out in con.execute(
            "SELECT * FROM tx_outputs WHERE system=? AND txid=? ORDER BY vout",
            (system, txid)):
        spent = con.execute(
            "SELECT i.txid AS txid, t.block_seq AS block_seq, "
            "t.block_id AS block_id FROM tx_inputs i "
            "LEFT JOIN transactions t ON t.system=i.system AND t.txid=i.txid "
            "WHERE i.system=? AND i.prev_txid=? AND i.prev_vout=? LIMIT 1",
            (system, txid, int(out["vout"]))).fetchone()
        spent_by = None
        if spent is not None:
            spent_by = {"txid": str(spent["txid"]),
                        "block_seq": spent["block_seq"],
                        "block_id": spent["block_id"]}
        outputs.append({
            "vout": int(out["vout"]),
            "value": int(out["value"] or 0),
            "address": str(out["address"] or ""),
            "addresses": json.loads(out["addresses"]) if out["addresses"] else [],
            "policy_type": str(out["policy_type"] or ""),
            "policy": json.loads(out["policy_json"]) if out["policy_json"] else {},
            "spent_by": spent_by,
        })
    raw = json.loads(row["raw"]) if row["raw"] else {}
    return {
        "kind": "tx",
        "query": query,
        "txid": txid,
        "tx": {
            "version": raw.get("version"),
            "type": str(row["tx_type"] or ""),
            "forkid": str(row["forkid"] or ""),
            "fee": row["fee"],
            "total_in": row["total_in"],
            "total_out": row["total_out"],
        },
        "block": block,
        "confirmations": block["confirmations"] if block else 0,
        "inputs": inputs,
        "outputs": outputs,
        "raw": raw,
    }


def _address_system(con: sqlite3.Connection, system: str,
                    address: str) -> dict | None:
    head = _head(con, system)
    out_rows = con.execute(
        "SELECT o.txid AS txid, o.vout AS vout, o.value AS value, "
        "t.block_seq AS block_seq, t.tx_index AS tx_index, "
        "t.tx_type AS tx_type, b.block_id AS block_id, b.created_at AS created_at, "
        "EXISTS(SELECT 1 FROM tx_inputs i WHERE i.system=o.system "
        "AND i.prev_txid=o.txid AND i.prev_vout=o.vout) AS spent "
        "FROM output_addresses a "
        "JOIN tx_outputs o ON o.system=a.system AND o.txid=a.txid AND o.vout=a.vout "
        "JOIN transactions t ON t.system=a.system AND t.txid=a.txid "
        "JOIN blocks b ON b.system=t.system AND b.seq=t.block_seq "
        "WHERE a.system=? AND a.address=? "
        "ORDER BY t.block_seq, t.tx_index, o.vout",
        (system, address)).fetchall()
    in_rows = con.execute(
        "SELECT i.txid AS txid, t.block_seq AS block_seq, "
        "t.tx_index AS tx_index, t.tx_type AS tx_type, b.block_id AS block_id, "
        "b.created_at AS created_at, o.value AS value, "
        "o.txid AS prev_txid, o.vout AS prev_vout "
        "FROM tx_inputs i "
        "JOIN output_addresses a ON a.system=i.system "
        "AND a.txid=i.prev_txid AND a.vout=i.prev_vout "
        "JOIN tx_outputs o ON o.system=i.system "
        "AND o.txid=i.prev_txid AND o.vout=i.prev_vout "
        "JOIN transactions t ON t.system=i.system AND t.txid=i.txid "
        "JOIN blocks b ON b.system=t.system AND b.seq=t.block_seq "
        "WHERE a.system=? AND a.address=? "
        "ORDER BY t.block_seq, t.tx_index",
        (system, address)).fetchall()
    if not out_rows and not in_rows:
        return None
    history: dict = {}
    utxos = []
    total_received = 0
    total_sent = 0

    def entry(txid: str, block_seq: int, block_id: str, created_at: str,
              tx_type: str) -> dict:
        key = str(txid)
        item = history.get(key)
        if item is None:
            seq = int(block_seq)
            item = {
                "txid": key,
                "block_seq": seq,
                "block_id": str(block_id or ""),
                "created_at": str(created_at or ""),
                "type": str(tx_type or ""),
                "confirmations": max(0, head - seq + 1),
                "received": 0,
                "sent": 0,
                "has_in": False,
                "has_out": False,
            }
            history[key] = item
        return item

    for r in out_rows:
        value = int(r["value"] or 0)
        total_received += value
        e = entry(r["txid"], r["block_seq"], r["block_id"],
                  r["created_at"], r["tx_type"])
        e["received"] += value
        e["has_out"] = True
        if not int(r["spent"] or 0):
            utxos.append({
                "txid": str(r["txid"]),
                "vout": int(r["vout"]),
                "value": value,
                "height": int(r["block_seq"]),
                "block_id": str(r["block_id"] or ""),
                "created_at": str(r["created_at"] or ""),
                "confirmations": max(0, head - int(r["block_seq"]) + 1),
                "coinbase": str(r["tx_type"] or "") == "coinbase",
            })
    for r in in_rows:
        value = int(r["value"] or 0)
        total_sent += value
        e = entry(r["txid"], r["block_seq"], r["block_id"],
                  r["created_at"], r["tx_type"])
        e["sent"] += value
        e["has_in"] = True
    txs = []
    for e in history.values():
        if e["has_in"] and e["has_out"]:
            direction = "self"
        elif e["has_in"]:
            direction = "out"
        elif e["type"] == "coinbase":
            direction = "coinbase"
        else:
            direction = "in"
        e["direction"] = direction
        e["delta"] = e["received"] - e["sent"]
        txs.append(e)
    txs.sort(key=lambda e: (int(e["block_seq"]), str(e["txid"])))
    utxos.sort(key=lambda u: (-int(u["height"]), str(u["txid"]), int(u["vout"])))
    balance = sum(int(u["value"]) for u in utxos)
    return {
        "system": system,
        "head": head,
        "balance": balance,
        "total_received": total_received,
        "total_sent": total_sent,
        "tx_count": len(txs),
        "utxos": utxos,
        "txs": txs,
    }


def _address_result(con: sqlite3.Connection, query: str,
                    address: str, system: str | None = None) -> dict:
    systems = []
    if system:
        rows = con.execute(
            "SELECT DISTINCT system FROM blocks WHERE system=? "
            "ORDER BY system", (system,))
    else:
        rows = con.execute("SELECT DISTINCT system FROM blocks ORDER BY system")
    for row in rows:
        one = _address_system(con, str(row[0]), address)
        if one is not None:
            systems.append(one)
    return {"kind": "address", "query": query, "address": address,
            "found": bool(systems), "systems": systems}


def _search_indexed(con: sqlite3.Connection, query: str,
                    system: str | None = None) -> dict:
    clause = " AND system=?" if system else ""
    extra = (system,) if system else ()
    if HEX64.match(query):
        low = query.lower()
        row = con.execute(
            "SELECT * FROM transactions WHERE txid=?" + clause + " LIMIT 1",
            (low,) + extra).fetchone()
        if row is not None:
            return {"ok": True, **_tx_result(con, row, query)}
        block = con.execute(
            "SELECT * FROM blocks WHERE block_id=?" + clause + " LIMIT 1",
            (low,) + extra).fetchone()
        if block is not None:
            return {"ok": True, **_block_result(con, block, query)}
        return {"ok": True, "kind": "not_found", "query": query}
    if query.startswith("dft1"):
        if not chain.is_address(query):
            return {"ok": False, "code": "bad_address",
                    "error": "invalid address checksum"}
        return {"ok": True, **_address_result(con, query, query, system)}
    if DIGITS.match(query):
        rows = con.execute(
            "SELECT * FROM blocks WHERE seq=?" + clause + " ORDER BY system",
            (int(query),) + extra).fetchall()
        if not rows:
            return {"ok": True, "kind": "not_found", "query": query}
        results = [_block_result(con, row, query) for row in rows]
        if len(results) == 1:
            return {"ok": True, **results[0]}
        return {"ok": True, "kind": "blocks", "query": query,
                "blocks": results}
    return {"ok": False, "code": "bad_format",
            "error": "expected a transaction hash, block hash/number or "
                     "a dft1 address"}


def search(results_root: str, query: str, system: str | None = None,
           masters: list[str] | None = None) -> dict:
    """One explorer lookup in the selected chain (all chains when system=None)."""
    q = str(query or "").strip()
    if not q:
        return {"ok": False, "code": "empty", "error": "enter a query"}
    if len(q) > 200:
        return {"ok": False, "code": "too_long", "error": "query is too long"}
    try:
        name = _system_arg(system)
    except ValueError as e:
        return {"ok": False, "code": "bad_system", "error": str(e)}
    root = os.path.abspath(results_root or _default_root())
    db_path = os.path.join(root, "explorer.db")
    try:
        with _FileLock(db_path + ".lock"):
            con = open_index(db_path)
            try:
                if name:
                    where = _chain_dir_for(root, name, masters,
                                           refresh=bool(masters))
                    sync_index(con, root, {name: where})
                else:
                    sync_index(con, root)
                return _search_indexed(con, q, name)
            finally:
                con.close()
    except Exception as e:  # noqa: BLE001 - a lookup answer, not a crash
        return {"ok": False, "code": "index_error",
                "error": f"{type(e).__name__}: {e}"}


def recent(results_root: str, limit: int = 10, system: str | None = None,
           masters: list[str] | None = None) -> dict:
    """The newest indexed blocks of the selected chain (all when system=None).

    With `masters` the wallet's chain view is refreshed first, so a stopped
    local master no longer freezes the Explorer at its old height.
    """
    try:
        name = _system_arg(system)
    except ValueError as e:
        return {"ok": False, "code": "bad_system", "error": str(e)}
    root = os.path.abspath(results_root or _default_root())
    db_path = os.path.join(root, "explorer.db")
    try:
        limit = max(1, min(int(limit), 50))
    except (TypeError, ValueError):
        limit = 10
    try:
        with _FileLock(db_path + ".lock"):
            con = open_index(db_path)
            try:
                if name:
                    where = _chain_dir_for(root, name, masters, refresh=True)
                    sync_index(con, root, {name: where})
                    rows = con.execute(
                        "SELECT * FROM blocks WHERE system=? ORDER BY "
                        "COALESCE(created_at_sec, 0) DESC, seq DESC LIMIT ?",
                        (name, limit)).fetchall()
                else:
                    sync_index(con, root)
                    rows = con.execute(
                        "SELECT * FROM blocks ORDER BY "
                        "COALESCE(created_at_sec, 0) DESC, seq DESC, "
                        "system ASC LIMIT ?", (limit,)).fetchall()
                blocks = [_block_dict(con, r) for r in rows]
                return {"ok": True, "kind": "recent", "element": name,
                        "blocks": blocks}
            finally:
                con.close()
    except Exception as e:  # noqa: BLE001 - a lookup answer, not a crash
        return {"ok": False, "code": "index_error",
                "error": f"{type(e).__name__}: {e}"}


def refresh(results_root: str, system: str | None,
            masters: list[str] | None, *, progress=None) -> dict:
    """Refresh the independent chain view from masters and re-index it.

    `progress` receives the phases the panel shows: height (target height
    from the best master), download (done/total/percent while fetching),
    index (re-indexing the new tail), done/error.
    """
    try:
        name = _system_arg(system)
    except ValueError as e:
        return {"ok": False, "code": "bad_system", "error": str(e)}
    if not name:
        return {"ok": False, "code": "bad_system",
                "error": "a chain (system) is required"}
    urls = [str(u).strip().rstrip("/") for u in (masters or [])
            if str(u).strip()]
    if not urls:
        err = "no masters known"
        if progress is not None:
            progress({"phase": "error", "element": name, "percent": 0,
                      "error": err})
        return {"ok": False, "code": "no_masters", "error": err}
    root = os.path.abspath(results_root or _default_root())
    local = os.path.join(root, name)
    target = [0]

    def on_progress(ev: dict) -> None:
        if str(ev.get("phase") or "") == "height":
            try:
                target[0] = int(ev.get("target") or 0)
            except (TypeError, ValueError):
                target[0] = 0
        if progress is not None:
            progress(ev)

    if progress is not None:
        progress({"phase": "connecting", "element": name, "target": None,
                  "percent": 0})
    try:
        from .wallet import sync as wallet_sync
    except Exception as e:  # noqa: BLE001
        err = f"wallet sync unavailable: {e}"
        if progress is not None:
            progress({"phase": "error", "element": name, "percent": 0,
                      "error": err})
        return {"ok": False, "code": "sync_error", "error": err}
    report: dict = {}
    for _attempt in range(16):
        try:
            report = wallet_sync.ensure_view(
                root, name, urls, local_dir=local, progress=on_progress)
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
            if progress is not None:
                progress({"phase": "error", "element": name, "percent": 0,
                          "error": err})
            return {"ok": False, "code": "sync_error", "error": err}
        if not report.get("ok"):
            break
        height_now = int(report.get("height") or 0)
        if (not target[0] or height_now >= target[0]
                or int(report.get("fetched") or 0) <= 0):
            break
    if not report.get("ok"):
        err = str(report.get("reason") or "sync failed")
        if progress is not None:
            progress({"phase": "error", "element": name, "percent": 0,
                      "error": err})
        return {"ok": False, "code": "sync_error", "error": err}
    where = str(report.get("dir") or "")
    height = int(report.get("height") or 0)
    if progress is not None:
        progress({"phase": "index", "element": name,
                  "target": int(target[0] or height), "have": height,
                  "percent": 100})
    db_path = os.path.join(root, "explorer.db")
    try:
        with _FileLock(db_path + ".lock"):
            con = open_index(db_path)
            try:
                sync_index(con, root, {name: where})
            finally:
                con.close()
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
        if progress is not None:
            progress({"phase": "error", "element": name, "percent": 0,
                      "error": err})
        return {"ok": False, "code": "index_error", "error": err}
    out = {"ok": True, "kind": "refresh", "element": name,
           "target": int(target[0] or height), "height": height,
           "fetched": int(report.get("fetched") or 0),
           "source": report.get("source"),
           "reason": report.get("reason") or ""}
    if progress is not None:
        progress({"phase": "done", "element": name,
                  "target": out["target"], "have": height,
                  "done": out["fetched"], "total": out["fetched"],
                  "percent": 100, "reason": out["reason"]})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Local chain explorer (JSON)")
    ap.add_argument("action", nargs="?", default="search",
                    choices=["search", "sync", "recent", "chains",
                             "refresh"],
                    help="search (default): answer one query; sync: update "
                         "index; recent: newest blocks; chains: list chains; "
                         "refresh: fetch the view from masters with progress")
    ap.add_argument("--results-root", default=None,
                    help="results directory (default: <repo>/results)")
    ap.add_argument("--query", default=None,
                    help="transaction hash, block hash/number or address")
    ap.add_argument("--limit", type=int, default=10,
                    help="how many blocks the recent action returns (1..50)")
    ap.add_argument("--element", "--system", dest="element", default=None,
                    help="chain (system) to read; default: all chains")
    ap.add_argument("--master", action="append", default=None,
                    help="master URL that may feed the wallet chain view")
    ap.add_argument("--progress", default=None,
                    help="refresh: write JSON progress events to this file")
    args = ap.parse_args(argv)
    root = os.path.abspath(args.results_root or _default_root())
    if args.action == "chains":
        out = chains(root, masters=args.master)
        _emit(out)
        return 0 if out.get("ok") else 1
    if args.action == "recent":
        out = recent(root, args.limit, system=args.element,
                     masters=args.master)
        _emit(out)
        return 0 if out.get("ok") else 1
    if args.action == "refresh":
        cb = None
        if args.progress:
            progress_path = str(args.progress)
            last = [0.0]

            def cb(ev: dict) -> None:
                now = time.time()
                final = str(ev.get("phase") or "") in ("done", "error")
                if not final and now - last[0] < 0.05:
                    return
                last[0] = now
                try:
                    os.makedirs(os.path.dirname(progress_path) or ".",
                                exist_ok=True)
                    tmp = progress_path + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(dict(ev, ts=now), f, ensure_ascii=False)
                    os.replace(tmp, progress_path)
                except OSError as e:
                    log.event(f"explorer: progress file write failed: {e}",
                              event="explorer.progress_failed",
                              level="debug")
        out = refresh(root, args.element or _default_system(),
                      args.master or [], progress=cb)
        _emit(out)
        return 0 if out.get("ok") else 1
    if args.action == "sync":
        db_path = os.path.join(root, "explorer.db")
        try:
            overrides: dict = {}
            if args.master:
                served = _masters_by_system(args.master, root)
                for name, m_for in served.items():
                    overrides[name] = _chain_dir_for(
                        root, name, m_for, refresh=True)
            with _FileLock(db_path + ".lock"):
                con = open_index(db_path)
                try:
                    out = {"ok": True, **sync_index(
                        con, root, overrides or None)}
                finally:
                    con.close()
        except Exception as e:  # noqa: BLE001 - report instead of traceback
            out = {"ok": False, "code": "index_error",
                   "error": f"{type(e).__name__}: {e}"}
        _emit(out)
        return 0 if out.get("ok") else 1
    out = search(root, args.query if args.query is not None else "",
                 system=args.element, masters=args.master)
    _emit(out)
    return 0 if out.get("ok") else 1
