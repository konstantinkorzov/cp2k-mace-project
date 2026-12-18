"""Canonical identifiers of the protocol: txid, Merkle root, dft hash, block_id.

Pure functions: they take values and return values; no files, network or clock.
Everything hashes the strict binary canon (`wire`), never JSON text.
"""

import hashlib

from . import wire

ZERO_HASH = "0" * 64

# The root of an empty tree. It is a named constant because the genesis block
# commits to it (no transactions, no unspent outputs).
EMPTY_MERKLE_ROOT = hashlib.sha256(b"cp2k-merkle-empty").hexdigest()
# The UTXO commitment is a Patricia trie (chain/utxo_trie.py); its empty root
# lives in the protocol so the genesis rule does not import the chain layer.
EMPTY_UTXO_ROOT = hashlib.sha256(b"cp2k-trie-empty-v1").hexdigest()


def txid_of(tx: dict) -> str:
    """txid = sha256("cp2k-tx-v1\\0" + wire(body)) - as in Bitcoin.

    It hashes the strict binary canon, not JSON text: key order, whitespace,
    -0.0 and 400/400.0 no longer give different txids. Input signatures and
    public_key of inputs are not part of the body (otherwise a signature would
    depend on itself).
    """
    body = {k: v for k, v in tx.items() if k not in ("txid", "_file", "pq")}
    if "inputs" in body:
        body = dict(body)
        body["inputs"] = [
            {k: v for k, v in i.items()
             # witness data is not part of txid: the signature covers the body, while
             # branch/preimage are checked by the policy (otherwise adding a preimage
             # after signing would break txid).
             if k not in ("signature", "public_key", "witness",
                          "branch", "preimage")}
            for i in body["inputs"]
        ]
    return hashlib.sha256(b"cp2k-tx-v1\x00" + wire.encode(body)).hexdigest()


def merkle_root(leaves: list[bytes]) -> str:
    """Merkle root with domain separation of leaves and nodes."""
    if not leaves:
        return EMPTY_MERKLE_ROOT
    level = [hashlib.sha256(b"\x00" + leaf).digest() for leaf in leaves]
    while len(level) > 1:
        if len(level) % 2:
            level.append(level[-1])
        level = [hashlib.sha256(b"\x01" + level[i] + level[i + 1]).digest()
                 for i in range(0, len(level), 2)]
    return level[0].hex()


def tx_root_of(txs: list[dict]) -> str:
    """Merkle root of txids. A malformed tx gives a mismatch, never a crash."""
    leaves = []
    for tx in txs:
        try:
            tid = (tx.get("txid") or txid_of(tx)) \
                if isinstance(tx, dict) else None
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            tid = None
        if not isinstance(tid, str):
            leaves.append(b"\x00" * 32)
            continue
        try:
            leaves.append(bytes.fromhex(tid))
        except ValueError:
            leaves.append(b"\x00" * 32)     # certainly not equal to tx_root
    return merkle_root(leaves)


def dft_sha256(dft: dict) -> str:
    """Commitment to dft.json: the strict binary canon, not JSON text."""
    return hashlib.sha256(b"cp2k-dft-v2\x00"
                          + wire.encode(dft or {})).hexdigest()


def geometry_seed(prev_id: str, nonce: int) -> int:
    """Geometry seed: depends on the previous block content and the nonce.

    Editing any field of block N changes block_id(N), hence seed(N+1): the old
    wfn no longer matches the geometry and must be recomputed.
    """
    h = hashlib.sha256(b"cp2k-geom-v1\x00"
                       + bytes.fromhex(prev_id or ZERO_HASH)
                       + int(nonce).to_bytes(8, "little")).digest()
    return int.from_bytes(h, "big")


def block_id_of(header: dict) -> str:
    """block_id = sha256("cp2k-block-v3\\0" + wire(header without block_id)).

    The same header gives one block_id in any implementation on any machine.
    """
    body = {k: v for k, v in header.items() if k != "block_id"}
    return hashlib.sha256(b"cp2k-block-v3\x00" + wire.encode(body)).hexdigest()
