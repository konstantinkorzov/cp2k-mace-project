#!/usr/bin/env python3
"""
Single wallet store for the master and workers (SQLite).

One database (results/keys.db by default) holds wallets:

    wallets(id, name UNIQUE, password_salt, password_hash, enc_salt, created_at)
    wallet_keys(id, wallet_id, created_at, public_key, address UNIQUE, enc_private)

A wallet is a self-contained entity: whether it is used by a master or a
worker is decided by the process that uses it, not by the money. A wallet is
identified by "name + password": names are distinct while the password may be
shared - one password for several wallets.

By default the database has NO wallet at all: one appears only on an explicit
`wallet.py create` command (or the "Create" button in the panel). Neither the
master nor the worker creates wallets on their own.

* The password is checked against scrypt(password, password_salt).
* Private keys (Ed25519 seed) are encrypted with scrypt(password, enc_salt)
  (encrypt-then-MAC, see src/crypto.py) - no clear key is in the database.
* Salts are random: the same password in two different wallets (or databases)
  gives different encryption keys and different addresses.
* The password is changed with wallet.py --change-to (in the panel - "Change
  password").

Cryptography is stdlib only (scrypt/HMAC/SHA-256/Ed25519 from crypto.py).
"""

import hmac
import os
import re
import secrets
import sqlite3
import time

from ..protocol import crypto

DEFAULT_PASSWORD = "root"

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
CREATE INDEX IF NOT EXISTS idx_keys_wallet ON wallet_keys(wallet_id);
"""


class WalletError(Exception):
    pass


class Wallet:
    """An unlocked wallet: creates keys and signs."""

    def __init__(self, conn: sqlite3.Connection, row: sqlite3.Row, password: str):
        self.conn = conn
        self.id = row["id"]
        self.name = row["name"]
        self._enc_key = crypto.kdf(password, row["enc_salt"])

    # ---- keys ----
    def keys(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, created_at, public_key, address FROM wallet_keys "
            "WHERE wallet_id = ? ORDER BY id ASC", (self.id,)).fetchall()
        return [{"id": r["id"], "created_at": r["created_at"],
                 "public_key": r["public_key"], "address": r["address"]} for r in rows]

    def addresses(self) -> set[str]:
        return {k["address"] for k in self.keys()}

    def latest_key(self) -> dict | None:
        rows = self.conn.execute(
            "SELECT id, created_at, public_key, address FROM wallet_keys "
            "WHERE wallet_id = ? ORDER BY id DESC LIMIT 1", (self.id,)).fetchone()
        return None if rows is None else {"id": rows["id"], "created_at": rows["created_at"],
                                          "public_key": rows["public_key"],
                                          "address": rows["address"]}

    def add_key(self) -> dict:
        seed = secrets.token_bytes(32)
        public = crypto.public_key_from_seed(seed)
        address = crypto.address_from_public(public)
        # Encryption AAD does NOT depend on the address format: otherwise the
        # address migration (bech32) would break private key decryption.
        enc = crypto.encrypt(self._enc_key, seed,
                             crypto.legacy_address_from_public(public).encode("ascii"))
        created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        cur = self.conn.execute(
            "INSERT INTO wallet_keys (wallet_id, created_at, public_key, address, enc_private) "
            "VALUES (?, ?, ?, ?, ?)",
            (self.id, created_at, public.hex(), address, enc))
        self.conn.commit()
        return {"id": cur.lastrowid, "created_at": created_at,
                "public_key": public.hex(), "address": address}

    def private_seed(self, address: str) -> bytes:
        row = self.conn.execute(
            "SELECT enc_private, public_key FROM wallet_keys "
            "WHERE wallet_id = ? AND address = ?",
            (self.id, address)).fetchone()
        if row is not None:
            try:
                pub = bytes.fromhex(row["public_key"])
                return crypto.decrypt(
                    self._enc_key, row["enc_private"],
                    crypto.legacy_address_from_public(pub).encode("ascii"))
            except Exception:  # noqa: BLE001
                pass
        if row is None:
            raise WalletError(f"address {address} does not belong to the wallet")
        return crypto.decrypt(self._enc_key, row["enc_private"], address.encode("ascii"))

    def migrate_addresses(self) -> int:
        """Rewrite old addresses (64 hex) as bech32 with a checksum.

        The chain is empty and there is no UTXO on old addresses; the address
        is derived from the public key, so the migration is unambiguous.
        UNIQUE(address) can only clash with an already fixed record - then the
        row is deleted as a duplicate.
        """
        fixed = 0
        for row in self.conn.execute(
                "SELECT id, public_key, address FROM wallet_keys WHERE wallet_id=?",
                (self.id,)).fetchall():
            try:
                pub = bytes.fromhex(row["public_key"])
                want = crypto.address_from_public(pub)
            except (ValueError, TypeError):
                continue
            if row["address"] == want:
                continue
            try:
                self.conn.execute(
                    "UPDATE wallet_keys SET address=? WHERE id=?",
                    (want, row["id"]))
            except Exception:  # noqa: BLE001
                self.conn.execute("DELETE FROM wallet_keys WHERE id=?",
                                  (row["id"],))
            fixed += 1
        if fixed:
            self.conn.commit()
        return fixed

    def public_for(self, address: str) -> bytes:
        row = self.conn.execute(
            "SELECT public_key FROM wallet_keys WHERE wallet_id = ? AND address = ?",
            (self.id, address)).fetchone()
        if row is None:
            raise WalletError(f"address {address} does not belong to the wallet")
        return bytes.fromhex(row["public_key"])

    def sign(self, address: str, message: bytes) -> bytes:
        return crypto.sign(self.private_seed(address), message)

    def change_password(self, old: str, new: str):
        if len(new) < MIN_PASSWORD:
            raise WalletError(f"wallet password is shorter than {MIN_PASSWORD} characters")
        row = self.conn.execute("SELECT * FROM wallets WHERE id = ?", (self.id,)).fetchone()
        if not _check_password(row, old):
            raise WalletError("wrong old password")
        # re-encrypt all private keys with the new key
        new_enc_salt = os.urandom(16)
        new_enc_key = crypto.kdf(new, new_enc_salt)
        pw_salt, pw_hash = crypto.hash_password(new)

        keys = self.conn.execute(
            "SELECT address, public_key, enc_private FROM wallet_keys "
            "WHERE wallet_id = ?", (self.id,)).fetchall()
        for k in keys:
            aad = crypto.legacy_address_from_public(
                bytes.fromhex(k["public_key"])).encode("ascii")
            seed = crypto.decrypt(self._enc_key, k["enc_private"], aad)
            enc = crypto.encrypt(new_enc_key, seed, aad)
            self.conn.execute("UPDATE wallet_keys SET enc_private = ? "
                              "WHERE wallet_id = ? AND address = ?",
                              (enc, self.id, k["address"]))

        self.conn.execute(
            "UPDATE wallets SET password_salt = ?, password_hash = ?, enc_salt = ? WHERE id = ?",
            (pw_salt, pw_hash, new_enc_salt, self.id))
        self.conn.commit()
        self._enc_key = new_enc_key


# ---------- database ----------
def migrate_all_addresses(conn: sqlite3.Connection) -> int:
    """Rewrite all addresses as bech32 (no password needed).

    The address is derived from the public key, so the migration does not
    depend on unlocking a wallet and works for the panel and the CLI at once.
    """
    fixed = 0
    for row in conn.execute("SELECT id, public_key, address FROM wallet_keys"):
        try:
            want = crypto.address_from_public(bytes.fromhex(row["public_key"]))
        except (ValueError, TypeError):
            continue
        if row["address"] == want:
            continue
        try:
            conn.execute("UPDATE wallet_keys SET address=? WHERE id=?",
                         (want, row["id"]))
        except Exception:  # noqa: BLE001
            conn.execute("DELETE FROM wallet_keys WHERE id=?", (row["id"],))
        fixed += 1
    if fixed:
        conn.commit()
    return fixed


def open_db(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=5.0)
    conn.row_factory = sqlite3.Row
    # The master and the panel write to keys.db at the same time: without
    # busy_timeout the second one gets "database is locked", and WAL removes
    # reader blocking.
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.DatabaseError:
        pass
    conn.executescript(SCHEMA)
    # keys must not be readable by other users of the machine (used to be 0644)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    _migrate(conn)
    # Addresses with a checksum: rewrite old 64-hex from the public key.
    migrate_all_addresses(conn)
    conn.commit()
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """
    Bring old databases to the current schema. Keys, passwords and ids are
    untouched: wallet_keys rows still reference the same wallets.

      * v1 (role + name): role is a property of the process, not of money; drop
        it, keep the name (it is the wallet identifier);
      * v2 (no name): the name was lost during migration - substitute a
        technical "wallet-<id>", the user can set their own with rename.
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(wallets)")}
    if "role" in cols:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            """
            CREATE TABLE wallets_v3 (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                name          TEXT    NOT NULL UNIQUE,
                password_salt BLOB    NOT NULL,
                password_hash BLOB    NOT NULL,
                enc_salt      BLOB    NOT NULL,
                created_at    TEXT    NOT NULL
            );
            INSERT INTO wallets_v3 (id, name, password_salt, password_hash, enc_salt, created_at)
                SELECT id, name, password_salt, password_hash, enc_salt, created_at FROM wallets;
            DROP TABLE wallets;
            ALTER TABLE wallets_v3 RENAME TO wallets;
            """)
        conn.commit()
        return
    if "name" not in cols:
        conn.execute("ALTER TABLE wallets ADD COLUMN name TEXT")
        conn.execute("UPDATE wallets SET name = 'wallet-' || id")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_wallets_name ON wallets(name)")
        conn.commit()


def _check_password(row: sqlite3.Row, password: str) -> bool:
    _, digest = crypto.hash_password(password, row["password_salt"])
    return hmac.compare_digest(digest, row["password_hash"])


MIN_PASSWORD = 4
NAME_RE = re.compile(r"^[\w.+-]{1,64}$")


def _check_name(name: str) -> str:
    name = str(name or "").strip()
    if not NAME_RE.match(name):
        raise WalletError("wallet name: 1-64 characters, letters/digits/dot/"
                          "dash/underscore, no spaces")
    return name


def _create(conn, name: str, password: str) -> Wallet:
    name = _check_name(name)
    pw_salt, pw_hash = crypto.hash_password(password)
    enc_salt = os.urandom(16)
    created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        cur = conn.execute(
            "INSERT INTO wallets (name, password_salt, password_hash, enc_salt, created_at) "
            "VALUES (?, ?, ?, ?, ?)", (name, pw_salt, pw_hash, enc_salt, created_at))
        conn.commit()
    except sqlite3.IntegrityError:
        raise WalletError(f"wallet '{name}' already exists")
    row = conn.execute("SELECT * FROM wallets WHERE id = ?", (cur.lastrowid,)).fetchone()
    wallet = Wallet(conn, row, password)
    wallet.add_key()  # the first key is created right away
    return wallet


def create_wallet(conn, name: str, password: str) -> Wallet:
    """
    Explicit wallet creation. There is no auto-creation anywhere: not in the
    master, not in the worker, not in the panel - only on a user command.
    """
    name = _check_name(name)
    password = str(password or "")
    if len(password) < MIN_PASSWORD:
        raise WalletError(f"wallet password is shorter than {MIN_PASSWORD} characters")
    return _create(conn, name, password)


def unlock(conn, name: str, password: str) -> Wallet | None:
    """Wallet by name and password (name is the identifier, password the key)."""
    row = conn.execute("SELECT * FROM wallets WHERE name = ?",
                       (str(name or "").strip(),)).fetchone()
    if row is None or not _check_password(row, password):
        return None
    return Wallet(conn, row, password)


def list_wallets(conn) -> list[dict]:
    """Wallet names for the panel (no secrets here)."""
    rows = conn.execute(
        "SELECT w.id, w.name, w.created_at, "
        "(SELECT COUNT(*) FROM wallet_keys k WHERE k.wallet_id = w.id) AS keys "
        "FROM wallets w ORDER BY w.name COLLATE NOCASE").fetchall()
    return [dict(r) for r in rows]


def open_wallet(conn, name: str, password: str) -> Wallet:
    """
    Open an existing wallet. If it is missing - a clear error, not creation of
    an empty one: a typo in the name must not cost lost coins.
    """
    name = str(name or "").strip()
    if not name:
        raise WalletError("wallet name is required (--wallet NAME); list: wallet.py list")
    row = conn.execute("SELECT * FROM wallets WHERE name = ?", (name,)).fetchone()
    if row is None:
        names = [w["name"] for w in list_wallets(conn)]
        hint = ("no wallets yet - create one: "
                f"python3 src/wallet/wallet.py create --name {name}")
        if names:
            hint = "available: " + ", ".join(names)
        raise WalletError(f"wallet '{name}' not found ({hint})")
    if not _check_password(row, password):
        raise WalletError(f"wrong password for wallet '{name}'")
    wallet = Wallet(conn, row, password)
    # Old keys.db stored the address as 64 hex: convert to bech32 with a
    # checksum (the address is derived from the key, the chain is empty - no
    # losses).
    wallet.migrate_addresses()
    return wallet


def rename_wallet(conn, name: str, new_name: str) -> dict:
    """Rename a wallet: id, keys and password are unchanged."""
    name = str(name or "").strip()
    new_name = _check_name(new_name)
    row = conn.execute("SELECT * FROM wallets WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise WalletError(f"wallet '{name}' not found")
    if conn.execute("SELECT 1 FROM wallets WHERE name = ?", (new_name,)).fetchone():
        raise WalletError(f"wallet '{new_name}' already exists")
    conn.execute("UPDATE wallets SET name = ? WHERE id = ?", (new_name, row["id"]))
    conn.commit()
    return {"id": row["id"], "name": new_name}


if __name__ == "__main__":
    import json

    conn = open_db(os.path.join("results", "keys.db"))
    rows = conn.execute(
        "SELECT w.id, w.name, w.created_at, "
        "(SELECT COUNT(*) FROM wallet_keys k WHERE k.wallet_id = w.id) AS keys "
        "FROM wallets w ORDER BY w.name").fetchall()
    print(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=2))
