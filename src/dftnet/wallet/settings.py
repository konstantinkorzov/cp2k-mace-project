"""Wallet-local settings: src/wallet.json.

The wallet has its own file, separate from the master's config.json and the
worker's worker.json: where the keys and chains live, which system to open by
default, how many confirmations a received transfer waits, the local DFT
finality policy (`dft_finality`: block / warn / off), and the master addresses
to use when none are passed on the command line.

Plain JSON values (like worker.json); {"value": ..., "help": ...} is accepted
too, so the file may carry help texts next to the values. A missing file means
the defaults below.
"""

import json
import os
from typing import Any

from ..core.paths import project_root

WALLET_CONFIG_NAME = "wallet.json"
PROJECT_ROOT = project_root(__file__)

DEFAULTS: dict[str, Any] = {
    "results_dir": "results",
    "element": None,
    "confirmations": 5,
    "dft_finality": "block",
    "masters": [],
}


def wallet_config_path(explicit: str | None = None) -> str | None:
    """Path of wallet.json: --config, then <project>/src/, <project>/."""
    if explicit:
        return os.path.abspath(str(explicit))
    for path in (os.path.join(PROJECT_ROOT, "src", WALLET_CONFIG_NAME),
                 os.path.join(PROJECT_ROOT, WALLET_CONFIG_NAME)):
        if os.path.isfile(path):
            return path
    return None


def load_wallet_config(explicit: str | None = None) -> dict:
    """Wallet settings merged over the defaults (never raises)."""
    cfg = dict(DEFAULTS)
    path = wallet_config_path(explicit)
    if not path:
        return cfg
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    for key, value in raw.items():
        cfg[key] = (value.get("value")
                    if isinstance(value, dict) and "value" in value else value)
    return cfg


def results_root(cfg: dict | None = None) -> str:
    """Results directory: results_dir from wallet.json, relative to the root."""
    value = str((cfg or load_wallet_config()).get("results_dir") or "results")
    if os.path.isabs(value):
        return os.path.abspath(value)
    return os.path.abspath(os.path.join(PROJECT_ROOT, value))


def confirmations(cfg: dict | None = None) -> int:
    """Confirmations for received transfers (0 allowed)."""
    try:
        return max(0, int((cfg or load_wallet_config()).get("confirmations", 5)))
    except (TypeError, ValueError):
        return int(DEFAULTS["confirmations"])


def dft_finality(cfg: dict | None = None) -> str:
    """Local money finality policy: block (default), warn or off.

    block - coins from blocks above the locally CP2K-verified height are
            "confirmed, DFT not verified": not available, not spent;
    warn  - the same split is reported, but the coins stay spendable;
    off   - no local finality check (plain confirmation/balance view).
    """
    value = str((cfg or load_wallet_config()).get(
        "dft_finality", DEFAULTS["dft_finality"]) or "").strip().lower()
    return value if value in ("block", "warn", "off") else "block"


def element(cfg: dict | None = None) -> str | None:
    """Default system (element), or None - take system.name from config.json."""
    value = (cfg or load_wallet_config()).get("element")
    return str(value) if value else None


def masters(cfg: dict | None = None) -> list[str]:
    """Default master URLs (used when none are passed on the command line)."""
    value = (cfg or load_wallet_config()).get("masters") or []
    if not isinstance(value, list):
        return []
    return [str(url).strip().rstrip("/") for url in value if str(url).strip()]
