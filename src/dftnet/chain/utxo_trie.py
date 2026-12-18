"""Incremental UTXO commitment: a binary Patricia trie.

The header commits to the unspent set through a Merkle root. A sorted-list
Merkle tree cannot be updated locally (an insertion shifts every position), so
the commitment is a radix trie over 256-bit keys:

    key   = sha256("cp2k-utxo-key-v2\x00" + "txid:vout")
    value = sha256("cp2k-utxo-value-v2\x00" + Wire(record))

Nodes are immutable and canonical:

    leaf   H(0x00 || varint(nbits) || packed(bits) || value_hash)
    ext    H(0x01 || varint(nbits) || packed(bits) || child_hash)
    branch H(0x02 || left_hash || right_hash)
    empty  sha256("cp2k-trie-empty-v1")

An extension holds the bits every key under it shares; a leaf holds the rest of
its own key. Unary paths are therefore compressed and a node exists only where
keys differ, so a full rebuild costs one hash per node (~2N) and one update
copies one root-to-leaf path - O(log N) hashes in practice, never O(N).

Because nodes are immutable, `with_entry`/`without_key` return a new root that
shares every untouched subtree with the old one: a snapshot of the previous
state stays valid while the next block is applied.

A proof is the list of steps from the root to the leaf (ext bits, branch
siblings, leaf suffix); the verifier replays the key bits, rebuilds the hashes
bottom-up and compares the root. The trie decides both inclusion and
non-inclusion (a missing key ends at an extension/leaf that does not match);
the public API (`utxo_commit.proof`) serves INCLUSION only - a missing key is
answered with 404, there is no non-inclusion proof endpoint.
"""

import hashlib
from dataclasses import dataclass
from typing import Any

from ..protocol import wire
from ..protocol.hashing import txid_of
from ..protocol.tx import policy_addresses, primary_address

BITS = 256
KEY_DOMAIN = b"cp2k-utxo-key-v2\x00"
VALUE_DOMAIN = b"cp2k-utxo-value-v2\x00"
EMPTY = hashlib.sha256(b"cp2k-trie-empty-v1").digest()
EMPTY_ROOT = EMPTY.hex()


# --------------------------------------------------------------------- bits
def _mask(n: int) -> int:
    return (1 << n) - 1 if n > 0 else 0


def _varint(n: int) -> bytes:
    """Minimal unsigned LEB128 (the length prefix of a node's bits)."""
    out = bytearray()
    while True:
        chunk = n & 0x7F
        n >>= 7
        if n:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            return bytes(out)


def _pack(bits: int, n: int) -> bytes:
    """Big-endian packing of n right-aligned bits, padded on the right."""
    if n <= 0:
        return b""
    pad = (-n) % 8
    return ((bits & _mask(n)) << pad).to_bytes((n + 7) // 8, "big")


def _unpack(data: bytes, n: int) -> int | None:
    """Inverse of _pack; None if the padding is not canonical."""
    if n < 0 or len(data) != (n + 7) // 8:
        return None
    value = int.from_bytes(data, "big")
    pad = (-n) % 8
    if pad and (value & _mask(pad)):
        return None
    value >>= pad
    return value if value <= _mask(n) else None


def _slice(bits: int, start: int, n: int) -> int:
    """n bits of a 256-bit key starting at absolute depth `start`."""
    if n <= 0:
        return 0
    return (bits >> (BITS - start - n)) & _mask(n)


def _bit(bits: int, depth: int) -> int:
    return (bits >> (BITS - 1 - depth)) & 1


def _cpl(x: int, nx: int, y: int, ny: int, limit: int) -> int:
    """Common prefix length of two right-aligned bit strings, bounded."""
    n = min(nx, ny, int(limit))
    if n <= 0:
        return 0
    diff = (x >> (nx - n)) ^ (y >> (ny - n))
    if diff == 0:
        return n
    return n - diff.bit_length()


def key_bits(key_text: str) -> int:
    """The 256-bit trie key of `txid:vout`."""
    raw = hashlib.sha256(KEY_DOMAIN + str(key_text).encode("utf-8")).digest()
    return int.from_bytes(raw, "big")


def _int(value) -> int:
    return int(value) if type(value) is int else 0


def value_hash(entry: dict) -> bytes:
    """Canonical hash of one output record (the key is committed by the path)."""
    policy = entry.get("policy")
    addresses = entry.get("addresses")
    if not isinstance(addresses, list):
        addresses = []
    payload = {
        "value": _int(entry.get("value")),
        "address": str(entry.get("address") or ""),
        "addresses": sorted(str(a) for a in addresses),
        "policy": policy if isinstance(policy, dict) else {},
        "height": _int(entry.get("height")),
        "coinbase": bool(entry.get("coinbase")),
    }
    return hashlib.sha256(VALUE_DOMAIN + wire.encode(payload)).digest()


# -------------------------------------------------------------------- nodes
@dataclass(frozen=True, slots=True)
class Leaf:
    """The remaining key suffix of one output and its value hash."""

    bits: int
    nbits: int
    value: bytes
    hg: bytes


@dataclass(frozen=True, slots=True)
class Ext:
    """A shared prefix and its only child (a unary path, compressed)."""

    bits: int
    nbits: int
    child: Any
    hg: bytes


@dataclass(frozen=True, slots=True)
class Branch:
    """Two children that differ at the next bit."""

    left: Any
    right: Any
    hg: bytes


def make_leaf(bits: int, nbits: int, value: bytes) -> Leaf:
    """A canonical leaf; total depth + nbits is always 256."""
    bits &= _mask(nbits)
    body = b"\x00" + _varint(nbits) + _pack(bits, nbits) + value
    return Leaf(bits, nbits, value, hashlib.sha256(body).digest())


def make_ext(bits: int, nbits: int, child) -> Any:
    """A canonical extension; merging keeps the shape equal to a fresh build."""
    if nbits <= 0:
        return child
    if isinstance(child, Leaf):
        return make_leaf((bits << child.nbits) | child.bits,
                         nbits + child.nbits, child.value)
    if isinstance(child, Ext):
        return make_ext((bits << child.nbits) | child.bits,
                        nbits + child.nbits, child.child)
    bits &= _mask(nbits)
    body = b"\x01" + _varint(nbits) + _pack(bits, nbits) + child.hg
    return Ext(bits, nbits, child, hashlib.sha256(body).digest())


def make_branch(left, right) -> Branch:
    """A branch with both sides present (a lone child is promoted instead)."""
    body = b"\x02" + left.hg + right.hg
    return Branch(left, right, hashlib.sha256(body).digest())


# --------------------------------------------------------------------- build
def _build(pairs: list[tuple[int, bytes]], depth: int) -> Any:
    if not pairs:
        return None
    if len(pairs) == 1:
        bits, value = pairs[0]
        nbits = BITS - depth
        return make_leaf(_slice(bits, depth, nbits), nbits, value)
    # Sorted keys: the first and the last define the common prefix of them all.
    common = _cpl(pairs[0][0], BITS, pairs[-1][0], BITS, BITS)
    if common > depth:
        return make_ext(_slice(pairs[0][0], depth, common - depth),
                        common - depth, _build(pairs, common))
    zero = [p for p in pairs if _bit(p[0], depth) == 0]
    one = [p for p in pairs if _bit(p[0], depth) == 1]
    return make_branch(_build(zero, depth + 1), _build(one, depth + 1))


# ------------------------------------------------------------------ updates
def _insert(node, key: int, depth: int, value: bytes):
    rem = BITS - depth
    if node is None:
        return make_leaf(_slice(key, depth, rem), rem, value), True
    if isinstance(node, Leaf):
        if node.nbits != rem:
            raise ValueError("trie: a leaf is not at its own depth")
        if node.bits == _slice(key, depth, rem):
            return make_leaf(node.bits, node.nbits, value), False
        want = _slice(key, depth, rem)
        common = _cpl(node.bits, node.nbits, want, rem, rem)
        old_len = node.nbits - common - 1
        old_rest = node.bits & _mask(old_len)
        new_len = rem - common - 1
        new_rest = want & _mask(new_len)
        old_bit = (node.bits >> (node.nbits - common - 1)) & 1
        old_child = make_leaf(old_rest, old_len, node.value)
        new_child = make_leaf(new_rest, new_len, value)
        if old_bit == 0:
            branch = make_branch(old_child, new_child)
        else:
            branch = make_branch(new_child, old_child)
        return make_ext(_slice(key, depth, common), common, branch), True
    if isinstance(node, Ext):
        want = _slice(key, depth, rem)
        common = _cpl(node.bits, node.nbits, want, rem,
                      min(node.nbits, rem))
        if common == node.nbits:
            child, added = _insert(node.child, key, depth + node.nbits, value)
            return make_ext(node.bits, node.nbits, child), added
        old_bit = (node.bits >> (node.nbits - common - 1)) & 1
        old_len = node.nbits - common - 1
        old_child = make_ext(node.bits & _mask(old_len), old_len, node.child)
        new_len = rem - common - 1
        new_child = make_leaf(_slice(key, depth + common + 1, new_len),
                              new_len, value)
        if old_bit == 0:
            branch = make_branch(old_child, new_child)
        else:
            branch = make_branch(new_child, old_child)
        return make_ext(_slice(key, depth, common), common, branch), True
    # Branch
    if _bit(key, depth) == 0:
        left, added = _insert(node.left, key, depth + 1, value)
        return make_branch(left, node.right), added
    right, added = _insert(node.right, key, depth + 1, value)
    return make_branch(node.left, right), added


def _delete(node, key: int, depth: int) -> tuple[Any, bool]:
    if node is None:
        return None, False
    if isinstance(node, Leaf):
        rem = BITS - depth
        if node.nbits == rem and node.bits == _slice(key, depth, rem):
            return None, True
        return node, False
    if isinstance(node, Ext):
        if _cpl(node.bits, node.nbits, _slice(key, depth, BITS - depth),
                BITS - depth, node.nbits) != node.nbits:
            return node, False
        child, found = _delete(node.child, key, depth + node.nbits)
        if not found:
            return node, False
        if child is None:
            return None, True
        return make_ext(node.bits, node.nbits, child), True
    bit = _bit(key, depth)
    if bit == 0:
        left, found = _delete(node.left, key, depth + 1)
        right = node.right
    else:
        left = node.left
        right, found = _delete(node.right, key, depth + 1)
    if not found:
        return node, False
    if left is None and right is None:
        return None, True
    if left is None:
        return make_ext(1, 1, right), True
    if right is None:
        return make_ext(0, 1, left), True
    return make_branch(left, right), True


# --------------------------------------------------------------------- trie
def _pairs_of(items) -> list[tuple[int, bytes]]:
    source = items.items() if hasattr(items, "items") else items
    pairs = []
    for key, entry in source:
        try:
            text = f"{str(key[0])}:{int(key[1])}"
        except (TypeError, ValueError, IndexError):
            text = ""
        if not text:
            continue
        pairs.append((key_bits(text), value_hash(entry if isinstance(entry, dict)
                                                 else {})))
    pairs.sort(key=lambda pair: pair[0])
    return pairs


class Trie:
    """A persistent view of the commitment: a root plus a leaf count."""

    __slots__ = ("root", "count")

    def __init__(self, root=None, count: int = 0) -> None:
        self.root = root
        self.count = int(count)

    @classmethod
    def from_items(cls, items) -> "Trie":
        """Build the canonical trie from a UTXO map (dict or iterable)."""
        pairs = _pairs_of(items)
        return cls(_build(pairs, 0), len(pairs))

    def root_hash(self) -> str:
        """Hex root of the current set (the empty constant when empty)."""
        return EMPTY_ROOT if self.root is None else self.root.hg.hex()

    # ---------------------------------------------------------- mutations
    def set_entry(self, key_text: str, entry: dict) -> "Trie":
        """A new trie with one output inserted or replaced."""
        bits = key_bits(key_text)
        root, added = _insert(self.root, bits, 0, value_hash(entry))
        return Trie(root, self.count + 1 if added else self.count)

    def remove_key(self, key_text: str) -> "Trie":
        """A new trie without one output (the same root when it was absent)."""
        root, found = _delete(self.root, key_bits(key_text), 0)
        return Trie(root, self.count - 1) if found else self

    def apply_txs(self, txs: list[dict], height: int) -> "Trie":
        """Apply one block's transactions (spend inputs, add outputs)."""
        trie = self
        for tx in txs:
            if not isinstance(tx, dict):
                continue
            tid = tx.get("txid") or txid_of(tx)
            if tx.get("type") != "coinbase":
                for item in tx.get("inputs") or []:
                    if not isinstance(item, dict):
                        continue
                    try:
                        key = f"{str(item.get('txid') or '')}:{int(item.get('vout', -1))}"
                    except (TypeError, ValueError):
                        key = ""
                    if not key:
                        continue
                    trie = trie.remove_key(key)
            for vout, out in enumerate(tx.get("outputs") or []):
                if not isinstance(out, dict):
                    continue
                policy = out.get("policy")
                try:
                    addresses = sorted(policy_addresses(policy))
                except Exception:  # noqa: BLE001 - the block check reports it
                    addresses = []
                trie = trie.set_entry(f"{tid}:{vout}", {
                    "value": out.get("value") if type(out.get("value")) is int else 0,
                    "address": primary_address(policy),
                    "addresses": addresses,
                    "policy": policy if isinstance(policy, dict) else {},
                    "height": int(height or 0),
                    "coinbase": tx.get("type") == "coinbase",
                })
        return trie

    # ------------------------------------------------------------- proofs
    def proof(self, key_text: str) -> dict | None:
        """Steps from the root to the leaf, or None when the key is absent."""
        key = key_bits(key_text)
        node = self.root
        depth = 0
        steps: list[dict] = []
        while node is not None:
            if isinstance(node, Leaf):
                rem = BITS - depth
                if node.nbits != rem or node.bits != _slice(key, depth, rem):
                    return None
                steps.append({"t": "leaf", "bits": _pack(node.bits, node.nbits).hex(),
                              "n": node.nbits})
                return {"key": str(key_text), "path": steps,
                        "root": self.root_hash()}
            if isinstance(node, Ext):
                if node.bits != _slice(key, depth, node.nbits):
                    return None
                steps.append({"t": "ext", "bits": _pack(node.bits, node.nbits).hex(),
                              "n": node.nbits})
                depth += node.nbits
                node = node.child
                continue
            side = _bit(key, depth)
            sibling = node.right if side == 0 else node.left
            steps.append({"t": "branch", "sibling": sibling.hg.hex(),
                          "side": side})
            depth += 1
            node = node.left if side == 0 else node.right
        return None


def verify_path(key_text: str, entry: dict, path: list, root: str) -> bool:
    """Rebuild the root from one leaf and its steps; False on any mismatch."""
    if not isinstance(path, list) or not path:
        return False
    key = key_bits(key_text)
    depth = 0
    values: list[tuple[str, Any]] = []
    leaf = None
    for step in path:
        if not isinstance(step, dict):
            return False
        kind = step.get("t")
        if kind == "leaf":
            n = step.get("n")
            if type(n) is not int or n != BITS - depth:
                return False
            try:
                bits = _unpack(bytes.fromhex(str(step.get("bits") or "")), n)
            except (TypeError, ValueError):
                return False
            if bits is None or bits != _slice(key, depth, n):
                return False
            leaf = make_leaf(bits, n, value_hash(entry if isinstance(entry, dict)
                                                 else {}))
            depth += n
            values.append(("leaf", leaf))
            if depth != BITS:
                return False
            continue
        if leaf is not None:
            return False
        if kind == "ext":
            n = step.get("n")
            if type(n) is not int or n <= 0 or n > BITS - depth:
                return False
            try:
                bits = _unpack(bytes.fromhex(str(step.get("bits") or "")), n)
            except (TypeError, ValueError):
                return False
            if bits is None or bits != _slice(key, depth, n):
                return False
            depth += n
            values.append(("ext", (bits, n)))
            continue
        if kind == "branch":
            side = step.get("side")
            if side not in (0, 1) or _bit(key, depth) != side:
                return False
            try:
                sibling = bytes.fromhex(str(step.get("sibling") or ""))
            except (TypeError, ValueError):
                return False
            if len(sibling) != 32:
                return False
            depth += 1
            values.append(("branch", (side, sibling)))
            continue
        return False
    if leaf is None or depth != BITS:
        return False
    node: Any = leaf
    for kind, data in reversed(values):
        if kind == "leaf":
            continue
        if kind == "ext":
            bits, n = data
            node = make_ext(bits, n, node)
            continue
        side, sibling = data
        right = _HashNode(sibling)
        if side == 0:
            node = make_branch(node, right)
        else:
            node = make_branch(right, node)
    return node.hg.hex() == str(root)


@dataclass(frozen=True, slots=True)
class _HashNode:
    """A node known only by its hash (a sibling from a proof)."""

    hg: bytes
