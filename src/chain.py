#!/usr/bin/env python3
"""
Blockchain blocks of accepted results plus UTXO transactions.

Block: results/<system>/blocks/000001_cu_2.zip
Name: <seq>_<element>_<atoms>.zip

Inside:
    header.json                 - version, seq, system (slug), composition,
                                n_atoms, prev_sha256, created_at (ISO 8601 UTC),
                                state_sha256, state_path
    tx-0000-coinbase.json       - 50 coins to the master address (latest key)
    tx-0001-reward.json         - 25 coins to the worker (if the master has a
                                                                confirmed balance)

The state file (.wfn) is NOT put into a block: it is stored once in
results/<system>/blobs/<sha256>.wfn, and the header only references it.

Transactions follow Bitcoin UTXO: inputs reference (txid, vout) of previous
outputs, the coinbase input is special. An output becomes available after
`confirmations` blocks (1 by default; changed in master-cli).
"""

import gzip
import hashlib
import math
import io
import json
import os
import re
import shutil
import time
import zipfile
from datetime import datetime

import numpy as np

from dftnet.chain import index as chain_index
from dftnet.protocol import consensus
from dftnet.protocol import crypto
from dftnet.protocol import wire

from dftnet.chain.blobs import (  # content-addressed blobs
    BlobTooBig, blob_sha256, gzip_isize, materialize_blob, store_blob,
)
from dftnet.chain.verify import (  # block/chain verification
    MAX_BAD_SIGNATURES, MAX_TX_PROBLEMS, VERIFIED_MARKER, _VERIFIED_SCHEMA,
    _chain_digest, _check_txs, _dft_problems, _utxo_apply, _verify_block,
    _write_marker, marker_matches, verify_block, verify_chain,
)
from dftnet.chain.blocks import (  # chain properties, rollback, balances
    balances, block_name, chain_build, chain_chemistry, chain_diameter,
    chain_header, height_of_hash, reset_chain_name, restore_blocks, write_block,
    truncate_chain,
)
from dftnet.chain.queries import (  # block/UTXO queries over the index
    available_utxos, list_blocks, next_seq, previous_hash, utxo_set, utxo_view,
)
from dftnet.chain.txbuild import (  # building and signing transactions
    build_transfer, build_wallet_transfer, validate_tx,
    _CHAIN_NAMES, _witness_for, chain_name, make_coinbase, make_coinbase_outputs,
    make_transfer, sign_transaction,
)
from dftnet.chain.files_views import (  # UTXO from files, no index
    BROKEN_BLOCKS, _input_key, blocks_on_disk, utxo_set_files,
)
from dftnet.chain.store import (  # zip blocks, guarded reads
    _BLOCK_ID_CACHE, _block_id_of_file,
    BLOCK_NAME_RE,
    DFT_NAME, HEADER_NAME, MAX_BLOCK_ENTRIES, MAX_BLOCK_UNPACKED, MAX_DFT_BYTES,
    MAX_HEADER_BYTES, MAX_TX_BYTES, _member_limit, _read_member, _zip_guard,
    read_block, read_block_bytes, read_block_txs,
)
from dftnet.chain.paths import (  # chain filesystem layout
    blob_path, blobs_dir, blocks_dir, now_iso, sha256_file,
)
from dftnet.protocol.geometry import expected_geometry  # seed -> coordinates
from dftnet.protocol.block import (  # pure block-header rules
    CHEMISTRY_KEYS, HEADER_FIELDS, MAX_NONCE, REQUIRED_CP2K_PARAMS,
    STATE_PATH_RE, SYMBOL_RE, SYSTEM_RE, TX_ALLOWED_KEYS, TX_INPUT_KEYS,
    TX_OUTPUT_KEYS, TX_WITNESS_KEYS, _CHEM_STR_RE,
    _build_text_ok, _header_diameter_value, _is_number, _parse_iso,
    chemistry_problems, tx_shape_problems, tx_wire_size, validate_header,
)
from dftnet.protocol.tx import (  # pure transaction and policy rules
    ADDRESS_RE, HTLC_DOMAIN, KEY_RE, SHA_RE,
    canonical_output, coinbase_cap, dft_number_problems, htlc_hash,
    invalid_outputs, is_address, output_owners, policy_addresses,
    policy_label, policy_problems, policy_spendable, primary_address,
    sum_outputs, tx_fee, tx_fee_safe, witness_problems,
    _policy_or_legacy, _policy_uses_hashlock, _witness_entries,
)

# Consensus constants live in consensus.py (one source of truth for the
# master, the worker and chain verification). Here is a re-export: the rest of
# the code keeps using chain.COINBASE_VALUE etc.
BLOCK_VERSION = consensus.BLOCK_VERSION
from dftnet.protocol.hashing import (  # pure identifiers
    ZERO_HASH, block_id_of, dft_sha256, geometry_seed, merkle_root,
    tx_root_of, txid_of,
)

# Money is INTEGER ONLY. One unit = one coin, emission 50 000 000 per block.
# A Bitcoin-like scheme (1 BTC = 1e8 satoshi) but with no fractions at all:
# float in consensus diverges when summed and lets checks be bypassed
# (NaN/rounding). Every amount must be int.
COINBASE_VALUE = consensus.COINBASE_VALUE
REWARD_VALUE = consensus.REWARD_VALUE
# The default wallet fee is POLICY, not consensus.
# Any fee (including 0) is valid if inputs >= outputs; consensus limits only
# the coinbase (<= subsidy + block fees).
from dftnet.core.money import DEFAULT_FEE  # wallet default, not consensus
# Consensus limit of transfers per block: a block must not grow without bound,
# otherwise "expensive first" in the mempool makes no sense.
MAX_TXS_PER_BLOCK = consensus.MAX_TXS_PER_BLOCK
DEFAULT_CONFIRMATIONS = consensus.DEFAULT_CONFIRMATIONS
# Coinbase maturity is CONSENSUS (not a setting): the coinbase output of block
# N can be spent only in block N + COINBASE_MATURITY. Bitcoin keeps 100; here
# 1 is the current compatibility, raising it = a new protocol version (see docs/AUDIT.md).
COINBASE_MATURITY = consensus.COINBASE_MATURITY
# Emission: the subsidy depends on block size (useful work) and is split in the
# coinbase between the master and the worker. Implementation - in consensus.py.
subsidy_for = consensus.subsidy_for
coinbase_split = consensus.coinbase_split


# ---------- common ----------













# ---------- transactions ----------





# Address - bech32 (dft1...) from sha256 of the public key: the checksum
# catches a typo before sending. It used to be "64 hex" - a typo led to burned
# coins. Quick shape check: 32-byte payload -> 52 characters + 6 checksum.
# Ed25519 public key in hex - 32 bytes.



# ---------- output policy (v2) ----------
# An output is {value, policy}. A policy is a small descriptor with a fixed
# set of types; it is NOT a stack interpreter, so every condition is checked
# by one function and has no side effects.
#   p2pkh     - signature by the key whose sha256 equals address;
#   m_of_n    - m signatures out of n listed keys;
#   timelock  - do not spend before height not_before, inside - another policy.



















# Numeric fields of dft.json that must be FINITE. NaN/Inf pass any comparison
# (abs(nan - x) > tol -> False), so a tinted block with NaN "agrees" with any
# recomputation, enters the chain and corrupts the MACE dataset (NaN loss). The
# money path is sealed by integers; physics is not.

















# Blocks that cannot be read (broken zip, truncated write) must not silently
# drop out of the UTXO set: the master would build on a wrong view.








# ---------- block writing ----------








# ---------- chain verification ----------


# ---------- Block header schema v2 (consensus) ----------
# system is the chain slug (results directory), not a chemical symbol:
# cu, cu3, al2o3, cu10-tpl. The display formula is derived from composition.
# 000001_cu_2.zip / 000001_al2o3_10.zip: the slug may contain . _ -, so it is
# taken greedily and n_atoms is the last _<number>.zip.
# Six digits are a minimum, not a maximum: at block 1 000 000 the name became
# 7 digits and stopped being found (audit 19, M-02).

# Content limits: a legitimate block is units to tens of KB.
# Records in a zip = header + dft + coinbase + transfers. The transfer count
# is set by consensus (MAX_TXS_PER_BLOCK), so the record limit is DERIVED
# from it: it used to be 64 with 2000 allowed - a block with 62+ transfers was
# written but not readable by its own guard, went to .bad and stopped the chain
# forever (audit 8, H1).
# The zip byte limit alone does not stop a JSON bomb: a 4 KB zip with a
# million {} in outputs expands into hundreds of MB of Python objects (audit 10, H1).
# So both each file and the element count per transaction are limited.
# Consensus: how many inputs/outputs one transaction may have. Without it a
# tx with 10^6 inputs forced iterating them and (in the mempool) checking
# signatures (audit 10, H2).
MAX_INPUTS_PER_TX = consensus.MAX_INPUTS_PER_TX
MAX_OUTPUTS_PER_TX = consensus.MAX_OUTPUTS_PER_TX
# Problem list cap: one garbage block must not generate millions of lines
# (memory and log).
# Early exit: a valid tx has no bad signatures, so after several failures
# checking the remaining inputs is pointless. Without it 512 inputs = 512 full
# Ed25519 checks (~2.4 s CPU) per /tx/submit (audit 12, H-02).
# Allowed transaction fields. Any "own" field (for example 8 MB of padding)
# changes txid and bloats the block: such a tx must be rejected, not take
# space in the mempool and in the zip (audit 11, F-01/M3).





_BUILD_UNKNOWN_MARK = "build not specified"




























if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Verify the block chain of an element")
    ap.add_argument("element_dir", help="element directory, e.g. results/Cu")
    args = ap.parse_args()
    element = os.path.basename(os.path.normpath(args.element_dir))
    print(json.dumps(verify_chain(args.element_dir, element), ensure_ascii=False, indent=2))
