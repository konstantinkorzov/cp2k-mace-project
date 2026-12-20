"""Chain queries: block list/height and UTXO views backed by the index."""

from ..protocol.consensus import COINBASE_MATURITY, DEFAULT_CONFIRMATIONS
from ..protocol.hashing import ZERO_HASH
from ..protocol.tx import _policy_or_legacy, policy_spendable
from . import index as chain_index


def local_head(element_dir: str) -> tuple[int, str]:
    """(height, head block_id) of the local chain; (0, ZERO_HASH) when empty."""
    blocks = list_blocks(element_dir)
    if not blocks:
        return 0, ZERO_HASH
    return int(blocks[-1]["seq"]), str(blocks[-1]["block_id"])


def list_blocks(element_dir: str) -> list[dict]:
    """Chain blocks in ascending seq.

    Data comes from the SQLite index (src/chain_index.py): every call used to
    read every zip and hash every file, i.e. O(chain size x block size) on any
    UTXO request. The index is derived: desync with files is caught by size/mtime,
    and on an SQLite error the list is built directly from files.
    assembled directly from files.
    """
    return chain_index.list_blocks(element_dir)


def next_seq(element_dir: str) -> int:
    blocks = list_blocks(element_dir)
    return (blocks[-1]["seq"] + 1) if blocks else 1


def previous_hash(element_dir: str, seq: int) -> str:
    """block_id of the previous block (zeros for seq=1)."""
    if seq <= 1:
        return ZERO_HASH
    # O(1) via the index cache: it used to be a linear pass over all blocks,
    # called on every task and every peer block at 100k blocks.
    found = chain_index.block_by_seq(element_dir, seq - 1)
    if found is not None:
        return found["block_id"]
    raise ValueError(f"no block {seq - 1} - the chain is broken")


def utxo_view(element_dir: str, before_seq: int | None = None):
    """Lazy UTXO from the index: individual lookups without a whole-chain dict."""
    return chain_index.utxo_view(element_dir, before_seq=before_seq)


def utxo_set(element_dir: str, before_seq: int | None = None) -> dict:
    """
    Unspent output set: (txid, vout) -> {value, address, height, coinbase}.

    before_seq - only blocks BELOW this height are counted: needed to verify
    block N against its own UTXO (otherwise inputs spent by block N itself are
    already deducted and the block is falsely rejected).

    Data comes from the SQLite index (src/chain_index.py), without reading zips.
    The full dict is for the wallet/balances/tests; the hot path (block check,
    tx acceptance) uses utxo_view().
    """
    view = chain_index.utxo_view(element_dir, before_seq=before_seq)
    try:
        return dict(view.items())
    finally:
        view.close()


def available_utxos(element_dir: str, addresses: set[str],
                    confirmations: int = DEFAULT_CONFIRMATIONS,
                    height: int | None = None,
                    secrets: dict | None = None,
                    max_utxo_height: int | None = None) -> list[dict]:
    """Outputs available at `height` (height + confirmations <= the new block height).

    secrets - preimages: without them a hashlock branch is not considered available.
    max_utxo_height - local DFT finality: only outputs created at/below this
    height (the wallet passes its locally CP2K-verified prefix).
    """
    height = height if height is not None else next_seq(element_dir)
    out = []
    for (txid, vout), info in utxo_set(element_dir).items():
        policy = _policy_or_legacy(info)
        if not policy_spendable(policy, addresses, height, secrets):
            continue
        need = COINBASE_MATURITY if info.get("coinbase") else max(0, confirmations)
        if info["height"] + need > height:
            continue
        if max_utxo_height is not None and int(info["height"]) > int(max_utxo_height):
            continue
        out.append({"txid": txid, "vout": vout, **info})
    return out
