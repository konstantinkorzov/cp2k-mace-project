#!/usr/bin/env python3
"""
wallet.py - a wallet by password.

Asks for a password, finds in the shared database (results/keys.db) every
wallet it opens (master and/or workers - salts differ, so even the same
password gives different records) and shows:

  * the element (system) - a separate chain, directory results/<element>;
  * addresses and balances (available / pending);
  * transactions for these addresses (in/out, fee, confirmations).

A wallet has no role: master and worker are processes that use it. The
password is the wallet, all its addresses give one balance and one history.

Example:
    python3 src/wallet/wallet.py
    python3 src/wallet/wallet.py --password root
"""

import argparse
import json
import os
import sqlite3
import sys

import requests

from .. import chain
from ..core import money
from ..core.paths import project_root
from ..protocol import crypto
from . import store as wallet_store

# Project root is found by a marker file, so the repo layout and the
# flat test sandbox both work (see dftnet/core/paths.py).
_HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = project_root(_HERE)
DEFAULT_DB = os.path.join(PROJECT_ROOT, "results", "keys.db")


def _save_confirmations(value: int) -> None:
    """Write coinbase_confirmations to src/config.json, keeping the file owner."""
    path = os.path.join(PROJECT_ROOT, "src", "config.json")
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    entry = raw.get("coinbase_confirmations")
    if isinstance(entry, dict) and "value" in entry:
        entry["value"] = int(value)
    else:
        raw["coinbase_confirmations"] = {"value": int(value)}
    st = os.stat(path)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)
    try:
        os.chown(tmp, st.st_uid, st.st_gid)
    except OSError:
        pass
    os.replace(tmp, path)


def _element() -> str:
    """
    Name of the current system (element) from config.json.

    It used to read the `element` key; the system is now described in
    `system.name` (composition lives there too). The old format is supported as
    a fallback - otherwise the wallet would silently look into results/Cu while
    the system is Al2O3.
    """
    try:
        with open(os.path.join(PROJECT_ROOT, "src", "config.json"), encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:  # noqa: BLE001
        return "Cu"
    system = raw.get("system")
    if isinstance(system, dict):
        value = system.get("value") if isinstance(system.get("value"), dict) else system
        name = str((value or {}).get("name") or "").strip()
        if name:
            return name
    legacy = raw.get("element")
    if isinstance(legacy, dict):
        legacy = legacy.get("value")
    return str(legacy or "Cu").strip() or "Cu"


_scan_cache: dict[str, tuple] = {}


def block_warning(block: dict, err: BaseException) -> dict:
    """One unreadable block as a JSON warning for the panel.

    A skipped block used to be invisible: the balance was quietly computed
    without it. The panel now gets the fact and the reason next to the data.
    """
    return {"what": "block", "seq": block.get("seq"),
            "block": block.get("name"),
            "error": f"{type(err).__name__}: {err}"}


def _scan(element_dir: str):
    """One pass over blocks: output addresses, values, transactions.

    The wallet used to read ALL blocks on every page refresh (audit 19, M-06).
    The cache is keyed by (directory, height, head block_id): the head changes
    once per block, so repeated panel requests are free, and a reorg changes
    block_id and the cache rebuilds itself.
    """
    blocks = chain.list_blocks(element_dir)
    tip = blocks[-1]["seq"] if blocks else 0
    head = blocks[-1]["block_id"] if blocks else ""
    key = os.path.abspath(str(element_dir))
    cached = _scan_cache.get(key)
    if cached and cached[0] == tip and cached[1] == head:
        return cached

    addr_map, values, entries = {}, {}, []
    warnings: list[dict] = []
    for b in blocks:
        try:
            txs = chain.read_block_txs(b["path"])
        except Exception as e:  # noqa: BLE001
            warnings.append(block_warning(b, e))
            continue
        for tx in txs:
            tid = tx.get("txid") or chain.txid_of(tx)
            for vout, o in enumerate(tx.get("outputs", [])):
                try:
                    owners = chain.output_owners(o)
                    values[(tid, vout)] = int(o["value"])
                except (KeyError, TypeError, ValueError) as e:
                    warnings.append({"what": "output", "seq": b["seq"],
                                     "txid": tid, "vout": vout,
                                     "error": f"{type(e).__name__}: {e}"})
                    continue
                addr_map[(tid, vout)] = owners
            entries.append((b["seq"], tx, tid))
    cached = (tip, head, addr_map, values, entries, warnings)
    _scan_cache[key] = cached
    if len(_scan_cache) > 16:
        # Directories of temporary chains (tests, reorg) must not pile up.
        for k in list(_scan_cache):
            if len(_scan_cache) <= 8:
                break
            if k != key:
                _scan_cache.pop(k, None)
    return cached


def _address_map(element_dir: str) -> dict:
    """(txid, vout) -> address over all blocks (to see whose inputs these are)."""
    return dict(_scan(element_dir)[2])


def scan_warnings(element_dir: str) -> list[dict]:
    """Blocks/outputs the last scan had to skip, for the JSON view."""
    return list(_scan(element_dir)[5])


def _transactions(element_dir: str, addresses: set[str]) -> list[dict]:
    tip, _head, addr_map, values, entries, _warnings = _scan(element_dir)
    rows = []
    for seq, tx, tid in entries:
        received = sum(
            o["value"] for o in tx.get("outputs", [])
            if chain.output_owners(o) & addresses)
        sent = 0
        for i in tx.get("inputs", []):
            if i.get("coinbase"):
                continue
            if (addr_map.get((i["txid"], int(i["vout"]))) or set()) & addresses:
                sent += values.get((i["txid"], int(i["vout"])), 0)
        fee = 0
        if tx.get("type") != "coinbase":
            total_in = sum(values.get((i["txid"], int(i["vout"])), 0)
                           for i in tx.get("inputs", []) if not i.get("coinbase"))
            total_out = sum(o["value"] for o in tx.get("outputs", []))
            fee = int(total_in - total_out)
        if received or sent:
            rows.append({
                "block": seq, "type": tx.get("type"), "txid": tid,
                "received": received, "sent": sent, "fee": fee,
                "confirmations": max(0, tip - seq + 1),
            })
    rows.sort(key=lambda r: (r["block"], r["type"]))
    return rows


def _output_value(element_dir: str, txid: str, vout: int) -> int:
    return int(_scan(element_dir)[3].get((txid, int(vout)), 0))


def _prompt(label: str) -> str:
    import getpass
    return getpass.getpass(label)


def show(wallet, element_dir: str, confirmations: int,
         element_name: str = "") -> int:
    chain_name = element_name or os.path.basename(os.path.abspath(element_dir))
    chain_identity = chain.chain_id(element_dir)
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

    bal = chain.balances(element_dir, addrs, confirmations)
    print("\nBalances:")
    if not bal:
        print("  (empty)")
    for a, b in bal.items():
        print(f"  {a[:16]}...  available {b['available']:>10.2f}  "
              f"pending {b['pending']:>8.2f}  total {b['total']:>10.2f}")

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


def backup_db(db_path: str, dest: str) -> str:
    """Copy of the wallet database (sqlite backup API) - insurance for the only
    copy of the keys."""
    dest = os.path.abspath(dest)
    if os.path.exists(dest):
        raise FileExistsError(dest)
    parent = os.path.dirname(dest)
    if parent:
        os.makedirs(parent, exist_ok=True)
    src = sqlite3.connect(db_path)
    try:
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    try:
        os.chmod(dest, 0o600)
    except OSError:
        pass
    return dest


def sign_text(wallet, address: str, text: str) -> str:
    return wallet.sign(address, text.encode("utf-8")).hex()


def verify_text(wallet, address: str, text: str, signature: str) -> bool:
    return crypto.verify(wallet.public_for(address), text.encode("utf-8"),
                         bytes.fromhex(signature))


def _totals(element_dir: str, addresses: set[str], confirmations: int) -> dict:
    totals = {"available": 0, "pending": 0, "total": 0}
    for b in chain.balances(element_dir, addresses, confirmations).values():
        for k in totals:
            totals[k] += int(b.get(k) or 0)
    return totals


def show_info(wallet, element: str, element_dir: str, confirmations: int) -> int:
    totals = _totals(element_dir, wallet.addresses(), confirmations)
    print(f"Wallet '{wallet.name}'")
    print(f"  chain    : {element} (results/{element})")
    print(f"  height   : {max(0, chain.next_seq(element_dir) - 1)}")
    print(f"  addresses: {len(wallet.keys())}")
    print(f"  available: {money.fmt(totals['available'])} {money.TICKER}"
          f"  pending: {money.fmt(totals['pending'])}"
          f"  total: {money.fmt(totals['total'])}")
    return 0


def show_balance(wallet, element_dir: str, confirmations: int) -> int:
    totals = _totals(element_dir, wallet.addresses(), confirmations)
    print(f"available={money.fmt(totals['available'])} "
          f"pending={money.fmt(totals['pending'])} "
          f"total={money.fmt(totals['total'])} {money.TICKER}")
    return 0


def show_unspent(wallet, element_dir: str, confirmations: int) -> int:
    """Wallet outputs: how many confirmations and whether they are spendable now."""
    next_height = chain.next_seq(element_dir)
    rows = []
    for (txid, vout), info in sorted(chain.utxo_set(element_dir).items()):
        if info["address"] not in wallet.addresses():
            continue
        need = chain.COINBASE_MATURITY if info.get("coinbase") else max(0, confirmations)
        ready = info["height"] + need <= next_height
        rows.append(f"  {txid[:16]}...:{vout:<3} {money.fmt(info['value']):>14}  "
                    f"conf {max(0, next_height - 1 - info['height']):>3}  "
                    f"{info['address'][:16]}...  "
                    + ("spendable" if ready else "waiting for confirmations")
                    + ("  coinbase" if info.get("coinbase") else ""))
    if not rows:
        print("  (no unspent outputs)")
    for r in rows:
        print(r)
    return 0


def send_coins(wallet, element_dir: str, to: str, amount: int, fee: int,
               masters: list[str], confirmations: int,
               to_policy: dict | None = None,
               secrets: dict | None = None,
               include: list[tuple[str, int]] | None = None) -> int:
    """
    CLI transfer: assemble, sign and submit to masters.

    This function used to be called but was never written - CLI `--send-to`
    failed with NameError. Amounts arrive already in base units (parsed by
    `money.parse` in main()).
    """
    problems = chain.policy_problems(to_policy) if to_policy else []
    if problems:
        print("FAIL output policy: " + "; ".join(problems), file=sys.stderr)
        return 1
    tx = chain.build_wallet_transfer(
        wallet, element_dir, to or "", amount, fee=fee,
        confirmations=confirmations, to_policy=to_policy, secrets=secrets,
        include=include)
    if tx is None:
        print("FAIL not enough confirmed funds", file=sys.stderr)
        return 1

    accepted, errors = 0, []
    for url in masters:
        url = str(url).rstrip("/")
        try:
            r = requests.post(url + "/tx/submit", json={"tx": tx}, timeout=30)
            body = r.json()
        except Exception as e:  # noqa: BLE001
            errors.append(f"{url}: {e}")
            continue
        if body.get("status") == "accepted":
            accepted += 1
        else:
            errors.append(f"{url}: {body.get('reason') or body.get('status')}")

    target = (chain.policy_label(to_policy) if to_policy else f"{to[:16]}...")
    print(f"Transfer {money.fmt(amount, ticker=True)} to {target}, "
          f"fee {money.fmt(fee)} {money.TICKER}")
    print(f"  txid: {tx.get('txid')}")
    print(f"  accepted by masters: {accepted}/{len(masters)}")
    for e in errors:
        print(f"  FAIL {e}")
    return 0 if accepted else 1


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
    bal = chain.balances(element_dir, {address}, confirmations).get(address)
    if bal:
        print(f"  available {money.fmt(bal['available'])}, "
              f"pending {money.fmt(bal['pending'])}, "
              f"total {money.fmt(bal['total'])} {money.TICKER}")
    else:
        print("  balance: empty")
    return 0


def main():
    ap = argparse.ArgumentParser(
        description="Wallet: create, balances, transfers, password change")
    ap.add_argument("--db", default=DEFAULT_DB,
                    help=f"wallet database (default {DEFAULT_DB})")
    ap.add_argument("--list", action="store_true", help="list wallets (names)")
    ap.add_argument("--create", metavar="NAME", default=None,
                    help="create a wallet with this name (password from --password or a prompt)")
    ap.add_argument("--wallet", "--name", dest="wallet", default=None,
                    help="wallet name for balance operations")
    ap.add_argument("--password", default=None,
                    help="wallet password (otherwise a prompt); visible in ps - "
                         "prefer --password-env")
    ap.add_argument("--change-to", default=None,
                    help="new password for this wallet")
    ap.add_argument("--element", "--system", dest="element", default=None,
                    help="element/system: chain results/<element> "
                         "(default: system.name from config.json)")
    ap.add_argument("--confirmations", type=int, default=None,
                    help="confirmations before a balance is available (default from config.json)")
    ap.add_argument("--set-confirmations", type=int, default=None,
                    help="save the confirmation count to config.json "
                         "(masters apply it on their next start)")
    ap.add_argument("--send-to", default=None, help="recipient address")
    ap.add_argument("--multisig", metavar="M:KEY1,KEY2,...", default=None,
                    help="recipient is an m-of-n multisig of public keys (hex)")
    ap.add_argument("--lock-until", type=int, default=None, metavar="HEIGHT",
                    help="the recipient can spend only from this height")
    ap.add_argument("--policy-json", default=None, metavar="JSON",
                    help="full recipient policy (p2pkh/m_of_n/timelock/"
                         "hashlock/or)")
    ap.add_argument("--preimage", default=None, metavar="HEX",
                    help="secret for spending a hashlock output (32 bytes hex)")
    ap.add_argument("--spend", action="append", default=None,
                    metavar="TXID:VOUT",
                    help="mandatory UTXO to spend (HTLC claim)")
    ap.add_argument("--amount", default=None,
                    help=f"transfer amount in {money.TICKER} (for example 12.5)")
    ap.add_argument("--fee", default=None,
                    help=f"fee in {money.TICKER} (default "
                         f"{money.fmt(chain.DEFAULT_FEE)})")
    ap.add_argument("--master", action="append", default=None,
                    help="master URL for tx submission (several allowed)")
    ap.add_argument("--new-address", action="store_true",
                    help="add a new address (key) to the wallet")
    ap.add_argument("--rename", metavar="NEW", default=None,
                    help="rename the wallet (keys and password unchanged)")
    ap.add_argument("--info", action="store_true",
                    help="summary: name, chain, height, addresses, balance")
    ap.add_argument("--balance", action="store_true",
                    help="balance numbers only (available=/pending=/total=)")
    ap.add_argument("--unspent", action="store_true",
                    help="wallet unspent outputs (listunspent)")
    ap.add_argument("--tx", metavar="TXID", default=None,
                    help="transaction details from blocks")
    ap.add_argument("--address", metavar="ADDR", default=None,
                    help="address information (or the address to sign with)")
    ap.add_argument("--backup", metavar="PATH", default=None,
                    help="copy of the wallet database (no password needed)")
    ap.add_argument("--sign-message", metavar="TEXT", default=None,
                    help="sign text with the key of the address (--address or the latest)")
    ap.add_argument("--verify-message", metavar="TEXT", default=None,
                    help="verify a signature for an address of this wallet")
    ap.add_argument("--signature", default=None,
                    help="signature in hex for --verify-message")
    args = ap.parse_args()

    if args.set_confirmations is not None:
        value = int(args.set_confirmations)
        if value < 0:
            print("FAIL --set-confirmations cannot be negative", file=sys.stderr)
            sys.exit(2)
        _save_confirmations(value)
        print(f"OK coinbase_confirmations = {value} "
              f"(applies to the next master start)")
        return

    conn = wallet_store.open_db(args.db)

    if args.list:
        rows = wallet_store.list_wallets(conn)
        if not rows:
            print("no wallets - create one: python3 src/wallet/wallet.py --create NAME")
            return
        for w in rows:
            print(f"  {w['name']:<24} addresses {w['keys']:>3}   created {w['created_at']}")
        return

    if args.create:
        password = args.password or _prompt("New password: ")
        if not args.password:
            if _prompt("Repeat password: ") != password:
                print("FAIL passwords do not match", file=sys.stderr)
                sys.exit(2)
        try:
            made = wallet_store.create_wallet(conn, args.create, password)
        except wallet_store.WalletError as e:
            print(f"FAIL {e}", file=sys.stderr)
            sys.exit(2)
        print(f"OK wallet '{made.name}' created, address {made.latest_key()['address']}")
        return

    if args.backup:
        try:
            dest = backup_db(args.db, args.backup)
        except FileExistsError:
            print(f"FAIL file already exists: {args.backup}", file=sys.stderr)
            sys.exit(2)
        print(f"OK wallet database copy: {dest}")
        return

    if not args.wallet:
        print("FAIL wallet name required: --wallet NAME "
              "(list - --list, create - --create NAME)", file=sys.stderr)
        sys.exit(2)

    password = args.password or _prompt(f"Wallet '{args.wallet}' password: ")
    try:
        wallet = wallet_store.open_wallet(conn, args.wallet, password)
    except wallet_store.WalletError as e:
        print(f"FAIL {e}", file=sys.stderr)
        sys.exit(1)

    if args.rename:
        try:
            renamed = wallet_store.rename_wallet(conn, wallet.name, args.rename)
        except wallet_store.WalletError as e:
            print(f"FAIL {e}", file=sys.stderr)
            sys.exit(2)
        print(f"OK wallet '{wallet.name}' renamed to '{renamed['name']}'")
        return

    if args.new_address:
        key = wallet.add_key()
        print(f"OK new address: {key['address']} (key #{key['id']})")
        return

    if args.sign_message is not None:
        addr = args.address or (wallet.latest_key() or {}).get("address")
        if not addr:
            print("FAIL the wallet has no addresses", file=sys.stderr)
            sys.exit(2)
        print(f"address: {addr}")
        print(f"signature: {sign_text(wallet, addr, args.sign_message)}")
        return

    if args.verify_message is not None:
        if not args.signature:
            print("FAIL --signature HEX is required", file=sys.stderr)
            sys.exit(2)
        addr = args.address or (wallet.latest_key() or {}).get("address")
        ok = verify_text(wallet, addr, args.verify_message, args.signature)
        print("OK signature is valid" if ok else "FAIL signature does not match")
        sys.exit(0 if ok else 1)

    if args.change_to:
        wallet.change_password(password, args.change_to)
        print(f"OK password of wallet '{wallet.name}' changed")
        return

    if args.confirmations is not None:
        confirmations = args.confirmations
    else:
        try:
            with open(os.path.join(PROJECT_ROOT, "src", "config.json"), encoding="utf-8") as f:
                confirmations = int(json.load(f).get("coinbase_confirmations", {}).get("value", 1))
        except Exception:  # noqa: BLE001
            confirmations = 1

    element = args.element or _element()
    element_dir = os.path.join(PROJECT_ROOT, "results", element)

    if args.info:
        sys.exit(show_info(wallet, element, element_dir, confirmations))

    if args.balance:
        sys.exit(show_balance(wallet, element_dir, confirmations))

    if args.unspent:
        sys.exit(show_unspent(wallet, element_dir, confirmations))

    if args.tx:
        sys.exit(show_tx(element_dir, wallet, args.tx))

    if args.address:
        sys.exit(show_address(wallet, element_dir, args.address, confirmations))

    if args.send_to:
        try:
            amount_units = money.parse(args.amount, "--amount")
            fee_units = (money.parse(args.fee, "--fee") if args.fee is not None
                         else chain.DEFAULT_FEE)
        except ValueError as e:
            print(f"FAIL {e}", file=sys.stderr)
            sys.exit(2)
        if amount_units <= 0:
            print(f"FAIL a positive amount is required: --amount (in {money.TICKER})",
                  file=sys.stderr)
            sys.exit(2)
        if fee_units < 0:
            print("FAIL fee cannot be negative", file=sys.stderr)
            sys.exit(2)
        if not chain.is_address(str(args.send_to)):
            print("FAIL recipient address must be dft1... (bech32 with a checksum)",
                  file=sys.stderr)
            sys.exit(2)
        masters = [m.rstrip("/") for m in (args.master or
                   [os.environ.get("MASTER_URL", "http://127.0.0.1:8000")]) if m]
        secrets = None
        if args.preimage:
            try:
                pre = args.preimage.strip().lower()
                raw = bytes.fromhex(pre)
            except ValueError:
                print("FAIL --preimage must be 32 bytes of hex", file=sys.stderr)
                sys.exit(2)
            if len(raw) != 32:
                print("FAIL --preimage must be 32 bytes of hex", file=sys.stderr)
                sys.exit(2)
            secrets = {chain.htlc_hash(raw): pre}

        policy = None
        if args.policy_json:
            try:
                policy = json.loads(args.policy_json)
            except ValueError as e:
                print(f"FAIL --policy-json: {e}", file=sys.stderr)
                sys.exit(2)
        elif args.multisig:
            try:
                m_text, keys_text = args.multisig.split(":", 1)
                policy = {"type": "m_of_n", "m": int(m_text),
                          "keys": [k.strip().lower()
                                   for k in keys_text.split(",") if k.strip()]}
            except ValueError:
                print("FAIL --multisig expects M:KEY1,KEY2,...", file=sys.stderr)
                sys.exit(2)
        elif args.send_to:
            policy = {"type": "p2pkh", "address": args.send_to}
        if args.lock_until is not None:
            if policy is None:
                print("FAIL --lock-until needs a recipient (--send-to or --multisig)",
                      file=sys.stderr)
                sys.exit(2)
            policy = {"type": "timelock", "not_before": int(args.lock_until),
                      "inner": policy}
        if policy is None:
            print("FAIL --send-to or --multisig is required", file=sys.stderr)
            sys.exit(2)
        include = None
        if args.spend:
            include = []
            for item in args.spend:
                try:
                    txid, vout = item.split(":", 1)
                    include.append((txid.strip().lower(), int(vout)))
                except ValueError:
                    print("FAIL --spend expects TXID:VOUT", file=sys.stderr)
                    sys.exit(2)
        sys.exit(send_coins(wallet, element_dir, args.send_to or "", amount_units,
                            fee_units, masters, confirmations,
                            to_policy=policy, secrets=secrets,
                            include=include))

    sys.exit(show(wallet, element_dir, confirmations, element))


if __name__ == "__main__":
    main()
