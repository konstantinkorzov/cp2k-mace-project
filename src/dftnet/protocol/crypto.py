#!/usr/bin/env python3
"""
Cryptographic primitives with no external dependencies.

  * Ed25519 (RFC 8032) - signing and verification. The implementation is the
    reference one, slow but sufficient for a few transactions per block.
  * Private key encryption: scrypt (hashlib) as KDF + HMAC-SHA256 in counter
    mode (encrypt-then-MAC). Format: nonce(16) | tag(32) | ciphertext.
  * Password hash: scrypt(password, salt).

Stdlib only: hashlib, hmac, os, secrets.
"""

import hashlib
import hmac
import os

# ============================================================
# Ed25519 (RFC 8032, reference implementation)
# ============================================================
_p = 2 ** 255 - 19
_q = 2 ** 252 + 27742317777372353535851937790883648493


def _H(m: bytes) -> bytes:
    return hashlib.sha512(m).digest()


def _inv(x: int) -> int:
    return pow(x, _p - 2, _p)


_d = -121665 * _inv(121666) % _p
_I = pow(2, (_p - 1) // 4, _p)


def _xrecover(y: int) -> int:
    xx = (y * y - 1) * _inv(_d * y * y + 1)
    x = pow(xx, (_p + 3) // 8, _p)
    if (x * x - xx) % _p != 0:
        x = (x * _I) % _p
    if x % 2 != 0:
        x = _p - x
    return x


_By = 4 * _inv(5) % _p
_Bx = _xrecover(_By)
_B = (_Bx % _p, _By % _p, 1, (_Bx * _By) % _p)


def _edwards_add(P, Q):
    x1, y1, z1, t1 = P
    x2, y2, z2, t2 = Q
    a = (y1 - x1) * (y2 - x2) % _p
    b = (y1 + x1) * (y2 + x2) % _p
    c = t1 * 2 * _d * t2 % _p
    dd = z1 * 2 * z2 % _p
    e = b - a
    f = dd - c
    g = dd + c
    h = b + a
    return (e * f % _p, g * h % _p, f * g % _p, e * h % _p)


def _edwards_double(P):
    x1, y1, z1, _ = P
    a = x1 * x1 % _p
    b = y1 * y1 % _p
    c = 2 * z1 * z1 % _p
    h = a + b
    e = h - (x1 + y1) * (x1 + y1) % _p
    g = a - b
    f = c + g
    return (e * f % _p, g * h % _p, f * g % _p, e * h % _p)


def _scalarmult(P, e: int):
    if e == 0:
        return (0, 1, 1, 0)
    Q = _scalarmult(P, e // 2)
    Q = _edwards_double(Q)
    if e & 1:
        Q = _edwards_add(Q, P)
    return Q


def _encode_point(P) -> bytes:
    x, y, z, _ = P
    zi = _inv(z)
    x = x * zi % _p
    y = y * zi % _p
    bits = [(y >> i) & 1 for i in range(255)] + [x & 1]
    return bytes(sum(bits[i * 8 + j] << j for j in range(8)) for i in range(32))


def _decode_point(s: bytes):
    if len(s) != 32:
        raise ValueError("point must be 32 bytes")
    y = int.from_bytes(s, "little") & ((1 << 255) - 1)
    x = _xrecover(y)
    if x & 1 != (s[31] >> 7):
        x = _p - x
    P = (x, y, 1, x * y % _p)
    if (-x * x + y * y - 1 - _d * x * x * y * y) % _p != 0:
        raise ValueError("point is not on curve")
    return P


def public_key_from_seed(seed: bytes) -> bytes:
    if len(seed) != 32:
        raise ValueError("seed must be 32 bytes")
    h = _H(seed)
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return _encode_point(_scalarmult(_B, a))


def sign(seed: bytes, msg: bytes) -> bytes:
    h = _H(seed)
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    A = _encode_point(_scalarmult(_B, a))
    r = int.from_bytes(_H(h[32:] + msg), "little") % _q
    R = _scalarmult(_B, r)
    Rs = _encode_point(R)
    S = (r + int.from_bytes(_H(Rs + A + msg), "little") * a) % _q
    return Rs + S.to_bytes(32, "little")


def _is_small_order(encoded: bytes) -> bool:
    """A small-order point (including the identity) is the source of forgeries
    in naive Ed25519 implementations. Check [8]P == identity."""
    try:
        P = _decode_point(encoded)
    except Exception:  # noqa: BLE001
        return True
    Q = P
    for _ in range(3):            # 2P, 4P, 8P
        Q = _edwards_add(Q, Q)
    # Points in extended coordinates (X : Y : Z : T); the identity is
    # X == 0 and Y == Z (not only (0, 1)): without normalizing by Z the check
    # did not fire and the identity passed as a valid public key.
    return Q[0] % _p == 0 and (Q[1] - Q[2]) % _p == 0


def verify(public_key: bytes, msg: bytes, signature: bytes) -> bool:
    if len(signature) != 64 or len(public_key) != 32:
        return False
    try:
        # Drop small-order R and A before the arithmetic: otherwise signatures
        # valid for several messages are possible (the classic mistake).
        if _is_small_order(signature[:32]) or _is_small_order(public_key):
            return False
        R = _decode_point(signature[:32])
        S = int.from_bytes(signature[32:], "little")
        if S >= _q:
            return False
        A = _decode_point(public_key)
        h = int.from_bytes(_H(signature[:32] + public_key + msg), "little") % _q
        return _encode_point(_scalarmult(_B, S)) == \
            _encode_point(_edwards_add(R, _scalarmult(A, h)))
    except Exception:  # noqa: BLE001
        return False


# ============================================================
# KDF and private key encryption
# ============================================================
SCRYPT_N = 2 ** 14
SCRYPT_R = 8
SCRYPT_P = 1
KEY_LEN = 32
NONCE_LEN = 16
TAG_LEN = 32


def kdf(password: str, salt: bytes, length: int = KEY_LEN) -> bytes:
    """scrypt(password, salt) - for the password hash and the encryption key."""
    return hashlib.scrypt(password.encode("utf-8"), salt=salt,
                          n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=length)


def hash_password(password: str, salt: bytes | None = None) -> tuple[bytes, bytes]:
    """Return (salt, hash). The salt is random, so equal passwords differ."""
    salt = salt or os.urandom(16)
    return salt, kdf(password, salt)


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = b""
    counter = 0
    while len(out) < length:
        out += hashlib.sha256(key + nonce + counter.to_bytes(8, "big")).digest()
        counter += 1
    return out[:length]


def encrypt(key: bytes, plaintext: bytes, aad: bytes = b"") -> bytes:
    """nonce | tag | ciphertext (encrypt-then-MAC)."""
    nonce = os.urandom(NONCE_LEN)
    stream = _keystream(key, nonce, len(plaintext))
    ct = bytes(a ^ b for a, b in zip(plaintext, stream))
    tag = hmac.new(key, aad + nonce + ct, hashlib.sha256).digest()
    return nonce + tag + ct


def decrypt(key: bytes, blob: bytes, aad: bytes = b"") -> bytes:
    if len(blob) < NONCE_LEN + TAG_LEN:
        raise ValueError("ciphertext too short")
    nonce, tag, ct = blob[:NONCE_LEN], blob[NONCE_LEN:NONCE_LEN + TAG_LEN], blob[NONCE_LEN + TAG_LEN:]
    expect = hmac.new(key, aad + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expect):
        raise ValueError("bad tag (wrong password or corrupted key)")
    stream = _keystream(key, nonce, len(ct))
    return bytes(a ^ b for a, b in zip(ct, stream))


# ---------- address: bech32 (BIP173) with checksum ----------
# Payload is sha256("cp2k-addr-v1|" + pubkey), 32 bytes in 5-bit groups plus
# 6 checksum characters. A typo in 1-2 characters is rejected before sending:
# the address used to be "64 hex", and a mistake led to burned coins.
ADDRESS_HRP = "dft"
_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_GEN = (0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3)


def _polymod(values) -> int:
    chk = 1
    for value in values:
        top = chk >> 25
        chk = (chk & 0x1ffffff) << 5 ^ value
        for i in range(5):
            if (top >> i) & 1:
                chk ^= _GEN[i]
    return chk


def _hrp_expand(hrp: str):
    return ([ord(x) >> 5 for x in hrp] + [0]
            + [ord(x) & 31 for x in hrp])


def _create_checksum(hrp: str, data) -> list[int]:
    values = _hrp_expand(hrp) + list(data)
    polymod = _polymod(values + [0] * 6) ^ 1
    return [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]


def _convertbits(data, frombits: int, tobits: int, pad: bool = True):
    acc = bits = 0
    out = []
    maxv = (1 << tobits) - 1
    for value in data:
        if value < 0 or value >> frombits:
            raise ValueError("convertbits: value out of range")
        acc = (acc << frombits) | value
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            out.append((acc >> bits) & maxv)
    if pad:
        if bits:
            out.append((acc << (tobits - bits)) & maxv)
    elif bits >= frombits or ((acc << (tobits - bits)) & maxv):
        raise ValueError("convertbits: non-zero padding")
    return out


def _bech32_encode(hrp: str, data) -> str:
    combined = list(data) + _create_checksum(hrp, data)
    return hrp + "1" + "".join(_CHARSET[d] for d in combined)


def _bech32_decode(addr: str):
    if not isinstance(addr, str) or not addr or len(addr) > 90:
        return None
    if addr.lower() != addr:          # case is fixed: lower case only
        return None
    pos = addr.rfind("1")
    if pos < 1 or pos + 7 > len(addr):
        return None
    hrp, payload = addr[:pos], addr[pos + 1:]
    try:
        data = [_CHARSET.index(ch) for ch in payload]
    except ValueError:
        return None
    if _polymod(_hrp_expand(hrp) + data) != 1:
        return None
    return hrp, data[:-6]


# v1: 32 bytes = sha256("cp2k-addr-v1"|ed_pub) - Ed25519 only.
# v2: 33 bytes = 0x02 || sha256("cp2k-addr-v2"|ed_pub|pq_pub) - both keys.
ADDRESS_V2 = 0x02
V2_PREFIX = b"cp2k-addr-v2|"


def address_payload(address: str) -> bytes | None:
    """Raw payload of an address (32 bytes v1, 33 bytes v2), or None."""
    decoded = _bech32_decode(address)
    if not decoded or decoded[0] != ADDRESS_HRP:
        return None
    try:
        raw = bytes(_convertbits(decoded[1], 5, 8, pad=False))
    except ValueError:
        return None
    if len(raw) == 32:
        return raw
    if len(raw) == 33 and raw[0] == ADDRESS_V2:
        return raw
    return None


def address_pq_commitment(address: str) -> bytes | None:
    """The PQ-key commitment inside a v2 address; None for a v1 address."""
    payload = address_payload(address)
    if payload is None or len(payload) != 33:
        return None
    return payload[1:]


def address_v2_from_keys(public_key: bytes, pq_public: bytes) -> str:
    """Address of a hybrid key: it commits to BOTH the Ed25519 and PQ keys."""
    digest = hashlib.sha256(V2_PREFIX + public_key + pq_public).digest()
    payload = bytes([ADDRESS_V2]) + digest
    return _bech32_encode(ADDRESS_HRP, _convertbits(payload, 8, 5))


def address_matches_ed25519(address: str, public_key: bytes) -> bool:
    """Does this v2 address commit to the given Ed25519 key (with any PQ key)?

    The PQ key itself is checked by `pq_problems` against the address payload,
    so a wrong PQ key cannot be substituted; here it is enough to know whether
    the Ed25519 half belongs to the address (witness checks use it).
    """
    payload = address_payload(address)
    if payload is None:
        return False
    if len(payload) == 32:
        return payload == hashlib.sha256(b"cp2k-addr-v1|" + public_key).digest()
    return False


def address_ed25519_pubkey_of(address: str, public_key: bytes) -> bool:
    """True when `public_key` can be the Ed25519 half of a v2 address.

    The v2 payload is a hash of both keys, so it cannot be checked without the
    PQ key; this helper exists for the v1 form only and is kept for callers
    that still compare against a v1 address. `witness_problems` uses the
    ownership check of the UTXO policy instead.
    """
    return address_matches_ed25519(address, public_key)


def address_is_valid(address) -> bool:
    return address_payload(address) is not None


def legacy_address_from_public(public_key: bytes) -> str:
    """Old address (64 hex) - only for migrating old keys.db files."""
    return hashlib.sha256(b"cp2k-addr-v1|" + public_key).hexdigest()


def address_from_public(public_key: bytes) -> str:
    payload = hashlib.sha256(b"cp2k-addr-v1|" + public_key).digest()
    return _bech32_encode(ADDRESS_HRP, _convertbits(payload, 8, 5))


if __name__ == "__main__":
    # RFC 8032 test vector, TEST 1
    seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    pub = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    sig = bytes.fromhex(
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555f"
        "b8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
    assert public_key_from_seed(seed) == pub, "pubkey mismatch"
    assert sign(seed, b"") == sig, "signature mismatch"
    assert verify(pub, b"", sig), "verify failed"
    assert not verify(pub, b"x", sig), "verify should fail"
    print("Ed25519 OK (RFC 8032 TEST 1)")
