"""Wallet files: one encrypted file per wallet, like Bitcoin's wallet.dat.

Layout (JSON, ``<results>/wallets/<name>.wallet.json``)::

    format, version, name, created_at
    kdf:  argon2id (m, t, p, salt) -> KEK            # only the password opens it
    mkey: ChaCha20-Poly1305(KEK, random 32-byte key) # wrong password = tag failure
    hd:   the master seed for address derivation (sealed with mkey) + next_index
    keys: seeds that do not come from hd (imported keys), sealed with mkey

Two levels, as in Bitcoin Core:

* the password derives a key-encryption key (Argon2id) that wraps a random
  master key, so a password change re-seals 32 bytes instead of every seed;
* every seed is sealed with the master key, and its AAD carries the address, so
  a ciphertext cannot be moved between records or under another address.

The file holds public keys and addresses in clear: they are not secrets (the
chain has them anyway) and the panel shows balances without a password.
Nothing here is consensus: a wallet is a local file, the chain does not see it.
"""

import contextlib
import json
import os
import re
import secrets
import time

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

from ..core import durable

FORMAT = "cp2k-wallet"
VERSION = 2

# Password policy for NEW wallets and password changes. An existing wallet keeps
# working with its old password: only the moment of setting one is enforced.
MIN_PASSWORD = 12

# Argon2id: 64 MiB, 3 passes, 4 lanes (~0.15 s on the reference CPU, ~64 MiB RAM).
ARGON2_MEMORY_KIB = 64 * 1024
ARGON2_ITERATIONS = 3
ARGON2_LANES = 4
ARGON2_SALT_BYTES = 16
KEY_BYTES = 32
AEAD = "chacha20poly1305"
NONCE_BYTES = 12

NAME_RE = re.compile(r"^[\w.+-]{1,64}$")


class WalletError(Exception):
    """A wallet-level refusal: wrong password, bad name, corrupted file."""


def check_name(name: str) -> str:
    """Wallet names are file names: 1-64 letters/digits/dot/dash/underscore."""
    name = str(name or "").strip()
    if not NAME_RE.match(name):
        raise WalletError("wallet name: 1-64 characters, letters/digits/dot/"
                          "dash/underscore, no spaces")
    # "." and ".." match the regex (dots are allowed inside a name) but read as
    # path components: the store never leaves wallets/, yet the name confuses
    # listings and backups.
    if not any(ch.isalnum() for ch in name):
        raise WalletError("wallet name: at least one letter or digit")
    return name


def check_password(password: str) -> str:
    """A password being SET must be long enough; opening does not check length."""
    password = str(password or "")
    if len(password) < MIN_PASSWORD:
        raise WalletError(f"wallet password is shorter than {MIN_PASSWORD} "
                          f"characters")
    return password


def wallets_dir(root: str) -> str:
    """Where wallet files live next to the results root."""
    return os.path.join(root, "wallets")


def wallet_path(root: str, name: str) -> str:
    """Path of one wallet file (no traversal: the name is checked)."""
    return os.path.join(wallets_dir(root), f"{check_name(name)}.wallet.json")


# ---------------------------------------------------------------- crypto glue
def _kek(password: str, salt: bytes, params: dict) -> bytes:
    return Argon2id(salt=salt, length=KEY_BYTES,
                    iterations=int(params["t"]), lanes=int(params["p"]),
                    memory_cost=int(params["m"])).derive(
        str(password).encode("utf-8"))


def _seal(key: bytes, aad: bytes, plaintext: bytes) -> dict:
    nonce = os.urandom(NONCE_BYTES)
    blob = ChaCha20Poly1305(key).encrypt(nonce, plaintext, aad)
    return {"nonce": nonce.hex(), "blob": blob.hex()}


def _open_seal(key: bytes, aad: bytes, box: dict) -> bytes:
    try:
        nonce = bytes.fromhex(str(box.get("nonce") or ""))
        blob = bytes.fromhex(str(box.get("blob") or ""))
        if len(nonce) != NONCE_BYTES:
            raise ValueError("bad nonce")
        return ChaCha20Poly1305(key).decrypt(nonce, blob, aad)
    except WalletError:
        raise
    except Exception as e:  # noqa: BLE001
        raise WalletError(f"wrong password or a corrupted wallet file "
                          f"({type(e).__name__})")


def _mkey_aad() -> bytes:
    return b"cp2k-wallet|mkey|v2"


def _seed_aad(address: str) -> bytes:
    return b"cp2k-wallet|seed|v2|" + str(address).encode("ascii")


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---------------------------------------------------------------- the document
def create_document(name: str, password: str, *,
                    enforce_policy: bool = True,
                    master_seed: bytes | None = None) -> tuple[dict, bytes]:
    """A new wallet document and its master key (both are not yet on disk).

    `enforce_policy=False` is only for importing an EXISTING wallet: its
    password was set before the policy, and refusing it would lose the keys.
    `master_seed` (32 bytes) restores a wallet from a recovery phrase; None
    makes a fresh random seed.
    """
    name = check_name(name)
    if enforce_policy:
        check_password(password)
    seed = (secrets.token_bytes(32) if master_seed is None
            else bytes(master_seed))
    if len(seed) != 32:
        raise WalletError("master seed must be 32 bytes")
    salt = os.urandom(ARGON2_SALT_BYTES)
    params = {"algo": "argon2id", "m": ARGON2_MEMORY_KIB,
              "t": ARGON2_ITERATIONS, "p": ARGON2_LANES, "salt": salt.hex()}
    mkey = secrets.token_bytes(KEY_BYTES)
    doc = {
        "format": FORMAT,
        "version": VERSION,
        "name": name,
        "created_at": _now(),
        "kdf": params,
        "mkey": _seal(_kek(password, salt, params), _mkey_aad(), mkey),
        "hd": {"next_index": 0,
               "seed": _seal(mkey, b"cp2k-wallet|hd|v2", seed)},
        "keys": [],
    }
    return doc, mkey


def unlock_document(doc: dict, password: str) -> bytes:
    """The master key of an opened file; a wrong password fails on the AEAD tag."""
    if str(doc.get("format")) != FORMAT:
        raise WalletError("not a wallet file")
    if int(doc.get("version") or 0) != VERSION:
        raise WalletError(f"wallet file version {doc.get('version')!r} is not "
                          f"supported by this build")
    salt = bytes.fromhex(str((doc.get("kdf") or {}).get("salt") or ""))
    key = _kek(password, salt, doc["kdf"])
    mkey = _open_seal(key, _mkey_aad(), doc.get("mkey") or {})
    if len(mkey) != KEY_BYTES:
        raise WalletError("wallet file is corrupted (bad master key)")
    return mkey


def hd_seed(doc: dict, mkey: bytes) -> bytes:
    """The master seed of the HD chain (32 bytes)."""
    box = (doc.get("hd") or {}).get("seed") or {}
    seed = _open_seal(mkey, b"cp2k-wallet|hd|v2", box)
    if len(seed) != 32:
        raise WalletError("wallet file: HD seed is corrupted")
    return seed


def seal_seed(address: str, seed: bytes) -> None:
    """The AAD of a seed is its address (checked on read)."""
    if len(seed) != 32:
        raise WalletError("a key seed must be 32 bytes")
    if not address:
        raise WalletError("a key seed needs its address")


def add_explicit_key(doc: dict, mkey: bytes, *, address: str, public_key: str,
                     seed: bytes, pq_public_key: str | None = None,
                     created_at: str | None = None) -> dict:
    """Store a seed that does not come from the HD chain (migration/import)."""
    seal_seed(address, seed)
    entry = {"address": str(address), "public_key": str(public_key),
             "pq_public_key": str(pq_public_key or ""),
             "created_at": created_at or _now(),
             "seed": _seal(mkey, _seed_aad(address), seed)}
    keys = doc.setdefault("keys", [])
    if any(k.get("address") == entry["address"] for k in keys):
        raise WalletError(f"address {address} is already in the wallet")
    keys.append(entry)
    return entry


def explicit_seed(doc: dict, mkey: bytes, address: str) -> bytes | None:
    """The seed stored for this address, or None when the HD chain owns it."""
    for entry in doc.get("keys") or []:
        if str(entry.get("address")) == str(address):
            return _open_seal(mkey, _seed_aad(address), entry.get("seed") or {})
    return None


def explicit_keys(doc: dict) -> list[dict]:
    """Public part of the explicit keys (no seeds)."""
    return [{"address": k["address"], "public_key": k.get("public_key", ""),
             "pq_public_key": k.get("pq_public_key", ""),
             "created_at": k.get("created_at", ""), "hd_index": None}
            for k in doc.get("keys") or []]


def rewrap_password(doc: dict, mkey: bytes, new_password: str) -> bytes:
    """Seal the SAME master key under a new password; returns the same mkey."""
    check_password(new_password)
    salt = os.urandom(ARGON2_SALT_BYTES)
    params = {"algo": "argon2id", "m": ARGON2_MEMORY_KIB,
              "t": ARGON2_ITERATIONS, "p": ARGON2_LANES, "salt": salt.hex()}
    doc["kdf"] = params
    doc["mkey"] = _seal(_kek(new_password, salt, params), _mkey_aad(), mkey)
    return mkey


# ---------------------------------------------------------------- disk
def load(path: str) -> dict:
    """Read a wallet file (JSON, no decryption)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
    except FileNotFoundError:
        raise WalletError(f"wallet file not found: {path}")
    except (OSError, ValueError) as e:
        raise WalletError(f"wallet file cannot be read: {e}")
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise WalletError(f"{path} is not a wallet file")
    return doc


def save(path: str, doc: dict) -> None:
    """Atomic write with a .bak of the previous file; the file is 0600."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    data = json.dumps(doc, ensure_ascii=False, indent=2)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise
    if os.path.exists(path):
        with contextlib.suppress(OSError):
            durable.atomic_replace(path, path + ".bak")
    durable.atomic_replace(tmp, path)


def create_file(root: str, name: str, password: str) -> str:
    """Create the wallet file; the caller writes the returned document."""
    path = wallet_path(root, name)
    if os.path.exists(path):
        raise WalletError(f"wallet '{check_name(name)}' already exists")
    doc, _mkey = create_document(name, password)
    save(path, doc)
    return path


def list_files(root: str) -> list[dict]:
    """Names and creation times of the wallet files in the directory."""
    folder = wallets_dir(root)
    out: list[dict] = []
    if not os.path.isdir(folder):
        return out
    for entry in sorted(os.listdir(folder)):
        if not entry.endswith(".wallet.json"):
            continue
        path = os.path.join(folder, entry)
        try:
            doc = load(path)
        except WalletError:
            doc = None          # a broken file is not a wallet (it stays on disk)
        if doc is None:
            continue
        hd_count = int((doc.get("hd") or {}).get("next_index") or 0)
        out.append({"name": str(doc.get("name") or entry), "path": path,
                    "created_at": str(doc.get("created_at") or ""),
                    "keys": hd_count + len(explicit_keys(doc))})
    return out


def rename_file(root: str, old: str, new: str) -> None:
    """Rename the file and the document; no password needed (name is not AAD)."""
    old_path = wallet_path(root, old)
    new_path = wallet_path(root, new)
    if not os.path.exists(old_path):
        raise WalletError(f"wallet '{old}' does not exist")
    if os.path.exists(new_path):
        raise WalletError(f"wallet '{check_name(new)}' already exists")
    doc = load(old_path)
    doc["name"] = check_name(new)
    save(old_path, doc)
    durable.atomic_replace(old_path, new_path)
    with contextlib.suppress(OSError):
        os.remove(old_path + ".bak")
