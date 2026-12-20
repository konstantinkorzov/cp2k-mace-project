"""Building and signing transactions (no index, no network).

`sign_transaction` takes the UTXO dict explicitly, so the caller decides where
the spendable set comes from (index, files, or a test fixture).
"""


from ..core import reasons as rc
from ..core.money import DEFAULT_FEE
from ..protocol import consensus, crypto
from ..protocol.block import (  # noqa: F401
    pq_key_for,
    pq_needs,
    pq_problems,
    pq_shape_problems,
    tx_shape_problems,
)
from ..protocol.consensus import (
    COINBASE_MATURITY,
    COINBASE_VALUE,
    DEFAULT_CONFIRMATIONS,
    MAX_INPUTS_PER_TX,
    REWARD_VALUE,
)
from ..protocol.crypto import key_id_from_public, verify  # noqa: F401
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
    witness_public_key,
)
from . import identity
from . import index as chain_index
from .files_views import _input_key
from .queries import available_utxos, next_seq, utxo_set
from .verify import MAX_BAD_SIGNATURES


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
        entries, branch, _p = _witness_for(policy.get("inner") or {}, signer,
                                           msg, addresses, height, secrets)
        # The branch of an `or` under the hashlock is this input's branch index:
        # dropping it made `hashlock{or{a,b}}` unspendable (audit repro
        # audit_policies2.py).
        return entries, branch, pre
    if kind == "or":
        for idx, branch in enumerate(policy.get("branches") or []):
            if not policy_spendable(branch, addresses, height, secrets):
                continue
            try:
                entries, _b, pre = _witness_for(branch, signer, msg, addresses,
                                                height, secrets)
            except ValueError:
                continue
            # `_b` is always None: an `or` inside an `or` is refused by the
            # schema, so this is the only branch index of the path.
            return entries, idx, pre
        raise ValueError("or: no branch is available")
    if kind == "m_of_n":
        out = []
        need = int(policy.get("m") or 0)
        for key in policy.get("keys") or []:
            try:
                key = str(key).lower()
                raw = bytes.fromhex(key)
                addr = crypto.key_id_from_public(raw)
            except (ValueError, TypeError):
                continue
            if hasattr(signer, "address_for_public"):
                owned = signer.address_for_public(raw) is not None
                if owned:
                    signature = signer.sign_for_public(raw, msg).hex()
                else:
                    continue
                out.append({"key": key, "signature": signature})
            elif addr in addresses:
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
    if hasattr(signer, "key_ids"):
        have = set(have) | set(signer.key_ids())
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

    # The second (ML-DSA) signature: exactly the requirements of the SATISFIED
    # path (`pq_needs`), one entry per key - many inputs of one address share
    # it. Walking the whole policy instead added an entry for the wallet's own
    # address in an `or` branch that was NOT taken, and missed a policy key
    # under `timelock`/`hashlock`: `TX_PQ_KEY`/`TX_PQ_MISSING` on a spend the
    # protocol accepts (audit 2026-12-04, A-01).
    pq_entries: dict[str, dict] = {}
    for i in tx.get("inputs", []):
        if "coinbase" in i:
            continue
        info = utxo[(i["txid"], int(i["vout"]))]
        policy = _policy_or_legacy(info)
        for need in pq_needs(policy, i, witness_public_key(i)):
            entry: dict | None = None
            if need.get("kind") == "policy" and hasattr(signer, "policy_pq_sign"):
                node = need.get("policy")
                if isinstance(node, dict):
                    entry = signer.policy_pq_sign(node, msg)
            elif need.get("kind") == "address" and hasattr(signer, "pq_sign"):
                addr = str(need.get("address") or "")
                if addr in have:
                    entry = signer.pq_sign(addr, msg)
            if entry:
                pq_entries[entry["key"]] = entry
    if pq_entries:
        tx["pq"] = list(pq_entries.values())
    else:
        tx.pop("pq", None)
    return tx


def make_coinbase(height: int, address: str, value: int = COINBASE_VALUE,
                  forkid: str | None = None) -> dict:
    return make_coinbase_outputs(height, [{"value": value, "address": address}],
                                 forkid=forkid)


def make_coinbase_outputs(height: int, outputs: list[dict],
                          forkid: str | None = None) -> dict:
    """Coinbase with an arbitrary set of outputs (master + worker).

    forkid - the identity of the chain this coinbase belongs to (the block_id
    of block 1). None is allowed for an unsigned coinbase that a block carries
    into its own chain (write_block fills it in).
    """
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
    if forkid is not None:
        tx["forkid"] = str(forkid)
    return tx


def make_transfer(inputs: list[dict], outputs: list[dict],
                  forkid: str | None = None) -> dict:
    """Transfer body. forkid is part of txid, hence of the signature."""
    tx = {
        "version": consensus.TX_VERSION,
        "type": "transfer",
        "inputs": [{"txid": i["txid"], "vout": int(i["vout"])} for i in inputs],
        "outputs": [canonical_output(o) for o in outputs],
    }
    if forkid is not None:
        tx["forkid"] = str(forkid)
    return tx


def chain_name(element_dir: str) -> str:
    """System name of the chain (facade over dftnet.chain.identity)."""
    return identity.chain_name(element_dir)


def forkid(element_dir: str) -> str | None:
    """Identity of the chain fixed by block 1 (None - the chain is empty)."""
    return identity.forkid(element_dir)


def build_transfer(element_dir: str, from_addresses: set[str], to_address: str,
                   change_address: str, value: int = REWARD_VALUE,
                   confirmations: int = DEFAULT_CONFIRMATIONS,
                   height: int | None = None,
                   fee: int = DEFAULT_FEE,
                   exclude: set[tuple[str, int]] | None = None,
                   to_policy: dict | None = None,
                   secrets: dict | None = None,
                   include: list[tuple[str, int]] | None = None,
                   max_utxo_height: int | None = None
                   ) -> dict | None:
    """
    Builds a transfer of `value` coins to `to_address` from the master confirmed
    outputs. The `fee` goes to the miner (in the coinbase of this block), change
    returns to `change_address`. If funds are short - None.
    """
    height = height if height is not None else next_seq(element_dir)
    available = available_utxos(element_dir, from_addresses, confirmations,
                                height, secrets,
                                max_utxo_height=max_utxo_height)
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
    return make_transfer(chosen, outputs, forkid=forkid(element_dir))


def build_wallet_transfer(wallet, element_dir: str, to_address: str,
                          value: int, fee: int = DEFAULT_FEE,
                          confirmations: int = DEFAULT_CONFIRMATIONS,
                          height: int | None = None,
                          exclude: set[tuple[str, int]] | None = None,
                          to_policy: dict | None = None,
                          secrets: dict | None = None,
                          include: list[tuple[str, int]] | None = None,
                          max_utxo_height: int | None = None
                          ) -> dict | None:
    """Builds and signs a transfer from the wallet addresses (wallet.addresses())."""
    height = height if height is not None else next_seq(element_dir)
    change = wallet.latest_key()["address"]
    # m-of-n outputs are identified by their participant keys, not by a payout
    # address: the wallet must see those outputs too.
    from_addresses = set(wallet.addresses())
    if hasattr(wallet, "key_ids"):
        from_addresses |= wallet.key_ids()
    tx = build_transfer(element_dir, from_addresses, to_address, change,
                        value=value, confirmations=confirmations,
                        height=height, fee=fee, exclude=exclude,
                        to_policy=to_policy, secrets=secrets,
                        include=include, max_utxo_height=max_utxo_height)
    if tx is None:
        return None
    sign_transaction(tx, wallet, utxo_set(element_dir), height=height,
                     secrets=secrets)
    tx["txid"] = txid_of(tx)
    return tx


def validate_tx(tx: dict, element_dir: str, height: int | None = None,
                confirmations: int = DEFAULT_CONFIRMATIONS,
                utxo: dict | None = None,
                forkid: str | None = None) -> tuple[bool, list[str]]:
    """Checks a transfer: chain identity, UTXO, confirmations, signatures, sums.

    forkid - the identity to check against. None means "the chain in
    element_dir" (what the master always does); an explicit value is for an
    offline check of a transaction against a UTXO snapshot of a chain that is not
    on this disk (tests, tools).
    """
    problems = []
    if not isinstance(tx, dict):
        return False, [rc.problem(rc.TX_SHAPE, "transaction is not an object")]
    if tx.get("type") != "transfer":
        return False, [rc.problem(rc.TX_SHAPE, "transaction is not a transfer")]
    inputs = tx.get("inputs")
    outputs = tx.get("outputs")
    if (not isinstance(inputs, list)
            or not all(isinstance(i, dict) for i in inputs)
            or not isinstance(outputs, list)
            or not all(isinstance(o, dict) for o in outputs)):
        return False, [rc.problem(
            rc.TX_SHAPE, "transaction inputs/outputs are not lists of objects")]
    expected = forkid if forkid is not None else identity.forkid(element_dir)
    if expected is None:
        return False, [rc.problem(
            rc.TX_FORKID,
            "the chain in " + str(element_dir) + " has no identity yet "
            "(block 1 is missing)")]
    if tx.get("forkid") != expected:
        # The signature hangs on txid, and txid on the body: a transaction of
        # another chain must not be spendable here, even another chain of the
        # same element (audit 6e0b05f, M-01).
        return False, [rc.problem(
            rc.TX_FORKID,
            f"transaction from another chain: forkid="
            f"{str(tx.get('forkid'))[:16]}..., expected {expected[:16]}...")]
    height = height if height is not None else next_seq(element_dir)
    if utxo is None:
        # The view lives only during the check; closed on exit.
        with chain_index.utxo_view(element_dir) as view:
            return validate_tx(tx, element_dir, height, confirmations,
                               utxo=view, forkid=expected)

    # txid is a commitment to the body: the signature is checked against it, so
    # the submitted value must equal the canonical hash.
    canonical = txid_of(tx)
    if tx.get("txid") is not None and tx["txid"] != canonical:
        return False, [rc.problem(rc.TX_TXID,
                                  "txid does not match the transaction body")]
    tid = canonical
    inputs = tx.get("inputs") or []
    if not inputs:
        problems.append(rc.problem(rc.TX_SHAPE, "no inputs"))
    elif len(inputs) > MAX_INPUTS_PER_TX:
        return False, [rc.problem(rc.TX_TOO_MANY_INPUTS,
                                  f"{len(inputs)} inputs > {MAX_INPUTS_PER_TX}")]

    total_in = 0
    seen = set()
    bad_sigs = 0
    needs: list = []
    for i in inputs:
        if bad_sigs >= MAX_BAD_SIGNATURES:
            problems.append(rc.problem(
                rc.TX_SIGNATURE,
                f"more than {MAX_BAD_SIGNATURES} bad signatures - "
                f"verification stopped"))
            break
        # The same key as the block (_input_key). It used to be
        # int(i.get("vout", -1)), so a tx with "vout": "0" passed the mempool but
        # made the block invalid: the master built a block, it went to quarantine,
        # and the tx stayed in the mempool - block production stuck forever
        # (audit 9, L1).
        key = _input_key(i)
        if key is None:
            problems.append(rc.problem(
                rc.TX_SHAPE,
                f"input {i!r} is malformed (txid must be 64 hex and "
                f"vout an integer >= 0)"))
            continue
        if key in seen:
            # Without continue a duplicate input still went to signature checks:
            # 8000 duplicates = tens of seconds of CPU per /tx/submit
            # (audit 10, H2).
            problems.append(rc.problem(rc.TX_SHAPE, f"duplicate input {key}"))
            continue
        seen.add(key)
        info = utxo.get(key)
        if info is None:
            problems.append(rc.problem(rc.TX_UNKNOWN_INPUT,
                                       f"input {key} is unknown or already spent"))
            continue
        need = COINBASE_MATURITY if info.get("coinbase") else max(0, confirmations)
        if info["height"] + need > height:
            problems.append(rc.problem(
                rc.TX_UNCONFIRMED,
                f"input {key} is not confirmed ({need} block(s) needed)"))
        total_in += info["value"]

        policy = _policy_or_legacy(info)
        ed_key = witness_public_key(i)
        required = pq_needs(policy, i, ed_key)
        needs.extend(required)
        pq_key = (pq_key_for(tx, required[0])
                  if required and ed_key is not None else None)
        w_problems, w_bad = witness_problems(policy, i, tid, height,
                                             pq_key=pq_key)
        problems.extend(rc.problem(getattr(p, "code", rc.TX_SIGNATURE),
                                   f"input {key}: {p}") for p in w_problems)
        bad_sigs += w_bad

    outputs = tx.get("outputs") or []
    if not outputs:
        problems.append(rc.problem(rc.TX_SHAPE, "no outputs"))
    problems.extend(invalid_outputs(tx))
    total_out = sum_outputs(tx)
    if total_out <= 0:
        problems.append(rc.problem(rc.TX_SHAPE, "zero output sum"))
    # Hybrid spends: one ML-DSA signature per hybrid address, or none.
    problems.extend(pq_problems(tx, needs, tid))
    # Strict, no epsilon: sums are integers, no rounding allowance is possible.
    # It used to be 1e-8 - and the mempool accepted an input of 10^30 for an output of 10^30+1.
    if total_in < total_out:
        problems.append(rc.problem(
            rc.TX_SUM,
            f"sum of inputs {total_in} < sum of outputs {total_out}"))
    # A public `validate_tx` must not accept a transaction its own block gate
    # rejects: exact shape and `pq` structure are checked here too (A-08).
    # They run last, so a more specific reason (bad txid/signature/sum) wins.
    problems.extend(tx_shape_problems(tx))
    problems.extend(pq_shape_problems(tx.get("pq")))
    return (not problems), problems
