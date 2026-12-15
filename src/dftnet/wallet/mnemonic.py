"""BIP39 recovery phrases for cp2k wallets (English wordlist).

A phrase is a human-readable backup of the wallet's HD master seed:

* 24 words encode the 32-byte master seed directly (BIP39 checksum included),
  so an EXISTING wallet can be exported as words and restored byte for byte;
* 12/15/18/21 words encode 16/20/24/28 bytes; those are expanded to a 32-byte
  master seed with SHA-256 over the domain ``cp2k-mnemonic-v1|`` + entropy.

The wordlist and checksum are the standard BIP39 English ones. Address
derivation stays the wallet's own ``hd.py`` sequence, so the same phrase gives
the same addresses on every server and in every client build.
"""

import functools
import hashlib
import os
import unicodedata

WORDLIST_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "bip39_english.txt")
WORD_COUNTS = {12: 128, 15: 160, 18: 192, 21: 224, 24: 256}
SEED_DOMAIN = b"cp2k-mnemonic-v1|"


class MnemonicError(ValueError):
    """A recovery phrase is malformed: wrong words, count or checksum."""


@functools.lru_cache(maxsize=1)
def wordlist() -> tuple[str, ...]:
    """The 2048 BIP39 English words in index order."""
    with open(WORDLIST_FILE, encoding="utf-8") as f:
        words = tuple(w.strip() for w in f if w.strip())
    if len(words) != 2048:
        raise MnemonicError(f"BIP39 wordlist must have 2048 words, got {len(words)}")
    return words


@functools.lru_cache(maxsize=1)
def _index() -> dict[str, int]:
    return {word: i for i, word in enumerate(wordlist())}


def normalize(phrase: str) -> list[str]:
    """Split a phrase into lower-case NFKD words (extra spaces tolerated)."""
    text = unicodedata.normalize("NFKD", str(phrase or "")).lower()
    return text.split()


def to_mnemonic(entropy: bytes) -> str:
    """Encode entropy (16/20/24/28/32 bytes) as a BIP39 English phrase."""
    if not isinstance(entropy, (bytes, bytearray)):
        raise MnemonicError("entropy must be bytes")
    data = bytes(entropy)
    bits = len(data) * 8
    if bits not in (128, 160, 192, 224, 256):
        raise MnemonicError("entropy must be 16, 20, 24, 28 or 32 bytes")
    checksum_bits = bits // 32
    checksum = hashlib.sha256(data).digest()[0] >> (8 - checksum_bits)
    value = (int.from_bytes(data, "big") << checksum_bits) | checksum
    total = (bits + checksum_bits) // 11
    words = wordlist()
    return " ".join(words[(value >> (11 * (total - 1 - i))) & 2047]
                     for i in range(total))


def from_mnemonic(phrase: str) -> bytes:
    """Validate a BIP39 phrase and return its entropy bytes."""
    words = normalize(phrase)
    if len(words) not in WORD_COUNTS:
        raise MnemonicError("a recovery phrase must have 12, 15, 18, 21 or 24 "
                            f"words (got {len(words)})")
    index = _index()
    for pos, word in enumerate(words, 1):
        if word not in index:
            raise MnemonicError(f"word {pos} is not in the BIP39 English "
                                f"wordlist: {word!r}")
    bits = WORD_COUNTS[len(words)]
    checksum_bits = bits // 32
    value = 0
    for word in words:
        value = (value << 11) | index[word]
    entropy = (value >> checksum_bits).to_bytes(bits // 8, "big")
    want = hashlib.sha256(entropy).digest()[0] >> (8 - checksum_bits)
    got = value & ((1 << checksum_bits) - 1)
    if got != want:
        raise MnemonicError("recovery phrase checksum is invalid")
    return entropy


def seed_for_entropy(entropy: bytes) -> bytes:
    """The 32-byte wallet master seed of a mnemonic entropy blob."""
    if len(entropy) == 32:
        return bytes(entropy)
    return hashlib.sha256(SEED_DOMAIN + bytes(entropy)).digest()


def master_seed_from_phrase(phrase: str) -> bytes:
    """The 32-byte wallet master seed restored by a recovery phrase."""
    return seed_for_entropy(from_mnemonic(phrase))


def phrase_for_master_seed(master_seed: bytes) -> str:
    """The 24-word BIP39 backup phrase of a 32-byte wallet master seed."""
    if len(master_seed) != 32:
        raise MnemonicError("master seed must be 32 bytes")
    return to_mnemonic(master_seed)


def generate(words: int = 24) -> str:
    """A fresh random recovery phrase of 12/15/18/21/24 words."""
    count = int(words)
    if count not in WORD_COUNTS:
        raise MnemonicError("words must be 12, 15, 18, 21 or 24")
    return to_mnemonic(os.urandom(WORD_COUNTS[count] // 8))
