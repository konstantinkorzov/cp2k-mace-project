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

from .. import chain
from ..chain import finality
from ..core import money
from ..core.paths import project_root
from . import file as wallet_file
from . import settings as wallet_settings
from . import store as wallet_store
from . import sync as chain_sync
from . import transport as wallet_transport
from .core import _element
from .remote import _masters_info, _mempool, _mempool_rows, locked_utxos
from .scan import (
    _outputs_index,
    _transactions,
    _tx_payload,
    _unique_warnings,
    block_warning,
    scan_warnings,
)

# Project root is found by a marker file, so the repo layout and the
# flat test sandbox both work (see dftnet/core/paths.py).
_HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = project_root(_HERE)
def _root(path: str) -> str:
    return os.path.abspath(path or wallet_settings.results_root())


def _confirmations(root: str | None = None) -> int:
    """Confirmations policy of the wallet (src/wallet.json)."""
    return wallet_settings.confirmations()


def _password(args) -> str:
    if args.password:
        return args.password
    env_name = args.password_env or "WEBUI_WALLET_PASSWORD"
    return os.environ.get(env_name, "")


def _phrase(args) -> str:
    if getattr(args, "phrase", None):
        return str(args.phrase)
    env_name = getattr(args, "phrase_env", None) or "WEBUI_WALLET_PHRASE"
    return os.environ.get(env_name, "")


def _emit(payload: dict) -> None:
    """One JSON answer of the CLI (the only print in this module)."""
    print(json.dumps(payload, ensure_ascii=False))


ELEMENT_RE = re.compile(r"^[A-Za-z0-9_.+-]{1,64}$")
# What distinguishes a chain directory from a service one (logs/ is central):
CHAIN_MARKERS = ("blocks", "blobs", "frames", "checkup", "mempool.json")


def _chain_dir(root: str, element: str | None) -> tuple[str, str]:
    """
    Chain directory of the selected element: results/<element>.

    One element (system) is one chain with its own genesis, UTXO and height.
    Empty - take the system from config.json (system.name).
    """
    name = str(element or wallet_settings.element() or _element()).strip()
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


def _mempool_cache(root: str) -> str:
    """Where the wallet keeps bodies fetched from remote mempools.

    Local state next to the address book, not chain data: a 5 s poll must not
    fetch every pending tx from a remote master again and again.
    """
    return os.path.join(root, ".wallet", "mempool.json")


def _sync_view(root: str, element: str, local_dir: str,
               masters: list[str] | None) -> tuple[str, dict]:
    """(chain dir, report): the wallet's own view when a master can feed it.

    The local `results/<system>` is the master's chain copy; with that master
    stopped the wallet would keep reading a frozen chain. `sync.ensure_view`
    keeps `results/.wallet/chain/<system>` fresh from any reachable master and
    falls back to the local directory when none answers.
    """
    if not masters:
        return local_dir, {"ok": False, "reason": "no masters"}
    try:
        report = chain_sync.ensure_view(root, element, masters,
                                        local_dir=local_dir)
    except Exception as e:  # noqa: BLE001 - the local chain is the fallback
        return local_dir, {"ok": False, "reason": f"{type(e).__name__}: {e}"}
    if report.get("ok"):
        return str(report.get("dir") or local_dir), report
    return local_dir, report


def _has_wallets(root: str) -> bool:
    """A wallet store is the wallet directory; there is no database any more."""
    return os.path.isdir(wallet_file.wallets_dir(root))


def list_wallets(root: str) -> dict:
    """Wallet names for the panel (no secrets: a name is not a secret).

    `dir` is the directory actually scanned, so the start dialog can say where
    it looked when there is nothing to choose.
    """
    root = _root(root)
    where = wallet_file.wallets_dir(root)
    if not _has_wallets(root):
        return {"ok": True, "root": root, "dir": where, "wallets": []}
    conn = wallet_store.open_db(os.path.join(root, "keys.db"))
    return {"ok": True, "root": root, "dir": where,
            "wallets": wallet_store.list_wallets(conn)}


def create_wallet(root: str, name: str, password: str) -> dict:
    """Explicit wallet creation from the panel. There is no auto-creation."""
    root = _root(root)
    conn = wallet_store.open_db(os.path.join(root, "keys.db"))
    try:
        wallet = wallet_store.create_wallet(conn, name, password)
    except wallet_store.WalletError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "name": wallet.name,
            "address": (wallet.latest_key() or {}).get("address"),
            "wallets": wallet_store.list_wallets(conn)}


def import_wallet(root: str, name: str, password: str, phrase: str,
                  addresses: int = 1) -> dict:
    """Create a wallet from a BIP39 recovery phrase (the panel's import)."""
    root = _root(root)
    conn = wallet_store.open_db(os.path.join(root, "keys.db"))
    try:
        wallet = wallet_store.import_wallet(
            conn, name, password, phrase, addresses=addresses)
    except wallet_store.WalletError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "name": wallet.name,
            "address": (wallet.latest_key() or {}).get("address"),
            "addresses": [k["address"] for k in wallet.keys()],
            "wallets": wallet_store.list_wallets(conn)}


def recovery_phrase(root: str, name: str, password: str) -> dict:
    """The 24-word BIP39 recovery phrase of an existing wallet (needs password)."""
    root = _root(root)
    conn = wallet_store.open_db(os.path.join(root, "keys.db"))
    try:
        wallet = wallet_store.open_wallet(conn, name, password)
    except wallet_store.WalletError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "name": wallet.name,
            "phrase": wallet.recovery_phrase(),
            "addresses": [k["address"] for k in wallet.keys()]}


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
    if not _has_wallets(root):
        return {"ok": False,
                "error": f"no wallets in {root} (create one first)",
                "root": root, "wallet": None}

    try:
        element, element_dir = _chain_dir(root, element)
    except ValueError as e:
        return {"ok": False, "error": str(e), "root": root, "wallet": None}

    conn = wallet_store.open_db(os.path.join(root, "keys.db"))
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
    # The wallet's own chain view (blocks from a reachable master), with the
    # local chain as the fallback: balances must not freeze when the master on
    # THIS host is stopped.
    chain_dir, sync_report = _sync_view(root, element, element_dir, masters)
    if sync_report.get("ok"):
        tip = max(tip, int(sync_report.get("height") or 0))
    # Mempool and master liveness are independent of each other: fetch them
    # together so one unreachable master does not add its timeout twice to a
    # panel call that has a command deadline (2026-12-21 wallet incident).
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        mempool_f = pool.submit(_mempool, masters, element,
                                chain.forkid(chain_dir),
                                _mempool_cache(root), root)
        masters_f = pool.submit(_masters_info, masters, element, root)
        mempool = mempool_f.result()
        masters_report = masters_f.result()
    if mempool:
        index, index_warnings = _outputs_index(chain_dir)
        warnings.extend(index_warnings)
    else:
        index = {}
    finality_policy = wallet_settings.dft_finality()
    fin_info = {"policy": finality_policy, "status_file": False,
                "head": tip, "final_height": 0,
                "unverified_ahead": max(0, tip)}
    if os.path.isdir(chain_dir):
        try:
            fin_info = finality.finality_info(element_dir, chain_dir,
                                              policy=finality_policy)
        except Exception as e:  # noqa: BLE001
            warnings.append({"what": "dft_finality",
                             "error": f"{type(e).__name__}: {e}"})
    if (finality_policy != "off" and fin_info.get("unverified_ahead")
            and os.path.isdir(chain_dir)):
        warnings.append({
            "what": "dft_finality",
            "policy": finality_policy,
            "final_height": fin_info.get("final_height"),
            "head": fin_info.get("head"),
            "unverified_ahead": fin_info.get("unverified_ahead"),
            "message": ("coins from blocks above the locally CP2K-verified "
                        "height are not final on this node"),
        })
    if addresses and os.path.isdir(chain_dir):
        try:
            if finality_policy == "off":
                balances = chain.balances(chain_dir, addresses, confirmations)
            else:
                balances = finality.balances_final(
                    element_dir, chain_dir, addresses, confirmations,
                    final_height=fin_info.get("final_height"),
                    enforce=(finality_policy == "block"))
        except Exception as e:  # noqa: BLE001
            balances = {}
            warnings.append({"what": "balances",
                             "error": f"{type(e).__name__}: {e}"})
        try:
            txs = _transactions(chain_dir, addresses)
            warnings.extend(scan_warnings(chain_dir))
        except Exception as e:  # noqa: BLE001
            txs = []
            warnings.append({"what": "transactions",
                             "error": f"{type(e).__name__}: {e}"})
        # unconfirmed on top
        txs = _mempool_rows(mempool, index, addresses) + txs

    totals = {"available": 0.0, "pending": 0.0, "awaiting_dft": 0.0,
              "total": 0.0}
    for b in balances.values():
        for key in totals:
            totals[key] += int(b.get(key) or 0)
    if finality_policy != "block":
        # warn/off: awaiting_dft is a subset of available, not a separate part
        totals["total"] = totals["available"] + totals["pending"]

    # The mempool locks spent outputs and adds future inflows.
    locked = sum(t["sent"] for t in txs if t.get("mempool"))
    incoming = sum(t["received"] for t in txs if t.get("mempool"))
    if locked or incoming:
        totals["available"] = max(0.0, totals["available"] - locked)
        totals["pending"] += incoming
        totals["total"] = (totals["available"] + totals["pending"]
                           + (totals["awaiting_dft"]
                              if finality_policy == "block" else 0))

    return {"ok": True, "root": root, "element": element, "height": tip,
            "confirmations": int(confirmations),
            "wallet": {
                "name": wallet.name,
                "addresses": [{"address": k["address"],
                               "created_at": k["created_at"]} for k in keys],
                "balances": balances,
                "totals": {k: int(v) for k, v in totals.items()},
                "transactions": txs,
            },
            "chains": list_chains(root)["chains"],
            "masters": masters_report,
            "mempool_count": len(mempool),
            "sync": sync_report,
            "transport": wallet_transport.info(root),
            "dft_finality": fin_info,
            "warnings": _unique_warnings(warnings)}


def tx_details(root: str, txid: str, masters: list[str] | None = None,
               element: str | None = None) -> dict:
    """Full transaction info from a block: inputs with addresses, outputs, fee."""
    root = _root(root)
    try:
        element, element_dir = _chain_dir(root, element)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    chain_dir, sync_report = _sync_view(root, element, element_dir, masters)
    if not os.path.isdir(chain_dir):
        return {"ok": False, "error": f"no directory {chain_dir}"}

    tip = chain.next_seq(chain_dir) - 1
    index, warnings = _outputs_index(chain_dir)

    for b in chain.list_blocks(chain_dir):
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
    for tid, tx in _mempool(masters, element, chain.forkid(chain_dir),
                            _mempool_cache(root), root).items():
        if tid == txid:
            payload = _tx_payload(tx, index, None, 0)
            payload["element"] = element
            payload["warnings"] = _unique_warnings(warnings)
            return payload

    return {"ok": False,
            "error": "transaction not found in blocks or in the mempool of "
                     "known masters",
            "warnings": _unique_warnings(warnings)}


def _submit_to_masters(masters: list[str], tx: dict,
                       timeout: float = 15.0,
                       root: str | None = None) -> tuple[list[str], list[dict]]:
    """POST one transaction to every master at once (bounded wall time).

    The panel's "send to all" list may contain dead addresses: sequential 30 s
    timeouts used to add up past the 90 s command deadline, so webwallet was
    killed after the reachable masters had already accepted the transaction -
    the UI then showed "Command failed" while the tx sat in the mempool. All
    masters are asked in parallel and the accepted ones are reported even when
    another address does not answer.
    """
    urls = [str(u).rstrip("/") for u in (masters or []) if str(u).strip()]
    if not urls:
        return [], []

    def one(url: str) -> tuple[dict, bool]:
        try:
            r = wallet_transport.post(url + "/tx/submit", json={"tx": tx},
                                      timeout=timeout, root=root)
        except Exception as e:  # noqa: BLE001 - a dead master is not a refusal
            return {"url": url, "error": str(e)}, False
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = {"raw": r.text[:200]}
        attempt = {"url": url, "status": r.status_code, "body": body}
        ok = (r.status_code == 200 and isinstance(body, dict)
              and body.get("status") == "accepted")
        return attempt, bool(ok)

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(urls)))) as ex:
        results = list(ex.map(one, urls))
    accepted = [attempt["url"] for attempt, ok in results if ok]
    return accepted, [attempt for attempt, _ok in results]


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
    chain_dir, sync_report = _sync_view(root, element, element_dir, masters)
    if not os.path.isdir(chain_dir):
        return {"ok": False, "error": f"no chain {element}: {chain_dir}"}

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
    finality_policy = wallet_settings.dft_finality()
    max_utxo_height = None
    fin_info = None
    if finality_policy != "off":
        fin_info = finality.finality_info(element_dir, chain_dir,
                                          policy=finality_policy)
        if finality_policy == "block":
            max_utxo_height = int(fin_info["final_height"])
    tx = chain.build_wallet_transfer(wallet, chain_dir, to or "", amount,
                                     fee=fee, confirmations=confirmations,
                                     exclude=locked_utxos(
                                         masters, element, chain_dir,
                                         _mempool_cache(root), root),
                                     to_policy=policy, secrets=secrets,
                                     include=spend,
                                     max_utxo_height=max_utxo_height)
    if tx is None:
        return {"ok": False,
                "error": "not enough confirmed funds (part may be locked by "
                         "unconfirmed transactions" +
                         (", or awaiting local CP2K verification"
                          if finality_policy == "block" else "") + ")"}

    accepted_by, attempts = _submit_to_masters(masters, tx, root=root)

    answer = {"ok": bool(accepted_by), "txid": tx["txid"], "tx": tx,
              "accepted_by": accepted_by, "attempts": attempts,
              "element": element, "wallet": wallet.name,
              "from": sorted(wallet.addresses())}
    if fin_info is not None:
        answer["dft_finality"] = fin_info
    return answer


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
                    choices=["list", "create", "import", "recovery", "info",
                             "send", "passwd", "tx", "newkey", "chains"])
    ap.add_argument("--name", default=None,
                    help="wallet name (required for info/send/passwd/newkey)")
    ap.add_argument("--password", default=None,
                    help="visible in ps/shell history; prefer --password-env")
    ap.add_argument("--password-env", default="WEBUI_WALLET_PASSWORD")
    ap.add_argument("--phrase", default=None,
                    help="BIP39 recovery phrase (prefer --phrase-env)")
    ap.add_argument("--phrase-env", default="WEBUI_WALLET_PHRASE")
    ap.add_argument("--addresses", type=int, default=1,
                    help="how many HD addresses to issue on import (default 1)")
    ap.add_argument("--results-root", default=wallet_settings.results_root(),
                    help="results directory (default: results_dir from src/wallet.json)")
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
        _emit(result)
        return 0 if result.get("ok") else 1

    if args.action == "create":
        if not args.name:
            _emit({"ok": False, "error": "--name is required"})
            return 2
        result = create_wallet(args.results_root, args.name, password)
        _emit(result)
        return 0 if result.get("ok") else 1

    if args.action == "import":
        phrase = _phrase(args)
        if not args.name or not phrase:
            _emit({"ok": False,
                   "error": "--name and a recovery phrase are required"})
            return 2
        result = import_wallet(args.results_root, args.name, password, phrase,
                               addresses=args.addresses)
        _emit(result)
        return 0 if result.get("ok") else 1

    if args.action == "recovery":
        if not args.name:
            _emit({"ok": False, "error": "--name is required"})
            return 2
        result = recovery_phrase(args.results_root, args.name, password)
        _emit(result)
        return 0 if result.get("ok") else 1

    if args.action == "chains":
        result = list_chains(args.results_root)
        _emit(result)
        return 0 if result.get("ok") else 1

    if args.action == "info":
        masters = [m for m in (args.master or wallet_settings.masters()) if m]
        result = collect(args.results_root, args.name, password, confirmations,
                         masters=masters, element=args.element)
    elif args.action == "tx":
        if not args.txid:
            _emit({"ok": False, "error": "--txid is required"})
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
            _emit({"ok": False, "error": str(e)})
            return 2
        policy = json.loads(args.policy) if args.policy else None
        if (not args.to and not policy) or amount_units <= 0:
            _emit({"ok": False,
                   "error": f"--to and --amount > 0 are required "
                            f"(in {money.TICKER})"})
            return 2
        if fee_units < 0:
            _emit({"ok": False, "error": "fee cannot be negative"})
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
            _emit({"ok": False, "error": "--change-to is required"})
            return 2
        result = change_password(args.results_root, args.name, password,
                                 args.change_to)

    _emit(result)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
