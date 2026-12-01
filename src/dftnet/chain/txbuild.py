"""Building and signing transactions (no index, no network).

`sign_transaction` takes the UTXO dict explicitly, so the caller decides where
the spendable set comes from (index, files, or a test fixture).
"""

import os

from ..core.money import DEFAULT_FEE
from ..protocol import consensus, crypto
from ..protocol.consensus import (
    COINBASE_MATURITY,
    COINBASE_VALUE,
    DEFAULT_CONFIRMATIONS,
    MAX_INPUTS_PER_TX,
    REWARD_VALUE,
)
from ..protocol.crypto import address_from_public, verify  # noqa: F401
from ..protocol.hashing import txid_of
from ..protocol.tx import (  # noqa: F401 - the last three feed dftnet.chain
    _policy_or_legacy,
    canonical_output,
    invalid_outputs,
    output_owners,
    policy_addresses,
    policy_spendable,
    primary_address,
    sum_outputs,
    witness_problems,
)
from . import index as chain_index
from .files_views import _input_key
from .paths import blocks_dir
from .queries import available_utxos, next_seq, utxo_set
from .store import BLOCK_NAME_RE
from .verify import MAX_BAD_SIGNATURES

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
