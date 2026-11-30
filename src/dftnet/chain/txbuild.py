"""Building and signing transactions (no index, no network).

`sign_transaction` takes the UTXO dict explicitly, so the caller decides where
the spendable set comes from (index, files, or a test fixture).
"""

import os

from ..protocol import consensus, crypto
from ..protocol.consensus import COINBASE_VALUE
from ..protocol.crypto import address_from_public, verify
from ..protocol.hashing import txid_of
from .paths import blocks_dir
from .store import BLOCK_NAME_RE
from ..protocol.tx import (
    _policy_or_legacy, canonical_output, output_owners, policy_addresses,
    policy_spendable, primary_address,
)

_CHAIN_NAMES: dict[str, str] = {}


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
