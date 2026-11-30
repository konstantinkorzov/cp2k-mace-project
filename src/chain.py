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

# Consensus constants live in consensus.py (one source of truth for the
# master, the worker and chain verification). Here is a re-export: the rest of
# the code keeps using chain.COINBASE_VALUE etc.
BLOCK_VERSION = consensus.BLOCK_VERSION
ZERO_HASH = "0" * 64
HEADER_NAME = "header.json"
DFT_NAME = "dft.json"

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
def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def now_iso() -> str:
    """ISO 8601 UTC: '2026-11-25T10:45:00Z' - parsed by JS/Python/C++ out of the box."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def blocks_dir(element_dir: str) -> str:
    return os.path.join(element_dir, "blocks")


def blobs_dir(element_dir: str) -> str:
    return os.path.join(element_dir, "blobs")


def store_blob(element_dir: str, wfn_path: str, compress: bool = True) -> tuple[str, str]:
    """
    Stores the state file in blobs/<sha256>.wfn (deduplicated by content).

    The name and `state_sha256` refer to the UNCOMPRESSED file: this way the hash
    can be checked by anyone who downloaded the blob. On disk the file may be
    gzip-compressed (magic 1f 8b) - compression is used only if it saves at least
    5%: a wfn is dense floats, the gain is small, and 3% is not worth the complexity.

    :return: (sha256 of the uncompressed file, path relative to the element directory)
    """
    sha = sha256_file(wfn_path)
    rel = f"blobs/{sha}.wfn"
    dst = os.path.join(blobs_dir(element_dir), f"{sha}.wfn")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.exists(dst):
        return sha, rel

    if compress:
        tmp = dst + f".{os.getpid()}.tmp"
        try:
            with open(wfn_path, "rb") as src, gzip.open(tmp, "wb", compresslevel=6) as out:
                shutil.copyfileobj(src, out, 1 << 20)
            raw_size = os.path.getsize(wfn_path)
            if os.path.getsize(tmp) < raw_size * 0.95:
                os.replace(tmp, dst)
                return sha, rel
        except Exception:  # noqa: BLE001
            pass
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    # Copy via a temporary file + os.replace: a half-written blob under the sha256
    # name must not be shown as ready (audit 10, L1).
    tmp = dst + f".{os.getpid()}.tmp"
    try:
        shutil.copyfile(wfn_path, tmp)
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return sha, rel


def _is_gzip(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(2) == b"\x1f\x8b"
    except OSError:
        return False


def blob_path(element_dir: str, rel: str) -> str:
    return os.path.join(element_dir, str(rel))


class BlobTooBig(ValueError):
    """The blob unpacks beyond the state limit (gzip bomb)."""


def gzip_isize(path: str) -> int | None:
    """Uncompressed size from the gzip ISIZE trailer (mod 2^32).

    Lets a bomb be rejected BEFORE unpacking: 64 MiB compressed can give tens of
    GiB, and then `blob_sha256`/`materialize_blob` would eat CPU and disk.
    """
    try:
        if os.path.getsize(path) < 18:
            return None
        with open(path, "rb") as f:
            f.seek(-4, os.SEEK_END)
            return int.from_bytes(f.read(4), "little")
    except OSError:
        return None


def _blob_size_guard(path: str, rel: str, max_bytes: int | None) -> None:
    if max_bytes is None or not _is_gzip(path):
        return
    hint = gzip_isize(path)
    if hint is not None and int(max_bytes) > 0 and hint > int(max_bytes):
        raise BlobTooBig(f"blob {rel} unpacks to {hint} bytes, "
                         f"while the state limit is {int(max_bytes)}")


def blob_sha256(element_dir: str, rel: str, max_bytes: int | None = None) -> str:
    """sha256 of the UNCOMPRESSED blob content (streamed, not loaded into memory).

    max_bytes is the unpacking cap (usually `consensus.max_state_bytes(n)`):
    without it a peer blob could be a gzip bomb.
    """
    path = blob_path(element_dir, rel)
    _blob_size_guard(path, rel, max_bytes)
    h = hashlib.sha256()
    opener = gzip.open if _is_gzip(path) else open
    total = 0
    with opener(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            total += len(chunk)
            if max_bytes is not None and total > int(max_bytes):
                raise BlobTooBig(f"blob {rel} exceeds the state limit "
                                 f"{int(max_bytes)} bytes while hashing")
            h.update(chunk)
    return h.hexdigest()


def materialize_blob(element_dir: str, rel: str, dst_path: str,
                     max_bytes: int | None = None) -> str:
    """
    Unpacks the blob into a plain file `dst_path` (for CP2K, which needs the path
    to an uncompressed -RESTART.wfn). Returns dst_path.

    max_bytes is the unpacking cap: a partially written file is deleted, and the
    BlobTooBig exception means the blob is not ours.
    """
    src = blob_path(element_dir, rel)
    if not _is_gzip(src):
        return src
    _blob_size_guard(src, rel, max_bytes)
    total = 0
    try:
        with gzip.open(src, "rb") as fi, open(dst_path, "wb") as fo:
            for chunk in iter(lambda: fi.read(1 << 20), b""):
                total += len(chunk)
                if max_bytes is not None and total > int(max_bytes):
                    raise BlobTooBig(f"blob {rel} exceeds the state limit "
                                     f"{int(max_bytes)} bytes while unpacking")
                fo.write(chunk)
    except Exception:
        try:
            os.remove(dst_path)
        except OSError:
            pass
        raise
    return dst_path


# ---------- transactions ----------
def txid_of(tx: dict) -> str:
    """txid = sha256("cp2k-tx-v1\0" + wire(body)) - as in Bitcoin.

    It hashes the strict binary canon (src/wire.py), not JSON text: key order,
    whitespace, -0.0 and 400/400.0 no longer give different txids. Input
    signatures and public_key of inputs are not part of the body (otherwise a signature would depend on itself).
    """
    body = {k: v for k, v in tx.items() if k not in ("txid", "_file")}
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


def _witness_for(policy: dict, signer, msg: bytes, addresses: set[str],
                 height: int | None,
                 secrets: dict | None) -> tuple[list[dict], int | None,
                                                str | None]:
    """Signatures for the policy: (entries, branch, preimage).

    branch/preimage are returned only when the chosen path requires them: so an
    input carries no garbage fields and or/hashlock are checked strictly.
    """
    kind = policy.get("type")
    if kind == "p2pkh":
        addr = policy.get("address")
        return ([{"key": signer.public_for(addr).hex(),
                  "signature": signer.sign(addr, msg).hex()}], None, None)
    if kind == "timelock":
        nb = int(policy.get("not_before") or 0)
        if height is not None and height < nb:
            raise ValueError(f"timelock: spendable from height {nb}")
        return _witness_for(policy.get("inner") or {}, signer, msg,
                            addresses, height, secrets)
    if kind == "hashlock":
        digest = str(policy.get("hash") or "").lower()
        pre = (secrets or {}).get(digest)
        if not pre:
            raise ValueError("hashlock: no preimage for this hash")
        entries, _b, _p = _witness_for(policy.get("inner") or {}, signer, msg,
                                       addresses, height, secrets)
        return entries, None, pre
    if kind == "or":
        for idx, branch in enumerate(policy.get("branches") or []):
            if not policy_spendable(branch, addresses, height, secrets):
                continue
            try:
                entries, _b, pre = _witness_for(branch, signer, msg, addresses,
                                                height, secrets)
            except ValueError:
                continue
            return entries, idx, pre
        raise ValueError("or: no branch is available")
    if kind == "m_of_n":
        out = []
        need = int(policy.get("m") or 0)
        for key in policy.get("keys") or []:
            try:
                key = str(key).lower()
                addr = crypto.address_from_public(bytes.fromhex(key))
            except (ValueError, TypeError):
                continue
            if addr in addresses:
                out.append({"key": key,
                            "signature": signer.sign(addr, msg).hex()})
                if len(out) >= need:
                    break
        return out, None, None
    return [], None, None


def sign_transaction(tx: dict, signer, utxo: dict, height: int | None = None,
                     secrets: dict | None = None) -> dict:
    """
    Signs inputs according to the policy of their outputs.

    height - the block height the tx will travel in (needed for timelock);
    secrets - {sha256 preimage: preimage} for hashlock branches.
    """
    tid = txid_of(tx)
    msg = bytes.fromhex(tid)
    have = signer.addresses() if hasattr(signer, "addresses") else set()
    for i in tx.get("inputs", []):
        if "coinbase" in i:
            continue
        info = utxo[(i["txid"], int(i["vout"]))]
        policy = _policy_or_legacy(info)
        for stale in ("public_key", "signature", "branch", "preimage"):
            i.pop(stale, None)
        entries, branch, preimage = _witness_for(policy, signer, msg, have,
                                                 height, secrets)
        i["witness"] = entries
        if branch is not None:
            i["branch"] = branch
        if preimage is not None:
            i["preimage"] = preimage
    return tx


def tx_fee(tx: dict, utxo: dict) -> int:
    """Fee = sum of inputs - sum of outputs (for non-coinbase).

    Integers only: there are no fractions in money. float does not represent
    amounts above 2^53 exactly, so a fee computed in float is positive on some
    nodes and zero on others (same input, different rounding).
    """
    if tx.get("type") == "coinbase":
        return 0
    total_in = sum(int(utxo[(i["txid"], int(i["vout"]))]["value"])
                   for i in tx.get("inputs", []))
    total_out = sum_outputs(tx)
    return total_in - total_out


def tx_fee_safe(tx: dict, utxo: dict) -> int | None:
    """Fee or None if the input is already spent/malformed (no exception)."""
    try:
        return tx_fee(tx, utxo)
    except (KeyError, TypeError, ValueError):
        return None


def make_coinbase(height: int, address: str, value: int = COINBASE_VALUE,
                  chain: str | None = None) -> dict:
    return make_coinbase_outputs(height, [{"value": value, "address": address}],
                                 chain=chain)


def make_coinbase_outputs(height: int, outputs: list[dict],
                          chain: str | None = None) -> dict:
    """Coinbase with an arbitrary set of outputs (master + worker)."""
    tx = {
        "version": consensus.TX_VERSION,
        "type": "coinbase",
        "height": int(height),
        "inputs": [{"coinbase": f"block-{int(height):06d}"}],
        "outputs": [canonical_output(
            dict(o) if "policy" in o else
            {"value": int(o["value"]), "address": o["address"]})
            for o in outputs],
    }
    if chain is not None:
        tx["chain"] = str(chain)
    return tx


_CHAIN_NAMES: dict[str, str] = {}


def chain_name(element_dir: str) -> str:
    """Chain name - the system fixed by the first block.

    One key store per node, so the address is one across all chains. Without a
    chain tag in the transaction body a signed transfer valid on Cu was also
    valid on Fe: a coinbase of the same height matches byte for byte, and a UTXO
    with the same txid exists on both chains (audit 19, C-01).

    The name is taken from the block file name (`NNNNNN_<system>_<n>.zip`), not
    from the directory: the directory is storage, while the system is written
    into the header and block_id. While the chain is empty - the directory name
    (for the master that is results/<system>). The result is cached: the chain system never changes.
    """
    key = os.path.abspath(str(element_dir))
    cached = _CHAIN_NAMES.get(key)
    if cached:
        return cached
    value = None
    try:
        with os.scandir(blocks_dir(str(element_dir))) as it:
            for entry in it:
                m = BLOCK_NAME_RE.match(entry.name)
                if m:
                    value = m.group(2)
                    break
    except OSError:
        pass
    if not value:
        # While the chain is empty the name is temporary: do NOT cache it, otherwise
        # the first block with another system would leave the directory name in cache forever.
        return os.path.basename(os.path.normpath(str(element_dir)))
    _CHAIN_NAMES[key] = value
    return value


def make_transfer(inputs: list[dict], outputs: list[dict],
                  chain: str | None = None) -> dict:
    tx = {
        "version": consensus.TX_VERSION,
        "type": "transfer",
        "inputs": [{"txid": i["txid"], "vout": int(i["vout"])} for i in inputs],
        "outputs": [canonical_output(o) for o in outputs],
    }
    if chain is not None:
        tx["chain"] = str(chain)
    return tx


STATE_PATH_RE = re.compile(r"^blobs/[0-9a-f]{64}\.wfn$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
# Address - bech32 (dft1...) from sha256 of the public key: the checksum
# catches a typo before sending. It used to be "64 hex" - a typo led to burned
# coins. Quick shape check: 32-byte payload -> 52 characters + 6 checksum.
ADDRESS_RE = re.compile(r"^dft1[0-9ac-hj-np-z]{58}$")
# Ed25519 public key in hex - 32 bytes.
KEY_RE = re.compile(r"^[0-9a-f]{64}$")


def _input_key(item) -> tuple[str, int] | None:
    """Input key (txid, vout) or None if the fields are malformed.

    `vout: null` in a block used to raise TypeError instead of a verdict (audit 7, M1).
    """
    if not isinstance(item, dict):
        return None
    tid, vout = item.get("txid"), item.get("vout")
    if not isinstance(tid, str) or not SHA_RE.match(tid):
        return None
    if type(vout) is not int or vout < 0:
        return None
    return (tid, vout)


# ---------- output policy (v2) ----------
# An output is {value, policy}. A policy is a small descriptor with a fixed
# set of types; it is NOT a stack interpreter, so every condition is checked
# by one function and has no side effects.
#   p2pkh     - signature by the key whose sha256 equals address;
#   m_of_n    - m signatures out of n listed keys;
#   timelock  - do not spend before height not_before, inside - another policy.

def output_owners(output: dict) -> set[str]:
    """Who can spend this output (addresses from the policy; legacy - address)."""
    if not isinstance(output, dict):
        return set()
    owners = policy_addresses(output.get("policy") or {})
    if not owners and isinstance(output.get("address"), str):
        owners = {output["address"]}
    return owners


def canonical_output(out):
    """Output in canonical form {value, policy}.

    Legacy {value, address} (before v2) is converted to p2pkh - only
    constructors and write_block do that; a block and txid have exactly one form.
    """
    if not isinstance(out, dict) or "policy" in out:
        return out
    addr = out.get("address")
    if isinstance(addr, str) and "value" in out:
        return {"value": out.get("value"),
                "policy": {"type": "p2pkh", "address": addr}}
    return out


def is_address(value) -> bool:
    """Address with a checksum (bech32, hrp=dft)."""
    return crypto.address_is_valid(value)


def policy_addresses(policy) -> set[str]:
    """Addresses (key sha256) that can spend an output under this policy."""
    if not isinstance(policy, dict):
        return set()
    kind = policy.get("type")
    if kind == "p2pkh":
        addr = policy.get("address")
        return {addr} if isinstance(addr, str) else set()
    if kind == "m_of_n":
        out = set()
        for key in policy.get("keys") or []:
            try:
                out.add(crypto.address_from_public(bytes.fromhex(str(key))))
            except (ValueError, TypeError):
                continue
        return out
    if kind == "timelock":
        return policy_addresses(policy.get("inner"))
    if kind == "hashlock":
        return policy_addresses(policy.get("inner"))
    if kind == "or":
        out = set()
        for branch in policy.get("branches") or []:
            out |= policy_addresses(branch)
        return out
    return set()


def primary_address(policy) -> str:
    """Address for the column/display: p2pkh has one, the others do not."""
    if isinstance(policy, dict) and policy.get("type") == "p2pkh":
        addr = policy.get("address")
        return addr if isinstance(addr, str) else ""
    return ""


HTLC_DOMAIN = b"cp2k-htlc-v1\x00"


def htlc_hash(preimage: bytes) -> str:
    """Secret hash for hashlock: sha256 with the protocol domain."""
    return hashlib.sha256(HTLC_DOMAIN + preimage).hexdigest()


def policy_problems(policy, depth: int = 0) -> list[str]:
    """Policy schema. Everything unknown is rejected - there are no "non-standard" outputs."""
    if not isinstance(policy, dict):
        return ["output without policy"]
    if depth > consensus.POLICY_MAX_DEPTH:
        return ["policy: nesting too deep"]
    if depth == 0:
        try:
            if len(json.dumps(policy, sort_keys=True)) > consensus.POLICY_MAX_BYTES:
                return ["policy: too large"]
        except (TypeError, ValueError):
            return ["policy: not serializable"]
    kind = policy.get("type")
    if kind == "p2pkh":
        extra = set(policy) - {"type", "address"}
        if extra:
            return [f"policy p2pkh: extra fields {sorted(extra)}"]
        addr = policy.get("address")
        if not isinstance(addr, str) or not ADDRESS_RE.match(addr):
            return ["policy p2pkh: address must be dft1... (bech32, 32 bytes)"]
        if not crypto.address_is_valid(addr):
            return ["policy p2pkh: bad address checksum"]
        return []
    if kind == "m_of_n":
        extra = set(policy) - {"type", "m", "keys"}
        if extra:
            return [f"policy m_of_n: extra fields {sorted(extra)}"]
        keys = policy.get("keys")
        m = policy.get("m")
        if not isinstance(keys, list) or not 1 <= len(keys) <= consensus.POLICY_MAX_KEYS:
            return [f"policy m_of_n: number of keys must be 1.."
                    f"{consensus.POLICY_MAX_KEYS}"]
        if type(m) is not int or not 1 <= m <= len(keys):
            return [f"policy m_of_n: m={m!r} outside 1..{len(keys)}"]
        problems, seen = [], set()
        for key in keys:
            if not isinstance(key, str) or not KEY_RE.match(key.lower()):
                problems.append("policy m_of_n: key must be 64 hex of a public key")
                continue
            if key.lower() in seen:
                problems.append("policy m_of_n: duplicate key")
            seen.add(key.lower())
        return problems[:4]
    if kind == "timelock":
        extra = set(policy) - {"type", "not_before", "inner"}
        if extra:
            return [f"policy timelock: extra fields {sorted(extra)}"]
        nb = policy.get("not_before")
        if (type(nb) is not int or not 0 <= nb <= consensus.POLICY_MAX_NOT_BEFORE):
            return [f"policy timelock: not_before {nb!r} outside "
                    f"0..{consensus.POLICY_MAX_NOT_BEFORE}"]
        return policy_problems(policy.get("inner"), depth + 1)
    if kind == "hashlock":
        extra = set(policy) - {"type", "hash", "inner"}
        if extra:
            return [f"policy hashlock: extra fields {sorted(extra)}"]
        digest = policy.get("hash")
        if not isinstance(digest, str) or not SHA_RE.match(digest.lower()):
            return ["policy hashlock: hash must be sha256 (64 hex)"]
        return policy_problems(policy.get("inner"), depth + 1)
    if kind == "or":
        extra = set(policy) - {"type", "branches"}
        if extra:
            return [f"policy or: extra fields {sorted(extra)}"]
        branches = policy.get("branches")
        if (not isinstance(branches, list) or not branches
                or len(branches) > consensus.POLICY_MAX_BRANCHES):
            return [f"policy or: number of branches must be 1.."
                    f"{consensus.POLICY_MAX_BRANCHES}"]
        problems = []
        for idx, branch in enumerate(branches):
            for p in policy_problems(branch, depth + 1):
                problems.append(f"policy or[{idx}]: {p}")
        return problems[:4]
    return [f"policy: unknown type {kind!r}"]


def policy_label(policy) -> str:
    """Short human-readable policy description for logs and the panel."""
    if not isinstance(policy, dict):
        return "?"
    kind = policy.get("type")
    if kind == "p2pkh":
        return f"p2pkh {str(policy.get('address'))[:16]}..."
    if kind == "m_of_n":
        return f"{policy.get('m')}-of-{len(policy.get('keys') or [])}"
    if kind == "timelock":
        return (f"timelock >={policy.get('not_before')} -> "
                f"{policy_label(policy.get('inner'))}")
    if kind == "hashlock":
        return f"hashlock {str(policy.get('hash'))[:12]}... -> " \
               f"{policy_label(policy.get('inner'))}"
    if kind == "or":
        return "or(" + " | ".join(policy_label(b)
                                  for b in policy.get("branches") or []) + ")"
    return str(kind)


def _policy_or_legacy(info: dict) -> dict:
    """Policy from a UTXO entry; old entries (no policy) - p2pkh by address."""
    policy = info.get("policy") if isinstance(info, dict) else None
    if isinstance(policy, dict):
        return policy
    addr = info.get("address") if isinstance(info, dict) else ""
    return {"type": "p2pkh", "address": addr if isinstance(addr, str) else ""}


def policy_spendable(policy, addresses: set[str], height: int,
                     secrets: dict | None = None) -> bool:
    """Can a set of addresses spend the output at this height.

    secrets - {sha256 preimage (hex): preimage (hex)}: without a secret the
    hashlock branch cannot be chosen, but the timelock refund branch remains.
    """
    if not isinstance(policy, dict):
        return False
    kind = policy.get("type")
    if kind == "p2pkh":
        return policy.get("address") in addresses
    if kind == "m_of_n":
        have = 0
        for key in policy.get("keys") or []:
            try:
                if crypto.address_from_public(bytes.fromhex(str(key))) in addresses:
                    have += 1
            except (ValueError, TypeError):
                continue
        return have >= int(policy.get("m") or 0)
    if kind == "timelock":
        try:
            nb = int(policy.get("not_before"))
        except (TypeError, ValueError):
            return False
        if height is None or height < nb:
            return False
        return policy_spendable(policy.get("inner"), addresses, height, secrets)
    if kind == "hashlock":
        digest = str(policy.get("hash") or "").lower()
        if not (secrets or {}).get(digest):
            return False
        return policy_spendable(policy.get("inner"), addresses, height, secrets)
    if kind == "or":
        return any(policy_spendable(branch, addresses, height, secrets)
                   for branch in policy.get("branches") or [])
    return False


def _witness_entries(inp: dict) -> list[dict]:
    """Input signatures: witness list or legacy public_key/signature."""
    witness = inp.get("witness")
    if isinstance(witness, list):
        return [w for w in witness if isinstance(w, dict)]
    if inp.get("public_key") and inp.get("signature"):
        return [{"key": inp.get("public_key"),
                 "signature": inp.get("signature")}]
    return []


def _policy_uses_hashlock(policy) -> bool:
    if not isinstance(policy, dict):
        return False
    kind = policy.get("type")
    if kind == "hashlock":
        return True
    if kind == "timelock":
        return _policy_uses_hashlock(policy.get("inner"))
    if kind == "or":
        return any(_policy_uses_hashlock(b)
                   for b in policy.get("branches") or [])
    return False


def witness_problems(policy, inp: dict, tid_hex: str, height: int | None,
                     top: bool = True) -> tuple[list[str], int]:
    """Checks input signatures against the policy. Returns (problems, errors)."""
    if not isinstance(policy, dict):
        return ["input: no policy"], 0
    kind = policy.get("type")
    if top:
        # Extra fields are a sign of confusion (branch for non-or, preimage without
        # hashlock): such input must not enter a block, otherwise witness bloats.
        if "branch" in inp and kind != "or":
            return ["branch given, but the policy is not or"], 0
        if "preimage" in inp and not _policy_uses_hashlock(policy):
            return ["preimage given, but the policy has no hashlock"], 0
    if kind == "timelock":
        nb = int(policy.get("not_before") or 0)
        h = int(height or 0)
        if h < nb:
            return [f"timelock: spendable from height {nb} (now {h})"], 0
        return witness_problems(policy.get("inner"), inp, tid_hex, height,
                                top=False)
    if kind == "hashlock":
        try:
            pre = bytes.fromhex(str(inp.get("preimage") or ""))
        except (ValueError, TypeError):
            return ["hashlock: preimage required (32 bytes hex)"], 0
        if len(pre) != consensus.POLICY_PREIMAGE_BYTES:
            return ["hashlock: preimage must be 32 bytes"], 0
        if htlc_hash(pre) != str(policy.get("hash") or "").lower():
            return ["hashlock: preimage does not match hash"], 0
        return witness_problems(policy.get("inner"), inp, tid_hex, height,
                                top=False)
    if kind == "or":
        branches = policy.get("branches") or []
        branch = inp.get("branch")
        if type(branch) is not int or not 0 <= branch < len(branches):
            return [f"or: branch 0..{len(branches) - 1} required"], 0
        return witness_problems(branches[branch], inp, tid_hex, height,
                                top=False)

    entries = _witness_entries(inp)
    if not entries:
        return ["input without signature"], 0
    msg = bytes.fromhex(tid_hex)
    problems, bad = [], 0

    def _check(key_hex, sig_hex, expected_address: str | None = None):
        nonlocal bad
        try:
            key = bytes.fromhex(str(key_hex))
            sig = bytes.fromhex(str(sig_hex))
        except (ValueError, TypeError):
            problems.append("input: key/signature is not hex")
            bad += 1
            return False
        if len(key) != 32 or len(sig) != 64:
            problems.append("input: bad key/signature length")
            bad += 1
            return False
        if expected_address is not None:
            if crypto.address_from_public(key) != expected_address:
                problems.append("input: key does not match the address")
                bad += 1
                return False
        if not crypto.verify(key, msg, sig):
            problems.append("input: bad signature")
            bad += 1
            return False
        return True

    if kind == "p2pkh":
        if len(entries) != 1:
            return ["p2pkh: exactly one signature required"], bad
        if not _check(entries[0].get("key"), entries[0].get("signature"),
                      policy.get("address")):
            return problems, bad
        return [], 0

    if kind == "m_of_n":
        keys = {str(k).lower() for k in policy.get("keys") or []}
        seen, valid = set(), 0
        for entry in entries:
            key = str(entry.get("key") or "").lower()
            if key not in keys:
                problems.append("m_of_n: signed by a key not in the policy")
                bad += 1
                continue
            if key in seen:
                problems.append("m_of_n: the key signed twice")
                bad += 1
                continue
            seen.add(key)
            if _check(key, entry.get("signature")):
                valid += 1
        if valid < int(policy.get("m") or 0):
            problems.append(f"m_of_n: {valid} signatures, "
                            f"{policy.get('m')}")
        return problems, bad

    return [f"input: unknown policy type {kind!r}"], bad


def invalid_outputs(tx: dict) -> list[str]:
    """Outputs: a finite positive number and a non-empty address (as in Bitcoin).

    Without this a negative value in one output is offset by a large positive one
    in another: inputs == outputs while money is created. NaN/Infinity pass any
    comparison and poison balances.
    """
    outputs = tx.get("outputs")
    if not isinstance(outputs, list):
        return ["outputs is not a list"]
    if len(outputs) > MAX_OUTPUTS_PER_TX:
        return [f"{len(outputs)} outputs > {MAX_OUTPUTS_PER_TX}"]
    problems = []
    for vout, out in enumerate(outputs):
        if not isinstance(out, dict):
            problems.append(f"output {vout}: not an object")
            continue
        value = out.get("value")
        if type(value) is not int:
            problems.append(f"output {vout}: value {value!r} is not an integer")
        elif value <= 0:
            problems.append(f"output {vout}: value {value} must be > 0")
        elif value > consensus.MAX_OUTPUT_VALUE:
            problems.append(f"output {vout}: value {value} is above the limit "
                            f"{consensus.MAX_OUTPUT_VALUE}")
        problems.extend(f"output {vout}: {p}"
                        for p in policy_problems(out.get("policy")))
    return problems


def coinbase_cap(n_atoms: int | None, block_fee: int) -> int:
    """Block coinbase cap: subsidy + actual block fees.

    One function for all checks: `_check_txs` used `subsidy_for(n_atoms)` while
    `verify_chain` used the constant `COINBASE_VALUE`. The numbers match now, but
    a change of emission would split the rules and the network would fork
    (audit 6, F10).
    """
    subsidy = subsidy_for(n_atoms) if n_atoms else COINBASE_VALUE
    return int(subsidy) + int(block_fee)


def sum_outputs(tx: dict) -> int:
    """Sum of outputs, robust to garbage: a non-int counts as 0 (the block is
    rejected by invalid_outputs anyway, but a NaN must not raise here)."""
    total = 0
    for out in tx.get("outputs") or []:
        if isinstance(out, dict) and type(out.get("value")) is int:
            total += out["value"]
    return total


# Numeric fields of dft.json that must be FINITE. NaN/Inf pass any comparison
# (abs(nan - x) > tol -> False), so a tinted block with NaN "agrees" with any
# recomputation, enters the chain and corrupts the MACE dataset (NaN loss). The
# money path is sealed by integers; physics is not.
DFT_FINITE_FIELDS = (
    "energy_ev", "homo_lumo_gap_ev", "magnetic_moment",
    "dipole_total_debye", "e_binding_per_atom_ev", "e_isolated_atom_ev",
)


def _is_finite_number(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(float(value)))


def dft_number_problems(dft: dict) -> list[str]:
    """Non-numeric/non-finite values in dft.json: energy, observables, forces."""
    if not isinstance(dft, dict):
        return ["dft.json is not an object"]
    problems = []
    for key in DFT_FINITE_FIELDS:
        value = dft.get(key)
        if value is None:
            continue                     # optional field
        if not _is_finite_number(value):
            problems.append(f"dft.json: {key} is not a finite number")
    # Energy in two units must agree: otherwise the block "energy" is a set of
    # inconsistent numbers (audit 14, H-03).
    eh, ev = dft.get("energy_hartree"), dft.get("energy_ev")
    if _is_finite_number(eh) and _is_finite_number(ev):
        if abs(float(eh) * consensus.HARTREE_TO_EV - float(ev)) > 0.02:
            problems.append("dft.json: energy_hartree does not agree with energy_ev")
    dipole = dft.get("dipole_debye")
    if dipole is not None:
        if not isinstance(dipole, list) or len(dipole) != 3 \
                or not all(_is_finite_number(x) for x in dipole):
            problems.append("dft.json: dipole_debye is not 3 finite numbers")
    forces = dft.get("forces_ev_ang")
    if forces is not None:
        if not isinstance(forces, list):
            problems.append("dft.json: forces_ev_ang is not a list")
        else:
            for idx, row in enumerate(forces):
                if not isinstance(row, list) or len(row) != 3 \
                        or not all(_is_finite_number(x) for x in row):
                    problems.append(f"dft.json: forces of atom {idx} are not 3 finite numbers")
                    break
    return problems


def merkle_root(leaves: list[bytes]) -> str:
    """Merkle root with domain separation of leaves and nodes."""
    if not leaves:
        return hashlib.sha256(b"cp2k-merkle-empty").hexdigest()
    level = [hashlib.sha256(b"\x00" + leaf).digest() for leaf in leaves]
    while len(level) > 1:
        if len(level) % 2:
            level.append(level[-1])
        level = [hashlib.sha256(b"\x01" + level[i] + level[i + 1]).digest()
                 for i in range(0, len(level), 2)]
    return level[0].hex()


def tx_root_of(txs: list[dict]) -> str:
    """Merkle root of txids. A malformed txid does not crash the check but gives a mismatch.

    bytes.fromhex("zz") used to raise ValueError straight out of verify_chain -
    an exception instead of a verdict (audit 8, M1).
    """
    leaves = []
    for tx in txs:
        tid = tx.get("txid") or txid_of(tx)
        try:
            leaves.append(bytes.fromhex(tid))
        except (TypeError, ValueError):
            leaves.append(b"\x00" * 32)     # certainly not equal to tx_root
    return merkle_root(leaves)


def dft_sha256(dft: dict) -> str:
    """Commitment to dft.json: the strict binary canon, not JSON text."""
    return hashlib.sha256(b"cp2k-dft-v2\x00"
                          + wire.encode(dft or {})).hexdigest()


def geometry_seed(prev_id: str, nonce: int) -> int:
    """Geometry seed: depends on the previous block content and the nonce.

    Editing any field of block N changes block_id(N), hence seed(N+1): the old
    wfn for N+1 no longer matches the geometry and must be recomputed.
    Rewriting K blocks costs K DFT runs.
    """
    h = hashlib.sha256(b"cp2k-geom-v1\x00"
                       + bytes.fromhex(prev_id or ZERO_HASH)
                       + int(nonce).to_bytes(8, "little")).digest()
    return int.from_bytes(h, "big")


def block_id_of(header: dict) -> str:
    """block_id = sha256("cp2k-block-v3\0" + wire(header without block_id)).

    Binary canon (src/wire.py, docs/FORMAT.md): float in nano-units truncated,
    -0.0 = 0, map keys sorted, NaN/Inf forbidden. The same header gives one
    block_id in any implementation on any machine.
    """
    body = {k: v for k, v in header.items() if k != "block_id"}
    return hashlib.sha256(b"cp2k-block-v3\x00" + wire.encode(body)).hexdigest()


def expected_geometry(header: dict) -> np.ndarray:
    """Which geometry a block must have for its prev_id/nonce/parameters."""
    import structure_generator

    comp = header.get("composition")
    if not isinstance(comp, dict) or not comp:
        comp = {str(header.get("system") or "X"): 1}
    comp = {str(k): int(v) for k, v in comp.items()}
    # Not `or 2.0`: an empty string/None means the field is absent, while an
    # explicit zero is a header error and must not be replaced by a default (audit 8, L3).
    raw_diameter = header.get("atom_diameter")
    cfg = {"atom_diameter": 2.0 if raw_diameter in (None, "")
           else float(raw_diameter),
           "composition": comp}
    return structure_generator.generate_for_seed(
        geometry_seed(str(header["prev_id"]), int(header["nonce"])),
        int(header["n_atoms"]), int(header["dim"]), cfg)


_BLOCK_ID_CACHE: dict[tuple, str] = {}


def _block_id_of_file(path: str) -> str:
    st = os.stat(path)
    key = (path, st.st_mtime_ns, st.st_size)
    if key in _BLOCK_ID_CACHE:
        return _BLOCK_ID_CACHE[key]
    try:
        with zipfile.ZipFile(path) as z:
            header = (json.loads(z.read(HEADER_NAME).decode("utf-8"))
                      if HEADER_NAME in set(z.namelist()) else {})
        bid = str(header.get("block_id") or "")
    except Exception:  # noqa: BLE001
        bid = ""
    _BLOCK_ID_CACHE[key] = bid
    return bid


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


def block_name(seq: int, element: str, n_atoms: int) -> str:
    return f"{seq:06d}_{element}_{int(n_atoms)}.zip"


def read_block_txs(path: str) -> list[dict]:
    txs = []
    with zipfile.ZipFile(path) as z:
        _zip_guard(z)
        for name in sorted(z.namelist()):
            if name.startswith("tx-") and name.endswith(".json"):
                tx = json.loads(_read_member(z, name).decode("utf-8"))
                tx["_file"] = name
                txs.append(tx)
    return txs


# Blocks that cannot be read (broken zip, truncated write) must not silently
# drop out of the UTXO set: the master would build on a wrong view.
BROKEN_BLOCKS: set[str] = set()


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


def blocks_on_disk(element_dir: str) -> list[dict]:
    """Blocks from the FILES in blocks/, without the SQLite index.

    Needed for independent verification: `utxo_set_files` used to take the block
    list from the index, so a corrupted index made the "independent" recomputation
    walk the same wrong list (audit 9, L3).
    """
    out: list[dict] = []
    try:
        entries = os.scandir(blocks_dir(element_dir))
    except OSError:
        return out
    with entries:
        for entry in entries:
            try:
                if not entry.is_file():
                    continue
            except OSError:
                continue
            m = BLOCK_NAME_RE.match(entry.name)
            if not m:
                continue
            out.append({"seq": int(m.group(1)), "system": m.group(2),
                        "n_atoms": int(m.group(3)),
                        "path": os.path.join(blocks_dir(element_dir), entry.name),
                        "name": entry.name})
    out.sort(key=lambda b: (b["seq"], b["name"]))
    return out


def utxo_set_files(element_dir: str, before_seq: int | None = None) -> dict:
    """The same UTXO, recomputed ONLY from block files.

    Needed for independent verification and parity mode: the index is derived,
    and an error in it must be caught by someone who does not use it. Therefore
    the block list here comes from the directory (blocks_on_disk), not the index.
    """
    utxo = {}
    for b in blocks_on_disk(element_dir):
        if before_seq is not None and b["seq"] >= int(before_seq):
            break
        try:
            txs = read_block_txs(b["path"])
        except Exception as e:  # noqa: BLE001
            BROKEN_BLOCKS.add(b["path"])
            print(f"[Chain] FAIL block {b['name']} is unreadable ({e}) - "
                  f"new blocks cannot be built, verify_chain/recovery needed")
            continue
        for tx in txs:
            txid = tx.get("txid") or txid_of(tx)
            if tx.get("type") != "coinbase":
                for i in tx.get("inputs", []):
                    key = _input_key(i)
                    if key is not None:
                        utxo.pop(key, None)
            for vout, out in enumerate(tx.get("outputs") or []):
                if not isinstance(out, dict):
                    continue
                policy = out.get("policy")
                utxo[(txid, vout)] = {
                    "value": out.get("value") if type(out.get("value")) is int else 0,
                    "address": primary_address(policy),
                    "addresses": sorted(policy_addresses(policy)),
                    "policy": policy if isinstance(policy, dict) else {},
                    "height": b["seq"],
                    "coinbase": tx.get("type") == "coinbase",
                }
    return utxo


def available_utxos(element_dir: str, addresses: set[str],
                    confirmations: int = DEFAULT_CONFIRMATIONS,
                    height: int | None = None,
                    secrets: dict | None = None) -> list[dict]:
    """Outputs available at `height` (height + confirmations <= the new block height).

    secrets - preimages: without them a hashlock branch is not considered available.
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
        out.append({"txid": txid, "vout": vout, **info})
    return out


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
def _parse_iso(value: str) -> bool:
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        return True
    except (TypeError, ValueError):
        return False


# ---------- Block header schema v2 (consensus) ----------
HEADER_FIELDS = frozenset({
    "version", "seq", "system", "composition", "chemistry", "charge",
    "multiplicity", "n_atoms", "dim", "atom_diameter",
    "prev_id", "created_at", "state_sha256", "state_path", "cp2k_version",
    "cp2k_build", "cp2k_params", "tx_root", "nonce", "dft_sha256", "geom_version",
    "block_id",
})
REQUIRED_CP2K_PARAMS = ("cutoff", "rel_cutoff", "eps_default", "eps_scf",
                        "max_scf", "min_cell_size", "cell_padding_frac",
                        "cell_max_factor", "box_padding")
# system is the chain slug (results directory), not a chemical symbol:
# cu, cu3, al2o3, cu10-tpl. The display formula is derived from composition.
SYSTEM_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,63}$")
SYMBOL_RE = re.compile(r"^[A-Z][a-z]?$")
# 000001_cu_2.zip / 000001_al2o3_10.zip: the slug may contain . _ -, so it is
# taken greedily and n_atoms is the last _<number>.zip.
# Six digits are a minimum, not a maximum: at block 1 000 000 the name became
# 7 digits and stopped being found (audit 19, M-02).
BLOCK_NAME_RE = re.compile(r"^(\d{6,})_(.+)_(\d+)\.zip$")
MAX_NONCE = 2 ** 64 - 1

# Content limits: a legitimate block is units to tens of KB.
# Records in a zip = header + dft + coinbase + transfers. The transfer count
# is set by consensus (MAX_TXS_PER_BLOCK), so the record limit is DERIVED
# from it: it used to be 64 with 2000 allowed - a block with 62+ transfers was
# written but not readable by its own guard, went to .bad and stopped the chain
# forever (audit 8, H1).
MAX_BLOCK_ENTRIES = MAX_TXS_PER_BLOCK + 3
# The zip byte limit alone does not stop a JSON bomb: a 4 KB zip with a
# million {} in outputs expands into hundreds of MB of Python objects (audit 10, H1).
# So both each file and the element count per transaction are limited.
MAX_BLOCK_UNPACKED = 32 * 1024 * 1024    # total unpacked size
MAX_HEADER_BYTES = 64 * 1024             # header.json
MAX_DFT_BYTES = 4 * 1024 * 1024          # dft.json (n=2000: geometry+forces ~1 MB)
MAX_TX_BYTES = 512 * 1024                # one tx-*.json
# Consensus: how many inputs/outputs one transaction may have. Without it a
# tx with 10^6 inputs forced iterating them and (in the mempool) checking
# signatures (audit 10, H2).
MAX_INPUTS_PER_TX = 512
MAX_OUTPUTS_PER_TX = 512
# Problem list cap: one garbage block must not generate millions of lines
# (memory and log).
MAX_TX_PROBLEMS = 200
# Early exit: a valid tx has no bad signatures, so after several failures
# checking the remaining inputs is pointless. Without it 512 inputs = 512 full
# Ed25519 checks (~2.4 s CPU) per /tx/submit (audit 12, H-02).
MAX_BAD_SIGNATURES = 16
# Allowed transaction fields. Any "own" field (for example 8 MB of padding)
# changes txid and bloats the block: such a tx must be rejected, not take
# space in the mempool and in the zip (audit 11, F-01/M3).
TX_ALLOWED_KEYS = frozenset({"version", "type", "inputs", "outputs", "txid",
                             "height", "chain"})
TX_INPUT_KEYS = frozenset({"txid", "vout", "public_key", "signature",
                           "witness", "branch", "preimage", "coinbase"})
TX_WITNESS_KEYS = frozenset({"key", "signature"})
TX_OUTPUT_KEYS = frozenset({"value", "policy"})


def tx_shape_problems(tx) -> list[str]:
    """Transaction shape: only known top-level fields."""
    if not isinstance(tx, dict):
        return ["tx is not an object"]
    if tx.get("type") not in ("transfer", "coinbase"):
        return [f"unknown transaction type {tx.get('type')!r}"]
    problems = []
    if tx.get("version") != consensus.TX_VERSION:
        problems.append(f"version {tx.get('version')!r} != "
                        f"{consensus.TX_VERSION}")
    allowed = TX_ALLOWED_KEYS if tx.get("type") == "coinbase" else \
        (TX_ALLOWED_KEYS - {"height"})
    extra = set(tx) - allowed - {"_file"}
    if extra:
        problems.append(f"unknown transaction fields: {sorted(extra)}")
    for i in tx.get("inputs") or []:
        if isinstance(i, dict):
            extra_i = set(i) - TX_INPUT_KEYS
            if extra_i:
                problems.append(f"unknown input fields: {sorted(extra_i)}")
            witness = i.get("witness")
            if witness is not None:
                if not isinstance(witness, list) or len(witness) > consensus.POLICY_MAX_KEYS:
                    problems.append("witness: a list of signatures is required")
                else:
                    for w in witness:
                        if not isinstance(w, dict):
                            problems.append("witness: item is not an object")
                            continue
                        extra_w = set(w) - TX_WITNESS_KEYS
                        if extra_w:
                            problems.append(
                                f"unknown witness fields: {sorted(extra_w)}")
            branch = i.get("branch")
            if branch is not None and type(branch) is not int:
                problems.append("branch is not an integer")
            preimage = i.get("preimage")
            if preimage is not None and (
                    not isinstance(preimage, str)
                    or not KEY_RE.match(preimage.lower())):
                problems.append("preimage must be 32 bytes hex")
    for o in tx.get("outputs") or []:
        if isinstance(o, dict):
            extra_o = set(o) - TX_OUTPUT_KEYS
            if extra_o:
                problems.append(f"unknown output fields: {sorted(extra_o)}")
    chain_id = tx.get("chain")
    if not isinstance(chain_id, str) or not SYSTEM_RE.fullmatch(chain_id):
        problems.append(f"chain {chain_id!r} is not a system name")
    return problems


def tx_wire_size(tx: dict) -> int:
    """Size of the tx in the same serialization it gets in a block."""
    return len(json.dumps(tx, ensure_ascii=False, separators=(",", ":")))


def _is_number(value) -> bool:
    return (type(value) is int or type(value) is float) and \
           not (isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))))


_BUILD_UNKNOWN_MARK = "build not specified"
_CHEM_STR_RE = re.compile(r"^[A-Za-z0-9_.+/-]{1,64}$")
CHEMISTRY_KEYS = frozenset({"basis", "potential", "valence"})


def _build_text_ok(build) -> bool:
    """cp2k_build is a printable build fingerprint of reasonable length.

    A global whitelist of two digests used to live here, so a block with a
    "local" build (local CP2K, cluster image) failed even its own check: after
    a restart the chain was declared broken, and a master with an unknown digest
    did not start at all. A build is now a property of the CHAIN: verify_chain
    requires all blocks of one chain to be computed by one build. Whether a
    build may join the network is decided by the node
    (cp2k_runner.cp2k_build_allowed + CP2K_ALLOW_BUILD), not by reading a block.
    """
    if not isinstance(build, str) or len(build) > 200:
        return False
    if not build:
        # An empty string means "build not recorded" (old blocks, tests, utilities).
        # The master always writes at least "<version> (build not specified)".
        return True
    return all(32 <= ord(ch) < 127 for ch in build)


def chemistry_problems(chem, composition=None) -> list[str]:
    """Strict check of the chemistry field: {element: basis, potential, valence}.

    Chemistry is part of consensus (v9). Basis and pseudopotential used to come
    only from each machine element catalogue: two masters with different
    catalogues computed different chemistry under the same block_id.
    """
    problems: list[str] = []
    if not isinstance(chem, dict) or not chem:
        return ["chemistry is not a non-empty object {element: {basis, potential, valence}}"]
    if len(chem) > 20:
        problems.append("chemistry: more than 20 elements")
    if isinstance(composition, dict) and composition and set(chem) != set(composition):
        problems.append(f"chemistry describes {sorted(chem)}, while composition is "
                        f"{sorted(composition)}")
    for sym, rec in chem.items():
        if not isinstance(sym, str) or not SYMBOL_RE.match(sym):
            problems.append(f"chemistry: {sym!r} is not a chemical symbol")
            continue
        if not isinstance(rec, dict):
            problems.append(f"chemistry.{sym} is not an object")
            continue
        extra = sorted(set(rec) - CHEMISTRY_KEYS)
        miss = sorted(CHEMISTRY_KEYS - set(rec))
        if extra or miss:
            problems.append(f"chemistry.{sym}: missing {miss}, extra {extra}")
            continue
        for key in ("basis", "potential"):
            if not isinstance(rec[key], str) or not _CHEM_STR_RE.match(rec[key]):
                problems.append(f"chemistry.{sym}.{key} {rec[key]!r} - "
                                f"invalid name (^[A-Za-z0-9_.+/-]{{1,64}}$)")
        val = rec["valence"]
        if type(val) is not int or not 1 <= val <= 120:
            problems.append(f"chemistry.{sym}.valence {val!r} is not an integer 1..120")
        elif isinstance(rec.get("potential"), str):
            m = re.search(r"-q(\d+)", rec["potential"])
            if m and int(m.group(1)) != val:
                problems.append(f"chemistry.{sym}: q{val} does not match "
                                f"potential {rec['potential']}")
    return problems


def _header_diameter_value(header: dict) -> float | None:
    """atom_diameter from the header as a number (for the dimension rule), or None."""
    try:
        value = float(header.get("atom_diameter"))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def validate_header(header: dict, *, expected_seq: int | None = None,
                    expected_system: str | None = None,
                    expected_n_atoms: int | None = None) -> list[str]:
    """Strict check of header.json v2. Returns a list of problems."""
    problems: list[str] = []
    if not isinstance(header, dict):
        return ["header is not an object"]

    keys = set(header)
    if keys != HEADER_FIELDS:
        missing = sorted(HEADER_FIELDS - keys)
        extra = sorted(keys - HEADER_FIELDS)
        problems.append(f"header field set violated: missing {missing}, extra {extra}")

    if type(header.get("version")) is not int or header["version"] != BLOCK_VERSION:
        problems.append(f"version {header.get('version')!r} != {BLOCK_VERSION}")

    seq = header.get("seq")
    if type(seq) is not int or seq < 1:
        problems.append(f"seq {seq!r} is not an integer >= 1")
    elif expected_seq is not None and seq != expected_seq:
        problems.append(f"seq {seq} != expected {expected_seq}")

    system = header.get("system")
    if not isinstance(system, str) or not SYSTEM_RE.match(system):
        problems.append(f"system {system!r} is not a slug ^[A-Za-z][A-Za-z0-9._-]{{0,63}}$")
    elif expected_system is not None and system != expected_system:
        problems.append(f"block system {system} != {expected_system}")

    n_atoms = header.get("n_atoms")
    if type(n_atoms) is not int or not 1 <= n_atoms <= consensus.MAX_N_ATOMS:
        problems.append(f"n_atoms {n_atoms!r} is not an integer 1..{consensus.MAX_N_ATOMS}")
    elif expected_n_atoms is not None and n_atoms != expected_n_atoms:
        problems.append(f"n_atoms {n_atoms} != expected {expected_n_atoms}")

    comp = header.get("composition")
    if not isinstance(comp, dict) or not comp:
        problems.append("composition is not a non-empty object")
    elif len(comp) > 20:
        problems.append("composition: more than 20 elements")
    else:
        total = 0
        for sym, cnt in comp.items():
            if not isinstance(sym, str) or not SYMBOL_RE.match(sym):
                problems.append(f"composition: {sym!r} is not a chemical symbol")
            if type(cnt) is not int or cnt < 1:
                problems.append(f"composition: {sym} count is not an integer >= 1")
            else:
                total += cnt
        if type(n_atoms) is int and total:
            # composition is the formula unit (Cu:1, Al2O3:5); n_atoms is a multiple of it
            if n_atoms % total:
                problems.append(f"n_atoms {n_atoms} is not a multiple of the formula ({total} atoms)")
            elif (type(seq) is int and seq >= 1 and type(n_atoms) is int
                  and 1 <= n_atoms <= consensus.MAX_N_ATOMS):
                # The cluster size is set by the network schedule, not by the block builder.
                # Without this check the "strict schedule" held only on the master: a peer
                # accepted any n (up to MAX_N_ATOMS) and the network could accumulate work
                # nobody else would reproduce.
                want = consensus.expected_n_atoms(seq - 1, total)
                if n_atoms != want:
                    problems.append(
                        f"n_atoms {n_atoms} != schedule {want} for height {seq}")

    # System chemistry is in the header (v9), hence in block_id: the same
    # element with another basis or potential is another chain, not "the same block".
    problems.extend(chemistry_problems(header.get("chemistry"), comp))

    # Charge is a chain property, multiplicity is a block property (it depends
    # on n): both are part of block_id, otherwise two nodes with different
    # settings would compute different systems as one "block" (audit 10, M1).
    charge = header.get("charge")
    if type(charge) is not int or not -20 <= charge <= 20:
        problems.append(f"charge {charge!r} is not an integer -20..20")
    mult = header.get("multiplicity")
    if type(mult) is not int or mult < 1:
        problems.append(f"multiplicity {mult!r} is not an integer >= 1")
    elif type(n_atoms) is int and not 1 <= mult <= n_atoms + 1:
        problems.append(f"multiplicity {mult} outside 1..{n_atoms + 1} for n={n_atoms}")

    dim = header.get("dim")
    if type(dim) is not int or dim not in consensus.DIM_CYCLE:
        problems.append(f"dim {dim!r} is not from the schedule {consensus.DIM_CYCLE}")
    elif type(seq) is int and seq >= 1:
        # v6: dimension is set by height, not by the master task counter.
        # v12: 2D is replaced by 3D if a flat cluster of this size does not fit the
        # cell - otherwise generation failed or atoms ended up outside the cell
        # (audit 19, H-04).
        fsize = (sum(v for v in comp.values()
                     if type(v) is int and v > 0)
                 if isinstance(comp, dict) else 1) or 1
        want_dim = consensus.dim_for_height(seq - 1,
                                            _header_diameter_value(header),
                                            fsize)
        if dim != want_dim:
            problems.append(f"dim {dim} != schedule {want_dim} for height {seq}")
    # Diameter is a STRING with exactly DIAMETER_DECIMALS digits: "2.560". A JSON
    # number cannot keep a trailing zero, so 2.56 / 2.560 / 2 would give different
    # block_ids for the same block.
    diam = header.get("atom_diameter")
    if not isinstance(diam, str):
        problems.append(f"atom_diameter {diam!r} is not a string "
                        f"(need \"2.560\": a JSON number keeps no trailing zero)")
    elif not consensus.DIAMETER_RE.match(diam):
        problems.append(f"atom_diameter {diam!r} needs the canonical spelling "
                        f"\"<integer>.{consensus.DIAMETER_DECIMALS} digits\", "
                        f"for example \"2.560\" (extra digits are dropped on write)")
    else:
        value = float(diam)
        if value < consensus.MIN_DIAMETER_ANG:
            problems.append(f"atom_diameter {diam} A is below the physical minimum "
                            f"{consensus.MIN_DIAMETER_ANG} A")

    prev = header.get("prev_id")
    if not isinstance(prev, str) or not SHA_RE.match(prev):
        problems.append("prev_id is not 64 hex")

    if not _parse_iso(header.get("created_at") or ""):
        problems.append("created_at is not ISO 8601 UTC")

    sha = header.get("state_sha256")
    if not isinstance(sha, str) or not SHA_RE.match(sha):
        problems.append("state_sha256 is not 64 hex")
    rel = header.get("state_path")
    if not isinstance(rel, str) or not STATE_PATH_RE.match(rel):
        problems.append("state_path is not blobs/<64hex>.wfn")

    version = header.get("cp2k_version")
    if not isinstance(version, str) or not version.strip():
        problems.append("cp2k_version is an empty string")
    build = header.get("cp2k_build")
    # The build is checked at the CHAIN level (verify_chain: all blocks by one
    # build), not by a global list at read time: otherwise a block built by a
    # cluster image is unreadable even by the node that wrote it.
    if not _build_text_ok(build):
        problems.append(f"cp2k_build {build!r} is not a build fingerprint "
                        f"(a printable string up to 200 characters)")
    params = header.get("cp2k_params")
    if not isinstance(params, dict) or not params:
        problems.append("cp2k_params is not a non-empty object")
    else:
        miss = [k for k in REQUIRED_CP2K_PARAMS if k not in params]
        if miss:
            problems.append(f"cp2k_params: missing keys {miss}")
        else:
            bad = consensus.profile_mismatch(params)
            if bad:
                problems.append("cp2k_params does not match the network profile: "
                                + "; ".join(bad[:4]))

    tx_root = header.get("tx_root")
    if not isinstance(tx_root, str) or not SHA_RE.match(tx_root):
        problems.append("tx_root is not 64 hex")

    nonce = header.get("nonce")
    if type(nonce) is not int or not 0 <= nonce <= MAX_NONCE:
        problems.append(f"nonce {nonce!r} is not an integer 0..2^64-1")

    dsha = header.get("dft_sha256")
    if not isinstance(dsha, str) or not SHA_RE.match(dsha):
        problems.append("dft_sha256 is not 64 hex")

    gv = header.get("geom_version")
    if type(gv) is not int:
        problems.append("geom_version is not an integer")
    else:
        # The generator is the only source of geometry: a block computed by another
        # generation of it cannot be reproduced (audit 10, L4).
        try:
            import structure_generator
            if gv != structure_generator.GEOM_VERSION:
                problems.append(f"geom_version {gv} != generator "
                                f"{structure_generator.GEOM_VERSION}")
        except Exception:  # noqa: BLE001
            pass



    bid = header.get("block_id")
    if not isinstance(bid, str) or not SHA_RE.match(bid):
        problems.append("block_id is not 64 hex")
    else:
        try:
            if block_id_of(header) != bid:
                problems.append("block_id does not match the header content")
        except Exception as e:  # noqa: BLE001
            problems.append(f"block_id cannot be computed: {e}")

    return problems


def _member_limit(name: str) -> int:
    if name == HEADER_NAME:
        return MAX_HEADER_BYTES
    if name == DFT_NAME:
        return MAX_DFT_BYTES
    return MAX_TX_BYTES


def _zip_guard(z: zipfile.ZipFile) -> None:
    """Quick cut by DECLARED sizes.

    The declared `file_size` is a hint: a zip header can be forged (100 bytes
    instead of GiB) and `z.read()` would unpack everything. The real protection
    is `_read_member()` below (reading with a cap).
    """
    infos = z.infolist()
    if len(infos) > MAX_BLOCK_ENTRIES:
        raise ValueError(f"block has {len(infos)} entries > {MAX_BLOCK_ENTRIES}")
    total = 0
    for info in infos:
        name = info.filename
        limit = _member_limit(name)
        if info.file_size > limit:
            raise ValueError(f"{name}: unpacked size {info.file_size} > {limit}")
        total += info.file_size
        if total > MAX_BLOCK_UNPACKED:
            raise ValueError("total unpacked block size is too large")


def _read_member(z: zipfile.ZipFile, name: str) -> bytes:
    """Reads an entry with a cap, not trusting the declared `file_size`.

    A zip bomb: a 261 KB archive with a lowered header unpacked to 510 MiB
    with one `z.read()` (audit 17, H-1).
    """
    limit = _member_limit(name)
    with z.open(name) as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{name}: unpacked size exceeds {limit} bytes")
    return data


def read_block_bytes(data: bytes) -> tuple[dict, dict, list[dict], set]:
    """Parses a zip block from memory (for peers and tests)."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        _zip_guard(z)
        names = set(z.namelist())
        header = (json.loads(_read_member(z, HEADER_NAME).decode("utf-8"))
                  if HEADER_NAME in names else {})
        dft = (json.loads(_read_member(z, DFT_NAME).decode("utf-8"))
               if DFT_NAME in names else {})
        txs = []
        for name in sorted(names):
            if name.startswith("tx-") and name.endswith(".json"):
                tx = json.loads(_read_member(z, name).decode("utf-8"))
                tx["_file"] = name
                txs.append(tx)
    return header, dft, txs, names


def read_block(path: str) -> tuple[dict, dict, list[dict], set]:
    """Returns (header, dft, txs, file names) from a zip block."""
    with open(path, "rb") as f:
        return read_block_bytes(f.read())


def _utxo_apply(utxo: dict, tx: dict, tid: str, height: int | None) -> None:
    """Adds transaction outputs to UTXO (a garbage value counts as zero)."""
    for vout, out in enumerate(tx.get("outputs") or []):
        if not isinstance(out, dict):
            continue
        policy = out.get("policy")
        utxo[(tid, vout)] = {
            "value": out["value"] if type(out.get("value")) is int else 0,
            "address": primary_address(policy),
            "addresses": sorted(policy_addresses(policy)),
            "policy": policy if isinstance(policy, dict) else {},
            "height": int(height or 0),
            "coinbase": tx.get("type") == "coinbase"}


def _check_txs(txs: list[dict], utxo: dict, label: str,
               add_outputs: bool = False,
               height: int | None = None,
               n_atoms: int | None = None,
               system: str | None = None) -> tuple[int, list[str]]:
    problems = []
    coinbases = [t for t in txs if t.get("type") == "coinbase"]
    if len(coinbases) != 1:
        problems.append(f"{label}: {len(coinbases)} coinbase transactions, 1 expected")
    transfers = [t for t in txs if t.get("type") != "coinbase"]
    if len(transfers) > MAX_TXS_PER_BLOCK:
        problems.append(f"{label}: {len(transfers)} transfers > {MAX_TXS_PER_BLOCK}")

    # Outputs are applied DURING the loop: a transaction may spend an output
    # of the previous transaction of THIS block (normal in Bitcoin). They used
    # to be added after the loop, so such a block failed its own check and went
    # to .bad even though the mempool assembled it.
    #
    # Do not spoil a foreign dict: the caller passes its own UTXO snapshot
    # (utxo_before), and it must stay unchanged. add_outputs=True is the UTXO
    # building mode (utxo_set), where mutation is the point.
    if add_outputs:
        work = utxo
    elif isinstance(utxo, chain_index.UtxoView):
        work = utxo.child()        # changes must not leak into the index
    else:
        work = dict(utxo)

    block_fee = 0
    seen_tids: set[str] = set()
    bad_sigs = 0
    for tx in txs:
        problems_before = len(problems)
        # Shape before any expensive checks: an unknown field is either garbage or
        # an attempt to bloat the block (audit 11, F-01).
        problems.extend(f"{label}: {p}" for p in tx_shape_problems(tx))
        if system is not None and tx.get("chain") != system:
            # Transaction for another chain: keep checking (a full problem list is
            # needed), but the block will be rejected anyway.
            problems.append(f"{label}: transaction from another chain "
                            f"({tx.get('chain')!r} != {system!r})")
        tid = tx.get("txid") or txid_of(tx)
        if tid != txid_of(tx):
            problems.append(f"{label}: txid does not match the content")
        if tid in seen_tids:
            # The same txid twice is either duplicate work or an attempt to bloat the
            # block (audit 7, L1).
            problems.append(f"{label}: txid {str(tid)[:12]}... repeats in the block")
        seen_tids.add(tid)
        problems.extend(f"{label}: {p}" for p in invalid_outputs(tx))
        outputs = tx.get("outputs")
        if not isinstance(outputs, list) or not outputs:
            problems.append(f"{label}: the transaction has no outputs")
        if tx.get("type") == "coinbase":
            # Coinbase input shape: exactly one {"coinbase": "block-NNNNNN"} and exactly
            # this height. 30k stubs bloated a block for nothing (audit 14, L-02).
            # (audit 14, L-02).
            cb_inputs = tx.get("inputs")
            want = f"block-{int(height):06d}" if height is not None else None
            if (not isinstance(cb_inputs, list) or len(cb_inputs) != 1
                    or not isinstance(cb_inputs[0], dict)
                    or set(cb_inputs[0]) != {"coinbase"}):
                problems.append(f"{label}: coinbase: exactly one input required "
                                f"{{\"coinbase\": \"block-NNNNNN\"}}")
            elif not isinstance(cb_inputs[0]["coinbase"], str):
                problems.append(f"{label}: coinbase.inputs[0].coinbase is not a string")
            elif want is not None and cb_inputs[0]["coinbase"] != want:
                problems.append(f"{label}: coinbase.inputs[0].coinbase "
                                f"{cb_inputs[0]['coinbase']!r} != {want!r}")
            _utxo_apply(work, tx, tid, height)
            continue

        inputs = tx.get("inputs")
        if not isinstance(inputs, list) or not inputs:
            # An empty transfer (0 inputs, 0 outputs) used to pass and gave a block of
            # garbage txs with the same txid (audit 7, L1).
            problems.append(f"{label}: the transfer has no inputs")
        elif len(inputs) > MAX_INPUTS_PER_TX:
            problems.append(f"{label}: {len(inputs)} inputs > {MAX_INPUTS_PER_TX}")
            continue
        total_in = 0
        for i in inputs or []:
            if bad_sigs >= MAX_BAD_SIGNATURES:
                problems.append(f"{label}: more than {MAX_BAD_SIGNATURES} bad signatures - "
                                f"verification stopped")
                break
            key = _input_key(i)
            if key is None:
                problems.append(f"{label}: input {str(i)[:40]}... is malformed "
                                f"(txid must be 64 hex and vout an integer >= 0)")
                continue
            if key not in work:
                problems.append(f"{label}: input {key} references an unknown/spent output")
                continue
            info = work.pop(key)
            total_in += info["value"]
            if (height is not None and info.get("coinbase")
                    and height - int(info.get("height") or 0) < COINBASE_MATURITY):
                problems.append(f"{label}: input {key} is an immature coinbase "
                                f"({height} - {info.get('height')} < {COINBASE_MATURITY})")

            policy = _policy_or_legacy(info)
            w_problems, w_bad = witness_problems(policy, i, tid, height)
            problems.extend(f"{label}: input {key}: {p}" for p in w_problems)
            bad_sigs += w_bad

        total_out = sum_outputs(tx)
        if total_in < total_out:
            problems.append(f"{label}: sum of inputs {total_in} < sum of outputs {total_out}")
        # The fee of a "garbage" transaction (bad signature etc.) must not inflate
        # the coinbase cap: the cap comes from clean inputs (audit 8, L1).
        if len(problems) == problems_before:
            block_fee += max(0, total_in - total_out)
        _utxo_apply(work, tx, tid, height)

    if coinbases and height is not None:
        # coinbase.height must equal the block height: otherwise two blocks give ONE
        # txid (it is computed from the body, height is not in it) and share one
        # UTXO key - history and coin attribution are lost.
        cb_height = coinbases[0].get("height")
        if type(cb_height) is not int or cb_height != int(height):
            problems.append(
                f"{label}: coinbase.height {cb_height!r} != block height {height} "
                f"(the coinbase txid would stop being unique)")

    if coinbases:
        # sum_outputs does not raise on garbage: the block is rejected by
        # invalid_outputs anyway, but the check must not throw.
        cb_value = sum_outputs(coinbases[0])
        # Emission is fixed per block (50 000 000), independent of atom count.
        cap = coinbase_cap(n_atoms, block_fee)
        if cb_value > cap:
            problems.append(
                f"{label}: coinbase {cb_value} > subsidy {cap} "
                f"(n={n_atoms}, fees {block_fee})")

    if len(problems) > MAX_TX_PROBLEMS:
        problems = problems[:MAX_TX_PROBLEMS] + [
            f"{label}: more than {MAX_TX_PROBLEMS} problems - list truncated"]
    return block_fee, problems


def _dft_problems(header: dict, dft: dict, deep: bool = True) -> list[str]:
    """dft.json checks - ONE function for block acceptance and history verification.

    They used to be done only by verify_block: substituted atom species or missing
    forces in a locally edited block passed verify_chain, i.e. the repair tool was
    weaker than acceptance (audit 9, M1).
    """
    problems: list[str] = []
    try:
        n_atoms = int(header.get("n_atoms", -1))
    except (TypeError, ValueError):
        n_atoms = -1
    geom = dft.get("geometry")
    forces = dft.get("forces_ev_ang")
    if not isinstance(geom, list) or len(geom) != n_atoms:
        problems.append("dft.json: geometry does not match n_atoms")
    if not isinstance(forces, list) or len(forces) != n_atoms:
        problems.append("dft.json: forces do not match n_atoms")
    if dft.get("energy_ev") is None:
        problems.append("dft.json: no energy_ev")
    problems.extend(dft_number_problems(dft))
    # Calculation parameters in dft.json must match the header: otherwise a
    # block holds two different descriptions of one run, and dataset metadata
    # (charge, multiplicity, diameter) can be substituted without touching the
    # consensus numbers (audit 19, L-09).
    for key in ("charge", "multiplicity"):
        if key in dft and dft.get(key) is not None:
            try:
                same = int(dft[key]) == int(header.get(key))
            except (TypeError, ValueError):
                same = False
            if not same:
                problems.append(f"dft.json: {key} {dft.get(key)!r} != "
                                f"header {header.get(key)!r}")
    if dft.get("atom_diameter") is not None:
        try:
            want_d = consensus.canonical_diameter_text(header.get("atom_diameter"))
            got_d = consensus.canonical_diameter_text(dft.get("atom_diameter"))
        except Exception:  # noqa: BLE001
            want_d, got_d = None, None
        if want_d is not None and got_d != want_d:
            problems.append(f"dft.json: atom_diameter {got_d} != "
                            f"header {want_d}")
    if dft_sha256(dft) != header.get("dft_sha256"):
        problems.append("dft_sha256 does not match dft.json")
    if deep:
        try:
            expect = expected_geometry(header)
            got = np.asarray(geom, dtype=float)
            if got.shape != expect.shape or not np.allclose(got, expect,
                                                            atol=1e-6, rtol=0.0):
                problems.append("geometry does not follow from seed(prev_id, nonce)")
        except Exception as e:  # noqa: BLE001
            problems.append(f"geometry cannot be reproduced: {e}")

    # Atom species are also derived from the seed and composition: otherwise any
    # element arrangement could be declared and the "wrong" system computed.
    species = dft.get("species")
    comp = header.get("composition")
    if isinstance(comp, dict) and len(comp) > 1 and not species:
        problems.append("dft.json: no species for a multi-component system")
    elif species is not None:
        try:
            import structure_generator
            want = structure_generator.assign_species(
                n_atoms, {"composition": comp},
                seed=geometry_seed(str(header["prev_id"]), int(header["nonce"])))
            if [str(s) for s in species] != want:
                problems.append("atom species do not follow from seed(prev_id, nonce)")
        except Exception as e:  # noqa: BLE001
            problems.append(f"atom species cannot be reproduced: {e}")
    return problems


def verify_block(element_dir: str, block_path: str,
                 expected_seq: int | None = None,
                 expected_prev: str | None = None,
                 utxo: dict | None = None,
                 parsed: tuple | None = None,
                 expected_n_atoms: int | None = None) -> dict:
    """Wrapper: an invalid/broken block returns ok=False instead of raising.

    parsed=(header, dft, txs, names) - an already read block: accepting a
    foreign block must not unpack the zip twice (2x memory peak, audit 10, H1).
    """
    try:
        return _verify_block(element_dir, block_path, expected_seq=expected_seq,
                             expected_prev=expected_prev, utxo=utxo,
                             parsed=parsed, expected_n_atoms=expected_n_atoms)
    except Exception as e:  # noqa: BLE001
        return {"ok": False,
                "problems": [f"block is not verifiable: {type(e).__name__}: {e}"],
                "header": {}, "dft": {}, "txs": []}


def _verify_block(element_dir: str, block_path: str,
                  expected_seq: int | None = None,
                  expected_prev: str | None = None,
                  utxo: dict | None = None,
                  parsed: tuple | None = None,
                  expected_n_atoms: int | None = None) -> dict:
    """
    Checks ONE downloaded block without writing anything:
    schema/block_id, prev_id, tx_root, dft_sha, geometry reproducibility,
    blob, transactions.
    """
    problems = []
    if parsed is not None:
        header, dft, txs, names = parsed
    else:
        try:
            header, dft, txs, names = read_block(block_path)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "problems": [f"block is unreadable: {e}"],
                    "header": {}, "dft": {}, "txs": []}

    system = os.path.basename(os.path.normpath(element_dir))
    problems.extend(validate_header(header, expected_seq=expected_seq,
                                    expected_system=system,
                                    expected_n_atoms=expected_n_atoms))
    if expected_prev is not None and header.get("prev_id") != expected_prev:
        problems.append("prev_id does not match the local chain head")
    seq = header.get("seq") if type(header.get("seq")) is int else -1

    n_atoms = int(header.get("n_atoms", -1))
    sha = header.get("state_sha256")
    rel = header.get("state_path")
    blob = ""
    if not sha or not rel:
        problems.append("no state_sha256/state_path")
    elif not SHA_RE.match(str(sha)) or not STATE_PATH_RE.match(str(rel)):
        problems.append("state_sha256/state_path have an invalid format")
    elif str(rel) != f"blobs/{sha}.wfn":
        # Otherwise the block references one file while another is downloaded/removed
        # (audit 19, H-01/L-02).
        problems.append(f"state_path {rel!r} does not match state_sha256 "
                        f"(blobs/{sha}.wfn required)")
    else:
        blob = blob_path(element_dir, str(rel))
        if not os.path.exists(blob):
            problems.append(f"no state file {rel} (a blob from a peer is needed)")
        else:
            limit = consensus.max_state_bytes(n_atoms) if n_atoms > 0 else None
            try:
                if blob_sha256(element_dir, str(rel), max_bytes=limit) != sha:
                    problems.append("state file sha256 does not match")
            except BlobTooBig as e:
                problems.append(f"state file {e}")
            except Exception as e:  # noqa: BLE001
                problems.append(f"state file is unreadable: {e}")

    if tx_root_of(txs) != header.get("tx_root"):
        problems.append("tx_root does not match the block transactions")

    if not dft:
        problems.append("no dft.json - the block cannot be recomputed")
    else:
        problems.extend(_dft_problems(header, dft))

    if utxo is None:
        # UTXO at height seq-1: without a verifiable block and everything above
        utxo = chain_index.utxo_view(element_dir, before_seq=seq if seq > 0 else 0)
        owns_utxo = True
    elif isinstance(utxo, chain_index.UtxoView):
        owns_utxo = False
    else:
        # A dict snapshot (utxo_set) comes from reorg (_precheck_branch) and must
        # keep policy/addresses. Records used to be rebuilt from four fields, policy
        # was lost, and every reorg branch spending m_of_n/hashlock was rejected as
        # "key does not match the address" (audit 20, H-01). A shallow copy is enough:
        # with add_outputs=False _check_txs copies the dict into work itself and does
        # not mutate ours.
        utxo = dict(utxo)
        owns_utxo = False
    try:
        _, tx_problems = _check_txs(txs, utxo, os.path.basename(block_path),
                                    height=seq, n_atoms=n_atoms,
                                    system=os.path.basename(os.path.normpath(element_dir)))
        problems.extend(tx_problems)
    finally:
        if owns_utxo:
            utxo.close()

    return {"ok": not problems, "problems": problems,
            "header": header, "dft": dft, "txs": txs}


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


VERIFIED_MARKER = ".verified.json"
_VERIFIED_SCHEMA = 1


def _chain_digest(blocks: list[dict]) -> str:
    """Chain file digest: name, size, mtime and the header block_id.

    blocks_on_disk() does not read contents (names only), so block_id/sha256
    cannot be taken from it - the fields are empty and the digest would depend
    only on the block count (caught by a test). block_id is read from the zip
    header, which is cheap; size and mtime catch a file edit.
    """
    h = hashlib.sha256()
    for b in blocks:
        try:
            st = os.stat(b["path"])
            size, mtime = st.st_size, st.st_mtime_ns
        except OSError:
            size, mtime = -1, -1
        bid = _block_id_of_file(b["path"])
        h.update(f"{b['name']}|{size}|{mtime}|{bid}".encode("utf-8"))
    return h.hexdigest()


def marker_matches(element_dir: str, system: str | None = None) -> bool:
    """Was the chain already verified in full and unchanged since?

    The marker is written after a successful FULL check and holds the block count
    and a digest (block_id, file sha256). At 100k blocks a full check with geometry
    generation takes hours, so startup cannot do it otherwise (audit 19, M-08).
    (audit 19, M-08).
    """
    try:
        with open(os.path.join(element_dir, VERIFIED_MARKER),
                  encoding="utf-8") as f:
            m = json.load(f)
    except (OSError, ValueError):
        return False
    if not isinstance(m, dict) or m.get("schema") != _VERIFIED_SCHEMA:
        return False
    if system is not None and m.get("system") != system:
        return False
    blocks = blocks_on_disk(element_dir)
    if int(m.get("count") or -1) != len(blocks):
        return False
    return m.get("digest") == _chain_digest(blocks)


def _write_marker(element_dir: str, blocks: list[dict], system) -> None:
    payload = {"schema": _VERIFIED_SCHEMA, "count": len(blocks),
               "digest": _chain_digest(blocks), "system": system,
               "at": now_iso()}
    try:
        tmp = os.path.join(element_dir, VERIFIED_MARKER + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, os.path.join(element_dir, VERIFIED_MARKER))
    except OSError:
        pass


def verify_chain(element_dir: str, system: str | None = None,
                 multiplicity_check=None, deep: bool = True) -> dict:
    """
    Full chain verification v2:
        schema/block_id, prev_id, tx_root, dft_sha256, geometry reproducibility,
        blob by state_sha256, transactions (coinbase, UTXO, signatures, fees,
        maturity, transfer limit).

    deep=False - skip the expensive parts (geometry generation and the blob hash)
    when the marker confirms the chain was fully verified and is unchanged.
    Cheap checks (header, tx, UTXO) always run.
    """
    # The block list comes from the directory files, not the SQLite index:
    # verify_chain is declared an independent tool, and index corruption must not
    # change the set of blocks checked (audit 10, L3).
    blocks = blocks_on_disk(element_dir)
    problems = []
    utxo: dict = {}
    expected_prev = ZERO_HASH
    expected_seq = 1
    chain_composition = None
    chain_diameter = None
    chain_chemistry = None
    chain_charge = None
    used_blobs: set[str] = set()

    for b in blocks:
        if b["seq"] != expected_seq:
            problems.append(f"gap in numbering: expected {expected_seq}, found {b['seq']}")
        if system and b["system"] != system:
            problems.append(f"{b['name']}: system {b['system']} != {system}")

        try:
            header, dft, txs, names = read_block(b["path"])
        except Exception as e:  # noqa: BLE001
            problems.append(f"{b['name']}: not readable as a zip ({e})")
            expected_seq += 1
            continue

        # Any garbage in a block is a problems entry, not an exception:
        # verify_chain is the only repair tool after disk corruption
        # (audit 8, M1).
        try:
            problems.extend(f"{b['name']}: {p}" for p in validate_header(
                header, expected_seq=b["seq"], expected_system=b["system"],
                expected_n_atoms=b["n_atoms"]))
            if multiplicity_check is not None:
                try:
                    want_mult = int(multiplicity_check(int(header.get("n_atoms") or 0)))
                except Exception:  # noqa: BLE001
                    want_mult = None
                if want_mult is not None and header.get("multiplicity") != want_mult:
                    problems.append(
                        f"{b['name']}: multiplicity {header.get('multiplicity')} "
                        f"!= expected {want_mult} (the repair tool must not "
                        f"be weaker than acceptance)")

            # Chemistry is a CHAIN property (v9): one element catalogue per chain.
            # The CP2K build is in block_id (it makes the block byte-reproducible), but
            # it does NOT pin the chain: a block is verified by its own run from its
            # .wfn, and the numbers within tolerances decide, not the binary version.
            # Therefore blocks of different builds in one chain are allowed.
            # blocks of different builds are allowed in one chain.
            if chain_charge is None:
                chain_charge = header.get("charge")
            elif header.get("charge") != chain_charge:
                problems.append(f"{b['name']}: charge {header.get('charge')} "
                                f"!= {chain_charge} (as in the first block)")
            if chain_chemistry is None:
                chain_chemistry = header.get("chemistry")
            elif header.get("chemistry") != chain_chemistry:
                problems.append(f"{b['name']}: chemistry does not match the first "
                                f"block of the chain (another basis/potential = "
                                f"another chain)")

            # atom_diameter defines the geometry distribution: it must be one per chain,
            # otherwise the dataset mixes different generators.
            if chain_diameter is None:
                chain_diameter = header.get("atom_diameter")
            elif header.get("atom_diameter") != chain_diameter:
                problems.append(f"{b['name']}: atom_diameter {header.get('atom_diameter')} "
                                f"!= {chain_diameter} (as in the first block)")
            if chain_composition is None:
                chain_composition = header.get("composition")
            elif header.get("composition") != chain_composition:
                problems.append(f"{b['name']}: composition {header.get('composition')} "
                                f"!= chain composition {chain_composition}")
            if header.get("prev_id") != expected_prev:
                problems.append(f"{b['name']}: prev_id does not match the previous block")

            if tx_root_of(txs) != header.get("tx_root"):
                problems.append(f"{b['name']}: tx_root does not match the transactions")

            if not dft:
                problems.append(f"{b['name']}: no dft.json - the block cannot be recomputed")
            else:
                # The same checks as at acceptance: the history repair tool must not be
                # weaker than acceptance (audit 9, M1).
                problems.extend(f"{b['name']}: {p}"
                                for p in _dft_problems(header, dft, deep=deep))

            sha = header.get("state_sha256")
            rel = header.get("state_path")
            if isinstance(rel, str) and rel:
                used_blobs.add(rel)
            if not sha or not rel:
                problems.append(f"{b['name']}: no state_sha256/state_path")
            elif not SHA_RE.match(str(sha)) or not STATE_PATH_RE.match(str(rel)):
                problems.append(f"{b['name']}: state_sha256/state_path have an invalid format")
            else:
                blob = blob_path(element_dir, str(rel))
                if not os.path.exists(blob):
                    problems.append(f"{b['name']}: no state file {rel}")
                else:
                    limit = consensus.max_state_bytes(b["n_atoms"]) if b["n_atoms"] > 0 else None
                    try:
                        # The wfn hash means gigabytes of reads on large blocks: with deep=False the
                        # file was already checked (marker), so only its presence is verified.
                        # only the presence.
                        if deep and blob_sha256(element_dir, str(rel),
                                                max_bytes=limit) != sha:
                            problems.append(f"{b['name']}: state file sha256 does not match")
                    except BlobTooBig as e:
                        problems.append(f"{b['name']}: state file {e}")
                    except Exception as e:  # noqa: BLE001
                        problems.append(f"{b['name']}: state file is unreadable ({e})")

            # Block rules - ONE function for acceptance and history verification.
            # It used to be a separate loop here (outputs added after all txs), so a
            # block spending an output of the same block passed verify_block but broke
            # verify_chain - the node then would not start (audit 7, H1).
            _, tx_problems = _check_txs(txs, utxo, b["name"], add_outputs=True,
                                        height=b["seq"], n_atoms=b["n_atoms"],
                                        system=b.get("system"))
            problems.extend(tx_problems)

        except Exception as e:  # noqa: BLE001
            problems.append(f"{b['name']}: block check failed: "
                            f"{type(e).__name__}: {e}")
        expected_prev = header.get("block_id") or ""
        expected_seq += 1

    if not problems and deep:
        _write_marker(element_dir, blocks, system)
    return {"ok": not problems, "blocks": len(blocks), "problems": problems,
            # state_path of all blocks: blobs referenced by them must not be deleted by
            # the GC (audit 15, H-01).
            "used_blobs": used_blobs}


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
