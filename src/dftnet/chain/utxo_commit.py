"""UTXO commitment: a Patricia-trie root, snapshots and inclusion proofs.

Every header carries `utxo_root`, the root of the unspent-output trie AFTER the
block. The trie itself is `chain/utxo_trie.py`:

    key   = sha256("cp2k-utxo-key-v2\\0" + "txid:vout")
    value = sha256("cp2k-utxo-value-v2\\0" + Wire({value, address, owners,
                                                   policy, height, coinbase}))

Leaves are sorted by key bits only inside a rebuild; an update copies one
root-to-leaf path and shares the rest (the structure is persistent), so the
root of the next block costs O(log N) hashes instead of a full rebuild.

A snapshot is the whole set of one height (`GET /utxo/snapshot?seq=N`); a proof
is the list of steps from the root to one leaf (`/utxo/proof?seq=N&key=`). A
receiver rebuilds the root against the block header, so a snapshot from an
untrusted master is either provably right or refused. Replay from transactions
stays the fallback; installing a snapshot is a deliberate operator action
(`apply_snapshot`), never automatic.
"""

import os
import time

from ..protocol.hashing import EMPTY_UTXO_ROOT, txid_of
from ..protocol.tx import SHA_RE, policy_addresses, primary_address
from . import files_views, utxo_trie
from . import index as chain_index
from .store import read_header

EMPTY_ROOT = EMPTY_UTXO_ROOT
UTXO_KEY_RE = SHA_RE

# Serving /utxo/* used to replay every zip and rebuild the trie on EVERY public
# request (audit 2026-12-08, H-2: 11-14 s of CPU/IO per request at 100k blocks,
# enough to saturate the thread pool). The set now comes from the index (used
# only when its root matches the header, otherwise from the files), and the
# assembled answer plus the trie are cached per (dir, seq, block_id): one build
# per block, then O(1) for a snapshot and O(log N) for a proof.
CACHE_TTL_SEC = 60.0
CACHE_MAX = 4
_SNAPSHOTS: dict[tuple, tuple[float, dict]] = {}
_TRIES: dict[tuple, tuple[float, utxo_trie.Trie]] = {}


def _cache_key(element_dir: str, header: dict) -> tuple:
    return (os.path.abspath(str(element_dir)), int(header.get("seq") or 0),
            str(header.get("block_id") or ""))


def _cache_get(store: dict, key: tuple):
    hit = store.get(key)
    if hit is None:
        return None
    if hit[0] <= time.time():
        store.pop(key, None)
        return None
    return hit[1]


def _cache_put(store: dict, key: tuple, value) -> None:
    store[key] = (time.time() + CACHE_TTL_SEC, value)
    if len(store) > CACHE_MAX:
        oldest = min(store, key=lambda k: store[k][0])
        store.pop(oldest, None)


def key_text(key) -> str:
    """Canonical text of a UTXO key: `txid:vout`."""
    return f"{str(key[0])}:{int(key[1])}"


def parse_key(text) -> tuple[str, int] | None:
    """`txid:vout` -> (txid, vout); None when the text is malformed."""
    if not isinstance(text, str) or ":" not in text:
        return None
    tid, _, vout = text.rpartition(":")
    if not UTXO_KEY_RE.match(tid):
        return None
    try:
        index = int(vout)
    except (TypeError, ValueError):
        return None
    if index < 0:
        return None
    return tid, index


def _int(value) -> int:
    """A hash-stable integer: bools and garbage do not change the leaf type."""
    return int(value) if type(value) is int else 0


def _sorted_items(utxo) -> list[tuple[tuple[str, int], dict]]:
    """The set as a list ordered by (txid, vout) - stable snapshot order."""
    items = utxo.items() if hasattr(utxo, "items") else utxo
    pairs = []
    for key, entry in items:
        try:
            pairs.append(((str(key[0]), int(key[1])), entry))
        except (TypeError, ValueError, IndexError):
            continue
    pairs.sort(key=lambda pair: (pair[0][0], pair[0][1]))
    return pairs


def root_of(utxo) -> str:
    """Trie root of the whole set; the empty set has the fixed empty root."""
    return utxo_trie.Trie.from_items(utxo).root_hash()


def apply_txs(utxo, txs: list[dict], height: int) -> None:
    """Spend inputs and add outputs of one block to a MUTABLE dict.

    Kept for tools and tests that work with a plain dict; the commitment itself
    is updated through `utxo_trie.Trie.apply_txs`, which follows the same rules.
    """
    for tx in txs:
        if not isinstance(tx, dict):
            continue
        tid = tx.get("txid") or txid_of(tx)
        if tx.get("type") != "coinbase":
            for item in tx.get("inputs") or []:
                if not isinstance(item, dict):
                    continue
                try:
                    key = (str(item.get("txid") or ""), int(item.get("vout", -1)))
                except (TypeError, ValueError):
                    continue
                utxo.pop(key, None)
        for vout, out in enumerate(tx.get("outputs") or []):
            if not isinstance(out, dict):
                continue
            policy = out.get("policy")
            try:
                addresses = sorted(policy_addresses(policy))
            except Exception:  # noqa: BLE001 - the block check reports the policy
                addresses = []
            utxo[(tid, vout)] = {
                "value": _int(out.get("value")),
                "address": primary_address(policy),
                "addresses": addresses,
                "policy": policy if isinstance(policy, dict) else {},
                "height": int(height or 0),
                "coinbase": tx.get("type") == "coinbase",
            }


def trie_after(utxo, txs: list[dict], height: int) -> utxo_trie.Trie:
    """A new trie with one block applied; the caller's set is untouched."""
    source = utxo if isinstance(utxo, dict) else utxo.items()
    return utxo_trie.Trie.from_items(source).apply_txs(txs, int(height))


def root_after(utxo, txs: list[dict], height: int) -> str:
    """Root of the trie after a block, without touching the caller's set."""
    return trie_after(utxo, txs, height).root_hash()


def entry_doc(key, entry: dict) -> dict:
    """One snapshot/proof entry as JSON (the same fields the leaf commits to)."""
    policy = entry.get("policy")
    return {
        "key": key_text(key),
        "value": _int(entry.get("value")),
        "address": str(entry.get("address") or ""),
        "addresses": sorted(str(a) for a in (entry.get("addresses") or [])),
        "policy": policy if isinstance(policy, dict) else {},
        "height": _int(entry.get("height")),
        "coinbase": bool(entry.get("coinbase")),
    }


def _block_at(element_dir: str, seq: int) -> tuple[dict, str | None]:
    """The header of one height, through the index (cheap; it only lists files)."""
    blocks = chain_index.list_blocks(element_dir)
    if not blocks:
        return {}, "the chain is empty"
    wanted = int(seq) if seq else int(blocks[-1]["seq"])
    found = next((b for b in blocks if int(b["seq"]) == wanted), None)
    if found is None:
        return {}, f"no block {wanted}"
    try:
        return read_header(found["path"]), None
    except Exception as e:  # noqa: BLE001 - a broken zip is a verdict, not a crash
        return {}, f"block {wanted} is unreadable: {e}"


def _utxo_at(element_dir: str, header: dict) -> dict:
    """The set after this header's block, trusted only when the root matches.

    The index is the fast path; a mismatch (or a broken index) falls back to a
    recomputation from the block FILES, which is the independent path that must
    catch a corrupt derived table.
    """
    wanted = int(header.get("seq") or 0)
    claimed = str(header.get("utxo_root") or "")
    try:
        # The index view, not a files replay: `chain_index` has no `utxo_set`
        # (that name lives in `chain.queries`). This call used to raise
        # AttributeError, which was swallowed, so EVERY snapshot/proof fell
        # back to reading all block zips (audit 2026-12-09, H-01).
        view = chain_index.utxo_view(element_dir, before_seq=wanted + 1)
        try:
            utxo = dict(view.items())
        finally:
            view.close()
    except Exception:  # noqa: BLE001 - a broken index falls back to the files
        utxo = {}
    if root_of(utxo) != claimed:
        utxo = files_views.utxo_set_files(element_dir, before_seq=wanted + 1)
    return utxo


def _entry_for(element_dir: str, header: dict, key: tuple[str, int]) -> dict:
    """One entry of the set at this header's height (index lookup)."""
    seq = int(header.get("seq") or 0)
    try:
        view = chain_index.utxo_view(element_dir, before_seq=seq + 1)
    except Exception:  # noqa: BLE001 - the proof itself still verifies
        return {}
    try:
        return view.get(key, {}) or {}
    finally:
        view.close()


def snapshot(element_dir: str, seq: int | None = None) -> dict:
    """The whole UTXO set of one height, with its commitment.

    Returns {"ok": True, seq, block_id, utxo_root, count, entries} or
    {"ok": False, reason, ...}. The local set is checked against the header
    BEFORE serving: a node must not hand out a set its own block does not
    commit to. `seq` defaults to the head; the answer is cached for a minute
    per (dir, seq, block_id).
    """
    header, error = _block_at(element_dir, int(seq or 0))
    if error:
        return {"ok": False, "reason": error}
    key = _cache_key(element_dir, header)
    cached = _cache_get(_SNAPSHOTS, key)
    if cached is not None:
        return cached
    utxo = _utxo_at(element_dir, header)
    claimed = str(header.get("utxo_root") or "")
    computed = root_of(utxo)
    if computed != claimed:
        return {"ok": False, "seq": int(header.get("seq") or 0),
                "block_id": str(header.get("block_id") or ""),
                "utxo_root": claimed, "computed": computed,
                "reason": "the UTXO set does not match the block commitment"}
    pairs = _sorted_items(utxo)
    doc = {"ok": True, "seq": int(header.get("seq") or 0),
           "block_id": str(header.get("block_id") or ""),
           "utxo_root": computed, "count": len(pairs),
           "entries": [entry_doc(key, entry) for key, entry in pairs]}
    _cache_put(_SNAPSHOTS, key, doc)
    return doc


def proof(element_dir: str, seq: int | None, key_text_value: str) -> dict:
    """Inclusion proof of one unspent output at one height.

    The answer is the leaf plus the steps from the root; the receiver verifies
    it against the `utxo_root` of the block header (see `verify_proof`). The
    trie is cached per (dir, seq, block_id), so a proof is O(log N) after the
    first one for that block.
    """
    parsed = parse_key(key_text_value)
    if parsed is None:
        return {"ok": False, "reason": "key must be txid:vout"}
    header, error = _block_at(element_dir, int(seq or 0))
    if error:
        return {"ok": False, "reason": error}
    key = _cache_key(element_dir, header)
    claimed = str(header.get("utxo_root") or "")
    trie = _cache_get(_TRIES, key)
    if trie is None:
        trie = utxo_trie.Trie.from_items(_utxo_at(element_dir, header))
        if trie.root_hash() != claimed:
            return {"ok": False, "reason": "the UTXO set does not match the "
                                           "block commitment"}
        _cache_put(_TRIES, key, trie)
    found = trie.proof(key_text(parsed))
    if found is None:
        return {"ok": False, "seq": int(header.get("seq") or 0),
                "reason": "no such unspent output at this height"}
    entry = _entry_for(element_dir, header, parsed)
    doc_entry = entry_doc(parsed, entry)
    if not utxo_trie.verify_path(key_text(parsed), doc_entry,
                                 found["path"], claimed):
        # The derived index disagrees with the leaf the commitment commits to
        # (a corrupted policy/address column does not change count/sum, so the
        # index is not rebuilt). Take the record from the same independent
        # FILES the trie fell back to; never serve a record the root rejects
        # (audit 2026-12-09, M-01).
        files = files_views.utxo_set_files(
            element_dir, before_seq=int(header.get("seq") or 0) + 1)
        entry = files.get(parsed, {})
        doc_entry = entry_doc(parsed, entry)
        if not utxo_trie.verify_path(key_text(parsed), doc_entry,
                                     found["path"], claimed):
            return {"ok": False, "seq": int(header.get("seq") or 0),
                    "reason": "the local UTXO index does not match the "
                              "commitment; rebuild the index"}
    return {"ok": True, "seq": int(header.get("seq") or 0),
            "block_id": str(header.get("block_id") or ""),
            "utxo_root": claimed, "key": found["key"],
            "entry": doc_entry, "count": trie.count,
            "path": found["path"]}


def verify_proof(key_text_value: str, entry: dict, path: list, root: str) -> bool:
    """Does one leaf belong to a trie with this root?"""
    parsed = parse_key(key_text_value)
    if parsed is None or not UTXO_KEY_RE.match(str(root or "")):
        return False
    try:
        return utxo_trie.verify_path(key_text(parsed), entry, path, root)
    except (TypeError, ValueError, IndexError):
        return False


def verify_snapshot(doc: dict, expect_root: str | None = None) -> dict:
    """Check a snapshot: every leaf, the rebuilt root, and the expected block.

    `expect_root` is the `utxo_root` the caller took from the header of the
    block it asked for - the root inside the document is only a claim until the
    rebuilt one matches it. Returns {"ok", "root", "count", "problems"}.
    """
    problems: list[str] = []
    if not isinstance(doc, dict):
        return {"ok": False, "root": "", "count": 0,
                "problems": ["the snapshot is not an object"]}
    entries = doc.get("entries")
    if not isinstance(entries, list):
        return {"ok": False, "root": "", "count": 0,
                "problems": ["the snapshot has no entries list"]}
    utxo: dict[tuple[str, int], dict] = {}
    for item in entries:
        if not isinstance(item, dict):
            problems.append("an entry is not an object")
            continue
        key = parse_key(item.get("key"))
        if key is None:
            problems.append(f"a malformed key: {str(item.get('key'))[:40]!r}")
            continue
        if key in utxo:
            problems.append(f"the key {key_text(key)} repeats")
        policy = item.get("policy") if isinstance(item.get("policy"), dict) else {}
        try:
            address = primary_address(policy)
            owners = sorted(policy_addresses(policy))
        except Exception:  # noqa: BLE001 - a broken policy is a problem below
            address, owners = "", []
        if str(item.get("address") or "") != address:
            problems.append(f"the entry {key_text(key)} has a non-canonical "
                            f"address")
        addrs = item.get("addresses")
        if not isinstance(addrs, list) or any(
                not isinstance(a, str) for a in addrs):
            # A non-list "addresses" (5, "x") used to raise TypeError out of
            # this verdict function (audit 2026-12-19, A-13).
            problems.append(f"the entry {key_text(key)} has a malformed "
                            f"addresses list")
        elif sorted(addrs) != owners:
            problems.append(f"the entry {key_text(key)} has non-canonical "
                            f"owners")
        for field in ("value", "height"):
            if type(item.get(field)) is not int:
                problems.append(f"the entry {key_text(key)} has a non-integer "
                                f"{field}")
        if type(item.get("coinbase")) is not bool:
            problems.append(f"the entry {key_text(key)} has a non-boolean "
                            f"coinbase")
        utxo[key] = {k: item.get(k) for k in
                     ("value", "address", "addresses", "policy", "height",
                      "coinbase")}
    root = root_of(utxo)
    claimed = str(doc.get("utxo_root") or "")
    if root != claimed:
        problems.append("the rebuilt root does not match utxo_root")
    if expect_root is not None and str(expect_root) != claimed:
        problems.append("the snapshot is not for the expected block")
    count = doc.get("count")
    if type(count) is int and count != len(entries):
        problems.append(f"count {count} != {len(entries)} entries")
    return {"ok": not problems, "root": root, "count": len(entries),
            "problems": problems[:8]}


def apply_snapshot(element_dir: str, doc: dict, *,
                   expect_root: str | None = None, status=None,
                   allow_unverified: bool = False) -> dict:
    """Install a verified snapshot into the index (a deliberate action).

    The snapshot is checked leaf by leaf and against the header of block `seq`
    that must already exist on disk. Unless `allow_unverified` is set (the
    operator's explicit anchor), the block must also be DFT-verified on this
    node (`status.is_verified`). Nothing is written on a mismatch.

    This is NOT automatic sync: a snapshot proves the set matches the header,
    not that the history is real; trusting a peer's history needs an anchor.
    """
    verdict = verify_snapshot(doc, expect_root=expect_root)
    if not verdict.get("ok"):
        return {"ok": False, "installed": 0,
                "problems": verdict.get("problems") or []}
    try:
        seq = int(doc.get("seq") or 0)
    except (TypeError, ValueError):
        seq = 0
    block_id = str(doc.get("block_id") or "")
    if seq < 1 or not UTXO_KEY_RE.match(block_id):
        return {"ok": False, "installed": 0,
                "problems": ["the snapshot has no seq/block_id"]}
    from . import index as chain_index
    found = chain_index.block_by_seq(element_dir, seq)
    if found is None:
        return {"ok": False, "installed": 0,
                "problems": [f"block {seq} is not on disk"]}
    try:
        header = read_header(found["path"])
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "installed": 0,
                "problems": [f"block {seq} is unreadable: {e}"]}
    if str(header.get("block_id") or "") != block_id:
        return {"ok": False, "installed": 0,
                "problems": ["the snapshot block_id is not the block on disk"]}
    if str(header.get("utxo_root") or "") != str(doc.get("utxo_root") or ""):
        return {"ok": False, "installed": 0,
                "problems": ["the snapshot root is not the header root"]}
    if status is not None and not allow_unverified:
        if not status.is_verified(seq, block_id):
            return {"ok": False, "installed": 0,
                    "problems": [f"block {seq} is not DFT-verified on this "
                                 f"node (use the explicit trust flag)"]}
    elif status is None and not allow_unverified:
        # Fail closed: a library call without a status must not silently skip
        # the anchor check (audit 2026-12-08, L-2).
        return {"ok": False, "installed": 0,
                "problems": ["no verification status: pass the local status "
                             "or the explicit trust flag"]}
    entries = []
    for item in doc.get("entries") or []:
        key = parse_key(item.get("key"))
        if key is None:
            return {"ok": False, "installed": 0,
                    "problems": [f"a malformed key: {item.get('key')!r}"]}
        entries.append((key, item))
    chain_index.install_utxo_snapshot(element_dir, seq, block_id, entries)
    return {"ok": True, "installed": len(entries), "seq": seq,
            "block_id": block_id, "root": verdict.get("root"),
            "problems": []}
