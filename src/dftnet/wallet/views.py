#!/usr/bin/env python3
"""Human-readable wallet views: balances, history, one transaction, one address.

These functions only print. They take a wallet object and an element directory,
so the panel (web.py) can reuse the same data helpers without the CLI text.
"""

import os

from .. import chain
from ..chain import finality
from ..core import money
from . import settings as wallet_settings
from .scan import _address_map, _output_value, _totals, _transactions


def _balances(element_dir: str, addresses: set[str], confirmations: int) -> dict:
    """Balances under the wallet's local DFT finality policy."""
    policy = wallet_settings.dft_finality()
    if policy == "off":
        return chain.balances(element_dir, addresses, confirmations)
    info = finality.finality_info(element_dir, element_dir, policy=policy)
    return finality.balances_final(
        element_dir, element_dir, addresses, confirmations,
        final_height=info["final_height"], enforce=(policy == "block"))


def show(wallet, element_dir: str, confirmations: int,
         element_name: str = "") -> int:
    chain_name = element_name or os.path.basename(os.path.abspath(element_dir))
    chain_identity = chain.forkid(element_dir)
    keys = wallet.keys()
    addrs = wallet.addresses()
    print("=" * 70)
    # The identity, not only the name: two chains of Cu are different chains,
    # and their coins are not interchangeable (audit 6e0b05f, M-01).
    print(f"Wallet '{wallet.name}'   |   chain: {chain_name}"
          + (f" [id {chain_identity[:16]}]" if chain_identity else
             " [no genesis yet]"))
    print(f"Addresses: {len(keys)}")
    for k in keys:
        print(f"  {k['address']}  (created {k['created_at']})")

    bal = _balances(element_dir, addrs, confirmations)
    print("\nBalances:")
    if not bal:
        print("  (empty)")
    for a, b in bal.items():
        extra = (f"  awaiting_dft {b['awaiting_dft']:>8.2f}"
                 if b.get("awaiting_dft") else "")
        print(f"  {a[:16]}...  available {b['available']:>10.2f}  "
              f"pending {b['pending']:>8.2f}  total {b['total']:>10.2f}{extra}")

    print("\nTransactions:")
    rows = _transactions(element_dir, addrs)
    if not rows:
        print("  (none)")
    for r in rows:
        if r["received"]:
            sign = f"+{r['received']:.2f}"
        else:
            sign = f"-{r['sent']:.2f}"
        print(f"  block {r['block']:>3}  {r['type']:<8} {sign:>10}  "
              f"conf {r['confirmations']:>3}  {r['txid'][:16]}..."
              + (f"  fee {r['fee']:.8f}" if r["fee"] else ""))
    return 0



def show_info(wallet, element: str, element_dir: str, confirmations: int) -> int:
    totals = _totals(element_dir, wallet.addresses(), confirmations)
    print(f"Wallet '{wallet.name}'")
    print(f"  chain    : {element} (results/{element})")
    print(f"  height   : {max(0, chain.next_seq(element_dir) - 1)}")
    print(f"  addresses: {len(wallet.keys())}")
    extra = (f"  awaiting_dft: {money.fmt(totals['awaiting_dft'])}"
             if totals.get("awaiting_dft") else "")
    print(f"  available: {money.fmt(totals['available'])} {money.TICKER}"
          f"  pending: {money.fmt(totals['pending'])}"
          f"  total: {money.fmt(totals['total'])}{extra}")
    return 0


def show_balance(wallet, element_dir: str, confirmations: int) -> int:
    totals = _totals(element_dir, wallet.addresses(), confirmations)
    extra = (f" awaiting_dft={money.fmt(totals['awaiting_dft'])}"
             if totals.get("awaiting_dft") else "")
    print(f"available={money.fmt(totals['available'])} "
          f"pending={money.fmt(totals['pending'])} "
          f"total={money.fmt(totals['total'])} {money.TICKER}{extra}")
    return 0


def show_unspent(wallet, element_dir: str, confirmations: int) -> int:
    """Wallet outputs: how many confirmations and whether they are spendable now."""
    next_height = chain.next_seq(element_dir)
    policy = wallet_settings.dft_finality()
    final_h = None
    if policy != "off":
        final_h = finality.finality_info(element_dir, element_dir,
                                         policy=policy)["final_height"]
    rows = []
    for (txid, vout), info in sorted(chain.utxo_set(element_dir).items()):
        if info["address"] not in wallet.addresses():
            continue
        need = chain.COINBASE_MATURITY if info.get("coinbase") else max(0, confirmations)
        ready = info["height"] + need <= next_height
        dft_ok = final_h is None or int(info["height"]) <= int(final_h)
        if not ready:
            state = "waiting for confirmations"
        elif dft_ok or policy == "warn":
            state = "spendable"
        else:
            state = "confirmed, DFT not verified"
        rows.append(f"  {txid[:16]}...:{vout:<3} {money.fmt(info['value']):>14}  "
                    f"conf {max(0, next_height - 1 - info['height']):>3}  "
                    f"{info['address'][:16]}...  "
                    + state
                    + ("  coinbase" if info.get("coinbase") else ""))
    if not rows:
        print("  (no unspent outputs)")
    for r in rows:
        print(r)
    return 0



def show_tx(element_dir: str, wallet, txid: str) -> int:
    """Transaction details from blocks: inputs (with addresses), outputs, fee."""
    addrs = wallet.addresses()
    owners = _address_map(element_dir)
    for b in chain.list_blocks(element_dir):
        try:
            txs = chain.read_block_txs(b["path"])
        except Exception:  # noqa: BLE001
            continue
        for tx in txs:
            tid = tx.get("txid") or chain.txid_of(tx)
            if tid != txid:
                continue
            print(f"Transaction {tid}")
            print(f"  block {b['seq']}   type {tx.get('type')}")
            total_in = 0
            for i in tx.get("inputs", []):
                if i.get("coinbase"):
                    print("  <- coinbase (new coins)")
                    continue
                value = _output_value(element_dir, i["txid"], int(i["vout"]))
                owners_of = owners.get((i["txid"], int(i["vout"]))) or set()
                total_in += value
                mark = " (ours)" if owners_of & addrs else ""
                shown = ", ".join(sorted(owners_of))[:32] or "-"
                print(f"  <- {money.fmt(value):>14}  {shown}...{mark}")
            total_out = 0
            for n, o in enumerate(tx.get("outputs", [])):
                total_out += int(o["value"])
                policy = o.get("policy") or {}
                owners_of = chain.policy_addresses(policy)
                mark = " (ours)" if owners_of & addrs else ""
                print(f"  -> #{n:<2} {money.fmt(o['value']):>12}  "
                      f"{chain.policy_label(policy)}{mark}")
            if tx.get("type") != "coinbase" and total_in:
                print(f"  fee: {money.fmt(total_in - total_out)} {money.TICKER}")
            return 0
    print(f"FAIL transaction {txid} not found in the blocks of chain "
          f"{os.path.basename(os.path.normpath(element_dir))}")
    print("  if the transfer was just sent - it is still in the master's mempool")
    return 1


def show_address(wallet, element_dir: str, address: str, confirmations: int) -> int:
    key = next((k for k in wallet.keys() if k["address"] == address), None)
    print(f"Address {address}")
    if key:
        print(f"  ours: key #{key['id']} (created {key['created_at']})")
    else:
        print("  ours: no (foreign address - chain balance only)")
    bal = _balances(element_dir, {address}, confirmations).get(address)
    if bal:
        extra = (f", awaiting_dft {money.fmt(bal['awaiting_dft'])}"
                 if bal.get("awaiting_dft") else "")
        print(f"  available {money.fmt(bal['available'])}, "
              f"pending {money.fmt(bal['pending'])}, "
              f"total {money.fmt(bal['total'])}{extra} {money.TICKER}")
    else:
        print("  balance: empty")
    return 0


