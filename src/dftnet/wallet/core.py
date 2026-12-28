#!/usr/bin/env python3
"""
wallet.py - a wallet by password.

Asks for a password and opens the wallet file (<root>/wallets/<name>.wallet.json)
of the master and/or the workers and shows:

  * the element (system) - a separate chain, directory results/<element>;
  * addresses and balances (available / pending);
  * transactions for these addresses (in/out, fee, confirmations).

A wallet has no role: master and worker are processes that use it. The
password is the wallet, all its addresses give one balance and one history.

Example:
    python3 src/wallet/wallet.py
    WALLET_PASSWORD=root python3 src/wallet/wallet.py --info
"""

import argparse
import contextlib
import json
import os
import sys

from .. import chain
from ..chain import finality
from ..core import durable, money
from ..core.paths import project_root
from ..protocol import crypto
from . import file as wallet_file
from . import settings as wallet_settings
from . import store as wallet_store
from . import transport as wallet_transport
from .scan import _scan  # noqa: F401 - the CLI/test surface keeps wallet._scan
from .views import (  # noqa: F401 - re-exported for the CLI dispatcher and tests
    show,
    show_address,
    show_balance,
    show_info,
    show_tx,
    show_unspent,
)

# Project root is found by a marker file, so the repo layout and the
# flat test sandbox both work (see dftnet/core/paths.py).
_HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = project_root(_HERE)
DEFAULT_DB = os.path.join(wallet_settings.results_root(), "keys.db")


def _save_confirmations(value: int) -> None:
    """Write confirmations to src/wallet.json, keeping the file owner."""
    path = wallet_settings.wallet_config_path() or os.path.join(
        wallet_settings.PROJECT_ROOT, "src", wallet_settings.WALLET_CONFIG_NAME)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    raw["confirmations"] = int(value)
    st = os.stat(path) if os.path.exists(path) else None
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)
        f.write("\n")
    if st is not None:
        try:
            os.chown(tmp, st.st_uid, st.st_gid)
        except OSError:
            pass
    durable.atomic_replace(tmp, path)


def _element() -> str:
    """
    Name of the current system (element) from config.json.

    It used to read the `element` key; the system is now described in
    `system.name` (composition lives there too). The old format is supported as
    a fallback - otherwise the wallet would silently look into results/Cu while
    the system is Al2O3.
    """
    preferred = wallet_settings.element()
    if preferred:
        return preferred
    try:
        from ..core import local_config as local_cfg_mod  # noqa: F401
    except Exception:  # noqa: BLE001 - relative import outside the package
        local_cfg_mod = None
    try:
        if local_cfg_mod is not None:
            base_path = os.path.join(PROJECT_ROOT, "src", "config.json")
            raw = local_cfg_mod.load_config_doc(
                base_path, local_cfg_mod.config_overlay_path(
                    local_cfg_mod.default_results_root(PROJECT_ROOT)))
        else:
            with open(os.path.join(PROJECT_ROOT, "src", "config.json"),
                      encoding="utf-8") as f:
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


def _prompt(label: str) -> str:
    import getpass
    return getpass.getpass(label)


def _stdin_password(args) -> str | None:
    """A password for scripts: --password-stdin, then WALLET_PASSWORD."""
    if args.password_stdin:
        return sys.stdin.readline().rstrip("\n")
    env = os.environ.get("WALLET_PASSWORD")
    return env if env else None


def _refuse_password_flag(args) -> None:
    """No password on the command line: it lands in ps and the shell history."""
    if args.password:
        sys.stderr.write("FAIL --password is not accepted: it is visible in ps "
                         "and in the shell history. Use --password-stdin, "
                         "WALLET_PASSWORD or the prompt.\n")
        sys.exit(2)


def _new_password(args, label: str = "New password: ") -> str:
    """A password being SET: stdin/env or two prompts (no echo)."""
    given = _stdin_password(args)
    if given is not None:
        return given
    first = _prompt(label)
    if _prompt("Repeat password: ") != first:
        sys.stderr.write("FAIL passwords do not match\n")
        sys.exit(2)
    return first


def backup_db(db_path: str, dest: str) -> str:
    """Copy of the wallet files - insurance for the only copy of the keys.

    The wallet is a directory of encrypted files now; the copy keeps the same
    names and permissions, so it opens with the same passwords.
    """
    import shutil
    store = wallet_store.open_db(db_path)
    src = wallet_file.wallets_dir(store.root)
    dest = os.path.abspath(dest)
    if os.path.exists(dest):
        raise FileExistsError(dest)
    if not os.path.isdir(src):
        raise FileNotFoundError(src)
    shutil.copytree(src, dest)
    for name in os.listdir(dest):
        with contextlib.suppress(OSError):
            os.chmod(os.path.join(dest, name), 0o600)
    return dest


def sign_text(wallet, address: str, text: str) -> str:
    return wallet.sign(address, text.encode("utf-8")).hex()


def verify_text(wallet, address: str, text: str, signature: str) -> bool:
    return crypto.verify(wallet.public_for(address), text.encode("utf-8"),
                         bytes.fromhex(signature))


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
    finality_policy = wallet_settings.dft_finality()
    max_utxo_height = None
    fin_info = None
    if finality_policy != "off":
        fin_info = finality.finality_info(element_dir, element_dir,
                                          policy=finality_policy)
        if finality_policy == "block":
            max_utxo_height = int(fin_info["final_height"])
    tx = chain.build_wallet_transfer(
        wallet, element_dir, to or "", amount, fee=fee,
        confirmations=confirmations, to_policy=to_policy, secrets=secrets,
        include=include, max_utxo_height=max_utxo_height)
    if tx is None:
        print("FAIL not enough confirmed funds" +
              (" (or awaiting local CP2K verification)"
               if finality_policy == "block" else ""), file=sys.stderr)
        return 1
    if fin_info is not None and fin_info.get("unverified_ahead"):
        sys.stderr.write(
            f"WARN local DFT finality: head {fin_info.get('head')} above "
            f"verified height {fin_info.get('final_height')} "
            f"({fin_info.get('unverified_ahead')} block(s) awaiting CP2K); "
            f"policy {finality_policy}\n")

    accepted, errors = 0, []
    for url in masters:
        url = str(url).rstrip("/")
        try:
            r = wallet_transport.post(url + "/tx/submit", json={"tx": tx},
                                      timeout=30,
                                      root=os.path.dirname(element_dir))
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
    for err in errors:
        print(f"  FAIL {err}")
    return 0 if accepted else 1


def main():
    ap = argparse.ArgumentParser(
        description="Wallet: create, balances, transfers, password change")
    ap.add_argument("--db", default=DEFAULT_DB,
                    help=f"wallet database (default {DEFAULT_DB})")
    ap.add_argument("--list", action="store_true", help="list wallets (names)")
    ap.add_argument("--create", metavar="NAME", default=None,
                    help="create a wallet with this name (the password is asked twice)")
    ap.add_argument("--wallet", "--name", dest="wallet", default=None,
                    help="wallet name for balance operations")
    ap.add_argument("--password-stdin", action="store_true",
                    help="read the password from stdin (for scripts; no echo, "
                         "not in ps)")
    ap.add_argument("--password", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--change-password", action="store_true",
                    help="change the wallet password (asks for the new one twice)")
    ap.add_argument("--change-to", default=None, help=argparse.SUPPRESS)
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
                    help="copy of the wallet store (no password needed)")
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
        print(f"OK confirmations = {value} (src/wallet.json)")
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
        _refuse_password_flag(args)
        password = args.password or _new_password(args)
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

    _refuse_password_flag(args)
    password = (args.password or _stdin_password(args)
                or _prompt(f"Wallet '{args.wallet}' password: "))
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

    if args.change_password or args.change_to:
        new_password = args.change_to or _new_password(args)
        try:
            wallet.change_password(password, new_password)
        except wallet_store.WalletError as e:
            sys.stderr.write(f"FAIL {e}\n")
            sys.exit(2)
        print(f"OK password of wallet '{wallet.name}' changed")
        return

    confirmations = (args.confirmations if args.confirmations is not None
                     else wallet_settings.confirmations())

    element = args.element or _element()
    element_dir = os.path.join(wallet_settings.results_root(), element)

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
        masters = [m.rstrip("/") for m in (
            args.master or wallet_settings.masters()
            or [os.environ.get("MASTER_URL", "http://127.0.0.1:8000")]) if m]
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
        if policy is not None and hasattr(wallet, "attach_policy_pq"):
            def _attach(p):
                """Add the policy PQ key to every m-of-n inside the policy."""
                if not isinstance(p, dict):
                    return p
                if p.get("type") == "m_of_n":
                    return wallet.attach_policy_pq(p)
                if p.get("type") in ("timelock", "hashlock"):
                    return dict(p, inner=_attach(p.get("inner")))
                if p.get("type") == "or":
                    return dict(p, branches=[_attach(b) for b in
                                             p.get("branches") or []])
                return p
            policy = _attach(policy)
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
