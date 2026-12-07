"""Parsing of CP2K wavefunction files (-RESTART.wfn).

Only structure: Fortran records, header fields, column count. No CP2K run.
"""

import os
import struct

WFN_MAX_RECORDS = 200_000


class WfnError(Exception):
    """State (wfn) not accepted: the file has a wrong structure or is from another task."""


def read_fortran_records(path: str, max_records: int = WFN_MAX_RECORDS) -> list:
    """
    Parses the structure of Fortran unformatted records WITHOUT reading their bodies.

    The file used to be read whole, but not more than 64 MiB, and the matrix block
    count was derived from that slice: for Cu acceptance broke at n~174, for Fe at
    ~142, and only after a full CP2K run (audit 19, F-01). Record bodies are not
    needed at all here - only length markers, so the file is traversed via seek:
    memory O(1), time O(record count).

    Returns [(offset, length), ...]; [] - wrong structure or more records than max_records.
        more records than max_records.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    records = []
    with open(path, "rb") as f:
        off = 0
        while off + 8 <= size:
            f.seek(off)
            head = f.read(4)
            if len(head) < 4:
                break
            (length,) = struct.unpack("<i", head)
            end = off + 8 + length
            if length < 0 or end > size:
                break
            f.seek(off + 4 + length)
            tail = f.read(4)
            if len(tail) < 4 or struct.unpack("<i", tail)[0] != length:
                break
            records.append((off, length))
            if len(records) > max_records:
                return []
            off = end
    return records


def parse_wfn_header(path: str) -> dict:
    """
    Syntactic parse of the submitted -RESTART.wfn WITHOUT running CP2K.

    Gives: nspin, nao (number of AO functions) and the matrix column count
    (= the sum of the per-spin occupied orbitals: 22 for Cu2, 33 for the
    33-electron Cu3, where nspin * n_occ would say 34). Changing element,
    basis, potential with another q or the
    atom count changes nao, hence the file size and structure.

    nao comes from the record header (checked against nao from the master CP2K log),
    columns are counted over the WHOLE file - the 64 MiB cut is gone.

    :return: {ok, reason, size, nspin, nao, nao_header, columns, header_ints, records}
    """
    info = {"ok": False, "reason": "", "size": 0, "nspin": None, "nao": None,
            "nao_header": None, "columns": 0, "header_ints": None, "records": []}
    if not path or not os.path.exists(path):
        info["reason"] = "state file not found"
        return info

    size = os.path.getsize(path)
    info["size"] = size
    if size < 32 or size % 4 != 0:
        info["reason"] = f"size {size} does not look like a wfn"
        return info

    records = read_fortran_records(path)
    lengths = [ln for _off, ln in records]
    info["records"] = lengths
    if not records:
        info["reason"] = ("not Fortran unformatted (no valid records) "
                          f"or more records than {WFN_MAX_RECORDS}")
        return info

    if lengths[0] == 20:
        with open(path, "rb") as f:
            f.seek(records[0][0] + 4)
            head = f.read(20)
        if len(head) == 20:
            ints = list(struct.unpack("<5i", head))
            info["header_ints"] = ints
            if ints[0] in (1, 2):
                info["nspin"] = ints[0]
            if 0 < ints[2] <= 100000:
                info["nao_header"] = ints[2]

    # nao from the header: the master checks it against nao of its own CP2K run.
    # If there is no header - use the longest record, as before.
    if info["nao_header"]:
        nao = int(info["nao_header"])
        col_len = 8 * nao
    else:
        col_len = max(lengths)
        if col_len % 8 != 0:
            info["reason"] = f"block length {col_len} is not a multiple of 8"
            return info
        nao = col_len // 8
    info["nao"] = nao
    info["columns"] = lengths.count(col_len) if col_len > 8 else 0
    if nao <= 0 or info["columns"] <= 0:
        info["reason"] = "coefficient matrix not found"
        return info

    info["ok"] = True
    return info
