"""The lazy UTXO view over the SQLite index.

Extracted from index.py: a view reads one output by key and keeps its
changes in an overlay, so a block can be checked without materialising the
whole chain as a dict. The index stays the owner of the connection and the
schema; this module only interprets rows.
"""

import json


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
