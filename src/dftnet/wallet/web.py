#!/usr/bin/env python3
"""
webwallet.py - JSON wrapper over the wallet for the web panel.

Repeats the logic of wallet.py (find_by_password -> addresses -> balances ->
transactions with confirmations) but returns JSON so the page can draw tables
itself.

Examples:
    python3 src/wallet/webwallet.py info --password master --results-root results
    python3 src/wallet/webwallet.py info --password-env WEBUI_WALLET_PASSWORD
    python3 src/wallet/webwallet.py send --password master --to <addr> --amount 5 \
            --master http://127.0.0.1:8000
"""

import argparse
import json
import os
import re
import sys

import requests

from .. import chain
from ..core import money
from ..core.paths import project_root
from . import store as wallet_store
from .core import _element
from .scan import _transactions, block_warning, scan_warnings

# Project root is found by a marker file, so the repo layout and the
# flat test sandbox both work (see dftnet/core/paths.py).
_HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = project_root(_HERE)
DEFAULT_ROOT = os.path.join(PROJECT_ROOT, "results")


def _root(path: str) -> str:
    return os.path.abspath(path or DEFAULT_ROOT)


def _confirmations(root: str) -> int:
    try:
        with open(os.path.join(PROJECT_ROOT, "src", "config.json"), encoding="utf-8") as f:
            raw = json.load(f)
        entry = raw.get("coinbase_confirmations")
        if isinstance(entry, dict):
            return int(entry.get("value", 1))
        return int(entry or 1)
    except Exception:  # noqa: BLE001
        return 1


def _password(args) -> str:
    if args.password:
        return args.password
    env_name = args.password_env or "WEBUI_WALLET_PASSWORD"
    return os.environ.get(env_name, "")


def _master_chain(url: str) -> dict | None:
    """Element and chain identity of the master, or None if it did not answer."""
    try:
        r = requests.get(url + "/chain/height", timeout=3)
        if r.status_code != 200:
            return None
        data = r.json() or {}
        return {"element": data.get("element"),
                "chain_id": data.get("chain_id")}
    except Exception:  # noqa: BLE001
        return None


def _mempool(masters: list[str] | None, element: str | None = None,
             chain_id: str | None = None) -> dict:
    """
    Merged mempool of masters of ONE chain: txid -> tx.

    One address lives in every chain (Cu, Fe, Al2O3), so without the element
    filter unconfirmed transfers from the iron chain would land in the copper
    wallet - as if copper could be spent as iron. Since v18 the element name is
    not enough: two chains of Cu have their own genesis and their own UTXO, so a
    master of another chain_id is skipped as well (audit 6e0b05f, M-01).
    """
    out = {}
    for url in masters or []:
        url = str(url).rstrip("/")
        if not url:
            continue
        if element is not None or chain_id is not None:
            remote = _master_chain(url) or {}
            if element is not None and remote.get("element") not in (None, element):
                continue
            remote_id = remote.get("chain_id")
            if chain_id is not None and remote_id and remote_id != chain_id:
                continue
        try:
            # full=1: the client is local (the panel on the same node), and
            # the master serves bodies only to a loopback client (audit 19,
            # M-06).
            r = requests.get(url + "/tx/mempool?full=1", timeout=5)
            if r.status_code != 200:
                continue
            for tx in (r.json().get("txs") or []):
                tid = tx.get("txid") or chain.txid_of(tx)
                out[tid] = tx
        except Exception:  # noqa: BLE001
            continue
    return out


def _mempool_rows(txs: dict, index: dict, addresses: set[str]) -> list[dict]:
    """Unconfirmed transactions touching wallet addresses."""
    rows = []
    for tid, tx in txs.items():
        received = sum(int(o.get("value") or 0)
                       for o in tx.get("outputs", [])
                       if chain.output_owners(o) & addresses)
        sent = 0.0
        total_in = 0.0
        for i in tx.get("inputs", []):
            if i.get("coinbase"):
                continue
            key = (i.get("txid"), int(i.get("vout", -1)))
            addr, value = index.get(key, (None, None))
            if value:
                total_in += value
            if addr in addresses and value:
                sent += value
        if not received and not sent:
            continue
        total_out = sum(int(o.get("value") or 0) for o in tx.get("outputs", []))
        rows.append({
            "block": None, "type": tx.get("type"), "txid": tid,
            "received": int(received), "sent": int(sent),
            "fee": int(max(0, total_in - total_out)),
            "confirmations": 0, "mempool": True,
        })
    rows.sort(key=lambda r: r["txid"])
    return rows


def _masters_info(masters: list[str] | None,
                  element: str | None = None) -> list[dict]:
    """Live masters of the selected chain (masters of other elements ignored)."""
    out = []
    for url in masters or []:
        url = str(url).rstrip("/")
        if not url:
            continue
        try:
            r = requests.get(url + "/chain/height", timeout=3)
            h = r.json() if r.status_code == 200 else None
            if element is not None and h and h.get("element") not in (None, element):
                continue
            out.append({"url": url, "ok": bool(h),
                        "height": (h or {}).get("height")})
        except Exception:  # noqa: BLE001
            out.append({"url": url, "ok": False, "height": None})
    return out


ELEMENT_RE = re.compile(r"^[A-Za-z0-9_.+-]{1,64}$")
# What distinguishes a chain directory from a service one (worker_logs etc.):
CHAIN_MARKERS = ("blocks", "blobs", "frames", "checkup", "mempool.json")


def _chain_dir(root: str, element: str | None) -> tuple[str, str]:
    """
    Chain directory of the selected element: results/<element>.

    One element (system) is one chain with its own genesis, UTXO and height.
    Empty - take the system from config.json (system.name).
    """
    name = str(element or _element()).strip()
    if not ELEMENT_RE.match(name) or name in (".", ".."):
        raise ValueError(f"invalid element name: {name!r}")
    return name, os.path.join(_root(root), name)


def list_chains(root: str) -> dict:
    """Available chains (elements) in the results directory and their height."""
    root = _root(root)
    current = _element()
    out = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        names = []
    for name in names:
        d = os.path.join(root, name)
        if name.startswith(".") or not os.path.isdir(d):
            continue
        if not any(os.path.exists(os.path.join(d, m)) for m in CHAIN_MARKERS):
            continue
        try:
            height = max(0, chain.next_seq(d) - 1)
        except Exception:  # noqa: BLE001
            height = 0
        out.append({"name": name, "height": height, "current": name == current})
    out.sort(key=lambda c: (not c["current"], c["name"]))
    return {"ok": True, "root": root, "element": current, "chains": out}


def list_wallets(root: str) -> dict:
    """Wallet names for the panel (no secrets: a name is not a secret)."""
    root = _root(root)
    db_path = os.path.join(root, "keys.db")
    if not os.path.exists(db_path):
        return {"ok": True, "root": root, "wallets": []}
    conn = wallet_store.open_db(db_path)
    return {"ok": True, "root": root, "wallets": wallet_store.list_wallets(conn)}


def create_wallet(root: str, name: str, password: str) -> dict:
    """Explicit wallet creation from the panel. There is no auto-creation."""
    root = _root(root)
    conn = wallet_store.open_db(os.path.join(root, "keys.db"))
    try:
        wallet = wallet_store.create_wallet(conn, name, password)
    except wallet_store.WalletError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "name": wallet.name,
            "address": wallet.latest_key()["address"],
            "wallets": wallet_store.list_wallets(conn)}


def collect(root: str, name: str, password: str, confirmations: int,
            masters: list[str] | None = None,
            element: str | None = None) -> dict:
    """
    Wallet by name and password in the selected chain.

    A wallet is a self-contained entity: it has no role. The name is the
    identifier (several wallets may share one password), the password is the
    key.
    """
    root = _root(root)
    db_path = os.path.join(root, "keys.db")
    if not os.path.exists(db_path):
        return {"ok": False, "error": f"no wallet database: {db_path}",
                "root": root, "wallet": None}

    try:
        element, element_dir = _chain_dir(root, element)
    except ValueError as e:
        return {"ok": False, "error": str(e), "root": root, "wallet": None}

    conn = wallet_store.open_db(db_path)
    tip = (chain.next_seq(element_dir) - 1) if os.path.isdir(element_dir) else 0
    tip = max(0, tip)

    try:
        wallet = wallet_store.open_wallet(conn, name, password)
    except wallet_store.WalletError as e:
        return {"ok": False, "root": root, "element": element, "height": tip,
                "error": str(e), "wallet": None,
                "chains": list_chains(root)["chains"]}

    keys = wallet.keys()
    addresses = wallet.addresses()

    balances, txs = {}, []
    warnings: list[dict] = []
    mempool = _mempool(masters, element, chain.chain_id(element_dir))
    if mempool:
        index, index_warnings = _outputs_index(element_dir)
        warnings.extend(index_warnings)
    else:
        index = {}
    if addresses and os.path.isdir(element_dir):
        try:
            balances = chain.balances(element_dir, addresses, confirmations)
        except Exception as e:  # noqa: BLE001
            balances = {}
            warnings.append({"what": "balances",
                             "error": f"{type(e).__name__}: {e}"})
        try:
            txs = _transactions(element_dir, addresses)
            warnings.extend(scan_warnings(element_dir))
        except Exception as e:  # noqa: BLE001
            txs = []
            warnings.append({"what": "transactions",
                             "error": f"{type(e).__name__}: {e}"})
        # unconfirmed on top
        txs = _mempool_rows(mempool, index, addresses) + txs

    totals = {"available": 0.0, "pending": 0.0, "total": 0.0}
    for b in balances.values():
        for key in totals:
            totals[key] += int(b.get(key) or 0)

    # The mempool locks spent outputs and adds future inflows.
    locked = sum(t["sent"] for t in txs if t.get("mempool"))
    incoming = sum(t["received"] for t in txs if t.get("mempool"))
    if locked or incoming:
        totals["available"] = max(0.0, totals["available"] - locked)
        totals["pending"] += incoming
        totals["total"] = totals["available"] + totals["pending"]

    return {"ok": True, "root": root, "element": element, "height": tip,
            "wallet": {
                "name": wallet.name,
                "addresses": [{"address": k["address"],
                               "created_at": k["created_at"]} for k in keys],
                "balances": balances,
                "totals": {k: int(v) for k, v in totals.items()},
                "transactions": txs,
            },
            "chains": list_chains(root)["chains"],
            "masters": _masters_info(masters, element),
            "mempool_count": len(mempool),
            "warnings": _unique_warnings(warnings)}


def _unique_warnings(warnings: list[dict]) -> list[dict]:
    """Report one unreadable block once: two passes may both see it."""
    seen, out = set(), []
    for w in warnings:
        key = (w.get("what"), w.get("seq"), w.get("txid"), w.get("vout"),
               w.get("error"))
        if key in seen:
            continue
        seen.add(key)
        out.append(w)
    return out


def _outputs_index(element_dir: str) -> tuple[dict, list[dict]]:
    """(txid, vout) -> (address, value) over all blocks, plus skipped blocks."""
    index: dict = {}
    warnings: list[dict] = []
    for b in chain.list_blocks(element_dir):
        try:
            txs = chain.read_block_txs(b["path"])
        except Exception as e:  # noqa: BLE001
            warnings.append(block_warning(b, e))
            continue
        for tx in txs:
            tid = tx.get("txid") or chain.txid_of(tx)
            for n, out in enumerate(tx.get("outputs", [])):
                owners = sorted(chain.output_owners(out))
                index[(tid, n)] = (owners, int(out.get("value") or 0))
    return index, warnings


def _tx_payload(tx: dict, index: dict, block: int | None,
                confirmations: int) -> dict:
    inputs, total_in = [], 0.0
    for i in tx.get("inputs", []):
        if i.get("coinbase"):
            inputs.append({"coinbase": True, "address": None,
                           "value": None, "txid": None, "vout": None})
            continue
        key = (i.get("txid"), int(i.get("vout", -1)))
        owners, value = index.get(key, ([], None))
        if value:
            total_in += value
        inputs.append({"coinbase": False,
                       "address": ", ".join(owners) if owners else None,
                       "owners": owners, "value": value,
                       "txid": i.get("txid"), "vout": i.get("vout")})

    outputs = [{"vout": n,
                "address": (chain.primary_address(o.get("policy"))
                            or chain.policy_label(o.get("policy"))),
                "policy": chain.policy_label(o.get("policy")),
                "owners": sorted(chain.output_owners(o)),
                "value": int(o.get("value") or 0)}
               for n, o in enumerate(tx.get("outputs", []))]
    total_out = sum(o["value"] for o in outputs)

    fee = None
    if tx.get("type") != "coinbase" and total_in:
        fee = int(total_in - total_out)

    return {
        "ok": True, "block": block, "confirmations": confirmations,
        "mempool": block is None,
        "type": tx.get("type"),
        "txid": tx.get("txid") or chain.txid_of(tx),
        "fee": fee, "inputs": inputs, "outputs": outputs,
        "total_in": int(total_in), "total_out": int(total_out),
        "raw": {k: v for k, v in tx.items() if k != "_file"},
    }


def tx_details(root: str, txid: str, masters: list[str] | None = None,
               element: str | None = None) -> dict:
    """Full transaction info from a block: inputs with addresses, outputs, fee."""
    root = _root(root)
    try:
        element, element_dir = _chain_dir(root, element)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    if not os.path.isdir(element_dir):
        return {"ok": False, "error": f"no directory {element_dir}"}

    tip = chain.next_seq(element_dir) - 1
    index, warnings = _outputs_index(element_dir)

    for b in chain.list_blocks(element_dir):
        try:
            txs = chain.read_block_txs(b["path"])
        except Exception as e:  # noqa: BLE001
            warnings.append(block_warning(b, e))
            continue
        for tx in txs:
            tid = tx.get("txid") or chain.txid_of(tx)
            if tid != txid:
                continue

            # The payload is built by _tx_payload (it needs the same index).
            payload = _tx_payload(tx, index, b["seq"],
                                  max(0, tip - b["seq"] + 1))
            payload["warnings"] = _unique_warnings(warnings)
            return payload

    # not found in blocks - look in the mempools of known masters
    for tid, tx in _mempool(masters, element, chain.chain_id(element_dir)).items():
        if tid == txid:
            payload = _tx_payload(tx, index, None, 0)
            payload["element"] = element
            payload["warnings"] = _unique_warnings(warnings)
            return payload

    return {"ok": False,
            "error": "transaction not found in blocks or in the mempool of "
                     "known masters",
            "warnings": _unique_warnings(warnings)}


def locked_utxos(masters: list[str] | None,
                 element: str | None = None,
                 element_dir: str | None = None) -> set[tuple[str, int]]:
    """Outputs already spent in mempools: they must not be spent again."""
    locked = set()
    identity = chain.chain_id(element_dir) if element_dir else None
    for tx in _mempool(masters, element, identity).values():
        for i in tx.get("inputs", []):
            if i.get("coinbase"):
                continue
            locked.add((i.get("txid"), int(i.get("vout", -1))))
    return locked


def send(root: str, name: str, password: str, to: str, amount: int, fee: int,
         masters: list[str], confirmations: int,
         element: str | None = None, policy: dict | None = None,
         preimage: str | None = None,
         spend: list[tuple[str, int]] | None = None) -> dict:
    root = _root(root)
    conn = wallet_store.open_db(os.path.join(root, "keys.db"))
    try:
        element, element_dir = _chain_dir(root, element)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    if not os.path.isdir(element_dir):
        return {"ok": False, "error": f"no chain {element}: {element_dir}"}

    if policy is None:
        if not chain.is_address(str(to or "")):
            return {"ok": False,
                    "error": "recipient address must be dft1... (bech32 with "
                             "a checksum), or pass a policy"}
        policy = {"type": "p2pkh", "address": str(to)}
    problems = chain.policy_problems(policy)
    if problems:
        return {"ok": False, "error": "policy: " + "; ".join(problems[:3])}

    try:
        wallet = wallet_store.open_wallet(conn, name, password)
    except wallet_store.WalletError as e:
        return {"ok": False, "error": str(e)}

    secrets = None
    if preimage:
        try:
            raw = bytes.fromhex(str(preimage).strip().lower())
        except ValueError:
            return {"ok": False, "error": "preimage must be 32 bytes of hex"}
        if len(raw) != 32:
            return {"ok": False, "error": "preimage must be 32 bytes of hex"}
        secrets = {chain.htlc_hash(raw): str(preimage).strip().lower()}
    tx = chain.build_wallet_transfer(wallet, element_dir, to or "", amount,
                                     fee=fee, confirmations=confirmations,
                                     exclude=locked_utxos(masters, element,
                                                           element_dir),
                                     to_policy=policy, secrets=secrets,
                                     include=spend)
    if tx is None:
        return {"ok": False,
                "error": "not enough confirmed funds (part may be locked by "
                         "unconfirmed transactions)"}

    accepted_by = []
    attempts = []
    for url in masters:
        url = url.rstrip("/")
        try:
            r = requests.post(url + "/tx/submit", json={"tx": tx}, timeout=30)
            body = {}
            try:
                body = r.json()
            except Exception:  # noqa: BLE001
                body = {"raw": r.text[:200]}
            attempts.append({"url": url, "status": r.status_code, "body": body})
            if r.status_code == 200 and body.get("status") == "accepted":
                accepted_by.append(url)
        except Exception as e:  # noqa: BLE001
            attempts.append({"url": url, "error": str(e)})

    return {"ok": bool(accepted_by), "txid": tx["txid"], "tx": tx,
            "accepted_by": accepted_by, "attempts": attempts,
            "element": element, "wallet": wallet.name,
            "from": sorted(wallet.addresses())}


def change_password(root: str, name: str, old: str, new: str) -> dict:
    """Change the password of one wallet (other wallets are unaffected)."""
    root = _root(root)
    conn = wallet_store.open_db(os.path.join(root, "keys.db"))
    try:
        wallet = wallet_store.open_wallet(conn, name, old)
    except wallet_store.WalletError as e:
        return {"ok": False, "error": str(e)}
    wallet.change_password(old, new)
    return {"ok": True, "name": wallet.name, "keys": len(wallet.keys())}


def new_address(root: str, name: str, password: str) -> dict:
    """A new address (key) inside the given wallet."""
    conn = wallet_store.open_db(os.path.join(root, "keys.db"))
    try:
        wallet = wallet_store.open_wallet(conn, name, password)
    except wallet_store.WalletError as e:
        return {"ok": False, "error": str(e)}
    key = wallet.add_key()
    return {
        "ok": True,
        "name": wallet.name,
        "address": key["address"],
        "key_id": key["id"],
        "addresses": [k["address"] for k in wallet.keys()],
    }


def _parse_spend(text) -> list[tuple[str, int]] | None:
    """TXID:VOUT[,TXID:VOUT] -> list of UTXO keys (None - no restriction)."""
    if not text:
        return None
    out = []
    for item in str(text).split(","):
        item = item.strip()
        if not item:
            continue
        try:
            txid, vout = item.split(":", 1)
            out.append((txid.strip().lower(), int(vout)))
        except ValueError:
            continue
    return out or None


def main() -> int:
    ap = argparse.ArgumentParser(description="JSON wallet for the web panel")
    ap.add_argument("action",
                    choices=["list", "create", "info", "send", "passwd",
                             "tx", "newkey", "chains"])
    ap.add_argument("--name", default=None,
                    help="wallet name (required for info/send/passwd/newkey)")
    ap.add_argument("--password", default=None,
                    help="visible in ps/shell history; prefer --password-env")
    ap.add_argument("--password-env", default="WEBUI_WALLET_PASSWORD")
    ap.add_argument("--results-root", default=DEFAULT_ROOT)
    ap.add_argument("--element", "--system", dest="element", default=None,
                    help="element/system: chain results/<element> "
                         "(default: system.name from config.json)")
    ap.add_argument("--confirmations", type=int, default=None)
    ap.add_argument("--to", default=None)
    ap.add_argument("--policy", default=None,
                    help="recipient policy JSON (p2pkh/m_of_n/timelock/"
                         "hashlock/or)")
    ap.add_argument("--preimage", default=None,
                    help="secret for spending a hashlock output (32 bytes hex)")
    ap.add_argument("--spend", default=None,
                    help="TXID:VOUT[,TXID:VOUT] - mandatory inputs")
    ap.add_argument("--amount", default="0",
                    help=f"amount in {money.TICKER} (for example 12.5)")
    ap.add_argument("--fee", default=None,
                    help=f"fee in {money.TICKER} (default "
                         f"{money.fmt(chain.DEFAULT_FEE)})")
    ap.add_argument("--change-to", default=None)
    ap.add_argument("--txid", default=None)
    ap.add_argument("--master", action="append", default=None)
    args = ap.parse_args()

    password = _password(args)
    confirmations = args.confirmations if args.confirmations is not None \
        else _confirmations(args.results_root)

    if args.action == "list":
        result = list_wallets(args.results_root)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    if args.action == "create":
        if not args.name:
            print(json.dumps({"ok": False, "error": "--name is required"},
                             ensure_ascii=False))
            return 2
        result = create_wallet(args.results_root, args.name, password)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    if args.action == "chains":
        result = list_chains(args.results_root)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    if args.action == "info":
        masters = [m for m in (args.master or []) if m]
        result = collect(args.results_root, args.name, password, confirmations,
                         masters=masters, element=args.element)
    elif args.action == "tx":
        if not args.txid:
            print(json.dumps({"ok": False, "error": "--txid is required"},
                             ensure_ascii=False))
            return 2
        result = tx_details(args.results_root, args.txid,
                            masters=[m for m in (args.master or []) if m],
                            element=args.element)
    elif args.action == "newkey":
        result = new_address(args.results_root, args.name, password)
    elif args.action == "send":
        try:
            amount_units = money.parse(args.amount, "--amount")
            fee_units = (money.parse(args.fee, "--fee") if args.fee is not None
                         else chain.DEFAULT_FEE)
        except ValueError as e:
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
            return 2
        policy = json.loads(args.policy) if args.policy else None
        if (not args.to and not policy) or amount_units <= 0:
            print(json.dumps({"ok": False,
                              "error": f"--to and --amount > 0 are required "
                                       f"(in {money.TICKER})"},
                             ensure_ascii=False))
            return 2
        if fee_units < 0:
            print(json.dumps({"ok": False, "error": "fee cannot be negative"},
                             ensure_ascii=False))
            return 2
        masters = [m for m in (args.master or [os.environ.get(
            "MASTER_URL", "http://127.0.0.1:8000")]) if m]
        result = send(args.results_root, args.name, password, args.to,
                      amount_units, fee_units, masters, confirmations,
                      element=args.element, policy=policy,
                      preimage=args.preimage,
                      spend=_parse_spend(args.spend))
    else:
        if not args.change_to:
            print(json.dumps({"ok": False, "error": "--change-to is required"},
                             ensure_ascii=False))
            return 2
        result = change_password(args.results_root, args.name, password,
                                 args.change_to)

    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
