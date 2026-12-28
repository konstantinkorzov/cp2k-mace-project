#!/usr/bin/env python3
"""
Transport encryption between nodes: master <-> worker, master <-> master.

We do not use HTTPS (certificates, CAs, renewal - extra hassle), and we do not
write our own TLS. Instead there is an application layer on top of plain HTTP:

  keys         X25519 (static exchange), from the node identity seed
               (transport/identity.py) - never from a wallet;
  agreement    X25519(own private, peer key) -> HKDF-SHA256 -> session key;
  cipher       AES-256-GCM (authenticated encryption, nonce per message);
  binding      AAD = version | from | to | method | path | time;
  protection   timestamp +/-120 s plus a nonce cache (a replay is rejected).

What is encrypted: control messages (registration/sessions, tasks, result
submission, height sync/announcements). Large binary data (blocks, state files)
travel in the clear: it is not secret and already has integrity
(`block_id`/`tx_root` and `state_sha256`). The worker session is sent as a
one-time ticket when uploading a .wfn, so it never appears in a URL.

Trust in a master key is TOFU: on first contact the key is remembered (as in
SSH), and a later change is refused until the operator re-pins it explicitly.
"""

import base64
import hashlib
import json
import os
import re
import threading
import time
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ..protocol import crypto

SECURE_VERSION = 1
AAD_PREFIX = b"cp2k-secure-v1"
HELLO_SIGN_PREFIX = b"cp2k-secure-hello-v1"
CLOCK_SKEW_SEC = 120
REPLAY_TTL_SEC = 300
PUB_RE = re.compile(r"^[0-9a-f]{64}$")


# --------------------------------------------------------------- keys
def transport_keypair(seed: bytes) -> tuple[bytes, bytes]:
    """(private, public) X25519 from the node identity seed (32 bytes)."""
    if len(seed) != 32:
        raise ValueError("seed must be 32 bytes")
    raw = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
               info=b"cp2k-transport-x25519-v1").derive(seed)
    priv = X25519PrivateKey.from_private_bytes(raw)
    pub = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw)
    return raw, pub


def transport_public(seed: bytes) -> bytes:
    return transport_keypair(seed)[1]


def node_ed_seed(seed: bytes) -> bytes:
    """Ed25519 seed of the node: domain-separated from its X25519 key."""
    if len(seed) != 32:
        raise ValueError("seed must be 32 bytes")
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                info=b"cp2k-node-ed25519-v1").derive(seed)


def _priv_obj(raw: bytes) -> X25519PrivateKey:
    return X25519PrivateKey.from_private_bytes(raw)


def derive_key(priv: bytes, peer_pub: bytes,
               from_pub: bytes, to_pub: bytes) -> bytes:
    """Shared session key bound to the pair of participants."""
    if not PUB_RE.match(peer_pub.hex()):
        raise ValueError("bad peer public key")
    ss = _priv_obj(priv).exchange(X25519PublicKey.from_public_bytes(peer_pub))
    # the order of participants must not matter: the salt is symmetric (sorted)
    pair = sorted([from_pub.hex(), to_pub.hex()])
    salt = hashlib.sha256((pair[0] + pair[1]).encode("ascii")).digest()
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt,
                info=b"cp2k-secure-session-v1").derive(ss)


def normalize_client_keys(entries) -> list[str]:
    """Normalise a list (or comma/space text) of X25519 client public keys.

    The panel/exchanger publishes its static X25519 public key; the operator
    puts it into config.json -> secure_clients. Only 64-hex keys are kept.
    """
    if entries is None:
        return []
    if isinstance(entries, str):
        raw = entries.replace(",", " ").replace(";", " ").replace("\n", " ").split()
    elif isinstance(entries, (list, tuple, set)):
        raw = list(entries)
    else:
        raw = [entries]
    out: list[str] = []
    for item in raw:
        key = str(item or "").strip().lower()
        if PUB_RE.match(key) and key not in out:
            out.append(key)
    return out


def node_key_info(seed: bytes) -> dict:
    """Public node keys + fingerprints for /admin/node-keys and master-cli."""
    _priv, pub = transport_keypair(seed)
    ed_pub = crypto.public_key_from_seed(node_ed_seed(seed))
    xh = pub.hex()
    eh = ed_pub.hex()
    return {
        "x25519": xh,
        "ed25519": eh,
        "x25519_fingerprint": "x25519:" + xh,
        "ed25519_fingerprint": "ed25519:" + eh,
    }


def hello_message(pub: bytes) -> bytes:
    return HELLO_SIGN_PREFIX + b"|" + pub.hex().encode("ascii")


def hello_payload(seed: bytes) -> dict:
    """Public node package: X25519 key plus an Ed25519 signature over it.

    Both keys come from the node identity seed, not from a wallet: /secure/hello
    says nothing about which wallet the node runs with.
    """
    _priv, pub = transport_keypair(seed)
    ed_seed = node_ed_seed(seed)
    ed_pub = crypto.public_key_from_seed(ed_seed)
    sig = crypto.sign(ed_seed, hello_message(pub))
    return {"v": SECURE_VERSION, "x": pub.hex(),
            "ed": ed_pub.hex(), "sig": sig.hex()}


def verify_hello(payload: dict) -> str | None:
    """Verify the self-signature of hello. Return None or the refusal reason."""
    try:
        pub = bytes.fromhex(str(payload.get("x") or ""))
        ed_pub = bytes.fromhex(str(payload.get("ed") or ""))
        sig = bytes.fromhex(str(payload.get("sig") or ""))
    except ValueError:
        return "hello: not hex"
    if len(pub) != 32 or len(ed_pub) != 32 or len(sig) != 64:
        return "hello: bad length"
    if not crypto.verify(ed_pub, hello_message(pub), sig):
        return "hello: bad signature"
    return None


# --------------------------------------------------------------- envelope
def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text) -> bytes:
    return base64.b64decode(str(text or ""), validate=True)


def aad_bytes(from_hex: str, to_hex: str, method: str, path: str, ts: int) -> bytes:
    return (AAD_PREFIX + b"|" + from_hex.encode("ascii") + b"|"
            + to_hex.encode("ascii") + b"|" + method.upper().encode("ascii")
            + b"|" + path.encode("utf-8") + b"|" + str(int(ts)).encode("ascii"))


def seal(key: bytes, plaintext: bytes, aad: bytes) -> dict:
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, plaintext, aad)
    return {"n": _b64(nonce), "c": _b64(ct)}


def open_sealed(key: bytes, sealed: dict, aad: bytes) -> bytes:
    nonce = _unb64(sealed.get("n"))
    ct = _unb64(sealed.get("c"))
    if len(nonce) != 12 or not ct:
        raise ValueError("envelope: bad length")
    try:
        return AESGCM(key).decrypt(nonce, ct, aad)
    except InvalidTag:
        # A flipped bit, a foreign key or a swapped nonce: one answer, not a 500.
        # Callers turn ValueError into 400/403; InvalidTag used to escape them.
        raise ValueError("envelope: does not open") from None


def seal_request(seed: bytes, peer_pub: bytes, method: str, path: str,
                 query: dict | None = None, body: bytes | None = None,
                 ts: int | None = None) -> dict:
    """
    Request envelope: everything (method, path, query, body) inside the cipher.

    On the wire the envelope always travels as a POST to the same path, so the
    AAD is bound to "POST" and the path - both known to the parties before
    decryption.
    """
    _priv, own_pub = transport_keypair(seed)
    ts = int(ts if ts is not None else time.time())
    key = derive_key(_priv, peer_pub, own_pub, peer_pub)
    meta = {"m": method.upper(), "p": path,
            "q": {str(k): str(v) for k, v in (query or {}).items()},
            # The body is arbitrary bytes (a block+state zip on /chain/push).
            # surrogateescape makes non-UTF-8 bytes into lone surrogates; they
            # survive JSON only with ensure_ascii=True (\udcXX escapes). With
            # ensure_ascii=False the .encode("utf-8") below failed with
            # "surrogates not allowed", so push never sent a zip.
            "b": (body or b"").decode("utf-8", "surrogateescape")}
    sealed = seal(key, json.dumps(meta, ensure_ascii=True).encode("utf-8"),
                  aad_bytes(own_pub.hex(), peer_pub.hex(), "POST", path, ts))
    return {"v": SECURE_VERSION, "from": own_pub.hex(), "ts": ts, **sealed}


# envelope nonce - 12 random bytes in base64: exactly 16 characters without
# '='. Previously ANY value of the "n" field (up to a megabyte string) went
# into the cache, and the record lived until the dict exceeded 100k (audit 10,
# H4).
NONCE_RE = re.compile(r"^[A-Za-z0-9+/]{16}$")
REPLAY_GUARD_MAX = 50_000
# Share of the cache a sender the node does not know may occupy. Strangers
# (arbitrary X25519 keys that pass AES-GCM) cannot push known senders out and
# cannot fill the whole cache (audit 2026-12-19, A-11).
UNKNOWN_SENDER_SHARE = 0.5


class ReplayGuard:
    """Cache of (from, nonce) for REPLAY_TTL_SEC: a replayed envelope fails.

    A hard entry cap: without it a stream of unique nonces (up to a 12 MB
    envelope) grew the process to OOM, while the O(n) sweep on every envelope
    turned into CPU amplification.

    `check` records an entry, so it must be called only for envelopes that
    already authenticated (`open_request` does the decryption first): otherwise
    garbage evicts real entries and a replay becomes possible again.

    The capacity is split between known and unknown senders (audit 2026-12-19,
    A-11). `known_provider(from_hex)` says whether the key is one the node
    already knows (a pinned peer, a registered worker). Unknown keys share at
    most `unknown_share` of `max_entries`; when that share is full their OLDEST
    entries are retired, so a flood of arbitrary keys neither fills the whole
    cache nor evicts a known sender's live nonce. A known sender is always
    admitted: a slot is first reclaimed from a stranger entry, and only a cache
    made entirely of known senders retires the oldest entry of its largest
    bucket. An unknown sender arriving to a cache full of known senders is
    refused ("replay cache is full") instead of pushing a known nonce out
    (F-3). With no provider every sender counts as known (tests and embedded
    use keep the plain per-sender cap).
    """

    def __init__(self, ttl: int = REPLAY_TTL_SEC,
                 max_entries: int = REPLAY_GUARD_MAX,
                 max_per_sender: int | None = None,
                 known_provider: Any = None,
                 unknown_share: float = UNKNOWN_SENDER_SHARE):
        self.ttl = ttl
        self.max_entries = max(1, int(max_entries))
        if max_per_sender is None:
            max_per_sender = max(1, min(5000, self.max_entries // 10))
        self.max_per_sender = max(1, int(max_per_sender))
        self.known_provider = known_provider
        self.unknown_max = max(1, int(self.max_entries * float(unknown_share)))
        self._seen: dict[tuple[str, str], float] = {}
        self._sender_seen: dict[str, dict[str, float]] = {}
        self._sender_known: dict[str, bool] = {}
        self._unknown_seen: dict[tuple[str, str], float] = {}
        self._lock: Any = None  # lazy threading.Lock

    def _drop(self, key: tuple[str, str]) -> None:
        """Forget one nonce in every index (called under the lock)."""
        self._seen.pop(key, None)
        self._unknown_seen.pop(key, None)
        bucket = self._sender_seen.get(key[0])
        if bucket is not None:
            bucket.pop(key[1], None)
            if not bucket:
                self._sender_seen.pop(key[0], None)
                self._sender_known.pop(key[0], None)

    def _reclaim_unknown(self) -> bool:
        """Retire the oldest stranger entry; False when there is none."""
        victim = next(iter(self._unknown_seen), None)
        if victim is None:
            return False
        self._drop(victim)
        return True

    def _evict_largest_known(self) -> bool:
        """Retire the oldest nonce of the largest known bucket."""
        victim: tuple[str, str] | None = None
        size = 0
        for sender, bucket in self._sender_seen.items():
            if not self._sender_known.get(sender, True) or not bucket:
                continue
            if len(bucket) > size:
                size = len(bucket)
                victim = (sender, next(iter(bucket)))
        if victim is None:
            return False
        self._drop(victim)
        return True

    def _is_known(self, from_hex: str, known: bool | None) -> bool:
        if known is not None:
            return bool(known)
        provider = self.known_provider
        if provider is None:
            return True
        try:
            return bool(provider(from_hex))
        except Exception:  # noqa: BLE001 - an unknown sender, not a crash
            return False

    def check(self, from_hex: str, nonce_b64: str, ts: int,
              known: bool | None = None) -> str | None:
        """Record a nonce; None - accepted, otherwise the refusal reason."""
        import threading
        if not NONCE_RE.match(str(nonce_b64)):
            return "envelope: bad nonce"
        if self._lock is None:
            self._lock = threading.Lock()
        known_now = self._is_known(from_hex, known)
        now = time.time()
        key = (from_hex, nonce_b64)
        with self._lock:
            # insertion order = time order: expired entries are always first
            while self._seen:
                old_key = next(iter(self._seen))
                if now - self._seen[old_key] > self.ttl:
                    self._drop(old_key)
                else:
                    break
            # Replay is checked before any capacity decision.
            if key in self._seen:
                return "envelope: replay"
            if known_now:
                bucket = self._sender_seen.get(from_hex) or {}
                if len(bucket) >= self.max_per_sender:
                    self._drop((from_hex, next(iter(bucket))))
                if len(self._seen) >= self.max_entries:
                    if not (self._reclaim_unknown()
                            or self._evict_largest_known()):
                        return "envelope: replay cache is full"
            else:
                if len(self._unknown_seen) >= self.unknown_max:
                    self._reclaim_unknown()
                if len(self._seen) >= self.max_entries:
                    # A cache made only of known senders is never pushed out
                    # by a stranger (F-3).
                    if not self._reclaim_unknown():
                        return "envelope: replay cache is full"
                bucket = self._sender_seen.get(from_hex) or {}
                if len(bucket) >= self.max_per_sender:
                    self._drop((from_hex, next(iter(bucket))))
            bucket = self._sender_seen.setdefault(from_hex, {})
            self._sender_known[from_hex] = known_now
            self._seen[key] = now
            bucket[nonce_b64] = now
            if not known_now:
                self._unknown_seen[key] = now
        return None

def open_request(priv: bytes, own_pub: bytes, env: dict, path: str,
                 guard: ReplayGuard | None = None):
    """
    Decrypt an envelope. Return (from_hex, method, path, query, body).
    Raise ValueError with a reason - the caller answers 400/403.
    """
    from_hex = str(env.get("from") or "").lower()
    if not PUB_RE.match(from_hex):
        raise ValueError("envelope: no sender key")
    try:
        ts = int(env.get("ts"))
    except (TypeError, ValueError):
        raise ValueError("envelope: no timestamp")
    if abs(time.time() - ts) > CLOCK_SKEW_SEC:
        raise ValueError("envelope: timestamp outside the tolerance")
    # The nonce is the identifier the replay cache keys on: its form is checked
    # before anything is spent on the envelope (and before the cache sees it).
    if not NONCE_RE.match(str(env.get("n") or "")):
        raise ValueError("envelope: bad nonce")
    peer_pub = bytes.fromhex(from_hex)
    key = derive_key(priv, peer_pub, peer_pub, own_pub)
    raw = open_sealed(key, env, aad_bytes(from_hex, own_pub.hex(), "POST", path, ts))
    # The replay cache is filled AFTER the envelope is authenticated, not before.
    # `n` is the AES-GCM nonce and the tag covers it, so an envelope that opens
    # is the only one that may claim a slot: a stranger could otherwise walk in
    # with garbage envelopes, force the LRU to drop real entries and then replay
    # a captured request - the signature would still verify (audit repro
    # audit_replay_dft.py: 60k unauthenticated entries in 0.16 s evicted the
    # legitimate one).
    if guard is not None:
        why = guard.check(from_hex, str(env.get("n") or ""), ts)
        if why:
            raise ValueError(why)
    meta = json.loads(raw.decode("utf-8"))
    return (from_hex, str(meta.get("m") or "GET"), str(meta.get("p") or "/"),
            dict(meta.get("q") or {}), str(meta.get("b") or "").encode(
                "utf-8", "surrogateescape"))


# --------------------------------------------------------------- trust (TOFU)
class TrustStore:
    """Remembered node keys: like known_hosts in SSH.

    The file belongs to the operator: a running node (a worker, a master's peer
    client) reloads it when it changes on disk, so a re-pin made by the CLI or
    the panel takes effect without a restart.
    """

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._cache: dict[str, str] = {}
        self._sig: tuple[int, int, int] | None = None
        self._reload()

    def _signature(self) -> tuple[int, int, int] | None:
        """The file's (mtime_ns, size, inode), or None when it does not exist."""
        try:
            st = os.stat(self.path)
            return (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            return None

    def _reload(self) -> None:
        """Re-read the file when it changed on disk (called under the lock)."""
        sig = self._signature()
        if sig == self._sig:
            return
        self._sig = sig
        if sig is None:
            self._cache = {}
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self._cache = {str(k): str(v) for k, v in data.items()}
        except Exception:
            self._cache = {}

    def entries(self) -> dict[str, str]:
        """A copy of every remembered host -> key (reloads the file first)."""
        with self._lock:
            self._reload()
            return dict(self._cache)

    def get(self, host: str) -> str | None:
        """The pinned key of the host, or None (reloads the file first)."""
        with self._lock:
            self._reload()
            return self._cache.get(host)

    def _save(self) -> None:
        """Write the book atomically (a crash must not truncate the pins)."""
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._cache, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
            self._sig = self._signature()
        except Exception:
            pass

    def pin(self, host: str, pub_hex: str, allow_change: bool = False) -> str | None:
        """None - ok; otherwise the refusal reason (the key changed)."""
        with self._lock:
            self._reload()
            old = self._cache.get(host)
            if old and old != pub_hex and not allow_change:
                return (f"key of {host} changed: was {old[:12]}..., "
                        f"now {pub_hex[:12]}...; if this is expected, re-pin "
                        f"it (master: peers rekey; worker: trust rekey) or "
                        f"remove the line from {self.path}")
            if old != pub_hex:
                self._cache[host] = pub_hex
                self._save()
            return None

    def rekey(self, host: str, pub_hex: str) -> None:
        """Replace one pin with a confirmed new key (atomic, reload-safe)."""
        with self._lock:
            self._reload()
            self._cache[host] = pub_hex
            self._save()

    def forget(self, host: str) -> bool:
        """Drop one remembered key (a deliberate re-pin). True if it existed."""
        with self._lock:
            self._reload()
            if host not in self._cache:
                return False
            del self._cache[host]
            self._save()
            return True
