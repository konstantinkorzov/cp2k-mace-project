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
    """(seed, public_key hex, bech32 address) of one HD address."""
    seed = derive_seed(master_seed, index)
    public = crypto.public_key_from_seed(seed)
    return {"seed": seed, "public_key": public.hex(),
            "address": crypto.address_from_public(public), "index": int(index)}
