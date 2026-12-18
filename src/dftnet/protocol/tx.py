"""Pure transaction and policy rules: outputs, witnesses, fees, observables.

No I/O here: functions take values and return verdicts/problems. The chain layer
uses them for the mempool, a block, and history verification.
"""

import hashlib
import json
import math
import re

from ..core import reasons as rc
from . import consensus, crypto
from .consensus import COINBASE_VALUE, MAX_OUTPUTS_PER_TX, subsidy_for

SHA_RE = re.compile(r"^[0-9a-f]{64}$")
# A payable address is 33 bytes -> 59 data characters.
ADDRESS_RE = re.compile(r"^dft1[0-9ac-hj-np-z]{59}$")
KEY_RE = re.compile(r"^[0-9a-f]{64}$")
HTLC_DOMAIN = b"cp2k-htlc-v1\x00"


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
                out.add(crypto.key_id_from_public(bytes.fromhex(str(key))))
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


def policy_pays_alone(policy, address: str) -> bool:
    """Can `address` spend this output alone - is it exactly p2pkh{address}?

    A template's worker is paid only by such an output. A policy that merely
    LISTS the address gives the worker no coins: `or{p2pkh worker, p2pkh
    assembler}` is spendable by the assembler's branch, `timelock{later,
    worker}` is frozen, `hashlock{secret, worker}` is spendable only by
    whoever knows the secret, and m-of-n needs other keys.
    `policy_addresses` answers "is the address involved", not "does it get
    the coins" (audit 2026-12-14, B-1).
    """
    return (isinstance(policy, dict)
            and policy.get("type") == "p2pkh"
            and isinstance(policy.get("address"), str)
            and policy["address"] == str(address))


def primary_address(policy) -> str:
    """Address for the column/display: p2pkh has one, the others do not."""
    if isinstance(policy, dict) and policy.get("type") == "p2pkh":
        addr = policy.get("address")
        return addr if isinstance(addr, str) else ""
    return ""


def htlc_hash(preimage: bytes) -> str:
    """Secret hash for hashlock: sha256 with the protocol domain."""
    return hashlib.sha256(HTLC_DOMAIN + preimage).hexdigest()


def policy_problems(policy, depth: int = 0, inside_or: bool = False) -> list[str]:
    """Policy schema. Everything unknown is rejected - there are no "non-standard" outputs.

    inside_or - an `or` was already met on this path. The witness carries ONE
    branch index per input, so a second `or` at ANY depth (not only a directly
    nested one) would silently reuse that index: `or[a, timelock{n, or[b, c]}]`
    read `branch=1` twice, sent b's witness into c and locked b's branch (audit
    2026-12-03, A-01).
    """
    if not isinstance(policy, dict):
        return [rc.problem(rc.TX_POLICY, "output without policy")]
    if depth > consensus.POLICY_MAX_DEPTH:
        return [rc.problem(rc.TX_POLICY, "policy: nesting too deep")]
    if depth == 0:
        try:
            if len(json.dumps(policy, sort_keys=True)) > consensus.POLICY_MAX_BYTES:
                return [rc.problem(rc.TX_POLICY, "policy: too large")]
        except (TypeError, ValueError):
            return [rc.problem(rc.TX_POLICY, "policy: not serializable")]
    kind = policy.get("type")
    if kind == "p2pkh":
        extra = set(policy) - {"type", "address"}
        if extra:
            return [rc.problem(rc.TX_POLICY,
                               f"policy p2pkh: extra fields {sorted(extra)}")]
        addr = policy.get("address")
        if not isinstance(addr, str) or not ADDRESS_RE.match(addr):
            return [rc.problem(
                rc.TX_POLICY,
                "policy p2pkh: address must be a hybrid dft1... (33 bytes)")]
        if not crypto.address_is_valid(addr):
            return [rc.problem(rc.TX_POLICY, "policy p2pkh: bad address checksum")]
        return []
    if kind == "m_of_n":
        extra = set(policy) - {"type", "m", "keys", "pq_sha256"}
        if extra:
            return [rc.problem(rc.TX_POLICY,
                               f"policy m_of_n: extra fields {sorted(extra)}")]
        keys = policy.get("keys")
        m = policy.get("m")
        if not isinstance(keys, list) or not 1 <= len(keys) <= consensus.POLICY_MAX_KEYS:
            return [rc.problem(rc.TX_POLICY,
                               f"policy m_of_n: number of keys must be 1.."
                               f"{consensus.POLICY_MAX_KEYS}")]
        if type(m) is not int or not 1 <= m <= len(keys):
            return [rc.problem(rc.TX_POLICY,
                               f"policy m_of_n: m={m!r} outside 1..{len(keys)}")]
        problems, seen = [], set()
        for key in keys:
            if not isinstance(key, str) or not KEY_RE.match(key.lower()):
                problems.append(rc.problem(
                    rc.TX_POLICY,
                    "policy m_of_n: key must be 64 hex of a public key"))
                continue
            if key.lower() in seen:
                problems.append(rc.problem(rc.TX_POLICY,
                                           "policy m_of_n: duplicate key"))
            seen.add(key.lower())
        if "pq_sha256" in policy:
            commit = policy.get("pq_sha256")
            if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{64}",
                                                              commit):
                problems.append(rc.problem(
                    rc.TX_POLICY,
                    "policy m_of_n: pq_sha256 must be 64 hex (the hash of the "
                    "policy PQ key)"))
        return problems[:4]
    if kind == "timelock":
        extra = set(policy) - {"type", "not_before", "inner"}
        if extra:
            return [rc.problem(rc.TX_POLICY,
                               f"policy timelock: extra fields {sorted(extra)}")]
        nb = policy.get("not_before")
        if (type(nb) is not int or not 0 <= nb <= consensus.POLICY_MAX_NOT_BEFORE):
            return [rc.problem(
                rc.TX_POLICY,
                f"policy timelock: not_before {nb!r} outside "
                f"0..{consensus.POLICY_MAX_NOT_BEFORE}")]
        return policy_problems(policy.get("inner"), depth + 1, inside_or)
    if kind == "hashlock":
        extra = set(policy) - {"type", "hash", "inner"}
        if extra:
            return [rc.problem(rc.TX_POLICY,
                               f"policy hashlock: extra fields {sorted(extra)}")]
        digest = policy.get("hash")
        if not isinstance(digest, str) or not SHA_RE.match(digest.lower()):
            return [rc.problem(rc.TX_POLICY,
                               "policy hashlock: hash must be sha256 (64 hex)")]
        return policy_problems(policy.get("inner"), depth + 1, inside_or)
    if kind == "or":
        extra = set(policy) - {"type", "branches"}
        if extra:
            return [rc.problem(rc.TX_POLICY,
                               f"policy or: extra fields {sorted(extra)}")]
        if inside_or:
            return [rc.problem(rc.TX_POLICY,
                               "policy or: a second or on one path - flatten it "
                               "(one input carries one branch index)")]
        branches = policy.get("branches")
        if (not isinstance(branches, list) or not branches
                or len(branches) > consensus.POLICY_MAX_BRANCHES):
            return [rc.problem(rc.TX_POLICY,
                               f"policy or: number of branches must be 1.."
                               f"{consensus.POLICY_MAX_BRANCHES}")]
        problems = []
        for idx, branch in enumerate(branches):
            for p in policy_problems(branch, depth + 1, True):
                problems.append(rc.problem(getattr(p, "code", rc.TX_POLICY),
                                           f"policy or[{idx}]: {p}"))
        return problems[:4]
    return [rc.problem(rc.TX_POLICY, f"policy: unknown type {kind!r}")]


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
                if crypto.key_id_from_public(bytes.fromhex(str(key))) in addresses:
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


def _policy_uses_or(policy) -> bool:
    """Is there an `or` anywhere on the paths of this policy?

    The witness carries ONE branch index per input, and it belongs to the `or`
    of the chosen path - which may sit under a timelock/hashlock wrapper
    (`timelock{or{a,b}}`). An `or` directly inside an `or` is refused by
    `policy_problems`, so at most one `or` can be reached and a single index is
    unambiguous (audit repro audit_policies2.py / audit_nested_or.py: such
    outputs used to be accepted by the schema and then unspendable).
    """
    if not isinstance(policy, dict):
        return False
    kind = policy.get("type")
    if kind == "or":
        return True
    if kind in ("timelock", "hashlock"):
        return _policy_uses_or(policy.get("inner"))
    return False


def witness_public_key(inp: dict) -> bytes | None:
    """The Ed25519 key of the witness (legacy single-sig or a list entry)."""
    for entry in _witness_entries(inp):
        try:
            key = bytes.fromhex(str(entry.get("key") or ""))
        except (TypeError, ValueError):
            continue
        if len(key) == 32:
            return key
    return None


def witness_problems(policy, inp: dict, tid_hex: str, height: int | None,
                     top: bool = True,
                     pq_key: bytes | None = None) -> tuple[list[str], int]:
    """Checks input signatures against the policy. Returns (problems, errors).

    `branch` in the input is the index chosen at the `or` of this path; it is
    read at the `or` node even when that node sits under a timelock or a
    hashlock, so those wrappers do not make an output unspendable. A policy
    without any reachable `or` must not carry the field at all.

    pq_key - the ML-DSA public key of this input (the address commits to BOTH
    keys, so the Ed25519 half cannot be checked against it without the PQ key).
    """
    if not isinstance(policy, dict):
        return ["input: no policy"], 0
    kind = policy.get("type")
    if top:
        # Extra fields are a sign of confusion (branch for a policy without an or,
        # preimage without hashlock): such input must not enter a block, otherwise
        # witness bloats.
        if "branch" in inp and not _policy_uses_or(policy):
            return [rc.problem(rc.TX_POLICY,
                               "branch given, but the policy has no or")], 0
        if "preimage" in inp and not _policy_uses_hashlock(policy):
            return [rc.problem(
                rc.TX_POLICY,
                "preimage given, but the policy has no hashlock")], 0
    if kind == "timelock":
        nb = int(policy.get("not_before") or 0)
        h = int(height or 0)
        if h < nb:
            return [f"timelock: spendable from height {nb} (now {h})"], 0
        return witness_problems(policy.get("inner"), inp, tid_hex, height,
                                top=False, pq_key=pq_key)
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
                                top=False, pq_key=pq_key)
    if kind == "or":
        branches = policy.get("branches") or []
        branch = inp.get("branch")
        if type(branch) is not int or not 0 <= branch < len(branches):
            return [f"or: branch 0..{len(branches) - 1} required"], 0
        return witness_problems(branches[branch], inp, tid_hex, height,
                                top=False, pq_key=pq_key)

    entries = _witness_entries(inp)
    if not entries:
        return [rc.problem(rc.TX_NO_WITNESS, "input without signature")], 0
    try:
        msg = bytes.fromhex(str(tid_hex))
    except (TypeError, ValueError):
        return [rc.problem(rc.TX_TXID,
                           "transaction id is not hex")], 0
    problems, bad = [], 0

    def _check(key_hex, sig_hex, expected_address: str | None = None):
        nonlocal bad
        try:
            key = bytes.fromhex(str(key_hex))
            sig = bytes.fromhex(str(sig_hex))
        except (ValueError, TypeError):
            problems.append(rc.problem(rc.TX_SIGNATURE,
                                       "input: key/signature is not hex"))
            bad += 1
            return False
        if len(key) != 32 or len(sig) != 64:
            problems.append(rc.problem(rc.TX_SIGNATURE,
                                       "input: bad key/signature length"))
            bad += 1
            return False
        if expected_address is not None:
            if crypto.address_pq_commitment(expected_address) is None:
                problems.append(rc.problem(rc.TX_KEY_MISMATCH,
                                           "input: the address is not a hybrid address"))
                bad += 1
                return False
            if pq_key is None:
                problems.append(rc.problem(
                    rc.TX_PQ_MISSING,
                    "pq: a hybrid address is spent without its ML-DSA key"))
                bad += 1
                return False
            want = crypto.address_v2_from_keys(key, pq_key)
            if want != expected_address:
                problems.append(rc.problem(rc.TX_KEY_MISMATCH,
                                           "input: key does not match the address"))
                bad += 1
                return False
        if not crypto.verify(key, msg, sig):
            problems.append(rc.problem(rc.TX_SIGNATURE, "input: bad signature"))
            bad += 1
            return False
        return True

    if kind == "p2pkh":
        if len(entries) != 1:
            return [rc.problem(rc.TX_SIGNATURE_COUNT,
                               "p2pkh: exactly one signature required")], bad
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
                problems.append(rc.problem(
                    rc.TX_SIGNATURE, "m_of_n: signed by a key not in the policy"))
                bad += 1
                continue
            if key in seen:
                problems.append(rc.problem(
                    rc.TX_SIGNATURE_COUNT, "m_of_n: the key signed twice"))
                bad += 1
                continue
            seen.add(key)
            if _check(key, entry.get("signature")):
                valid += 1
        if valid < int(policy.get("m") or 0):
            problems.append(rc.problem(
                rc.TX_SIGNATURE_COUNT,
                f"m_of_n: {valid} signatures, {policy.get('m')}"))
        return problems, bad

    return [rc.problem(rc.TX_POLICY, f"input: unknown policy type {kind!r}")], bad


def invalid_outputs(tx: dict) -> list[str]:
    """Outputs: a finite positive number and a non-empty address (as in Bitcoin).

    Without this a negative value in one output is offset by a large positive one
    in another: inputs == outputs while money is created. NaN/Infinity pass any
    comparison and poison balances.
    """
    if not isinstance(tx, dict):
        return [rc.problem(rc.TX_SHAPE, "tx is not an object")]
    outputs = tx.get("outputs")
    if not isinstance(outputs, list):
        return [rc.problem(rc.TX_SHAPE, "outputs is not a list")]
    if len(outputs) > MAX_OUTPUTS_PER_TX:
        return [rc.problem(rc.TX_SHAPE,
                           f"{len(outputs)} outputs > {MAX_OUTPUTS_PER_TX}")]
    problems = []
    for vout, out in enumerate(outputs):
        if not isinstance(out, dict):
            problems.append(rc.problem(rc.TX_SHAPE,
                                       f"output {vout}: not an object"))
            continue
        value = out.get("value")
        if type(value) is not int:
            problems.append(rc.problem(
                rc.TX_VALUE_TYPE,
                f"output {vout}: value {value!r} is not an integer"))
        elif value <= 0:
            problems.append(rc.problem(
                rc.TX_VALUE_RANGE,
                f"output {vout}: value {value} must be > 0"))
        elif value > consensus.MAX_OUTPUT_VALUE:
            problems.append(rc.problem(
                rc.TX_VALUE_LIMIT,
                f"output {vout}: value {value} is above the limit "
                f"{consensus.MAX_OUTPUT_VALUE}"))
        problems.extend(rc.problem(getattr(p, "code", rc.TX_POLICY),
                                   f"output {vout}: {p}")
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
    outputs = tx.get("outputs") if isinstance(tx, dict) else None
    if not isinstance(outputs, list):
        return 0
    for out in outputs:
        if isinstance(out, dict) and type(out.get("value")) is int:
            total += out["value"]
    return total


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


def _is_finite_number(value) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        # An integer from JSON is arbitrary precision: 10**400 cannot be
        # converted to float and raised OverflowError in a verdict function
        # (audit 2026-12-19, A-2).
        try:
            float(value)
        except OverflowError:
            return False
        return True
    return isinstance(value, float) and math.isfinite(value)


def dft_number_problems(dft: dict) -> list[str]:
    """Non-numeric/non-finite values in dft.json: energy, observables, forces."""
    if not isinstance(dft, dict):
        return [rc.problem(rc.DFT_NUMBER, "dft.json is not an object")]
    problems = []
    for key in DFT_FINITE_FIELDS:
        value = dft.get(key)
        if value is None:
            continue                     # optional field
        if not _is_finite_number(value):
            problems.append(rc.problem(
                rc.DFT_NUMBER, f"dft.json: {key} is not a finite number"))
    # Energy in two units must agree: otherwise the block "energy" is a set of
    # inconsistent numbers (audit 14, H-03).
    eh, ev = dft.get("energy_hartree"), dft.get("energy_ev")
    if _is_finite_number(eh) and _is_finite_number(ev):
        if abs(float(eh) * consensus.HARTREE_TO_EV - float(ev)) > 0.02:
            problems.append(rc.problem(
                rc.DFT_ENERGY,
                "dft.json: energy_hartree does not agree with energy_ev"))
    dipole = dft.get("dipole_debye")
    if dipole is not None:
        if not isinstance(dipole, list) or len(dipole) != 3 \
                or not all(_is_finite_number(x) for x in dipole):
            problems.append(rc.problem(
                rc.DFT_NUMBER,
                "dft.json: dipole_debye is not 3 finite numbers"))
    forces = dft.get("forces_ev_ang")
    if forces is not None:
        if not isinstance(forces, list):
            problems.append(rc.problem(
                rc.DFT_NUMBER, "dft.json: forces_ev_ang is not a list"))
        else:
            for idx, row in enumerate(forces):
                if not isinstance(row, list) or len(row) != 3 \
                        or not all(_is_finite_number(x) for x in row):
                    problems.append(rc.problem(
                        rc.DFT_NUMBER,
                        f"dft.json: forces of atom {idx} are not 3 finite numbers"))
                    break
    # v17: block 1 carries one isolated-atom energy per element (a map), so
    # E_binding can be recomputed by anyone instead of trusting a node cache.
    iso = dft.get("e_isolated_atom")
    if iso is not None:
        if not isinstance(iso, dict) or not iso:
            problems.append(rc.problem(
                rc.DFT_NUMBER,
                "dft.json: e_isolated_atom is not a non-empty object"))
        else:
            for sym, value in iso.items():
                if not isinstance(sym, str) or not _is_finite_number(value):
                    problems.append(rc.problem(
                        rc.DFT_NUMBER,
                        f"dft.json: e_isolated_atom[{sym!r}] is not a finite number"))
                    break
    return problems


DFT_FINITE_FIELDS = (
    "energy_ev", "homo_lumo_gap_ev", "gap_alpha_ev", "gap_beta_ev",
    "magnetic_moment", "dipole_total_debye", "e_binding_per_atom_ev",
    "e_isolated_atom_ev",
)
