"""Reading zip blocks with strict guards (entry count, unpacked size).

The declared zip sizes are only a hint: every member is read with a cap, so a
zip bomb cannot unpack GiB into memory.
"""

import io
import json
import os
import re
import zipfile

from ..protocol.consensus import MAX_TXS_PER_BLOCK

HEADER_NAME = "header.json"
DFT_NAME = "dft.json"
MAX_BLOCK_ENTRIES = MAX_TXS_PER_BLOCK + 3
MAX_BLOCK_UNPACKED = 32 * 1024 * 1024    # total unpacked size
MAX_HEADER_BYTES = 64 * 1024             # header.json
MAX_DFT_BYTES = 4 * 1024 * 1024          # dft.json (n=2000: geometry+forces ~1 MB)
MAX_TX_BYTES = 512 * 1024                # one tx-*.json


def read_block_txs(path: str) -> list[dict]:
    txs = []
    with zipfile.ZipFile(path) as z:
        _zip_guard(z)
        for name in sorted(z.namelist()):
            if name.startswith("tx-") and name.endswith(".json"):
                tx = json.loads(_read_member(z, name).decode("utf-8"))
                txs.append(tx)
    return txs


def _member_limit(name: str) -> int:
    if name == HEADER_NAME:
        return MAX_HEADER_BYTES
    if name == DFT_NAME:
        return MAX_DFT_BYTES
    return MAX_TX_BYTES


def _zip_guard(z: zipfile.ZipFile) -> None:
    """Quick cut by DECLARED sizes.

    The declared `file_size` is a hint: a zip header can be forged (100 bytes
    instead of GiB) and `z.read()` would unpack everything. The real protection
    is `_read_member()` below (reading with a cap).
    """
    infos = z.infolist()
    if len(infos) > MAX_BLOCK_ENTRIES:
        raise ValueError(f"block has {len(infos)} entries > {MAX_BLOCK_ENTRIES}")
    total = 0
    for info in infos:
        name = info.filename
        # A block carries exactly header.json, dft.json and tx-*.json. Any
        # other member is not part of the format and must not be read/served
        # (A-09).
        if name not in (HEADER_NAME, DFT_NAME) and not (
                name.startswith("tx-") and name.endswith(".json")):
            raise ValueError(f"unexpected block member: {name!r}")
        limit = _member_limit(name)
        if info.file_size > limit:
            raise ValueError(f"{name}: unpacked size {info.file_size} > {limit}")
        total += info.file_size
        if total > MAX_BLOCK_UNPACKED:
            raise ValueError("total unpacked block size is too large")


def _read_member(z: zipfile.ZipFile, name: str) -> bytes:
    """Reads an entry with a cap, not trusting the declared `file_size`.

    A zip bomb: a 261 KB archive with a lowered header unpacked to 510 MiB
    with one `z.read()` (audit 17, H-1).
    """
    limit = _member_limit(name)
    with z.open(name) as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{name}: unpacked size exceeds {limit} bytes")
    return data


def read_block_bytes(data: bytes) -> tuple[dict, dict, list[dict], set]:
    """Parses a zip block from memory (for peers and tests)."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        _zip_guard(z)
        names = set(z.namelist())
        header = (json.loads(_read_member(z, HEADER_NAME).decode("utf-8"))
                  if HEADER_NAME in names else {})
        dft = (json.loads(_read_member(z, DFT_NAME).decode("utf-8"))
               if DFT_NAME in names else {})
        txs = []
        for name in sorted(names):
            if name.startswith("tx-") and name.endswith(".json"):
                tx = json.loads(_read_member(z, name).decode("utf-8"))
                txs.append(tx)
    return header, dft, txs, names


def read_block(path: str) -> tuple[dict, dict, list[dict], set]:
    """Returns (header, dft, txs, file names) from a zip block."""
    with open(path, "rb") as f:
        return read_block_bytes(f.read())


def read_header(path: str) -> dict:
    """header.json only: the cheap read of the schedule (no dft, no txs).

    A block's time and size are in the header; the index and the v17 schedule
    need them per height and must not unpack megabytes of dft.json for that.
    """
    with zipfile.ZipFile(path) as z:
        if HEADER_NAME not in set(z.namelist()):
            return {}
        return json.loads(_read_member(z, HEADER_NAME).decode("utf-8"))


BLOCK_NAME_RE = re.compile(r"^(\d{6,})_(.+)_(\d+)\.zip$")


_BLOCK_ID_CACHE: dict[tuple, str] = {}


def _block_id_of_file(path: str) -> str:
    st = os.stat(path)
    key = (path, st.st_mtime_ns, st.st_size)
    if key in _BLOCK_ID_CACHE:
        return _BLOCK_ID_CACHE[key]
    try:
        header = read_header(path)
        bid = str(header.get("block_id") or "")
    except Exception:  # noqa: BLE001
        bid = ""
    _BLOCK_ID_CACHE[key] = bid
    return bid
