"""Block assembly helpers, rollback/restore, chain properties and balances."""

import os
import shutil
import time

from ..protocol.consensus import COINBASE_MATURITY, DEFAULT_CONFIRMATIONS

from ..protocol.hashing import block_id_of, dft_sha256, tx_root_of
from ..protocol.geometry import expected_geometry
from ..protocol.tx import canonical_output
from . import index as chain_index
from .paths import blocks_dir, now_iso
from .queries import list_blocks, next_seq, utxo_set
from .store import read_block, read_block_txs
from .txbuild import _CHAIN_NAMES

_DIAMETER_CACHE: dict[tuple, object] = {}

_HEADER_CACHE: dict[tuple, dict] = {}


def block_name(seq: int, element: str, n_atoms: int) -> str:
    return f"{seq:06d}_{element}_{int(n_atoms)}.zip"


def truncate_chain(element_dir: str, keep_height: int) -> tuple[list[dict], list[dict]]:
    """
    Rolls the chain back to keep_height: blocks above go to orphan/<ts>/.
    Returns (removed blocks, their transfer transactions for the mempool).
    """
    d = blocks_dir(element_dir)
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    orphan = os.path.join(element_dir, "orphan", ts)
    removed, txs = [], []
    for b in list_blocks(element_dir):
        if b["seq"] <= keep_height:
            continue
        try:
            for tx in read_block_txs(b["path"]):
                if tx.get("type") != "coinbase":
                    txs.append(tx)
        except Exception:  # noqa: BLE001
            pass
        os.makedirs(orphan, exist_ok=True)
        dst = os.path.join(orphan, b["name"])
        shutil.move(b["path"], dst)
        removed.append({**b, "orphan_path": dst})
    chain_index.invalidate(element_dir)
    return removed, txs


def restore_blocks(removed: list[dict]):
    """Returns blocks from orphan back to blocks/ (undo of a failed reorg)."""
    for b in removed:
        path = b["orphan_path"]
        if not os.path.exists(path):
            continue
        # path = <element>/orphan/<ts>/<name>
        element_dir = os.path.dirname(os.path.dirname(os.path.dirname(path)))
        dst = os.path.join(blocks_dir(element_dir), b["name"])
        shutil.move(path, dst)
        chain_index.invalidate(element_dir)


def height_of_hash(element_dir: str, sha: str) -> int | None:
    """Height of the block with this FILE sha256 (not block_id)."""
    for b in list_blocks(element_dir):
        if b["sha256"] == sha:
            return b["seq"]
    return None


def reset_chain_name(element_dir: str) -> None:
    """Forget the cached chain name (after clearing the directory)."""
    _CHAIN_NAMES.pop(os.path.abspath(str(element_dir)), None)


def chain_diameter(element_dir: str):
    """atom_diameter of the first chain block (None - the chain is empty)."""
    blocks = list_blocks(element_dir)
    if not blocks:
        return None
    b = blocks[0]
    try:
        st = os.stat(b["path"])
    except OSError:
        return None
    key = (b["path"], st.st_mtime_ns, st.st_size)
    if key in _DIAMETER_CACHE:
        return _DIAMETER_CACHE[key]
    try:
        header, _dft, _txs, _names = read_block(b["path"])
        value = header.get("atom_diameter")
    except Exception:  # noqa: BLE001
        value = None
    _DIAMETER_CACHE[key] = value
    return value


def chain_header(element_dir: str) -> dict:
    """Header of the FIRST chain block ({} for an empty chain).

    The first block defines the properties of the whole chain: diameter, chemistry
    (basis, potential) and the CP2K build. Changing any of them mid-chain means
    another chain, not a continuation of this one.
    """
    blocks = list_blocks(element_dir)
    if not blocks:
        return {}
    b = blocks[0]
    try:
        st = os.stat(b["path"])
    except OSError:
        return {}
    key = (b["path"], st.st_mtime_ns, st.st_size)
    if key in _HEADER_CACHE:
        return _HEADER_CACHE[key]
    try:
        header, _dft, _txs, _names = read_block(b["path"])
    except Exception:  # noqa: BLE001
        header = {}
    _HEADER_CACHE[key] = header
    return header


def chain_build(element_dir: str):
    """cp2k_build of the first block (None - the chain is empty).

    Informational: which build computed the chain. Not consensus (see
    verify_chain) - blocks of different builds are allowed in one chain.
    """
    return chain_header(element_dir).get("cp2k_build")


def chain_chemistry(element_dir: str):
    """chemistry of the first block (None - the chain is empty)."""
    return chain_header(element_dir).get("chemistry")


def balances(element_dir: str, addresses: set[str] | None = None,
             confirmations: int = DEFAULT_CONFIRMATIONS) -> dict:
    """Balances by address: unconfirmed and available (>= confirmations)."""
    height = next_seq(element_dir)
    result: dict[str, dict] = {}
    for info in utxo_set(element_dir).values():
        owners = set(info.get("addresses") or [])
        if not owners and info.get("address"):
            owners = {info["address"]}
        if not owners:
            continue
        if addresses is not None and not (owners & addresses):
            continue
        # For m_of_n/timelock an output belongs to SEVERAL addresses: it is visible in
        # the balance of each (only the policy rule can spend it).
        for addr in owners:
            rec = result.setdefault(addr, {"available": 0, "pending": 0,
                                           "total": 0})
            rec["total"] += int(info["value"])
            # coinbase matures by COINBASE_MATURITY, not only by confirmations: otherwise
            # with confirmations: 0 the panel showed coins as available while
            # build_transfer refused to spend them (audit 13, L-3).
            need = (COINBASE_MATURITY if info.get("coinbase")
                    else max(0, confirmations))
            if info["height"] + need <= height:
                rec["available"] += int(info["value"])
            else:
                rec["pending"] += int(info["value"])
    return result
