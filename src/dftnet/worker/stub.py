#!/usr/bin/env python3
"""
Worker stub script. Registers with a signed key, takes a task and sends back a
deliberately wrong result.

It exists to test acceptance: the master must reject such a result. The stub
computes nothing and proves nothing except ownership of the key (which is all
the master requires to issue a task).
"""

import os
import sys

# Layout: this file lives in src/<role>/, while the shared modules (chain,
# consensus, cp2k_runner, crypto...) are in the src root. The entry point adds
# the root and the sibling packages so that bare imports (import chain, import
# wallet_store...) work both when running `python3 src/<role>/<file>.py` and
# when importing from another package.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "master"), os.path.join(_ROOT, "worker"),
           os.path.join(_ROOT, "wallet")):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import argparse
import secrets

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ..protocol import crypto
from ..protocol import pq as pq_sig


def register(base_url: str) -> tuple[str, str, str] | None:
    """Register with proof of key -> (worker_id, session, address)."""
    seed = secrets.token_bytes(32)
    public_key = crypto.public_key_from_seed(seed)
    pq_seed = pq_sig.seed_from_ed25519(seed)
    pq_public = pq_sig.public_from_seed(pq_seed)
    pubkey_hash = crypto.address_v2_from_keys(public_key, pq_public)

    ch = requests.get(base_url + "/register-challenge", timeout=10)
    ch.raise_for_status()
    nonce = str(ch.json()["nonce"])
    sig = crypto.sign(seed, b"cp2k-mace-register:" + bytes.fromhex(nonce)).hex()

    reg = requests.post(base_url + "/register-worker", json={
        "name": "stub",
        "pubkey_hash": pubkey_hash,
        "public_key": public_key.hex(),
        "pq_public_key": pq_public.hex(),
        "nonce": nonce,
        "signature": sig,
    }, timeout=10)
    if reg.status_code != 200:
        print(f"Registration failed: HTTP {reg.status_code} {reg.text}")
        return None
    data = reg.json()
    return data["worker_id"], data["session"], pubkey_hash


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8000, help="main.py server port")
    parser.add_argument("--server", type=str, default="127.0.0.1")
    args = parser.parse_args()

    base_url = f"http://{args.server}:{args.port}"

    reg = register(base_url)
    if not reg:
        return
    worker_id, session, pubkey_hash = reg
    print(f"Registered: {worker_id} (address {pubkey_hash[:12]}...)")

    print(f"[{worker_id}] Requesting a task...")
    try:
        response = requests.get(base_url + "/get-task",
                                params={"worker_id": worker_id, "session": session},
                                timeout=10)
        res_data = response.json()

        if res_data.get("status") == "empty":
            print(f"[{worker_id}] Queue is empty.")
            return

        task = res_data.get("task")
        struct_id = task["struct_id"]
        print(f"[{worker_id}] Got structure: {struct_id}. Simulating a failed run...")

        submit_resp = requests.post(base_url + "/submit-result", json={
            "worker_id": worker_id,
            "session": session,
            "struct_id": struct_id,
            "success": False,   # the run "failed" - the master must requeue
            "data": {"error_reason": "SCF convergence failed / bad forces"},
        }, timeout=10)
        print(f"[{worker_id}] Server response to the fake result:")
        print(submit_resp.json())

    except Exception as e:  # noqa: BLE001
        print(f"[{worker_id}] Error: {e}")


if __name__ == "__main__":
    main()
