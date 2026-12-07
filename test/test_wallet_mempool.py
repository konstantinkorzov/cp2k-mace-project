#!/usr/bin/env python3
"""Integration: the wallet view with an unconfirmed transfer.

The panel asks `webwallet.py info` for balances and unconfirmed rows. That
path used to crash inside `_mempool_rows` ("unhashable type: list") as soon as
a transaction sat in the mempool: the output index stored owners as a list,
while the mempool view intersected them with a set of wallet addresses.

No offline test covered `collect()` with a non-empty mempool, which is exactly
what the panel does every 5 seconds. This script builds a one-block chain, a
wallet and a pending transfer, and then asks the wallet the same question the
panel does.
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), os.path.join(ROOT, "test")]

from _maturity import relax  # noqa: E402

from dftnet import chain                      # noqa: E402
from dftnet.protocol import consensus         # noqa: E402
from dftnet.wallet import scan                # noqa: E402
from dftnet.wallet import store as wallet_store  # noqa: E402
from dftnet.wallet import web                 # noqa: E402

PASSWORD = "wallet-mempool-12"
FAILS = []


def check(name, ok, note=""):
    print(("[OK ] " if ok else "[FAIL] ") + name + (f" {note}" if note else ""))
    if not ok:
        FAILS.append(name)
    return bool(ok)


def main():
    relax()
    tmp = tempfile.mkdtemp(prefix="wallet_mempool_")
    try:
        root = os.path.join(tmp, "results")
        os.makedirs(root, exist_ok=True)

        conn = wallet_store.open_db(os.path.join(root, "keys.db"))
        wallet = wallet_store.create_wallet(conn, "w1", PASSWORD)
        addr = wallet.latest_key()["address"]

        # Block 1: a coinbase paying the wallet, enough for the scan and for a
        # later spend.
        element_dir = os.path.join(root, "Cu")
        os.makedirs(element_dir, exist_ok=True)
        wfn = os.path.join(tmp, "s.wfn")
        with open(wfn, "wb") as f:
            f.write(b"x" * 1200)
        sha, rel = chain.store_blob(element_dir, wfn)
        h = {"prev_id": chain.ZERO_HASH, "nonce": 1, "n_atoms": 2,
             "dim": consensus.dim_for_height(0), "atom_diameter": 2.56,
             "system": "Cu", "composition": {"Cu": 1}}
        cb = chain.make_coinbase(1, addr, chain.COINBASE_VALUE)
        chain.write_block(
            element_dir, "Cu", 2, sha, rel, [cb],
            cp2k_version="test", cp2k_build="",
            cp2k_params=dict(consensus.CP2K_PROFILE),
            dft={"energy_ev": -1.0,
                 "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
                 "geometry": chain.expected_geometry(h).tolist(),
                 "species": ["Cu", "Cu"]},
            nonce=1, atom_diameter=2.56, composition={"Cu": 1})

        index, warnings = scan._outputs_index(element_dir)
        ref = index.get((chain.txid_of(cb), 0))
        check("the output index holds a typed OutputRef",
              isinstance(ref, scan.OutputRef)
              and ref.owners == frozenset({addr}), (ref, warnings[:2]))

        # The pending transfer: spends the coinbase, pays the same wallet.
        tx = chain.make_transfer(
            [{"txid": chain.txid_of(cb), "vout": 0}],
            [{"value": 1_000, "address": addr}],
            forkid=chain.forkid(element_dir))
        tx["txid"] = chain.txid_of(tx)

        real_mempool = web._mempool
        web._mempool = lambda *a, **k: {tx["txid"]: tx}
        try:
            result = web.collect(root, "w1", PASSWORD, 5,
                                 masters=[], element="Cu")
        finally:
            web._mempool = real_mempool

        check("the wallet info loads with a pending transfer",
              result.get("ok") is True, result.get("error"))
        rows = [t for t in (result.get("wallet") or {}).get("transactions", [])
                if t.get("mempool")]
        check("the pending transfer is listed", len(rows) == 1, rows)
        check("the spent input is counted as sent",
              bool(rows) and rows[0].get("sent") == chain.COINBASE_VALUE,
              rows[:1])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    print("=" * 60)
    print(f"TOTAL: {'PASS' if not FAILS else 'FAIL ' + ', '.join(FAILS)}")
    print("=" * 60)
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
