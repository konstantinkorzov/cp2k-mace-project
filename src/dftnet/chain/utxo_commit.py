"""UTXO commitment: one sorted Merkle root and positional inclusion proofs.

Every block header carries `utxo_root` - the root of the unspent-output set
AFTER that block. A leaf is the canonical Wire encoding of one output:

    key `txid:vout`, value, address, owners, policy, creating height, coinbase

Leaves are sorted by (txid, vout) and the tree is the one
`protocol.hashing.merkle_root` builds: leaf `H(0x00 || leaf)`, node
`H(0x01 || L || R)`, an odd level padded by duplicating its last node. A proof
is therefore the positional sibling path plus the leaf index.

The root is a commitment, not a second consensus layer: `block_id` covers it,
so a peer cannot silently change the set behind a block. A snapshot of one
height is served with all leaves; the receiver rebuilds the root and compares
it with the header of that block - a snapshot from an untrusted master is
either provably right or refused. Replay from transactions stays the fallback.

Cost: the root is computed from the whole set (O(N log N)). The incremental
index (a trie kept next to the SQLite table) is a follow-up; until then a block
is committed once when it is written and checked where the set is already
materialized (append/snapshot/full chain check).
"""

from ..protocol import wire
from ..protocol.hashing import (
    EMPTY_MERKLE_ROOT,
    merkle_path,
    merkle_root,
    merkle_root_from_path,
    txid_of,
)
from ..protocol.tx import SHA_RE, policy_addresses, primary_address
from . import files_views
from .store import read_header
from .utxo import UtxoView

# The leaf is domain-separated from txids: a UTXO leaf must never hash like a
# transaction id, even when both end up in a Merkle tree.
UTXO_DOMAIN = b"cp2k-utxo-v1\x00"

EMPTY_ROOT = EMPTY_MERKLE_ROOT
UTXO_KEY_RE = SHA_RE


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


def leaf_of(key, entry: dict) -> bytes:
    """Canonical bytes of one UTXO leaf (domain included)."""
    policy = entry.get("policy")
    payload = {
        "key": key_text(key),
        "value": _int(entry.get("value")),
        "address": str(entry.get("address") or ""),
        "addresses": sorted(str(a) for a in (entry.get("addresses") or [])),
        "policy": policy if isinstance(policy, dict) else {},
        "height": _int(entry.get("height")),
        "coinbase": bool(entry.get("coinbase")),
    }
    return UTXO_DOMAIN + wire.encode(payload)


def _sorted_items(utxo) -> list[tuple[tuple[str, int], dict]]:
    """The set as a list ordered by (txid, vout) - the canonical leaf order."""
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
    """Merkle root of the whole set; the empty set has the fixed empty root."""
    pairs = _sorted_items(utxo)
    if not pairs:
        return EMPTY_ROOT
    return merkle_root([leaf_of(key, entry) for key, entry in pairs])


def apply_txs(utxo, txs: list[dict], height: int) -> None:
    """Spend inputs and add outputs of one block to a MUTABLE set.

    The same rules as the consensus check: a garbage value counts as zero, a
    policy keeps its owners, `height` is the block that created the output and
    `coinbase` marks an emission. A malformed transaction is skipped rather
    than raising: the caller verifies shape separately.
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


def root_after(utxo, txs: list[dict], height: int) -> str:
    """Root of the set after a block, without touching the caller's set."""
    work = utxo.child() if isinstance(utxo, UtxoView) else dict(utxo)
    apply_txs(work, txs, height)
    return root_of(work)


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


def _state_at(element_dir: str, seq: int) -> tuple[dict, dict, str | None]:
    """(header, UTXO set, error) of one height, from block FILES only.

    Files, not the SQLite view: a snapshot must be checkable by a node that
    distrusts its own derived index.
    """
    blocks = files_views.blocks_on_disk(element_dir)
    if not blocks:
        return {}, {}, "the chain is empty"
    wanted = int(seq) if seq else int(blocks[-1]["seq"])
    found = next((b for b in blocks if int(b["seq"]) == wanted), None)
    if found is None:
        return {}, {}, f"no block {wanted}"
    try:
        header = read_header(found["path"])
    except Exception as e:  # noqa: BLE001 - a broken zip is a verdict, not a crash
        return {}, {}, f"block {wanted} is unreadable: {e}"
    utxo = files_views.utxo_set_files(element_dir, before_seq=wanted + 1)
    return header, utxo, None


def snapshot(element_dir: str, seq: int | None = None) -> dict:
    """The whole UTXO set of one height, with its commitment.

    Returns {"ok": True, seq, block_id, utxo_root, count, entries} or
    {"ok": False, reason, ...}. The local set is checked against the header
    BEFORE serving: a node must not hand out a set its own block does not
    commit to. `seq` defaults to the head.
    """
    header, utxo, error = _state_at(element_dir, int(seq or 0))
    if error:
        return {"ok": False, "reason": error}
    claimed = str(header.get("utxo_root") or "")
    computed = root_of(utxo)
    if computed != claimed:
        return {"ok": False, "seq": int(header.get("seq") or 0),
                "block_id": str(header.get("block_id") or ""),
                "utxo_root": claimed, "computed": computed,
                "reason": "the UTXO set does not match the block commitment"}
    pairs = _sorted_items(utxo)
    return {"ok": True, "seq": int(header.get("seq") or 0),
            "block_id": str(header.get("block_id") or ""),
            "utxo_root": computed, "count": len(pairs),
            "entries": [entry_doc(key, entry) for key, entry in pairs]}


def proof(element_dir: str, seq: int | None, key_text_value: str) -> dict:
    """Inclusion proof of one unspent output at one height.

    The answer carries the leaf, its position and the sibling path; the receiver
    verifies it against the `utxo_root` of the block header (see `verify_proof`).
    """
    parsed = parse_key(key_text_value)
    if parsed is None:
        return {"ok": False, "reason": "key must be txid:vout"}
    header, utxo, error = _state_at(element_dir, int(seq or 0))
    if error:
        return {"ok": False, "reason": error}
    claimed = str(header.get("utxo_root") or "")
    if root_of(utxo) != claimed:
        return {"ok": False, "reason": "the UTXO set does not match the block "
                                       "commitment"}
    pairs = _sorted_items(utxo)
    keys = [pair[0] for pair in pairs]
    try:
        index = keys.index(parsed)
    except ValueError:
        return {"ok": False, "seq": int(header.get("seq") or 0),
                "reason": "no such unspent output at this height"}
    path = merkle_path([leaf_of(k, e) for k, e in pairs], index)
    return {"ok": True, "seq": int(header.get("seq") or 0),
            "block_id": str(header.get("block_id") or ""),
            "utxo_root": claimed, "key": key_text(parsed),
            "entry": entry_doc(parsed, pairs[index][1]),
            "index": index, "count": len(pairs), "path": path}


def verify_proof(key_text_value: str, entry: dict, index: int,
                 path: list, root: str) -> bool:
    """Does one leaf belong to a tree with this root at this position?"""
    parsed = parse_key(key_text_value)
    if parsed is None or not UTXO_KEY_RE.match(str(root or "")):
        return False
    try:
        leaf = leaf_of(parsed, entry if isinstance(entry, dict) else {})
        return merkle_root_from_path(leaf, int(index), path) == str(root)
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
