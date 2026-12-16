"""The genesis block: one rule for every system, fixed constants in code.

Bitcoin's genesis is a special block that violates the normal rules. Ours is the
same idea: block 1 has no DFT, no state and no coinbase, its `nonce` and
`created_at` are consensus constants, and every node can build or verify it
without a peer or an artifact. The system, composition, chemistry, charge,
multiplicity and diameter come from the node config, so two elements (or two
different configs) get different `block_id`s under the same rule - a different
genesis is another network, not another protocol version.
"""

import hashlib

from ..core import reasons as rc
from . import consensus
from .block import format_block_time
from .hashing import EMPTY_UTXO_ROOT, ZERO_HASH, block_id_of, dft_sha256, tx_root_of

# No state file exists. The field commits to a fixed sentence (as Bitcoin's
# genesis coinbase carries a message), so the block is still a valid header and
# cannot silently change with an empty-file default.
GENESIS_STATE_MESSAGE = (
    "What gives eggshells their remarkable biomechanical properties?")
GENESIS_STATE_SHA256 = hashlib.sha256(
    GENESIS_STATE_MESSAGE.encode("utf-8")).hexdigest()
GENESIS_STATE_PATH = f"blobs/{GENESIS_STATE_SHA256}.wfn"
EMPTY_DFT_SHA256 = dft_sha256({})
EMPTY_TX_ROOT = tx_root_of([])
# `EMPTY_UTXO_ROOT` (block 1 has no transactions, hence no unspent outputs) is
# imported from hashing: the trie root constant is protocol-level, so this rule
# does not import the chain layer.


def header_for_cfg(cfg: dict) -> dict:
    """The canonical genesis header of one system (all fields from consensus)."""
    comp = {str(k): int(v) for k, v in (cfg.get("composition") or {}).items()}
    if not comp:
        raise ValueError("genesis: composition is not set")
    fsize = sum(comp.values()) or 1
    n_atoms = int(consensus.stage_for_height(0, fsize)["n_atoms"])
    diameter = cfg.get("atom_diameter") or 2.0
    dim = int(consensus.dim_for_height(0, diameter, fsize, n_atoms=n_atoms))
    mult = consensus.multiplicity_for(
        n_atoms, n_valence=cfg.get("n_valence"), formula_size=fsize,
        charge=cfg.get("charge"), multiplicity=0, composition=comp,
        chemistry=cfg.get("chemistry"))
    return header_for(
        system=str(cfg["element"]), composition=comp,
        chemistry=cfg.get("chemistry"), charge=int(cfg.get("charge") or 0),
        multiplicity=mult, n_atoms=n_atoms, dim=dim,
        atom_diameter=diameter,
        cp2k_params=dict(consensus.CP2K_PROFILE))


def header_for(*, system: str, composition: dict, chemistry: dict | None,
               charge: int, multiplicity: int, n_atoms: int, dim: int,
               atom_diameter, cp2k_params: dict) -> dict:
    """Build the special block 1 from already resolved values."""
    header = {
        "version": consensus.BLOCK_VERSION,
        "seq": 1,
        "system": system,
        "composition": composition,
        "chemistry": chemistry,
        "charge": int(charge),
        "multiplicity": int(multiplicity),
        "n_atoms": int(n_atoms),
        "dim": int(dim),
        "atom_diameter": consensus.canonical_diameter_text(atom_diameter),
        "prev_id": ZERO_HASH,
        "created_at": format_block_time(consensus.GENESIS_TIME),
        "state_sha256": GENESIS_STATE_SHA256,
        "state_path": GENESIS_STATE_PATH,
        "cp2k_version": consensus.GENESIS_CP2K_VERSION,
        "cp2k_build": "",
        "cp2k_params": cp2k_params,
        "tx_root": EMPTY_TX_ROOT,
        "utxo_root": EMPTY_UTXO_ROOT,
        "nonce": consensus.GENESIS_NONCE,
        "dft_sha256": EMPTY_DFT_SHA256,
        "geom_version": consensus.GEOM_VERSION,
    }
    header["block_id"] = block_id_of(header)
    return header


def id_for_cfg(cfg: dict) -> str:
    """The `block_id` this node's config must start from."""
    return header_for_cfg(cfg)["block_id"]


def is_genesis(header: dict, dft: dict | None = None,
               txs: list[dict] | None = None) -> bool:
    """Is this block 1 the special genesis (not a legacy computed block)?"""
    return not problems(header, dft, txs)


def problems(header: dict, dft: dict | None = None,
             txs: list[dict] | None = None) -> list[str]:
    """Why this block is not the genesis; [] when it is.

    Only the special shape is checked. Which composition/system is correct is a
    node-policy question (`id_for_cfg`), not a property of the rule.
    """
    out: list[str] = []
    if header.get("seq") != 1:
        return [rc.problem(rc.BLOCK_SEQ, "genesis: seq is not 1")]
    if header.get("prev_id") != ZERO_HASH:
        out.append(rc.problem(rc.BLOCK_ID,
                              "genesis: prev_id is not the zero hash"))
    if header.get("nonce") != consensus.GENESIS_NONCE:
        out.append(rc.problem(rc.BLOCK_HEADER_FIELDS,
                              "genesis: nonce is not GENESIS_NONCE"))
    if header.get("created_at") != format_block_time(consensus.GENESIS_TIME):
        out.append(rc.problem(rc.BLOCK_TIME,
                              "genesis: created_at is not GENESIS_TIME"))
    if header.get("state_sha256") != GENESIS_STATE_SHA256:
        out.append(rc.problem(rc.BLOCK_STATE,
                              "genesis: state_sha256 is not the genesis state hash"))
    if header.get("state_path") != GENESIS_STATE_PATH:
        out.append(rc.problem(rc.BLOCK_STATE,
                              "genesis: state_path is not the genesis state path"))
    if header.get("dft_sha256") != EMPTY_DFT_SHA256:
        out.append(rc.problem(rc.BLOCK_HEADER_FIELDS,
                              "genesis: dft_sha256 is not the empty dft hash"))
    if header.get("tx_root") != EMPTY_TX_ROOT:
        out.append(rc.problem(rc.BLOCK_TX_ROOT,
                              "genesis: tx_root is not the empty root"))
    if header.get("utxo_root") != EMPTY_UTXO_ROOT:
        out.append(rc.problem(rc.BLOCK_UTXO_ROOT,
                              "genesis: utxo_root is not the empty-set root"))
    if header.get("cp2k_version") != consensus.GENESIS_CP2K_VERSION:
        out.append(rc.problem(rc.BLOCK_PROFILE,
                              "genesis: cp2k_version is not GENESIS_CP2K_VERSION"))
    if header.get("cp2k_build") != "":
        out.append(rc.problem(rc.BLOCK_PROFILE,
                              "genesis: cp2k_build is not empty"))
    if dft:
        out.append(rc.problem(rc.DFT_NUMBER,
                              "genesis: dft.json must be empty"))
    if txs:
        out.append(rc.problem(rc.BLOCK_COINBASE,
                              "genesis: carries transactions"))
    return out
