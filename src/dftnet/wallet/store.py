"""Wallets: one encrypted file per wallet (see wallet/file.py), HD addresses.

The public API did not change when the storage did - `open_db`, `create_wallet`,
`open_wallet`, `unlock`, `list_wallets`, `rename_wallet` and the `Wallet` object
are the same, so the master, the worker, the panel and the CLI keep working:

    store = open_db("results/keys.db")     # a handle: wallets live in ./wallets/
    wallet = create_wallet(store, "masterA", password)
    wallet.add_key()                       # a fresh HD address
    wallet.sign(address, txid_bytes)

A wallet is identified by "name + password": names are files, the password is
the key. Password policy (Argon2id, length >= 12, no default) applies when a
password is SET; an existing wallet opens with its old password.

Legacy `keys.db` is not deleted: a wallet that is still only there is imported
into a wallet file the first time it is opened with its password (and the panel
still lists it). Nothing in the chain changes: a wallet is a local file.
"""

import json
import os
import sqlite3

from ..protocol import crypto
from ..protocol import pq as pq_sig
from . import file as wallet_file
from . import hd
from .file import WalletError, check_name, check_password  # noqa: F401

# Re-exported: callers used wallet_store.MIN_PASSWORD before the files.
MIN_PASSWORD = wallet_file.MIN_PASSWORD

SCHEMA = """
CREATE TABLE IF NOT EXISTS wallets (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL UNIQUE,
    password_salt BLOB    NOT NULL,
    password_hash BLOB    NOT NULL,
    enc_salt      BLOB    NOT NULL,
    created_at    TEXT    NOT NULL
);
CREATE TABLE IF NOT EXISTS wallet_keys (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    wallet_id  INTEGER NOT NULL REFERENCES wallets(id),
    created_at TEXT    NOT NULL,
    public_key TEXT    NOT NULL,
    address    TEXT    NOT NULL UNIQUE,
    enc_private BLOB   NOT NULL
);
"""


class Store:
    """A wallet directory: the legacy DB path decides where `wallets/` lives."""

    def __init__(self, db_path: str) -> None:
        self.db = os.path.abspath(db_path)
        self.root = os.path.dirname(self.db)


def open_db(path: str) -> Store:
    """Open the wallet store next to `path` (kept for the old call sites)."""
    store = Store(path)
    os.makedirs(store.root, exist_ok=True)
    os.makedirs(wallet_file.wallets_dir(store.root), exist_ok=True)
    return store


# ---------------------------------------------------------------- the wallet
class Wallet:
    """An unlocked wallet: HD addresses, explicit (imported) keys, signing."""

    def __init__(self, doc: dict, path: str, mkey: bytes) -> None:
        self.doc = doc
        self.path = path
        self._mkey = mkey
        self.name = str(doc.get("name") or "")
        self._hd_seed: bytes | None = None
        self._derived: dict[int, dict] = {}      # index -> derived key
        self._by_address: dict[str, int] = {}    # address -> index

    # ---- crypto material ----
    def _seed(self) -> bytes:
        if self._hd_seed is None:
            self._hd_seed = wallet_file.hd_seed(self.doc, self._mkey)
        return self._hd_seed

    def _derive(self, index: int) -> dict:
        """Address `index`: Ed25519 + ML-DSA-65 from one seed, v2 address.

        The PQ seed is derived from the Ed25519 seed, so the wallet file keeps
        one seed per address and both keys are recoverable from it.
        """
        if index not in self._derived:
            key = hd.derive_key(self._seed(), index)
            pq_seed = pq_sig.seed_from_ed25519(key["seed"])
            pq_public = pq_sig.public_from_seed(pq_seed)
            key["pq_seed"] = pq_seed
            key["pq_public_key"] = pq_public.hex()
            key["address"] = crypto.address_v2_from_keys(
                bytes.fromhex(key["public_key"]), pq_public)
            self._derived[index] = key
            self._by_address[key["address"]] = index
        return self._derived[index]

    def _next_index(self) -> int:
        return int((self.doc.get("hd") or {}).get("next_index") or 0)

    # ---- keys ----
    def keys(self) -> list[dict]:
        """Every address of the wallet: HD first, then explicit (imported)."""
        created = str(self.doc.get("created_at") or "")
        out = []
        for index in range(self._next_index()):
            key = self._derive(index)
            out.append({"id": index + 1, "hd_index": index,
                        "address": key["address"],
                        "public_key": key["public_key"],
                        "pq_public_key": key["pq_public_key"],
                        "created_at": created})
        base = len(out)
        for i, entry in enumerate(wallet_file.explicit_keys(self.doc)):
            out.append({"id": base + i + 1, "hd_index": None,
                        "address": entry["address"],
                        "public_key": entry.get("public_key", ""),
                        "pq_public_key": None,
                        "created_at": entry.get("created_at", "")})
        return out

    def addresses(self) -> set[str]:
        return {k["address"] for k in self.keys()}

    def latest_key(self) -> dict | None:
        keys = self.keys()
        return keys[-1] if keys else None

    def add_key(self) -> dict:
        """Derive and issue the next HD address (the change address of a send)."""
        index = self._next_index()
        key = self._derive(index)
        self.doc.setdefault("hd", {})["next_index"] = index + 1
        wallet_file.save(self.path, self.doc)
        return {"id": index + 1, "hd_index": index, "address": key["address"],
                "public_key": key["public_key"],
                "pq_public_key": key["pq_public_key"],
                "created_at": str(self.doc.get("created_at") or "")}

    def add_imported_key(self, seed: bytes, *, created_at: str | None = None) -> dict:
        """Store a seed that is not part of the HD chain (migration, import)."""
        from ..protocol import crypto
        public = crypto.public_key_from_seed(seed)
        address = crypto.address_from_public(public)
        entry = wallet_file.add_explicit_key(
            self.doc, self._mkey, address=address, public_key=public.hex(),
            seed=seed, created_at=created_at)
        wallet_file.save(self.path, self.doc)
        return {"address": entry["address"], "public_key": entry["public_key"]}

    def private_seed(self, address: str) -> bytes:
        index = self._by_address.get(address)
        if index is None:
            for i in range(self._next_index()):
                if self._derive(i)["address"] == address:
                    index = i
                    break
        if index is not None:
            return self._derive(index)["seed"]
        seed = wallet_file.explicit_seed(self.doc, self._mkey, address)
        if seed is None:
            raise WalletError(f"address {address} does not belong to the wallet")
        return seed

    def public_for(self, address: str) -> bytes:
        return crypto.public_key_from_seed(self.private_seed(address))

    def sign(self, address: str, message: bytes) -> bytes:
        return crypto.sign(self.private_seed(address), message)

    def pq_public_for(self, address: str) -> bytes:
        """The ML-DSA-65 public key of an address (None for an imported key)."""
        index = self._index_of(address)
        if index is None:
            raise WalletError("the address has no PQ key (imported key)")
        return bytes.fromhex(self._derive(index)["pq_public_key"])

    # ---- PQ of a policy this wallet coordinates (m-of-n) ----
    @staticmethod
    def policy_label(policy: dict) -> bytes:
        """Canonical label of a policy: its JSON without the PQ commitment."""
        body = {k: v for k, v in dict(policy or {}).items() if k != "pq_sha256"}
        return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()

    def policy_pq_key(self, policy: dict) -> dict:
        """(pq seed, pq public key hex) of this wallet's policy key."""
        seed = hd.policy_seed(self._seed(), self.policy_label(policy))
        return {"seed": seed, "public_key": pq_sig.public_from_seed(seed).hex()}

    def policy_pq_commitment(self, policy: dict) -> str:
        """Commitment to put into the policy as `pq_sha256` (64 hex)."""
        public = bytes.fromhex(self.policy_pq_key(policy)["public_key"])
        return pq_sig.commitment(public).hex()

    def attach_policy_pq(self, policy: dict) -> dict:
        """Add `pq_sha256` to a policy created by this wallet (idempotent)."""
        if isinstance(policy, dict) and "pq_sha256" not in policy:
            policy["pq_sha256"] = self.policy_pq_commitment(policy)
        return policy

    def policy_pq_sign(self, policy: dict, message: bytes) -> dict | None:
        """{key, signature} of the policy PQ key, when this wallet owns it."""
        if not isinstance(policy, dict) or "pq_sha256" not in policy:
            return None
        key = self.policy_pq_key(policy)
        public = bytes.fromhex(key["public_key"])
        if pq_sig.commitment(public).hex() != str(policy["pq_sha256"]).lower():
            return None
        return {"key": key["public_key"],
                "signature": pq_sig.sign(key["seed"], message).hex()}

    def pq_sign(self, address: str, message: bytes) -> dict | None:
        """{key, signature} of the second signature, or None for a v1 key."""
        index = self._index_of(address)
        if index is None:
            return None
        key = self._derive(index)
        signature = pq_sig.sign(key["pq_seed"], message)
        return {"key": key["pq_public_key"], "signature": signature.hex()}

    def address_for_public(self, public_key: bytes) -> str | None:
        """The wallet address of an Ed25519 public key (any form), or None."""
        for entry in self.keys():
            try:
                if bytes.fromhex(str(entry.get("public_key") or "")) == public_key:
                    return entry["address"]
            except (TypeError, ValueError):
                continue
        return None

    def sign_for_public(self, public_key: bytes, message: bytes) -> bytes:
        """Sign with the key behind `public_key` (m-of-n policies hold keys)."""
        address = self.address_for_public(public_key)
        if address is None:
            raise WalletError("the key does not belong to the wallet")
        return self.sign(address, message)

    def legacy_addresses(self) -> set[str]:
        """v1 addresses of the keys: policies (m-of-n) are built from v1 forms."""
        out = set()
        for entry in self.keys():
            try:
                out.add(crypto.address_from_public(
                    bytes.fromhex(str(entry.get("public_key") or ""))))
            except (TypeError, ValueError):
                continue
        return out

    def _index_of(self, address: str) -> int | None:
        index = self._by_address.get(address)
        if index is not None:
            return index
        for i in range(self._next_index()):
            if self._derive(i)["address"] == address:
                return i
        return None

    def change_password(self, old: str, new: str) -> None:
        """Open with the old password and re-seal the master key with the new one."""
        opened = wallet_file.unlock_document(self.doc, old)
        if opened != self._mkey:
            raise WalletError("wrong old password")
        self._mkey = wallet_file.rewrap_password(self.doc, self._mkey, new)
        wallet_file.save(self.path, self.doc)


# ---------------------------------------------------------------- lifecycle
def create_wallet(store: Store, name: str, password: str) -> Wallet:
    """Explicit wallet creation: a new file, a fresh HD seed, the first address.

    There is no auto-creation anywhere: a typo in a name must not cost coins.
    """
    name = check_name(name)
    check_password(password)
    path = wallet_file.wallet_path(store.root, name)
    if os.path.exists(path):
        raise WalletError(f"wallet '{name}' already exists")
    doc, mkey = wallet_file.create_document(name, password)
    wallet = Wallet(doc, path, mkey)
    wallet.add_key()          # the first address exists right away
    wallet_file.save(path, doc)
    return wallet


def _legacy_rows(store: Store, name: str | None = None):
    """Wallets still in keys.db (not migrated yet), as rows."""
    if not os.path.exists(store.db):
        return []
    try:
        conn = sqlite3.connect(f"file:{store.db}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        return []
    conn.row_factory = sqlite3.Row
    try:
        if name is None:
            return conn.execute(
                "SELECT id, name, created_at FROM wallets ORDER BY name").fetchall()
        return conn.execute("SELECT * FROM wallets WHERE name = ?",
                            (str(name).strip(),)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _import_legacy(store: Store, name: str, password: str) -> Wallet | None:
    """Import a keys.db wallet into a wallet file on its first open.

    The old file used scrypt(password) + encrypt-then-MAC with the legacy hex
    address as AAD; the seeds are decrypted once and re-sealed with the new
    master key. The legacy DB is left untouched (a backup).
    """
    rows = _legacy_rows(store, name)
    if not rows:
        return None
    row = rows[0]
    from ..protocol import crypto

    if not _check_legacy_password(row, password):
        return None
    doc, mkey = wallet_file.create_document(str(row["name"]), password,
                                             enforce_policy=False)
    enc_key = crypto.kdf(password, row["enc_salt"])
    conn = sqlite3.connect(f"file:{store.db}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        keys = conn.execute(
            "SELECT created_at, public_key, address, enc_private FROM wallet_keys "
            "WHERE wallet_id = ? ORDER BY id", (row["id"],)).fetchall()
    finally:
        conn.close()
    for key in keys:
        try:
            public = bytes.fromhex(key["public_key"])
            aad = crypto.legacy_address_from_public(public).encode("ascii")
            seed = crypto.decrypt(enc_key, key["enc_private"], aad)
        except Exception:  # noqa: BLE001
            continue
        wallet_file.add_explicit_key(
            doc, mkey, address=crypto.address_from_public(public),
            public_key=key["public_key"], seed=seed,
            created_at=str(key["created_at"] or ""))
    path = wallet_file.wallet_path(store.root, str(row["name"]))
    wallet_file.save(path, doc)
    return Wallet(doc, path, mkey)


def _check_legacy_password(row, password: str) -> bool:
    import hmac as hmac_mod

    from ..protocol import crypto
    _, digest = crypto.hash_password(password, row["password_salt"])
    return hmac_mod.compare_digest(digest, row["password_hash"])


def open_wallet(store: Store, name: str, password: str) -> Wallet:
    """Open an existing wallet: a file first, then a not-yet-migrated keys.db."""
    name = str(name or "").strip()
    if not name:
        raise WalletError("wallet name is required (--wallet NAME); list: wallet.py list")
    path = wallet_file.wallet_path(store.root, name)
    if os.path.exists(path):
        doc = wallet_file.load(path)
        mkey = wallet_file.unlock_document(doc, password)
        return Wallet(doc, path, mkey)
    imported = _import_legacy(store, name, password)
    if imported is not None:
        return imported
    names = [w["name"] for w in list_wallets(store)]
    hint = ("no wallets yet - create one: "
            f"python3 src/wallet/wallet.py create --name {name}")
    if names:
        hint = "available: " + ", ".join(names)
    raise WalletError(f"wallet '{name}' not found ({hint})")


def unlock(store: Store, name: str, password: str) -> Wallet | None:
    """Wallet by name and password; None when the name or the password is wrong."""
    try:
        return open_wallet(store, name, password)
    except WalletError:
        return None


def list_wallets(store: Store) -> list[dict]:
    """Wallet names for the panel: files first, then keys.db-only leftovers."""
    out: list[dict] = []
    seen: set[str] = set()
    for entry in wallet_file.list_files(store.root):
        out.append({"id": len(out) + 1, "name": entry["name"],
                    "created_at": entry["created_at"],
                    "keys": entry["keys"], "storage": "file"})
        seen.add(entry["name"])
    for row in _legacy_rows(store):
        if row["name"] in seen:
            continue
        out.append({"id": len(out) + 1, "name": row["name"],
                    "created_at": row["created_at"] or "", "keys": None,
                    "storage": "keys.db"})
    return out


def rename_wallet(store: Store, name: str, new_name: str) -> dict:
    """Rename a wallet file (the name is a label; the password is unchanged)."""
    name = str(name or "").strip()
    new_name = check_name(new_name)
    path = wallet_file.wallet_path(store.root, name)
    if not os.path.exists(path):
        raise WalletError(f"wallet '{name}' not found")
    wallet_file.rename_file(store.root, name, new_name)
    return {"id": None, "name": new_name}


if __name__ == "__main__":
    store = open_db(os.path.join("results", "keys.db"))
    print(json.dumps(list_wallets(store), ensure_ascii=False, indent=2))
