"""Block and chain verification: structure, money, DFT recomputation, marker.

Checks run from cheap to expensive: header schema and hashes, geometry from the
seed, transactions/UTXO, the blob hash, and only then the DFT run.
"""

import hashlib
import json
import os
import time

import numpy as np

from ..core import durable
from ..core import reasons as rc
from ..protocol import consensus
from ..protocol import genesis as genesis_rule
from ..protocol.block import (
    STATE_PATH_RE,
    parse_block_time,
    pq_key_for,
    pq_needs,
    pq_problems,
    tx_shape_problems,
    validate_header,
)
from ..protocol.consensus import (
    COINBASE_MATURITY,
    MAX_INPUTS_PER_TX,
    MAX_TXS_PER_BLOCK,
)
from ..protocol.geometry import draw_diameter, geometry_for_header, species_for_header
from ..protocol.hashing import (
    ZERO_HASH,
    dft_sha256,
    tx_root_of,
    txid_of,
)
from ..protocol.template import header_is_v301
from ..protocol.tx import (
    SHA_RE,
    _is_finite_number,
    _policy_or_legacy,
    coinbase_cap,
    dft_number_problems,
    invalid_outputs,
    policy_addresses,
    policy_pays_alone,
    primary_address,
    sum_outputs,
    witness_problems,
    witness_public_key,
)
from ..protocol.wire import WireError
from . import checkpoints as chain_checkpoints
from . import index as chain_index
from . import novelty, utxo_commit, utxo_trie
from . import schedule as chain_schedule
from .blobs import BlobTooBig, blob_path, blob_sha256
from .files_views import _input_key, blocks_on_disk
from .paths import blocks_dir, now_iso  # noqa: F401 - chain facade
from .queries import list_blocks
from .store import _block_id_of_file, read_block, read_header

VERIFIED_MARKER = ".verified.json"


_VERIFIED_SCHEMA = 1


MAX_TX_PROBLEMS = 200


MAX_BAD_SIGNATURES = 16


def _utxo_apply(utxo: dict, tx: dict, tid: str, height: int | None) -> None:
    """Adds transaction outputs to UTXO (a garbage value counts as zero)."""
    outputs = tx.get("outputs") if isinstance(tx, dict) else None
    if not isinstance(outputs, list):
        return
    for vout, out in enumerate(outputs):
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


def _labelled(label: str, problems) -> list[str]:
    """Prefix problems with the block label, keeping each problem's code.

    The message format is exactly the old one (`"{label}: {p}"`); only the type
    changes, from a plain `str` to a `Problem` that also carries `.code`, so a
    test can ask for the reason without reading the text.
    """
    return [rc.problem(getattr(p, "code", rc.OK), f"{label}: {p}")
            for p in problems or []]


def _check_txs(txs: list[dict], utxo: dict, label: str,
               add_outputs: bool = False,
               height: int | None = None,
               n_atoms: int | None = None,
               forkid: str | None = None) -> tuple[int, list[str]]:
    """Money, shape and signature rules of one block's transactions.

    forkid - the identity of the chain (the block_id of block 1). Every
    transaction must carry exactly that id: it is inside txid and therefore
    inside the signature, so a transaction of another chain is invalid even
    when the signature itself is fine (audit 6e0b05f, M-01). None means "no
    chain context" - a values-only call from a test or a tool.
    """
    problems = []
    coinbases = [t for t in txs
                 if isinstance(t, dict) and t.get("type") == "coinbase"]
    if len(coinbases) != 1:
        problems.append(rc.problem(
            rc.BLOCK_COINBASE,
            f"{label}: {len(coinbases)} coinbase transactions, 1 expected"))
    transfers = [t for t in txs
                 if not (isinstance(t, dict) and t.get("type") == "coinbase")]
    if len(transfers) > MAX_TXS_PER_BLOCK:
        problems.append(rc.problem(
            rc.BLOCK_TX_COUNT,
            f"{label}: {len(transfers)} transfers > {MAX_TXS_PER_BLOCK}"))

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
        # an attempt to bloat the block (audit 11, F-01). Codes are kept: the label
        # is a prefix, the `Problem` underneath still carries its own.
        problems.extend(_labelled(label, tx_shape_problems(tx)))
        if not isinstance(tx, dict):
            continue
        if (forkid is not None and tx.get("forkid") != forkid
                and not (tx.get("type") == "coinbase"
                         and tx.get("height") == 1)):
            # Transaction for another chain: keep checking (a full problem list is
            # needed), but the block will be rejected anyway.
            problems.append(rc.problem(
                rc.TX_FORKID,
                f"{label}: transaction from another chain "
                f"({str(tx.get('forkid'))[:16]}... != {forkid[:16]}...)"))
        try:
            actual = txid_of(tx)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            problems.append(rc.problem(
                rc.TX_SHAPE, f"{label}: transaction cannot be hashed"))
            continue
        claimed = tx.get("txid")
        if claimed is not None and not isinstance(claimed, str):
            problems.append(rc.problem(
                rc.TX_TXID, f"{label}: txid is not a string"))
            tid = actual
        else:
            tid = claimed or actual
        if tid != actual:
            problems.append(rc.problem(
                rc.TX_TXID, f"{label}: txid does not match the content"))
        if tid in seen_tids:
            # The same txid twice is either duplicate work or an attempt to bloat the
            # block (audit 7, L1).
            problems.append(rc.problem(
                rc.BLOCK_DUP_TX,
                f"{label}: txid {str(tid)[:12]}... repeats in the block"))
        seen_tids.add(tid)
        problems.extend(_labelled(label, invalid_outputs(tx)))
        outputs = tx.get("outputs")
        if not isinstance(outputs, list) or not outputs:
            problems.append(rc.problem(
                rc.TX_SHAPE, f"{label}: the transaction has no outputs"))
        if tx.get("type") == "coinbase":
            # Coinbase input shape: exactly one {"coinbase": "block-NNNNNN"} and exactly
            # this height. 30k stubs bloated a block for nothing (audit 14, L-02).
            cb_inputs = tx.get("inputs")
            want = f"block-{int(height):06d}" if height is not None else None
            if (not isinstance(cb_inputs, list) or len(cb_inputs) != 1
                    or not isinstance(cb_inputs[0], dict)
                    or set(cb_inputs[0]) != {"coinbase"}):
                problems.append(rc.problem(
                    rc.BLOCK_COINBASE,
                    f"{label}: coinbase: exactly one input required "
                    f"{{\"coinbase\": \"block-NNNNNN\"}}"))
            elif not isinstance(cb_inputs[0]["coinbase"], str):
                problems.append(rc.problem(
                    rc.BLOCK_COINBASE,
                    f"{label}: coinbase.inputs[0].coinbase is not a string"))
            elif want is not None and cb_inputs[0]["coinbase"] != want:
                problems.append(rc.problem(
                    rc.BLOCK_COINBASE,
                    f"{label}: coinbase.inputs[0].coinbase "
                    f"{cb_inputs[0]['coinbase']!r} != {want!r}"))
            _utxo_apply(work, tx, tid, height)
            continue

        inputs = tx.get("inputs")
        if not isinstance(inputs, list) or not inputs:
            # An empty transfer (0 inputs, 0 outputs) used to pass and gave a block of
            # garbage txs with the same txid (audit 7, L1).
            problems.append(rc.problem(
                rc.TX_SHAPE, f"{label}: the transfer has no inputs"))
        elif len(inputs) > MAX_INPUTS_PER_TX:
            problems.append(rc.problem(
                rc.TX_TOO_MANY_INPUTS,
                f"{label}: {len(inputs)} inputs > {MAX_INPUTS_PER_TX}"))
            continue
        total_in = 0
        needs: list = []
        # A non-list inputs is already a TX_SHAPE problem; iterating it here
        # raised TypeError out of the verdict (audit 2026-12-19, A-12).
        for i in (inputs if isinstance(inputs, list) else []):
            if bad_sigs >= MAX_BAD_SIGNATURES:
                problems.append(rc.problem(
                    rc.TX_SIGNATURE,
                    f"{label}: more than {MAX_BAD_SIGNATURES} bad signatures - "
                    f"verification stopped"))
                break
            key = _input_key(i)
            if key is None:
                problems.append(rc.problem(
                    rc.TX_SHAPE,
                    f"{label}: input {str(i)[:40]}... is malformed "
                    f"(txid must be 64 hex and vout an integer >= 0)"))
                continue
            if key not in work:
                problems.append(rc.problem(
                    rc.TX_UNKNOWN_INPUT,
                    f"{label}: input {key} references an unknown/spent output"))
                continue
            info = work.pop(key)
            total_in += info["value"]
            if (height is not None and info.get("coinbase")
                    and height - int(info.get("height") or 0) < COINBASE_MATURITY):
                problems.append(rc.problem(
                    rc.TX_IMMATURE,
                    f"{label}: input {key} is an immature coinbase "
                    f"({height} - {info.get('height')} < {COINBASE_MATURITY})"))

            policy = _policy_or_legacy(info)
            ed_key = witness_public_key(i)
            required = pq_needs(policy, i, ed_key)
            needs.extend(required)
            pq_key = (pq_key_for(tx, required[0])
                      if required and ed_key is not None else None)
            w_problems, w_bad = witness_problems(policy, i, tid, height,
                                                 pq_key=pq_key)
            problems.extend(_labelled(label, [
                rc.problem(getattr(p, "code", rc.TX_SIGNATURE),
                           f"input {key}: {p}") for p in w_problems]))
            bad_sigs += w_bad

        problems.extend(_labelled(label, pq_problems(tx, needs, tid)))
        total_out = sum_outputs(tx)
        if total_in < total_out:
            problems.append(rc.problem(
                rc.TX_SUM,
                f"{label}: sum of inputs {total_in} < sum of outputs {total_out}"))
        # The fee of a "garbage" transaction (bad signature etc.) must not inflate
        # the coinbase cap: the cap comes from clean inputs (audit 8, L1).
        if len(problems) == problems_before:
            block_fee += max(0, total_in - total_out)
        _utxo_apply(work, tx, tid, height)

    if coinbases and height is not None:
        # coinbase.height must equal the block height: `height` is part of the
        # body and of txid (`hashing.txid_of`), so a coinbase minted for another
        # height has another txid and would not be the one this block
        # references; the equality also keeps one coinbase (and one UTXO key)
        # per height.
        cb_height = coinbases[0].get("height")
        if type(cb_height) is not int or cb_height != int(height):
            problems.append(rc.problem(
                rc.BLOCK_COINBASE,
                f"{label}: coinbase.height {cb_height!r} != block height {height} "
                f"(the coinbase would not belong to this block)"))

    if coinbases:
        # sum_outputs does not raise on garbage: the block is rejected by
        # invalid_outputs anyway, but the check must not throw.
        cb_value = sum_outputs(coinbases[0])
        # Emission is fixed per block (50 000 000), independent of atom count.
        cap = coinbase_cap(n_atoms, block_fee)
        if cb_value > cap:
            problems.append(rc.problem(
                rc.BLOCK_COINBASE,
                f"{label}: coinbase {cb_value} > subsidy {cap} "
                f"(n={n_atoms}, fees {block_fee})"))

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
    except (TypeError, ValueError, OverflowError):
        n_atoms = -1
    geom = dft.get("geometry")
    forces = dft.get("forces_ev_ang")
    if not isinstance(geom, list) or len(geom) != n_atoms:
        problems.append(rc.problem(rc.BLOCK_GEOMETRY,
                                   "dft.json: geometry does not match n_atoms"))
    if not isinstance(forces, list) or len(forces) != n_atoms:
        problems.append(rc.problem(rc.DFT_NUMBER,
                                   "dft.json: forces do not match n_atoms"))
    if dft.get("energy_ev") is None:
        problems.append(rc.problem(rc.DFT_NUMBER, "dft.json: no energy_ev"))
    problems.extend(dft_number_problems(dft))
    # Calculation parameters in dft.json must match the header: otherwise a
    # block holds two different descriptions of one run, and dataset metadata
    # (charge, multiplicity, diameter) can be substituted without touching the
    # consensus numbers (audit 19, L-09).
    for key in ("charge", "multiplicity"):
        if key in dft and dft.get(key) is not None:
            val = dft.get(key)
            try:
                same = (_is_finite_number(val)
                        and int(val) == int(header.get(key)))
            except (TypeError, ValueError, OverflowError):
                same = False
            if not same:
                problems.append(rc.problem(
                    rc.DFT_NUMBER,
                    f"dft.json: {key} {dft.get(key)!r} != "
                    f"header {header.get(key)!r}"))
    # v17: the isolated-atom energies live in block 1 and must follow from the
    # composition; E_binding must follow from them and E. Pure checks - any
    # node verifies a chain without running CP2K.
    comp = header.get("composition")
    iso = dft.get("e_isolated_atom")
    if iso is not None:
        # Legacy blocks carried the map in block 1; after the genesis anchor it
        # belongs to the first COMPUTED block (seq 2). Both are accepted here:
        # a v27 chain and the new one must be verifiable by the same tool.
        if header.get("seq") not in (1, 2):
            problems.append(rc.problem(
                rc.DFT_SPECIES,
                "dft.json: e_isolated_atom belongs to the first computed block only"))
        if isinstance(iso, dict) and isinstance(comp, dict) and set(iso) != set(comp):
            problems.append(rc.problem(
                rc.DFT_SPECIES,
                f"dft.json: e_isolated_atom elements {sorted(iso)} "
                f"!= composition {sorted(comp)}"))
        elif isinstance(iso, dict) and isinstance(comp, dict) and comp:
            total = sum(int(v) for v in comp.values()
                        if type(v) is int and v > 0) or 1
            mean = None
            if (all(type(comp[s]) is int and comp[s] > 0 for s in comp)
                    and all(_is_finite_number(iso.get(s)) for s in comp)):
                try:
                    mean = sum(float(iso[s]) * int(comp[s])
                               for s in comp) / total
                except (TypeError, ValueError, OverflowError, KeyError):
                    mean = None
            if mean is not None and _is_finite_number(mean):
                saved = dft.get("e_isolated_atom_ev")
                if (isinstance(saved, (int, float))
                        and _is_finite_number(saved)
                        and abs(float(saved) - mean) > 0.01):
                    problems.append(rc.problem(
                        rc.DFT_BINDING,
                        "dft.json: e_isolated_atom_ev does not follow "
                        "from the map"))
                e_ev = dft.get("energy_ev")
                bind = dft.get("e_binding_per_atom_ev")
                if (isinstance(e_ev, (int, float))
                        and isinstance(bind, (int, float))
                        and _is_finite_number(e_ev)
                        and _is_finite_number(bind) and n_atoms > 0
                        and abs(float(bind)
                                - (mean * n_atoms - float(e_ev)) / n_atoms) > 0.02):
                    problems.append(rc.problem(
                        rc.DFT_BINDING,
                        "dft.json: e_binding_per_atom_ev does not "
                        "follow from E_iso and E"))
    if dft.get("atom_diameter") is not None:
        try:
            want_d = consensus.canonical_diameter_text(header.get("atom_diameter"))
            got_d = consensus.canonical_diameter_text(dft.get("atom_diameter"))
        except Exception:  # noqa: BLE001
            want_d, got_d = None, None
        if want_d is not None and got_d != want_d:
            problems.append(rc.problem(
                rc.DFT_DIAMETER,
                f"dft.json: atom_diameter {got_d} != header {want_d}"))
    try:
        dsha = dft_sha256(dft)
    except WireError as e:
        # Garbage that has no canonical bytes (e.g. a JSON lone surrogate or a
        # non-JSON Python value) is a coded problem, not an exception.
        problems.append(rc.problem(rc.DFT_NUMBER,
                                   f"dft.json cannot be hashed: {e}"))
    else:
        if dsha != header.get("dft_sha256"):
            problems.append(rc.problem(
                rc.DFT_NUMBER, "dft_sha256 does not match dft.json"))
    if deep:
        try:
            expect = geometry_for_header(header)
            got = np.asarray(geom, dtype=float)
            if got.shape != expect.shape or not np.allclose(got, expect,
                                                            atol=1e-6, rtol=0.0):
                problems.append(rc.problem(
                    rc.BLOCK_GEOMETRY,
                    "geometry is not the draw of its template"))
            # The diameter is a label derived from the drawn structure: a
            # header that carries another one describes another cluster.
            try:
                want_d = consensus.canonical_diameter_text(
                    draw_diameter(expect))
                got_d = consensus.canonical_diameter_text(
                    header.get("atom_diameter"))
            except (TypeError, ValueError):
                want_d = got_d = None
            if want_d is not None and got_d != want_d:
                problems.append(rc.problem(
                    rc.BLOCK_DIAMETER,
                    f"atom_diameter {got_d} is not the drawn structure "
                    f"({want_d})"))
        except Exception as e:  # noqa: BLE001
            problems.append(rc.problem(
                rc.BLOCK_GEOMETRY, f"geometry cannot be reproduced: {e}"))

    # Atom species are also derived from the seed and composition: otherwise any
    # element arrangement could be declared and the "wrong" system computed.
    species = dft.get("species")
    comp = header.get("composition")
    if isinstance(comp, dict) and len(comp) > 1 and not species:
        problems.append(rc.problem(
            rc.DFT_SPECIES,
            "dft.json: no species for a multi-component system"))
    elif species is not None:
        try:
            want = species_for_header(header)
            if [str(s) for s in species] != want:
                problems.append(rc.problem(
                    rc.DFT_SPECIES, "atom species are not the template draw"))
        except Exception as e:  # noqa: BLE001
            problems.append(rc.problem(
                rc.DFT_SPECIES, f"atom species cannot be reproduced: {e}"))
    return problems


def template_coinbase_problems(header: dict, txs: list[dict]) -> list[str]:
    """v30.1: the coinbase pays the template's address exactly the worker reward.

    The payout address is inside `template_hash`, so a block that pays someone
    else is invalid for every peer, not only for the worker who computed it.
    The rest of the emission (and the fees) is one output to the assembler.

    "Paid" means a plain `p2pkh{worker}` output of REWARD: the worker must be
    able to spend it ALONE. A policy that only lists the address is not a
    payment - `or{worker, assembler}` lets the assembler take it, `timelock`
    freezes it (audit 2026-12-14, B-1).
    """
    if not header_is_v301(header):
        return []
    coins = [t for t in txs
             if isinstance(t, dict) and t.get("type") == "coinbase"]
    if len(coins) != 1:
        return []      # the count is already reported as BLOCK_COINBASE
    outs = coins[0].get("outputs")
    if not isinstance(outs, list) or not outs:
        return []      # shape is reported by tx_shape_problems
    address = str(header.get("worker_address") or "")

    def pays_worker(out) -> bool:
        return (isinstance(out, dict)
                and out.get("value") == consensus.REWARD_VALUE
                and policy_pays_alone(out.get("policy"), address))

    if not any(pays_worker(o) for o in outs):
        return [rc.problem(
            rc.TEMPLATE_REWARD,
            f"coinbase: no plain p2pkh output pays the template address "
            f"{str(address)[:12]}... exactly {consensus.REWARD_VALUE} "
            f"(an or/timelock/hashlock/m-of-n output does not give the "
            f"worker the coins)")]
    # The assembler may BE the worker (one address for both): the block then
    # carries two outputs of REWARD to that address - the reward and the
    # assembler's remainder. "Exactly one worker output" cannot be enforced on
    # chain (an output carries no role) and is not needed: two such outputs are
    # the reward plus the assembler's own share, while the emission cap bounds
    # the total. The strict rule was reverted after the live chain (worker ==
    # assembler) refused to load (audit 2026-12-14, S4-10).
    rest = [o for o in outs if not pays_worker(o)]
    if len(rest) > 1:
        return [rc.problem(
            rc.TEMPLATE_REWARD,
            f"coinbase: the remainder must be one output to the assembler, "
            f"found {len(rest)}")]
    return []


def state_problems(element_dir: str, header: dict) -> list[str]:
    """The state file a block references: name, presence, size and sha256.

    Split out of `_verify_block` so a caller can check the block itself first
    and download its state only when the block is structurally valid. A blob is
    up to `max_state_bytes(n)` (64 MiB even at n=2, ~15 GiB at n=2000), and a
    peer must not get one written by sending a block that fails a hash check
    (audit 2026-12-05, F-01).
    """
    try:
        n_atoms = int(header.get("n_atoms", -1))
    except (TypeError, ValueError):
        n_atoms = -1
    sha = header.get("state_sha256")
    rel = header.get("state_path")
    if not sha or not rel:
        return [rc.problem(rc.BLOCK_STATE, "no state_sha256/state_path")]
    if not SHA_RE.match(str(sha)) or not STATE_PATH_RE.match(str(rel)):
        return [rc.problem(
            rc.BLOCK_STATE, "state_sha256/state_path have an invalid format")]
    if str(rel) != f"blobs/{sha}.wfn":
        # Otherwise the block references one file while another is downloaded/removed
        # (audit 19, H-01/L-02).
        return [rc.problem(
            rc.BLOCK_STATE,
            f"state_path {rel!r} does not match state_sha256 "
            f"(blobs/{sha}.wfn required)")]
    blob = blob_path(element_dir, str(rel))
    if not os.path.exists(blob):
        return [rc.problem(
            rc.BLOCK_STATE,
            f"no state file {rel} (a blob from a peer is needed)")]
    limit = consensus.max_state_bytes(n_atoms) if n_atoms > 0 else None
    try:
        if blob_sha256(element_dir, str(rel), max_bytes=limit) != sha:
            return [rc.problem(rc.BLOCK_STATE,
                               "state file sha256 does not match")]
    except BlobTooBig as e:
        return [rc.problem(rc.BLOCK_STATE, f"state file {e}")]
    except Exception as e:  # noqa: BLE001
        return [rc.problem(rc.BLOCK_STATE,
                           f"state file is unreadable: {e}")]
    return []


def _utxo_root_problems(header: dict, txs: list[dict], utxo,
                        seq: int) -> list[str]:
    """`utxo_root` vs the set after this block, when the pre-state is known."""
    if type(seq) is not int or seq < 1:
        return []
    try:
        after = utxo_commit.root_after(utxo, txs, seq)
    except Exception as e:  # noqa: BLE001 - a verdict, not a crash
        return [rc.problem(rc.BLOCK_UTXO_ROOT,
                           f"utxo_root cannot be checked: "
                           f"{type(e).__name__}: {e}")]
    if after != header.get("utxo_root"):
        return [rc.problem(
            rc.BLOCK_UTXO_ROOT,
            "utxo_root does not match the UTXO set after the block")]
    return []


def verify_block(element_dir: str, block_path: str,
                 expected_seq: int | None = None,
                 expected_prev: str | None = None,
                 utxo: dict | None = None,
                 parsed: tuple | None = None,
                 prev_time: int | None = None,
                 time_window: list[int] | None = None,
                 now_sec: int | None = None,
                 forkid: str | None = None,
                 require_state: bool = True,
                 genesis_id: str | None = None,
                 check_utxo_root: bool = True,
                 allowed_bases: set[str] | None = None,
                 novelty_prefix: dict | None = None) -> dict:
    """Wrapper: an invalid/broken block returns ok=False instead of raising.

    parsed=(header, dft, txs, names) - an already read block: accepting a
    foreign block must not unpack the zip twice (2x memory peak, audit 10, H1).

    The v17 schedule size and the block-time context are DERIVED from the chain
    in `element_dir` unless the caller passes them: a branch precheck must pass
    its own `prev_time`/`time_window`, because the local chain is not the branch.

    require_state=False skips the state file (presence, size, sha256): a peer's
    block is checked first, its blob is downloaded only after that
    (audit 2026-12-05, F-01). `state_problems` checks the file separately.

    check_utxo_root checks the header's commitment against the set after the
    block. It needs the pre-state (the `utxo` argument or the local view) and
    is therefore O(N) in the set: the append path pays it once per block, the
    branch deep pass already checked it in `precheck_branch`.
    """
    try:
        return _verify_block(element_dir, block_path, expected_seq=expected_seq,
                             expected_prev=expected_prev, utxo=utxo,
                             parsed=parsed,
                             prev_time=prev_time, time_window=time_window,
                             now_sec=now_sec, forkid=forkid,
                             require_state=require_state,
                             genesis_id=genesis_id,
                             check_utxo_root=check_utxo_root,
                             allowed_bases=allowed_bases,
                             novelty_prefix=novelty_prefix)
    except Exception as e:  # noqa: BLE001
        return {"ok": False,
                "problems": [f"block is not verifiable: {type(e).__name__}: {e}"],
                "header": {}, "dft": {}, "txs": []}


def _verify_block(element_dir: str, block_path: str,
                  expected_seq: int | None = None,
                  expected_prev: str | None = None,
                  utxo: dict | None = None,
                  parsed: tuple | None = None,
                  prev_time: int | None = None,
                  time_window: list[int] | None = None,
                  now_sec: int | None = None,
                  forkid: str | None = None,
                  require_state: bool = True,
                  genesis_id: str | None = None,
                  check_utxo_root: bool = True,
                  allowed_bases: set[str] | None = None,
                  novelty_prefix: dict | None = None) -> dict:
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
    # v17: the schedule size and the block-time bounds follow from the chain
    # prefix (the local one - a branch precheck passes its own context).
    seq_hint = expected_seq if type(expected_seq) is int else header.get("seq")
    comp = header.get("composition")
    # A chain is one composition: refuse a mid-chain change at the single-block
    # gate too, so it cannot publish a block that verify_chain rejects later
    # (audit L-01).
    first = list_blocks(element_dir)
    if first and os.path.abspath(first[0]["path"]) != os.path.abspath(block_path):
        first_hdr = read_header(first[0]["path"])
        first_comp = first_hdr.get("composition")
        if first_comp is not None and comp != first_comp:
            problems.append(rc.problem(
                rc.BLOCK_COMPOSITION,
                f"composition {comp} != chain composition {first_comp}"))
    if type(seq_hint) is int and seq_hint >= 1:
        if time_window is None:
            prev_time, time_window = chain_schedule.time_window_before(
                element_dir, seq_hint - 1)
    if now_sec is None:
        now_sec = int(time.time())
    if allowed_bases is None:
        seq_now = header.get("seq")
        earlier = [b["block_id"] for b in first
                   if type(seq_now) is not int or b["seq"] < seq_now]
        allowed_bases = {b_id for b_id in
                         earlier[-consensus.TEMPLATE_WINDOW_BLOCKS:] if b_id}
    problems.extend(validate_header(header, expected_seq=expected_seq,
                                    expected_system=system,
                                    prev_time=prev_time,
                                    time_window=time_window,
                                    now_sec=now_sec,
                                    allowed_bases=allowed_bases))
    chain_fid = forkid or chain_checkpoints.forkid_of(
        element_dir, first if isinstance(first, list) else None)
    cp_problem = chain_checkpoints.mismatch_problem(header, forkid=chain_fid)
    if cp_problem is not None:
        problems.append(cp_problem)
    if expected_prev is not None and header.get("prev_id") != expected_prev:
        problems.append(rc.problem(rc.BLOCK_ID,
                                   "prev_id does not match the local chain head"))
    seq = header.get("seq") if type(header.get("seq")) is int else -1

    # Block 1 is the special genesis: no DFT, no state, no transactions. It is
    # recognized by its shape, so a tool can verify a chain without config; the
    # master also passes `genesis_id` and refuses another network's genesis.
    if seq == 1 and genesis_rule.is_genesis(header, dft, txs):
        problems.extend(genesis_rule.problems(header, dft, txs))
        if genesis_id is not None and header.get("block_id") != genesis_id:
            problems.append(rc.problem(
                rc.BLOCK_ID, "block 1 is not this network's genesis"))
        return {"ok": not problems, "problems": problems,
                "header": header, "dft": dft, "txs": txs}
    if seq == 1 and genesis_id is not None:
        problems.append(rc.problem(
            rc.BLOCK_ID, "block 1 is not the special genesis"))

    try:
        n_atoms = int(header.get("n_atoms", -1))
    except (TypeError, ValueError, OverflowError):
        n_atoms = -1
    # The state file is the only expensive part of this check (a hash of up to
    # max_state_bytes(n)). A caller that verifies a foreign block first asks
    # with require_state=False, and downloads the blob only after the block
    # itself passed (audit 2026-12-05, F-01).
    if require_state:
        problems.extend(state_problems(element_dir, header))

    if tx_root_of(txs) != header.get("tx_root"):
        problems.append(rc.problem(rc.BLOCK_TX_ROOT,
                                   "tx_root does not match the block transactions"))

    if not dft:
        problems.append(rc.problem(rc.DFT_NUMBER,
                                   "no dft.json - the block cannot be recomputed"))
    else:
        problems.extend(_dft_problems(header, dft))
        if header_is_v301(header):
            # The peer-side v30.1 rules: quota and novelty over the prefix.
            # A reorg precheck passes the BRANCH prefix explicitly: the local
            # blocks above the ancestor are about to be rolled back and must
            # not reject a branch block as a duplicate or eat its quota.
            if novelty_prefix is not None:
                prefix = novelty_prefix
            else:
                prefix = novelty.prefix_state(
                    element_dir, exclude_id=str(header.get("block_id") or ""))
            v301, _fp = novelty.block_problems(
                header, dft, counts=prefix["counts"],
                buckets=prefix["buckets"],
                formula_size=novelty.formula_size(header))
            problems.extend(_labelled(os.path.basename(block_path), v301))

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
                                    forkid=forkid)
        problems.extend(tx_problems)
        problems.extend(_labelled(os.path.basename(block_path),
                                  template_coinbase_problems(header, txs)))
        if check_utxo_root and not tx_problems:
            problems.extend(_utxo_root_problems(header, txs, utxo, seq))
    finally:
        if owns_utxo:
            utxo.close()

    return {"ok": not problems, "problems": problems,
            "header": header, "dft": dft, "txs": txs}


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
        durable.atomic_replace(tmp, os.path.join(element_dir, VERIFIED_MARKER))
    except OSError:
        pass


def verify_chain(element_dir: str, system: str | None = None,
                 multiplicity_check=None, deep: bool = True,
                 genesis_id: str | None = None,
                 state_missing_ok=None) -> dict:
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
    # A pinned checkpoint whose block-hash chain 1..H matches makes the prefix
    # trusted by its hashes: the .wfn files and the geometry redraw of those
    # blocks are not needed. A mismatch trusts nothing.
    cp_match = chain_checkpoints.verify_prefix(element_dir, blocks=blocks)
    trusted_prefix = int(cp_match["height"]) if cp_match.get("matched") else 0
    early_forkid = chain_checkpoints.forkid_of(blocks=blocks)
    problems = []
    utxo: dict = {}
    trie_state: utxo_trie.Trie | None = utxo_trie.Trie()
    expected_prev = ZERO_HASH
    expected_seq = 1
    chain_composition = None
    recent_ids: list[str] = []
    v301_counts: dict = {}
    v301_buckets: dict = {}
    chain_chemistry = None
    chain_charge = None
    chain_forkid = None
    used_blobs: set[str] = set()
    # v17: expected size from the chain's own times, block by block.
    times: list[int] = []
    now_sec = int(time.time())

    for b in blocks:
        if b["seq"] != expected_seq:
            problems.append(rc.problem(
                rc.BLOCK_SEQ,
                f"gap in numbering: expected {expected_seq}, found {b['seq']}"))
        if system and b["system"] != system:
            problems.append(rc.problem(
                rc.BLOCK_SYSTEM, f"{b['name']}: system {b['system']} != {system}"))

        try:
            header, dft, txs, names = read_block(b["path"])
        except Exception as e:  # noqa: BLE001
            problems.append(rc.problem(
                rc.BLOCK_STATE, f"{b['name']}: not readable as a zip ({e})"))
            expected_seq += 1
            continue

        is_v301 = header_is_v301(header)
        prev_t = times[-1] if times else None

        # Any garbage in a block is a problems entry, not an exception:
        # verify_chain is the only repair tool after disk corruption
        # (audit 8, M1).
        try:
            cp_problem = chain_checkpoints.mismatch_problem(
                header, forkid=chain_forkid or early_forkid)
            if cp_problem is not None:
                problems.append(rc.problem(
                    getattr(cp_problem, "code", rc.BLOCK_CHECKPOINT),
                    f"{b['name']}: {cp_problem}"))
            problems.extend(_labelled(b["name"], validate_header(
                header, expected_seq=b["seq"], expected_system=b["system"],
                prev_time=prev_t,
                time_window=times[-consensus.V17_MTP_WINDOW:],
                now_sec=now_sec,
                allowed_bases=set(recent_ids[-consensus.TEMPLATE_WINDOW_BLOCKS:]))))
            if multiplicity_check is not None:
                try:
                    want_mult = int(multiplicity_check(int(header.get("n_atoms") or 0)))
                except Exception:  # noqa: BLE001
                    want_mult = None
                if want_mult is not None and header.get("multiplicity") != want_mult:
                    problems.append(rc.problem(
                        rc.BLOCK_MULTIPLICITY,
                        f"{b['name']}: multiplicity {header.get('multiplicity')} "
                        f"!= expected {want_mult} (the repair tool must not "
                        f"be weaker than acceptance)"))

            # Chemistry is a CHAIN property (v9): one element catalogue per chain.
            # The CP2K build is in block_id (it makes the block byte-reproducible), but
            # it does NOT pin the chain: a block is verified by its own run from its
            # .wfn, and the numbers within tolerances decide, not the binary version.
            # Therefore blocks of different builds in one chain are allowed.
            # blocks of different builds are allowed in one chain.
            if chain_charge is None:
                chain_charge = header.get("charge")
            elif header.get("charge") != chain_charge:
                problems.append(rc.problem(
                    rc.BLOCK_CHARGE,
                    f"{b['name']}: charge {header.get('charge')} "
                    f"!= {chain_charge} (as in the first block)"))
            # The forkid of the chain is the `block_id` of block 1: the
            # transactions of every later block must carry it.
            if chain_forkid is None:
                chain_forkid = header.get("block_id")
            if chain_chemistry is None:
                chain_chemistry = header.get("chemistry")
            elif header.get("chemistry") != chain_chemistry:
                problems.append(rc.problem(
                    rc.BLOCK_CHEMISTRY,
                    f"{b['name']}: chemistry does not match the first "
                    f"block of the chain (another basis/potential = "
                    f"another chain)"))

            if chain_composition is None:
                chain_composition = header.get("composition")
            elif header.get("composition") != chain_composition:
                problems.append(rc.problem(
                    rc.BLOCK_COMPOSITION,
                    f"{b['name']}: composition {header.get('composition')} "
                    f"!= chain composition {chain_composition}"))
            if header.get("prev_id") != expected_prev:
                problems.append(rc.problem(
                    rc.BLOCK_ID,
                    f"{b['name']}: prev_id does not match the previous block"))

            if tx_root_of(txs) != header.get("tx_root"):
                problems.append(rc.problem(
                    rc.BLOCK_TX_ROOT,
                    f"{b['name']}: tx_root does not match the transactions"))

            # The special genesis: no dft, no state, no transactions. Record
            # its time/size for the schedule and move on.
            if b["seq"] == 1 and genesis_rule.is_genesis(header, dft, txs):
                problems.extend(_labelled(
                    b["name"], genesis_rule.problems(header, dft, txs)))
                if genesis_id is not None and header.get("block_id") != genesis_id:
                    problems.append(rc.problem(
                        rc.BLOCK_ID,
                        f"{b['name']}: block 1 is not this network's genesis"))
                gen_created = (parse_block_time(header.get("created_at"))
                               or consensus.GENESIS_TIME)
                times.append(gen_created)
                recent_ids.append(str(header.get("block_id") or ""))
                expected_prev = header.get("block_id") or ""
                expected_seq += 1
                continue
            if b["seq"] == 1 and genesis_id is not None:
                problems.append(rc.problem(
                    rc.BLOCK_ID,
                    f"{b['name']}: block 1 is not the special genesis"))

            if not dft:
                problems.append(rc.problem(
                    rc.DFT_NUMBER,
                    f"{b['name']}: no dft.json - the block cannot be recomputed"))
            else:
                # The same checks as at acceptance: the history repair tool must not be
                # weaker than acceptance (audit 9, M1).
                problems.extend(_labelled(b["name"],
                                          _dft_problems(
                                              header, dft,
                                              deep=deep and int(b["seq"]) > trusted_prefix)))
                if is_v301:
                    v301, mine = novelty.block_problems(
                        header, dft, counts=v301_counts,
                        buckets=v301_buckets,
                        formula_size=novelty.formula_size(header))
                    problems.extend(_labelled(b["name"], v301))
                    n = int(header.get("n_atoms") or 0)
                    v301_counts[n] = v301_counts.get(n, 0) + 1
                    if mine is not None:
                        v301_buckets.setdefault(n, []).append(mine)

            sha = header.get("state_sha256")
            rel = header.get("state_path")
            if isinstance(rel, str) and rel:
                used_blobs.add(rel)
            if b["seq"] <= trusted_prefix:
                # checkpoint-trusted prefix: the hash chain is checked by
                # verify_prefix; its .wfn files are not needed on this node.
                pass
            elif not sha or not rel:
                problems.append(rc.problem(
                    rc.BLOCK_STATE,
                    f"{b['name']}: no state_sha256/state_path"))
            elif not SHA_RE.match(str(sha)) or not STATE_PATH_RE.match(str(rel)):
                problems.append(rc.problem(
                    rc.BLOCK_STATE,
                    f"{b['name']}: state_sha256/state_path have an invalid format"))
            else:
                blob = blob_path(element_dir, str(rel))
                if not os.path.exists(blob):
                    # A structurally synced block may not have its .wfn yet:
                    # the lazy verifier will fetch it. A DFT-verified block
                    # must have one.
                    if state_missing_ok is None or not state_missing_ok(
                            b["seq"], header):
                        problems.append(rc.problem(
                            rc.BLOCK_STATE,
                            f"{b['name']}: no state file {rel}"))
                else:
                    limit = consensus.max_state_bytes(b["n_atoms"]) if b["n_atoms"] > 0 else None
                    try:
                        # The wfn hash means gigabytes of reads on large blocks: with deep=False the
                        # file was already checked (marker), so only its presence is verified.
                        # only the presence.
                        if deep and blob_sha256(element_dir, str(rel),
                                                max_bytes=limit) != sha:
                            problems.append(rc.problem(
                                rc.BLOCK_STATE,
                                f"{b['name']}: state file sha256 does not match"))
                    except BlobTooBig as e:
                        problems.append(rc.problem(
                            rc.BLOCK_STATE, f"{b['name']}: state file {e}"))
                    except Exception as e:  # noqa: BLE001
                        problems.append(rc.problem(
                            rc.BLOCK_STATE,
                            f"{b['name']}: state file is unreadable ({e})"))

            # Block rules - ONE function for acceptance and history verification.
            # It used to be a separate loop here (outputs added after all txs), so a
            # block spending an output of the same block passed verify_block but broke
            # verify_chain - the node then would not start (audit 7, H1).
            _, tx_problems = _check_txs(txs, utxo, b["name"], add_outputs=True,
                                        height=b["seq"], n_atoms=b["n_atoms"],
                                        forkid=chain_forkid)
            problems.extend(tx_problems)
            problems.extend(_labelled(b["name"],
                                      template_coinbase_problems(header, txs)))
            # The commitment is maintained INCREMENTALLY: one block touches a
            # few leaves, so a deep check stays O(n log N), not O(n * N).
            if trie_state is not None:
                try:
                    trie_state = trie_state.apply_txs(txs, b["seq"])
                except Exception as e:  # noqa: BLE001 - a verdict, not a crash
                    trie_state = None
                    problems.append(rc.problem(
                        rc.BLOCK_UTXO_ROOT,
                        f"{b['name']}: the UTXO trie cannot be built "
                        f"({type(e).__name__}: {e})"))
            # Every block on a full check; on the marker-based startup check only
            # the head - the history was checked when it was accepted.
            if (trie_state is not None and not tx_problems
                    and (deep or b["seq"] == len(blocks))):
                after = trie_state.root_hash()
                if after != header.get("utxo_root"):
                    problems.append(rc.problem(
                        rc.BLOCK_UTXO_ROOT,
                        f"{b['name']}: utxo_root does not match the UTXO "
                        f"set after the block"))

        except Exception as e:  # noqa: BLE001
            problems.append(rc.problem(
                rc.BLOCK_CHECK,
                f"{b['name']}: block check failed: {type(e).__name__}: {e}"))
        created = parse_block_time(header.get("created_at"))
        rec_time = created if created is not None else (times[-1] if times else 0)
        times.append(rec_time)
        recent_ids.append(str(header.get("block_id") or ""))
        expected_prev = header.get("block_id") or ""
        expected_seq += 1

    if not problems and deep:
        _write_marker(element_dir, blocks, system)
    return {"ok": not problems, "blocks": len(blocks), "problems": problems,
            # state_path of all blocks: blobs referenced by them must not be deleted by
            # the GC (audit 15, H-01).
            "used_blobs": used_blobs}
