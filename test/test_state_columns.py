#!/usr/bin/env python3
"""State-file columns for an odd electron count (Cu3, n=3).

Cu3 with multiplicity 2 has 33 electrons: 17 spin-up and 16 spin-down occupied
orbitals, so CP2K writes 33 columns into -RESTART.wfn. The master used to expect
n_occ (= 17) or nspin * n_occ (= 34) and refused every such state with
"columns 33, expected 17 or 34" - stage n=3 could not produce a block at all.

No CP2K, no network. Run: python3 test/test_state_columns.py
"""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master import acceptance  # noqa: E402
from dftnet.worker.cp2k_log import parse_cp2k_system_info  # noqa: E402

TOTAL = 0
FAILED = 0


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def trf(template, **kw):
    return template.format(**kw)


UKS_ODD = """
 Spin 1

 Number of electrons:                                                         17
 Number of occupied orbitals:                                                 17
 Number of molecular orbitals:                                                17

 Spin 2

 Number of electrons:                                                         16
 Number of occupied orbitals:                                                 16
 Number of molecular orbitals:                                                16

 Number of orbital functions:                                                 75
 Number of independent orbital functions:                                     75
"""

UKS_EVEN = """
 Spin 1

 Number of electrons:                                                         11
 Number of occupied orbitals:                                                 11

 Spin 2

 Number of electrons:                                                         11
 Number of occupied orbitals:                                                 11

 Number of orbital functions:                                                 50
"""

RKS = """
 Number of electrons:                                                         22
 Number of occupied orbitals:                                                 11
 Number of orbital functions:                                                 50
"""


def parse(text):
    fd, path = tempfile.mkstemp(suffix=".out")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        return parse_cp2k_system_info(path)
    finally:
        os.unlink(path)


def main():
    info = parse(UKS_ODD)
    check("Cu3: per-spin occupied orbitals 17 and 16",
          info.get("n_occ_all") == [17, 16], str(info))
    check("Cu3: their sum is 33", info.get("n_occ_sum") == 33, str(info))
    check("Cu3: the first value keeps the old name n_occ",
          info.get("n_occ") == 17, str(info))
    check("Cu3: electrons 17 + 16 = 33",
          info.get("nelec_all") == [17, 16] and info.get("nelec_sum") == 33, str(info))

    why = acceptance.restart_consistency({"nao": 75, "columns": 33}, info, 2, trf)
    check("Cu3: 33 columns are accepted", why is None, str(why))
    why = acceptance.restart_consistency({"nao": 75, "columns": 17}, info, 2, trf)
    check("Cu3: 17 columns are still accepted (legacy single-spin file)", why is None, str(why))
    why = acceptance.restart_consistency({"nao": 75, "columns": 34}, info, 2, trf)
    check("Cu3: 34 columns are refused", why is not None)
    why = acceptance.restart_consistency({"nao": 75, "columns": 32}, info, 2, trf)
    check("Cu3: 32 columns are refused", why is not None)

    # A repeated SCF header must not double the sum.
    doubled = parse(UKS_ODD + UKS_ODD)
    check("a repeated header does not inflate the sum",
          doubled.get("n_occ_sum") == 33, str(doubled))

    # Even count: the sum equals nspin * n_occ, so nothing changes for Cu2.
    info2 = parse(UKS_EVEN)
    check("Cu2: sum is 22", info2.get("n_occ_sum") == 22, str(info2))
    why = acceptance.restart_consistency({"nao": 50, "columns": 22}, info2, 2, trf)
    check("Cu2: 22 columns are accepted", why is None, str(why))
    why = acceptance.restart_consistency({"nao": 50, "columns": 11}, info2, 2, trf)
    check("Cu2: 11 columns are still accepted (legacy)", why is None, str(why))
    why = acceptance.restart_consistency({"nao": 50, "columns": 33}, info2, 2, trf)
    check("Cu2: 33 columns are refused", why is not None)

    # RKS (no per-spin blocks): exactly n_occ columns, as before.
    info1 = parse(RKS)
    check("RKS: no per-spin list", "n_occ_sum" not in info1, str(info1))
    why = acceptance.restart_consistency({"nao": 50, "columns": 11}, info1, 1, trf)
    check("RKS: 11 columns are accepted", why is None, str(why))
    why = acceptance.restart_consistency({"nao": 50, "columns": 22}, info1, 1, trf)
    check("RKS: 22 columns are refused", why is not None)

    # The old message had two placeholders; the new one names the real numbers.
    why = acceptance.restart_consistency({"nao": 75, "columns": 34}, info, 2, trf)
    check("the refusal names the sum, not nspin * n_occ",
          why is not None and "33" in why and "34" not in why.split("expected")[-1],
          str(why))

    print("--- SMEAR columns: occupied + ADDED_MOS per spin channel ---")
    why = acceptance.restart_consistency(
        {"nao": 75, "columns": 33 + 16 * 2}, info, 2, trf, added_mos=16)
    check("SMEAR Cu3: 65 columns (33 + 16 * 2) are accepted",
          why is None, str(why))
    why = acceptance.restart_consistency(
        {"nao": 75, "columns": 33}, info, 2, trf, added_mos=16)
    check("SMEAR Cu3: the plain 33-column state is refused for SMEAR",
          why is not None)
    why = acceptance.restart_consistency(
        {"nao": 50, "columns": 22 + 8 * 2}, info2, 2, trf, added_mos=8)
    check("SMEAR Cu2: 38 columns (22 + 8 * 2) are accepted",
          why is None, str(why))

    print()
    print(f"TOTAL: {TOTAL - FAILED}/{TOTAL} checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
