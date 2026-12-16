"""Block assembly helpers, rollback/restore, chain properties and balances."""

import json
import os
import shutil
import time
import zipfile

import numpy as np

from ..core import log
from ..core.elements import chemistry_for
from ..protocol import consensus, geometry
from ..protocol import template as job_template
from ..protocol.block import SYMBOL_RE, format_block_time
from ..protocol.consensus import (
    BLOCK_VERSION,
    COINBASE_MATURITY,
    DEFAULT_CONFIRMATIONS,
)
from ..protocol.hashing import block_id_of, dft_sha256, tx_root_of, txid_of
from ..protocol.tx import canonical_output
from . import identity, novelty, utxo_commit
from . import index as chain_index
from . import schedule as chain_schedule
from .paths import blocks_dir
from .queries import list_blocks, next_seq, previous_hash, utxo_set
from .store import _BLOCK_ID_CACHE, DFT_NAME, HEADER_NAME, read_block, read_block_txs

_DIAMETER_CACHE: dict[tuple, object] = {}

_HEADER_CACHE: dict[tuple, dict] = {}


def block_name(seq: int, element: str, n_atoms: int) -> str:
    return f"{seq:06d}_{element}_{int(n_atoms)}.zip"


def truncate_chain(element_dir: str, keep_height: int) -> tuple[list[dict], list[dict]]:
    """
    Rolls the chain back to keep_height: blocks above go to orphan/<ts>/.
    Returns (removed blocks, their transfer transactions for the mempool).
    """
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


def height_of_hash(element_dir: str, sha: str) -> int | None:
    """Height of the block with this FILE sha256 (not block_id)."""
    for b in list_blocks(element_dir):
        if b["sha256"] == sha:
            return b["seq"]
    return None


def reset_chain_name(element_dir: str) -> None:
    """Forget the cached chain name (after clearing the directory)."""
    identity.reset_chain_name(element_dir)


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
                multiplicity: int | None = None,
                forkid: str | None = None,
                utxo_before=None,
                template_hash: str | None = None,
                base: str | None = None,
                worker_address: str | None = None) -> str:
    """Creates the next block of the element chain.

    block_id is the canonical header hash (including tx_root, utxo_root,
    wfn_sha, dft_sha, prev_id). Block geometry must be a function of
    (prev_id, nonce).

    utxo_before - the unspent set BEFORE this block (a dict or a lazy view).
    It is used only to commit to the set after the block; when omitted, the
    set is rebuilt from the chain files. The caller may pass its own view to
    avoid a second replay.

    forkid - the identity of the chain: the block_id of block 1. A block does
    not store it in its header: a chain is already linked by prev_id, and the
    hash of block 1 DEFINES it. Every transaction of the block carries it, so a
    transfer cannot move to another chain. A value that disagrees with block 1
    is refused - a chain cannot change its identity mid-way.

    template_hash/base/worker_address - a v30.1 block: the geometry is the draw
    of that template, not of (prev_id, nonce). All three are required together;
    `dim` is then mandatory and `atom_diameter` is DERIVED from the draw (the
    template has no diameter, so the field is a label, not a setting).
    """


    # Chain identity: the `block_id` of block 1. Every transaction repeats it
    # as the forkid. Nothing is generated here: the hash of block 1 defines the
    # chain, so two independently started chains differ. An empty chain has no
    # identity yet, and its genesis coinbase stays untagged.
    first = list_blocks(element_dir)
    fixed = identity.forkid(element_dir) if first else None
    if first and fixed is None:
        raise ValueError(
            f"the chain in {element_dir} has no identity (the first block "
            f"has no block_id): rebuild it")
    if forkid is not None and fixed is not None and str(forkid) != fixed:
        raise ValueError(f"forkid {str(forkid)[:16]}... != chain identity "
                         f"{fixed[:16]}... (a chain keeps its id)")
    forkid = fixed

    seq = next_seq(element_dir)
    # v30.1 only: block 1 is the genesis (plain header), every later block is
    # a template block with its geometry, base and payout address.
    template_mode = seq > 1
    if template_mode and (template_hash is None or base is None
                          or worker_address is None or dim is None):
        raise ValueError("a v30.1 block needs template_hash, base, "
                         "worker_address and dim")
    if geom_version is None:
        geom_version = (consensus.GEOM_VERSION_V301 if template_mode
                        else consensus.GEOM_VERSION)
    if template_mode and int(geom_version) not in consensus.TEMPLATE_GEOMETRY_VERSIONS:
        raise ValueError(
            f"geom_version {geom_version!r} is not a template generator "
            f"{list(consensus.TEMPLATE_GEOMETRY_VERSIONS)}")


    if composition is None:
        if not SYMBOL_RE.match(str(system)):
            raise ValueError("composition is required for a system without a symbolic name")
        composition = {str(system): 1}
    composition = {str(k): int(v) for k, v in composition.items()}
    if chemistry is None:
        # Default chemistry comes from the element catalogue (basis, potential,
        # valence). The master passes it explicitly (CONFIG["chemistry"]), tests and
        # utilities get a consistent set without extra arguments.
        chemistry = chemistry_for(composition)
    chemistry = {str(sym): dict(rec) for sym, rec in chemistry.items()}
    if multiplicity is None:
        # Consensus spin rule from the system data (high-spin for a partially
        # filled d shell, parity otherwise); callers that need an explicit
        # value pass it, but the header check still verifies the rule.
        n_valence = sum(int(chemistry[sym]["valence"]) * int(cnt)
                        for sym, cnt in composition.items())
        multiplicity = consensus.multiplicity_for(
            int(n_atoms), n_valence=n_valence,
            formula_size=sum(composition.values()), charge=int(charge or 0),
            multiplicity=0, composition=composition, chemistry=chemistry)
    multiplicity = int(multiplicity)

    # --- v30.1: the template is the geometry, and the base is its anchor ---
    draw_points = None
    if template_mode:
        if base is None or worker_address is None:
            raise ValueError("a v30.1 block needs template_hash, base and "
                             "worker_address")
        if dim is None:
            raise ValueError("a v30.1 block needs dim (a template field)")
        recent = {b["block_id"] for b in
                  first[-consensus.TEMPLATE_WINDOW_BLOCKS:]}
        if str(base) not in recent:
            raise ValueError(
                f"base {str(base)[:16]}... is not a block of the last "
                f"{consensus.TEMPLATE_WINDOW_BLOCKS} blocks (the window keeps "
                f"old work valid, not any work)")
        made = job_template.make_template(
            system=system, composition=composition, dim=int(dim),
            n_atoms=int(n_atoms), nonce=int(nonce), base_id=str(base),
            worker_address=str(worker_address),
            geom_version=(int(geom_version) if template_mode else None))
        if (made["template_hash"] != str(template_hash)
                and isinstance(cp2k_params, dict)):
            # v3 template: the CP2K profile is inside the template hash.
            made = job_template.make_template(
                system=system, composition=composition, dim=int(dim),
                n_atoms=int(n_atoms), nonce=int(nonce), base_id=str(base),
                worker_address=str(worker_address),
                geom_version=(int(geom_version) if template_mode else None),
                profile=cp2k_params)
        unusable = job_template.template_shape_problems(made)
        if unusable:
            raise ValueError(
                "the template is not usable: " + "; ".join(unusable[:3]))
        if made["template_hash"] != str(template_hash):
            raise ValueError(
                f"template_hash {str(template_hash)[:12]}... does not match the "
                f"block fields ({made['template_hash'][:12]}...)")
        draw_points = geometry.expected_template_geometry(made)[1]
        atom_diameter = geometry.draw_diameter(draw_points)

    # Canonicalize txid BEFORE computing tx_root: otherwise the root would be
    # computed from the submitted field while the archive got the recomputed one - the block lost validity.
    txs = []
    for tx in transactions:
        # The tag is set on the SAME dict that came from the caller: otherwise the
        # txid computed outside (tests, wallet) diverges from the written one.
        # Only a coinbase is tagged silently: it is not signed, and the block is
        # what puts it into a chain. A missing id on a transfer is NOT repaired
        # here - its forkid is inside txid, so filling it after signing would
        # only invalidate the signature. Such a transaction is refused by
        # verification (tx_shape_problems), which is also the repair tool's view.
        if tx.get("type") == "coinbase" and (seq == 1 or forkid is None):
            # The genesis coinbase cannot carry the forkid: block 1's block_id
            # does not exist yet, and any value would change txid without
            # binding it to a chain.
            tx.pop("forkid", None)
        elif "forkid" not in tx and tx.get("type") == "coinbase":
            tx["forkid"] = str(forkid)
        elif "forkid" in tx and tx["forkid"] != forkid:
            raise ValueError(
                f"transaction {str(tx.get('txid') or tx.get('type'))[:16]} belongs "
                f"to another chain ({str(tx['forkid'])[:16]}... != "
                f"{str(forkid)[:16]}...)")
        # A block has exactly one output form ({value, policy}) and exactly one version.
        tx["version"] = consensus.TX_VERSION
        if isinstance(tx.get("outputs"), list):
            tx["outputs"] = [canonical_output(o) for o in tx["outputs"]]
        tx["txid"] = txid_of(tx)
        txs.append(tx)
    transactions = txs

    d = blocks_dir(element_dir)
    os.makedirs(d, exist_ok=True)
    fsize = sum(composition.values()) or 1
    if dim is None:
        # v17: the size for this height comes from the chain's times, not from
        # the height alone; the dimension follows the expected size.
        want_n = chain_schedule.expected_n_at(element_dir, seq - 1, fsize)
        dim = consensus.dim_for_height(seq - 1, atom_diameter, fsize,
                                       n_atoms=want_n)
    # Two blocks in one second would make the block-time check ambiguous
    # (strictly later than the median-time-past): bump to prev + 1.
    # After a long idle the real clock is days ahead of the chain; writing it
    # at once breaks the consensus bound "<= 1 day after the previous block"
    # and the chain cannot be continued. So the time catches up by a bounded
    # step per block: min(now, prev + BLOCK_TIME_CATCH_UP_SEC), never <= prev.
    prev_sec, _window = chain_schedule.time_window_before(element_dir, seq - 1)
    now = int(time.time())
    created = now
    if prev_sec is not None:
        prev_int = int(prev_sec)
        created = max(prev_int + 1,
                      min(now, prev_int + consensus.BLOCK_TIME_CATCH_UP_SEC))
        behind = now - created
        if behind >= consensus.BLOCK_TIME_CATCH_UP_SEC:
            log.event(f"[Chain] block time catch-up: behind {behind} s, "
                      f"step {consensus.BLOCK_TIME_CATCH_UP_SEC} s",
                      event="block.time_catchup", behind=int(behind),
                      step=int(consensus.BLOCK_TIME_CATCH_UP_SEC))
    prev_id = previous_hash(element_dir, seq)
    path = os.path.join(d, block_name(seq, system, n_atoms))

    # Commitment to the unspent set AFTER this block. The pre-state comes from
    # the caller's view when given, else from the chain files.
    pre_utxo = (utxo_before if utxo_before is not None
                else utxo_set(element_dir, before_seq=seq))
    utxo_root = utxo_commit.root_after(pre_utxo, transactions, seq)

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
        "created_at": format_block_time(created),
        "state_sha256": state_sha256,
        "state_path": state_path,
        "cp2k_version": cp2k_version,
        "cp2k_build": cp2k_build,
        "cp2k_params": cp2k_params or {},
        "tx_root": tx_root_of(transactions),
        "utxo_root": utxo_root,
        "nonce": int(nonce),
        "dft_sha256": dft_sha256(dft or {}),
        "geom_version": int(geom_version),
    }
    if template_mode:
        header["template_hash"] = str(template_hash)
        header["base"] = str(base)
        header["worker_address"] = str(worker_address)
    header["block_id"] = block_id_of(header)

    # Cheap check in place: the geometry must be the draw of the template.
    if dft is not None and template_mode:
        expect = draw_points
        got = np.asarray(dft.get("geometry"), dtype=float)
        if got.shape != expect.shape or not np.allclose(got, expect, atol=1e-6, rtol=0.0):
            raise ValueError("geometry is not the draw of its template")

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
            # `_file` (if a caller kept the reader's bookmark) is not part of
            # txid: never store bytes that no hash commits to (audit A-02).
            body = {k: v for k, v in tx.items() if k != "_file"}
            z.writestr(fname, json.dumps(body, ensure_ascii=False,
                                         separators=(",", ":")))
    os.replace(tmp, path)
    # Extend the novelty index in O(1): only this block is read. A head
    # that left the index (a reorg) is rebuilt by the next query once.
    novelty.note_block(element_dir, header, dft or {})
    _BLOCK_ID_CACHE.clear()
    chain_index.invalidate(element_dir)
    return path
