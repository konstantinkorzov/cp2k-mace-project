#!/usr/bin/env python3
"""
Strict binary serialization of everything that is hashed (protocol v11).

Why: JSON is lenient about key order, whitespace, `-0.0`/`0.0`, `400`/`400.0`
and Unicode normalization, while `block_id`, `txid` and `dft_sha256` must match
on every node and implementation. Here is one canonical form:

  0x00  null
  0x01  false
  0x02  true
  0x03  int    zigzag varint (LEB128), unbounded integer range
  0x04  float  int64 little-endian = trunc(x * 1e9), no rounding
  0x05  str    varint(len) + UTF-8
  0x06  bytes  varint(len) + data
  0x07  list   varint(count) + items
  0x08  map    varint(count) + (str key, value), keys by ascending UTF-8 bytes;
               duplicates are impossible by construction
  0x09  NaN    canonical NaN (the value carries no information)
  0x0a  +Inf
  0x0b  -Inf

Rules:
  * NaN and +-Infinity are encoded with separate tags 0x09/0x0a/0x0b (rather
    than rejected): otherwise txid_of/dft_sha256 would raise on garbage input.
    Consensus rejects such numbers separately (dft_number_problems);
  * `-0.0` is encoded as 0 (int units), so the sign of zero does not affect
    the hash;
  * float is converted to nano-units via its decimal spelling
    (Decimal(str(x))), not by double multiplication: 0.1 * 1e9 as a double is
    100000000.00000001, and truncation would sometimes eat a unit;
  * the format does not depend on the Python version or the implementation
    language.

Full description - doc/en/FORMAT.md.
"""

import math
import struct
from decimal import Decimal, InvalidOperation

# 1 unit = 1e-9 (nano). int64: an energy of 1e3 eV -> 1e12, huge headroom.
FLOAT_SCALE = 10 ** 9
INT_MIN = -(1 << 63)
# float is packed with "<q" (signed int64), so the upper bound is int64 and not
# 2^64-1: otherwise a value like 1e10 passed the range check and failed in
# struct.error instead of WireError (audit 19, L-01).
INT_MAX = (1 << 63) - 1


class WireError(ValueError):
    """The value cannot be encoded canonically."""


def _varint(n: int) -> bytes:
    if type(n) is not int or n < 0:
        raise WireError(f"varint: expected an integer >= 0, got {n!r}")
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _zigzag(n: int) -> int:
    """Zigzag for an integer of any length.

    The range is NOT limited to int64: garbage sums (10^30) must hash just like
    legitimate ones, otherwise txid_of would raise on the input and such a
    transaction would have to be rejected by an exception instead of a verdict.
    The consensus limit (MAX_OUTPUT_VALUE) is checked separately.
    """
    if type(n) is not int:
        raise WireError(f"int: expected an integer, got {n!r}")
    return (n << 1) if n >= 0 else ((-n << 1) - 1)


def float_units(x) -> int:
    """Fixed point: truncate toward zero to 1e-9, no rounding."""
    if type(x) is bool or not isinstance(x, (int, float)):
        raise WireError(f"float: expected a number, got {x!r}")
    value = float(x)
    if not math.isfinite(value):
        raise WireError("float: non-finite value")   # encoded separately
    try:
        units = int(Decimal(str(value)) * FLOAT_SCALE)
    except (InvalidOperation, ValueError, OverflowError):
        raise WireError(f"float: cannot convert to 1e-9: {x!r}")
    if not INT_MIN <= units <= INT_MAX:
        raise WireError(f"float outside the nano-unit range: {x!r}")
    return units


def encode(value) -> bytes:
    """Canonical bytes of a value. No decoding is needed: we read JSON."""
    out = bytearray()
    _encode(value, out)
    return bytes(out)


def _encode(value, out: bytearray) -> None:
    if value is None:
        out.append(0x00)
        return
    if value is True:
        out.append(0x02)
        return
    if value is False:
        out.append(0x01)
        return
    if isinstance(value, int) and not isinstance(value, bool):
        out.append(0x03)
        out += _varint(_zigzag(int(value)))
        return
    if isinstance(value, float):
        if math.isnan(value):
            out.append(0x09)
        elif value == float("inf"):
            out.append(0x0a)
        elif value == float("-inf"):
            out.append(0x0b)
        else:
            out.append(0x04)
            out += struct.pack("<q", float_units(value))
        return
    if isinstance(value, str):
        try:
            raw = value.encode("utf-8")
        except UnicodeEncodeError:
            # JSON allows "\ud800"; such a string has no UTF-8 and therefore no
            # canonical bytes. A WireError lets callers turn it into a verdict
            # instead of an unhandled UnicodeEncodeError (audit 2026-12-21, A-2).
            raise WireError("str: not valid UTF-8 (lone surrogate)") from None
        out.append(0x05)
        out += _varint(len(raw))
        out += raw
        return
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        out.append(0x06)
        out += _varint(len(raw))
        out += raw
        return
    if hasattr(value, "item") and callable(getattr(value, "item", None)):
        # numpy scalar (np.int64, np.float64...): reduce to a Python type.
        _encode(value.item(), out)
        return
    if isinstance(value, (list, tuple)):
        out.append(0x07)
        out += _varint(len(value))
        for item in value:
            _encode(item, out)
        return
    if isinstance(value, dict):
        items = []
        for key, item in value.items():
            if not isinstance(key, str):
                raise WireError(f"map key must be a string: {key!r}")
            try:
                key_bytes = key.encode("utf-8")
            except UnicodeEncodeError:
                raise WireError(
                    "map key: not valid UTF-8 (lone surrogate)") from None
            items.append((key_bytes, item))
        items.sort(key=lambda pair: pair[0])
        out.append(0x08)
        out += _varint(len(items))
        for key_bytes, item in items:
            out.append(0x05)
            out += _varint(len(key_bytes))
            out += key_bytes
            _encode(item, out)
        return
    raise WireError(f"type {type(value).__name__} is not serializable")
