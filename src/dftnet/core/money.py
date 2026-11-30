#!/usr/bin/env python3
"""
Money display in the "large" DFT unit.

Consensus counts in integer base units (int), as before: 1 coin = 1 base unit,
emission 50 000 000 per block. That is inconvenient for humans, so everything
the user sees is shown in DFT:

    1 DFT = 1 000 000 base units (like 1 BTC = 10^8 satoshi)

The fractional part has up to 6 digits with trailing zeros removed:
25 000 000 -> "25", 100 000 -> "0.1", 1 -> "0.000001". Input is also in DFT,
but parsing is strictly string based (no float): "12.345678" -> 12 345 678
base units.
"""

TICKER = "DFT"
DECIMALS = 6
BASE = 10 ** DECIMALS          # 1 DFT in base units


def fmt(value, ticker: bool = False, signed: bool = False) -> str:
    """Base units -> DFT string (no trailing zeros)."""
    value = int(value)
    sign = "-" if value < 0 else ("+" if signed and value > 0 else "")
    whole, frac = divmod(abs(value), BASE)
    text = str(whole)
    if frac:
        text += "." + f"{frac:0{DECIMALS}d}".rstrip("0")
    return f"{sign}{text}" + (f" {TICKER}" if ticker else "")


def parse(text, field: str = "amount") -> int:
    """
    DFT string -> base units. Strict, no float and no rounding:
    "12.3456789" is an error, not 12.345678.
    """
    raw = str(text if text is not None else "").strip().replace(",", ".")
    if not raw:
        raise ValueError(f"{field}: empty")
    if raw.startswith(("-", "+")):
        # an amount is a magnitude: the sign sets the transaction direction,
        # not the number
        raise ValueError(f"{field}: sign not allowed, {raw!r}")
    if raw.count(".") > 1:
        raise ValueError(f"{field}: malformed number {raw!r}")
    whole, _, frac = raw.partition(".")
    if whole in ("", "+", "-"):
        whole = whole + "0" if whole.startswith(("+", "-")) else "0"
    if not whole.lstrip("+-").isdigit():
        raise ValueError(f"{field}: malformed number {raw!r}")
    if frac and not frac.isdigit():
        raise ValueError(f"{field}: malformed fractional part {raw!r}")
    if len(frac) > DECIMALS:
        raise ValueError(f"{field}: more than {DECIMALS} digits after the point "
                         f"({raw!r}); 1 {TICKER} = 10^{DECIMALS} base units")
    sign = -1 if whole.startswith("-") else 1
    whole_digits = whole.lstrip("+-")
    units = (int(whole_digits) * BASE + int(frac.ljust(DECIMALS, "0"))) * sign
    return units


def fmt_money(value, **kw) -> str:
    return fmt(value, ticker=True, **kw)


DEFAULT_FEE = 100_000  # wallet default, not a consensus rule
