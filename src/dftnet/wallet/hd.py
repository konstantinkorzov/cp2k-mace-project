"""HD addresses: one master seed, many addresses (a simplified BIP32).

The wallet keeps ONE 32-byte master seed sealed in the file; address `i` is
`Ed25519_seed_i = HMAC-SHA256(master, "cp2k-hd-v1" || i)` and its public key
gives the address. Nothing per address is stored, so a backup is one seed and
the index counter, and two payments to different addresses are not linked by
the wallet.

This is not BIP32: there is no chain code, no xpub export and no hardened
derivation levels - the wallet never shares a public derivation. It is a
deterministic, one-way sequence, which is all the wallet needs.
"""

import hashlib
import hmac

from ..protocol import crypto
from ..protocol import pq as pq_sig

PREFIX = b"cp2k-hd-v1"


def derive_seed(master_seed: bytes, index: int) -> bytes:
    """The Ed25519 seed of address `index` (0-based)."""
    if len(master_seed) != 32:
        raise ValueError("master seed must be 32 bytes")
    if int(index) < 0 or int(index) > 2 ** 31 - 1:
        raise ValueError("hd index out of range")
    message = PREFIX + int(index).to_bytes(4, "big")
    return hmac.new(master_seed, message, hashlib.sha256).digest()


def derive_key(master_seed: bytes, index: int) -> dict:
    """(seed, public_key hex, hybrid address) of one HD address."""
    seed = derive_seed(master_seed, index)
    public = crypto.public_key_from_seed(seed)
    pq_public = pq_sig.public_from_seed(pq_sig.seed_from_ed25519(seed))
    return {"seed": seed, "public_key": public.hex(),
            "address": crypto.address_v2_from_keys(public, pq_public),
            "index": int(index)}


def policy_seed(master_seed: bytes, label: bytes) -> bytes:
    """The PQ seed of a POLICY this wallet coordinates (m-of-n, option "a").

    It is not derived from a participant's key: the policy gets its own PQ key,
    deterministic from the wallet's master seed and the policy label (the
    canonical policy without `pq_sha256`). Only this wallet can sign the PQ
    half, which is what "independent of the participants" means here.
    """
    if len(master_seed) != 32:
        raise ValueError("master seed must be 32 bytes")
    return hmac.new(master_seed, b"cp2k-policy-pq-v1|" + bytes(label),
                    hashlib.sha256).digest()
