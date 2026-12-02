#!/usr/bin/env python3
"""
CP2K -RESTART.wfn format probe (diagnostics, read-only).

Goal: on your CP2K (2024.3/2026.2) record exactly what the wavefunction file contains,
so the master can do a MECHANICAL check (number of basis functions, number of
MOs, spin channels) before the physical check (gradient/energy).

Run inside the container that has CP2K:

    python3 probe_wfn.py /path/to/PROJECT-RESTART.wfn [--log /path/to/PROJECT.out]

What it prints:
    * file size, type (looks like Fortran unformatted or not);
    * hexdump of the first 256 bytes;
    * all ASCII strings inside (CP2K may have a project name/format markers);
    * candidates for integer header fields (nao, nmo, nspin) - a scan over
        4- and 8-byte little-endian integers in a reasonable range;
    * parsing of the Fortran record chain (4- or 8-byte length markers);
    * with --log, a cross-check against what CP2K wrote about the system:
        orbital function count, electron count, occupied orbital count, and
        restart reading messages plus incompatibility warnings.
"""

import argparse
import os
import re
import struct
import sys


def hexdump(data: bytes, width: int = 16, limit: int = 256) -> str:
    out = []
    for off in range(0, min(len(data), limit), width):
        chunk = data[off:off + width]
        hexs = " ".join(f"{b:02x}" for b in chunk)
        asci = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        out.append(f"  {off:08x}  {hexs:<{width * 3}}  |{asci}|")
    return "\n".join(out)


def ascii_strings(data: bytes, min_len: int = 4, limit: int = 40) -> list:
    found = re.findall(rb"[ -~]{%d,}" % min_len, data)
    return [s.decode("ascii", "replace") for s in found[:limit]]


def int_candidates(data: bytes, limit_each: int = 12) -> dict:
    """Scan of little-endian integers: values that look like task dimensions."""
    res4, res8 = [], []
    for off in range(0, max(0, len(data) - 4), 4):
        v = struct.unpack_from("<i", data, off)[0]
        if 1 <= v <= 4096:
            res4.append((off, v))
    for off in range(0, max(0, len(data) - 8), 4):
        v = struct.unpack_from("<q", data, off)[0]
        if 1 <= v <= 4096:
            res8.append((off, v))
    return {"int32": res4[:limit_each], "int64": res8[:limit_each]}


def fortran_records(data: bytes, marker: int) -> list:
    recs = []
    off = 0
    fmt = "<i" if marker == 4 else "<q"
    n = len(data)
    while off + 2 * marker <= n:
        (length,) = struct.unpack_from(fmt, data, off)
        if length < 0 or off + 2 * marker + length > n:
            break
        (tail,) = struct.unpack_from(fmt, data, off + marker + length)
        if tail != length:
            break
        recs.append(length)
        off += 2 * marker + length
        if len(recs) > 64:
            break
    return recs


def parse_log(logpath: str):
    """Extract system dimensions and restart messages from the CP2K log."""
    pats = {
        "orbital_functions": r"Number of orbital functions\s*:?\s*(\d+)",
        "electrons": r"Number of electrons\s*:?\s*([\d.]+)",
        "occupied": r"Number of occupied orbitals\s*:?\s*(\d+)",
        "molecular_orbitals": r"Number of molecular orbitals\s*:?\s*(\d+)",
        "basis_functions": r"Number of basis functions\s*:?\s*(\d+)",
    }
    info = {}
    reading = []
    warnings = []
    if not os.path.exists(logpath):
        return {"missing": logpath}
    with open(logpath, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            for key, pat in pats.items():
                m = re.search(pat, line, re.IGNORECASE)
                if m and key not in info:
                    info[key] = m.group(1)
            up = line.upper()
            if "RESTART" in up and ("WAVEFUNCTION" in up or "WFN" in up or "READ" in up):
                reading.append(line.strip())
            if any(w in up for w in ("NOT COMPATIBLE", "INCOMPATIBLE", "DIFFERENT NUMBER",
                                     "ATOMIC GUESS", "COULD NOT READ", "IGNOR")):
                if "RESTART" in up or "WFN" in up or "WAVEFUNCTION" in up:
                    warnings.append(line.strip())
    return {"info": info, "reading": reading[:10], "warnings": warnings[:10]}


def main():
    ap = argparse.ArgumentParser(description="CP2K -RESTART.wfn format probe")
    ap.add_argument("wfn", help="path to PROJECT-RESTART.wfn")
    ap.add_argument("--log", help="path to PROJECT.out (to cross-check dimensions)")
    ap.add_argument("--bytes", type=int, default=4096, help="how many bytes to read (default 4096)")
    args = ap.parse_args()

    if not os.path.exists(args.wfn):
        print(f"FAIL file not found: {args.wfn}")
        return 2

    size = os.path.getsize(args.wfn)
    walk_bytes = 64 * 1024 * 1024
    with open(args.wfn, "rb") as f:
        raw = f.read(min(size, walk_bytes))
    head = raw[:max(args.bytes, 4096)]

    print("=" * 72)
    print(f"file:   {args.wfn}")
    print(f"size: {size} bytes ({size / 1024 / 1024:.2f} MB)")
    print("=" * 72)

    print("\n--- hexdump (first 256 bytes) ---")
    print(hexdump(head))

    strs = ascii_strings(head)
    print(f"\n--- ASCII strings inside (first {len(strs)}) ---")
    for s in strs[:20]:
        print(f"  {s!r}")

    print("\n--- candidates for integer header fields ---")
    cand = int_candidates(head)
    print("  int32 (offset, value):", ", ".join(f"{o}:{v}" for o, v in cand["int32"]))
    print("  int64 (offset, value):", ", ".join(f"{o}:{v}" for o, v in cand["int64"]))

    print("\n--- parsed as Fortran unformatted (first "
          f"{min(len(raw), walk_bytes) // 1024} KB) ---")
    for marker in (4, 8):
        recs = fortran_records(raw, marker)
        print(f"  marker {marker} bytes: {len(recs)} records parsed"
              + (f", lengths: {recs[:16]}" if recs else " (does not look like it)"))

    print("\n--- size divisibility (suggests a dense float64/float32 array) ---")
    for width, name in ((8, "float64/int64"), (4, "float32/int32")):
        q, r = divmod(size, width)
        print(f"  size % {width} = {r}  ({'divisible' if r == 0 else 'NOT divisible'}, ~{q} elements {name})")
    if size % 8 == 0:
        total = size // 8
        print(f"  if all 8-byte: {total} numbers; check combinations "
              f"nao*nmo (e.g. 26*26=676, 40*40=1600)")

    if args.log:
        print("\n--- cross-check with the CP2K log ---")
        info = parse_log(args.log)
        if "missing" in info:
            print(f"  FAIL log not found: {info['missing']}")
        else:
            for k, v in info["info"].items():
                print(f"  {k}: {v}")
            print("  restart reading lines:")
            for l in info["reading"] or ["    (none - check that the log is from this run)"]:
                print(f"    {l}")
            print("  IMPORTANT - restart incompatibility warnings:")
            for l in info["warnings"] or ["    (none)"]:
                print(f"    WARN {l}")
            print("\n  Conclusion: if the log has 'Number of orbital functions' and that number\n"
                  "  matches the candidate found in the file header - fix it as nao, and the\n"
                  "  master then checks element/basis/q mechanically.")

    print("\nDone. Send this output - we will fix the exact field set from it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
