#!/usr/bin/env python3
"""
Worker identity: Ed25519 + ML-DSA-65 (a utility; inside the worker itself keys
are kept by wallet_store).

The private key is 32 random bytes (seed); the PQ seed is derived from it, so
pubkey_hash is a payable hybrid address (dft1..., 33-byte payload).
"""

import secrets

from ..protocol import crypto
from ..protocol import pq as pq_sig


def make_identity(name: str) -> dict:
    """A fresh key pair for a name (does not write to the DB - utility/tests)."""
    if not name:
        raise ValueError("worker name must not be empty")
    seed = secrets.token_bytes(32)
    public = crypto.public_key_from_seed(seed)
    pq_seed = pq_sig.seed_from_ed25519(seed)
    pq_public = pq_sig.public_from_seed(pq_seed)
    return {
        "name": name,
        "private_key": seed.hex(),
        "public_key": public.hex(),
        "pq_private_key": pq_seed.hex(),
        "pq_public_key": pq_public.hex(),
        "pubkey_hash": crypto.address_v2_from_keys(public, pq_public),
    }


def new_worker_name() -> str:
    return f"worker_{secrets.token_hex(4)}"


if __name__ == "__main__":
    import argparse
    import json

    ap = argparse.ArgumentParser(description="Generate a worker identity (Ed25519)")
    ap.add_argument("--name", default=None, help="worker name (random by default)")
    args = ap.parse_args()

    ident = make_identity(args.name or new_worker_name())
    print(json.dumps(ident, ensure_ascii=False, indent=2))
