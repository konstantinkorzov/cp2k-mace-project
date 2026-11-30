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

import chain_index
import consensus
import crypto
import wire

from dftnet.chain.blobs import (  # content-addressed blobs
    BlobTooBig, blob_sha256, gzip_isize, materialize_blob, store_blob,
)
from dftnet.chain.verify import (  # block/chain verification
    MAX_BAD_SIGNATURES, MAX_TX_PROBLEMS, VERIFIED_MARKER, _VERIFIED_SCHEMA,
    _chain_digest, _check_txs, _dft_problems, _utxo_apply, _verify_block,
    _write_marker, marker_matches, verify_block, verify_chain,
)
from dftnet.chain.queries import (  # block/UTXO queries over the index
    available_utxos, list_blocks, next_seq, previous_hash, utxo_set, utxo_view,
)
from dftnet.chain.txbuild import (  # building and signing transactions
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
DEFAULT_FEE = 100_000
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








_CHAIN_NAMES: dict[str, str] = {}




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















def block_name(seq: int, element: str, n_atoms: int) -> str:
    return f"{seq:06d}_{element}_{int(n_atoms)}.zip"



# Blocks that cannot be read (broken zip, truncated write) must not silently
# drop out of the UTXO set: the master would build on a wrong view.







def build_transfer(element_dir: str, from_addresses: set[str], to_address: str,
                   change_address: str, value: int = REWARD_VALUE,
                   confirmations: int = DEFAULT_CONFIRMATIONS,
                   height: int | None = None,
                   fee: int = DEFAULT_FEE,
                   exclude: set[tuple[str, int]] | None = None,
                   to_policy: dict | None = None,
                   secrets: dict | None = None,
                   include: list[tuple[str, int]] | None = None
                   ) -> dict | None:
    """
    Builds a transfer of `value` coins to `to_address` from the master confirmed
    outputs. The `fee` goes to the miner (in the coinbase of this block), change
    returns to `change_address`. If funds are short - None.
    """
    height = height if height is not None else next_seq(element_dir)
    available = available_utxos(element_dir, from_addresses, confirmations,
                                height, secrets)
    if exclude:
        # do not spend what is already locked in the mempool (otherwise we replace our own tx)
        available = [u for u in available
                     if (u["txid"], int(u["vout"])) not in exclude]
    if not available:
        return None

    chosen, total = [], 0
    include_set = {(str(t), int(v)) for t, v in (include or [])}
    if include_set:
        # an HTLC claim MUST spend exactly this output: otherwise the preimage never
        # enters a block and the swap does not complete.
        chosen = [u for u in available
                  if (u["txid"], int(u["vout"])) in include_set]
        if len(chosen) != len(include_set):
            return None
        total = sum(int(u["value"]) for u in chosen)
    for u in sorted(available, key=lambda x: -x["value"]):
        if total >= int(value) + int(fee):
            break
        if any(u["txid"] == c["txid"] and int(u["vout"]) == int(c["vout"])
               for c in chosen):
            continue
        chosen.append(u)
        total += int(u["value"])
    if total < value + fee:
        return None

    # The recipient may be a policy rather than an address (multisig/timelock):
    # change is always a simple p2pkh to our own address.
    if to_policy is not None:
        outputs = [{"value": int(value), "policy": to_policy}]
    else:
        outputs = [{"value": int(value), "address": to_address}]
    change = int(total - value - fee)
    if change > 0:
        outputs.append({"value": change, "address": change_address})
    return make_transfer(chosen, outputs, chain=chain_name(element_dir))


# ---------- block writing ----------
def validate_tx(tx: dict, element_dir: str, height: int | None = None,
                confirmations: int = DEFAULT_CONFIRMATIONS,
                utxo: dict | None = None) -> tuple[bool, list[str]]:
    """Checks a transfer: UTXO, confirmations, signatures, sums."""
    problems = []
    if tx.get("type") != "transfer":
        return False, ["transaction is not a transfer"]
    expected_chain = chain_name(element_dir)
    if tx.get("chain") != expected_chain:
        # The signature hangs on txid, and txid on the body; without a chain tag the
        # same signed transfer passes on any chain that has such a UTXO.
        return False, [f"transaction from another chain: chain={tx.get('chain')!r}, "
                       f"expected {expected_chain!r}"]
    height = height if height is not None else next_seq(element_dir)
    if utxo is None:
        # The view lives only during the check; closed on exit.
        with chain_index.utxo_view(element_dir) as view:
            return validate_tx(tx, element_dir, height, confirmations, utxo=view)

    # txid is a commitment to the body: the signature is checked against it, so
    # the submitted value must equal the canonical hash.
    canonical = txid_of(tx)
    if tx.get("txid") is not None and tx["txid"] != canonical:
        return False, ["txid does not match the transaction body"]
    tid = canonical
    inputs = tx.get("inputs") or []
    if not inputs:
        problems.append("no inputs")
    elif len(inputs) > MAX_INPUTS_PER_TX:
        return False, [f"{len(inputs)} inputs > {MAX_INPUTS_PER_TX}"]

    total_in = 0
    seen = set()
    bad_sigs = 0
    for i in inputs:
        if bad_sigs >= MAX_BAD_SIGNATURES:
            problems.append(f"more than {MAX_BAD_SIGNATURES} bad signatures - "
                            f"verification stopped")
            break
        # The same key as the block (_input_key). It used to be
        # int(i.get("vout", -1)), so a tx with "vout": "0" passed the mempool but
        # made the block invalid: the master built a block, it went to quarantine,
        # and the tx stayed in the mempool - block production stuck forever
        # (audit 9, L1).
        key = _input_key(i)
        if key is None:
            problems.append(f"input {i!r} is malformed (txid must be 64 hex and "
                            f"vout an integer >= 0)")
            continue
        if key in seen:
            # Without continue a duplicate input still went to signature checks:
            # 8000 duplicates = tens of seconds of CPU per /tx/submit
            # (audit 10, H2).
            problems.append(f"duplicate input {key}")
            continue
        seen.add(key)
        info = utxo.get(key)
        if info is None:
            problems.append(f"input {key} is unknown or already spent")
            continue
        need = COINBASE_MATURITY if info.get("coinbase") else max(0, confirmations)
        if info["height"] + need > height:
            problems.append(f"input {key} is not confirmed ({need} block(s) needed)")
        total_in += info["value"]

        policy = _policy_or_legacy(info)
        w_problems, w_bad = witness_problems(policy, i, tid, height)
        problems.extend(f"input {key}: {p}" for p in w_problems)
        bad_sigs += w_bad

    outputs = tx.get("outputs") or []
    if not outputs:
        problems.append("no outputs")
    problems.extend(invalid_outputs(tx))
    total_out = sum_outputs(tx)
    if total_out <= 0:
        problems.append("zero output sum")
    # Strict, no epsilon: sums are integers, no rounding allowance is possible.
    # It used to be 1e-8 - and the mempool accepted an input of 10^30 for an output of 10^30+1.
    if total_in < total_out:
        problems.append(f"sum of inputs {total_in} < sum of outputs {total_out}")
    return (not problems), problems


def build_wallet_transfer(wallet, element_dir: str, to_address: str,
                          value: int, fee: int = DEFAULT_FEE,
                          confirmations: int = DEFAULT_CONFIRMATIONS,
                          height: int | None = None,
                          exclude: set[tuple[str, int]] | None = None,
                          to_policy: dict | None = None,
                          secrets: dict | None = None,
                          include: list[tuple[str, int]] | None = None
                          ) -> dict | None:
    """Builds and signs a transfer from the wallet addresses (wallet.addresses())."""
    height = height if height is not None else next_seq(element_dir)
    change = wallet.latest_key()["address"]
    tx = build_transfer(element_dir, wallet.addresses(), to_address, change,
                        value=value, confirmations=confirmations,
                        height=height, fee=fee, exclude=exclude,
                        to_policy=to_policy, secrets=secrets,
                        include=include)
    if tx is None:
        return None
    sign_transaction(tx, wallet, utxo_set(element_dir), height=height,
                     secrets=secrets)
    tx["txid"] = txid_of(tx)
    return tx


def height_of_hash(element_dir: str, sha: str) -> int | None:
    """Height of the block with this FILE sha256 (not block_id)."""
    for b in list_blocks(element_dir):
        if b["sha256"] == sha:
            return b["seq"]
    return None


def reset_chain_name(element_dir: str) -> None:
    """Forget the cached chain name (after clearing the directory)."""
    _CHAIN_NAMES.pop(os.path.abspath(str(element_dir)), None)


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


def write_block(element_dir: str, system: str, n_atoms: int,
                state_sha256: str, state_path: str,
                transactions: list[dict],
                cp2k_version: str = "",
                cp2k_build: str = "",
                cp2k_params: dict | None = None,
                dft: dict | None = None,
                nonce: int = 0,
                dim: int | None = None,
                atom_diameter: float = 2.0,
                geom_version: int | None = None,
                composition: dict | None = None,
                chemistry: dict | None = None,
                charge: int = 0,
                multiplicity: int = 1) -> str:
    """Creates the next block of the element chain (protocol v2).

    block_id is the canonical header hash (including tx_root, wfn_sha, dft_sha,
    prev_id). Block geometry must be a function of (prev_id, nonce).
    """
    import structure_generator

    if geom_version is None:
        geom_version = structure_generator.GEOM_VERSION

    if composition is None:
        if not SYMBOL_RE.match(str(system)):
            raise ValueError("composition is required for a system without a symbolic name")
        composition = {str(system): 1}
    composition = {str(k): int(v) for k, v in composition.items()}
    if chemistry is None:
        # Default chemistry comes from the element catalogue (basis, potential,
        # valence). The master passes it explicitly (CONFIG["chemistry"]), tests and
        # utilities get a consistent set without extra arguments.
        import cp2k_runner
        chemistry = cp2k_runner.chemistry_for(composition)
    chemistry = {str(sym): dict(rec) for sym, rec in chemistry.items()}

    # Canonicalize txid BEFORE computing tx_root: otherwise the root would be
    # computed from the submitted field while the archive got the recomputed one - the block lost validity.
    txs = []
    for tx in transactions:
        # The tag is set on the SAME dict that came from the caller: otherwise the
        # txid computed outside (tests, wallet) diverges from the written one.
        if tx.get("type") == "coinbase" and "chain" not in tx:
            tx["chain"] = str(system)
        # A block has exactly one output form ({value, policy}) and exactly one version.
        tx["version"] = consensus.TX_VERSION
        if isinstance(tx.get("outputs"), list):
            tx["outputs"] = [canonical_output(o) for o in tx["outputs"]]
        tx["txid"] = txid_of(tx)
        txs.append(tx)
    transactions = txs

    d = blocks_dir(element_dir)
    os.makedirs(d, exist_ok=True)
    seq = next_seq(element_dir)
    if dim is None:
        dim = consensus.dim_for_height(seq - 1, atom_diameter,
                                       sum(composition.values()) or 1)
    prev_id = previous_hash(element_dir, seq)
    path = os.path.join(d, block_name(seq, system, n_atoms))

    header = {
        "version": BLOCK_VERSION,
        "seq": seq,
        "system": system,
        "composition": composition,
        "chemistry": chemistry,
        "charge": int(charge),
        "multiplicity": int(multiplicity),
        "n_atoms": int(n_atoms),
        "dim": int(dim),
        "atom_diameter": consensus.canonical_diameter_text(atom_diameter),
        "prev_id": prev_id,
        "created_at": now_iso(),
        "state_sha256": state_sha256,
        "state_path": state_path,
        "cp2k_version": cp2k_version,
        "cp2k_build": cp2k_build,
        "cp2k_params": cp2k_params or {},
        "tx_root": tx_root_of(transactions),
        "nonce": int(nonce),
        "dft_sha256": dft_sha256(dft or {}),
        "geom_version": int(geom_version),
    }
    header["block_id"] = block_id_of(header)

    # Cheap check in place: geometry must follow from prev_id+nonce.
    if dft is not None:
        expect = expected_geometry(header)
        got = np.asarray(dft.get("geometry"), dtype=float)
        if got.shape != expect.shape or not np.allclose(got, expect, atol=1e-6, rtol=0.0):
            raise ValueError("geometry does not match seed(prev_id, nonce)")

    tmp = path + ".tmp"
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as z:
        # Compact: the file size must match what was checked at tx acceptance.
        # With indent=2 the same tx was 2.5% larger and failed MAX_TX_BYTES inside
        # its own block (audit 11, F-01).
        z.writestr(HEADER_NAME, json.dumps(header, ensure_ascii=False,
                                           separators=(",", ":")))
        if dft is not None:
            z.writestr(DFT_NAME, json.dumps(dft, ensure_ascii=False,
                                            separators=(",", ":")))
        for idx, tx in enumerate(transactions):
            fname = f"tx-{idx:04d}-{tx.get('type', 'tx')}.json"
            z.writestr(fname, json.dumps(tx, ensure_ascii=False,
                                         separators=(",", ":")))
    os.replace(tmp, path)
    _BLOCK_ID_CACHE.clear()
    chain_index.invalidate(element_dir)
    return path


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
















_DIAMETER_CACHE: dict[tuple, object] = {}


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


_HEADER_CACHE: dict[tuple, dict] = {}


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


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Verify the block chain of an element")
    ap.add_argument("element_dir", help="element directory, e.g. results/Cu")
    args = ap.parse_args()
    element = os.path.basename(os.path.normpath(args.element_dir))
    print(json.dumps(verify_chain(args.element_dir, element), ensure_ascii=False, indent=2))
