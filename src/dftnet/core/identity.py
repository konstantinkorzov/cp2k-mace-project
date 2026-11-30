#!/usr/bin/env python3
"""
Worker identity on Ed25519 (a utility; inside the worker itself keys are kept
by wallet_store in the shared results/keys.db).

The private key is 32 random bytes (seed), the public key is Ed25519, and
pubkey_hash is a bech32 address (dft1...): sha256("cp2k-addr-v1|" + key) plus
a checksum.
"""

import secrets

from ..protocol import crypto


def make_identity(name: str) -> dict:
    """A fresh key pair for a name (does not write to the DB - utility/tests)."""
    if not name:
        raise ValueError("worker name must not be empty")
    seed = secrets.token_bytes(32)
    public = crypto.public_key_from_seed(seed)
    return {
        "name": name,
        "private_key": seed.hex(),
        "public_key": public.hex(),
        "pubkey_hash": crypto.address_from_public(public),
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
