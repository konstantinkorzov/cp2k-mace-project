"""Write and check the consensus genesis block (the rule is in protocol/genesis).

The node does not ship a block artifact: it builds block 1 from its config with
the one rule in `protocol.genesis`, so every system uses the same code and the
same protocol version. On startup an empty chain gets that block; a chain whose
block 1 is anything else is refused (a different genesis is another network).
"""

import json
import os
import zipfile

from ..core import durable
from ..protocol import genesis as rule
from . import index as chain_index
from .paths import blocks_dir
from .queries import list_blocks, next_seq
from .store import _BLOCK_ID_CACHE, DFT_NAME, HEADER_NAME, read_header


class GenesisError(RuntimeError):
    """The node cannot start on the consensus genesis."""


def write(element_dir: str, cfg: dict) -> dict:
    """Write block 1 for this config; returns the canonical header."""
    header = rule.header_for_cfg(cfg)
    path = os.path.join(blocks_dir(element_dir),
                        f"000001_{header['system']}_{header['n_atoms']}.zip")
    os.makedirs(blocks_dir(element_dir), exist_ok=True)
    tmp = path + ".tmp"
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr(HEADER_NAME, json.dumps(header, ensure_ascii=False,
                                           separators=(",", ":")))
        # A real file, empty: the hash in the header commits to these bytes.
        z.writestr(DFT_NAME, "{}")
    durable.atomic_replace(tmp, path)
    _BLOCK_ID_CACHE.clear()
    chain_index.invalidate(element_dir)
    return header


def ensure(element_dir: str, cfg: dict) -> dict:
    """Make the chain start with the genesis of THIS config.

    Empty chain: write it. Non-empty chain: compare the first block's id with
    the one this config produces. Returns ``{"seeded": bool, "block_id": str}``.
    """
    want = rule.id_for_cfg(cfg)
    cfg["genesis_id"] = want
    blocks = list_blocks(element_dir)
    if blocks:
        got = str(blocks[0].get("block_id") or "")
        if got != want:
            raise GenesisError(
                f"block 1 is {got[:16] or 'unreadable'}..., not this network's "
                f"genesis {want[:16]}...")
        return {"seeded": False, "block_id": want}
    write(element_dir, cfg)
    return {"seeded": True, "block_id": want}


def first_computed(cfg: dict) -> bool:
    """Is the next accepted block the first COMPUTED one (carries E_iso)?

    Empty chain: yes (legacy/tests). A new chain: only right after the genesis,
    when next_seq == 2 and block 1 is the special block.
    """
    nxt = next_seq(cfg["output_dir"])
    if nxt == 1:
        return True
    if nxt != 2:
        return False
    blocks = list_blocks(cfg["output_dir"])
    if not blocks:
        return False
    try:
        return rule.is_genesis(read_header(blocks[0]["path"]))
    except Exception:  # noqa: BLE001
        return False
