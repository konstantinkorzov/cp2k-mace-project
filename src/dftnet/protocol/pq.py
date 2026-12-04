"""ML-DSA-65 (FIPS 204): the second, post-quantum signature of a transaction.

Ed25519 stays: a quantum computer that breaks it must still forge ML-DSA, and
a broken ML-DSA does not help against Ed25519 (different assumptions, both are
checked - "hybrid, and"). The keys are derived deterministically from a 32-byte
seed, so a wallet keeps only its one master seed and gets both keys back.

Sizes (FIPS 204, ML-DSA-65): public key 1952 bytes, signature 3309 bytes. They
are what makes a per-input PQ signature expensive; the transaction carries one
signature per distinct key commitment instead (see `pq_problems`).
"""

import hashlib
import hmac

from cryptography.hazmat.primitives.asymmetric import mldsa

NAME = "ml-dsa-65"
PUBLIC_BYTES = 1952
SIGNATURE_BYTES = 3309
SEED_BYTES = 32

# The commitment that an address or a policy carries: hash of the PUBLIC key.
COMMIT_PREFIX = b"cp2k-pq-v1|"


def private_from_seed(seed: bytes):
    """The ML-DSA-65 private key of a 32-byte seed (deterministic)."""
    if len(seed) != SEED_BYTES:
        raise ValueError("pq seed must be 32 bytes")
    return mldsa.MLDSA65PrivateKey.from_seed_bytes(seed)


def public_from_seed(seed: bytes) -> bytes:
    """The 1952-byte public key of a 32-byte seed."""
    return private_from_seed(seed).public_key().public_bytes_raw()


def sign(seed: bytes, message: bytes) -> bytes:
    """A 3309-byte signature over the message (here: the txid bytes)."""
    return private_from_seed(seed).sign(message)


def verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """True only for a valid signature of exactly this key and message."""
    if len(public_key) != PUBLIC_BYTES or len(signature) != SIGNATURE_BYTES:
        return False
    try:
        mldsa.MLDSA65PublicKey.from_public_bytes(public_key).verify(
            signature, message)
        return True
    except Exception:  # noqa: BLE001 - InvalidSignature and friends
        return False


def seed_from_ed25519(ed_seed: bytes) -> bytes:
    """The PQ seed that belongs to an Ed25519 seed (one wallet seed, two keys)."""
    if len(ed_seed) != 32:
        raise ValueError("ed25519 seed must be 32 bytes")
    return hmac.new(ed_seed, b"cp2k-pq-v1", hashlib.sha256).digest()


def commitment(public_key: bytes) -> bytes:
    """32-byte commitment to a PQ public key (address v2 and policy field)."""
    return hashlib.sha256(COMMIT_PREFIX + public_key).digest()
