#!/usr/bin/env python3
"""
wallet.py — кошелёк по паролю.

Запрашивает пароль, находит в общей базе (results/keys.db) все кошельки,
к которым он подходит (мастер и/или воркеры — соли разные, поэтому даже
одинаковый пароль даёт разные записи), и показывает:

  * элемент (система) — отдельная цепочка, каталог results/<element>;
  * адреса и балансы (доступно / pending);
  * транзакции по этим адресам (приход/расход, комиссия, подтверждения).

Роли у кошелька нет: мастер и воркер — это процессы, которые им пользуются.
Пароль — это кошелёк, все его адреса дают один баланс и одну историю.

Пример:
    python3 src/wallet/wallet.py
    python3 src/wallet/wallet.py --password root
"""

import argparse
import json
import os
import sqlite3
import sys

import requests

# Раскладка: файл лежит в src/<роль>/, общие модули (chain, consensus,
# cp2k_runner, crypto…) — в корне src. Точка входа добавляет корень src и
# соседние пакеты, чтобы bare-импорты работали и при запуске файла напрямую,
# и при импорте из другого пакета.
_SRC_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_SRC_DIR, os.path.join(_SRC_DIR, "master"),
           os.path.join(_SRC_DIR, "worker"), os.path.join(_SRC_DIR, "wallet")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import chain
import money
import crypto
import wallet_store

# src/wallet/wallet.py -> src/wallet -> src -> корень репо
_HERE = os.path.dirname(os.path.abspath(__file__))
# src/<роль>/<файл>.py или плоская копия в песочнице тестов
_SRC_DIR = (_HERE if os.path.basename(_HERE) not in
            ("master", "worker", "wallet") else os.path.dirname(_HERE))
PROJECT_ROOT = os.path.dirname(_SRC_DIR)
DEFAULT_DB = os.path.join(PROJECT_ROOT, "results", "keys.db")


def _save_confirmations(value: int) -> None:
    """Пишет coinbase_confirmations в src/config.json, сохраняя владельца файла."""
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
    Имя текущей системы (элемента) из config.json.

    Раньше читался ключ `element`, теперь система описывается в `system.name`
    (там же состав). Старый формат поддерживаем как запасной вариант — иначе
    кошелёк молча смотрел бы в results/Cu при системе Al2O3.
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


def _scan(element_dir: str):
    """Один проход по блокам: адреса выходов, суммы, транзакции.

    Кошелёк читал ВСЕ блоки на каждое обновление страницы (аудит-19, M-06).
    Кэш привязан к (каталог, высота, block_id головы): голова меняется раз в
    блок, поэтому повторные запросы панели бесплатны, а реорг меняет block_id
    и кэш пересобирается сам.
    """
    blocks = chain.list_blocks(element_dir)
    tip = blocks[-1]["seq"] if blocks else 0
    head = blocks[-1]["block_id"] if blocks else ""
    key = os.path.abspath(str(element_dir))
    cached = _scan_cache.get(key)
    if cached and cached[0] == tip and cached[1] == head:
        return cached

    addr_map, values, entries = {}, {}, []
    for b in blocks:
        try:
            txs = chain.read_block_txs(b["path"])
        except Exception:  # noqa: BLE001
            continue
        for tx in txs:
            tid = tx.get("txid") or chain.txid_of(tx)
            for vout, o in enumerate(tx.get("outputs", [])):
                try:
                    owners = chain.output_owners(o)
                    values[(tid, vout)] = int(o["value"])
                except (KeyError, TypeError, ValueError):
                    continue
                addr_map[(tid, vout)] = owners
            entries.append((b["seq"], tx, tid))
    cached = (tip, head, addr_map, values, entries)
    _scan_cache[key] = cached
    if len(_scan_cache) > 16:
        # Каталоги временных цепочек (тесты, реорг) не должны копиться.
        for k in list(_scan_cache):
            if len(_scan_cache) <= 8:
                break
            if k != key:
                _scan_cache.pop(k, None)
    return cached


def _address_map(element_dir: str) -> dict:
    """(txid, vout) -> адрес по всем блокам (чтобы понять, чьи входы)."""
    return dict(_scan(element_dir)[2])


def _transactions(element_dir: str, addresses: set[str]) -> list[dict]:
    tip, _head, addr_map, values, entries = _scan(element_dir)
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
    keys = wallet.keys()
    addrs = wallet.addresses()
    print("=" * 70)
    print(f"Кошелёк «{wallet.name}»   ·   цепочка: {chain_name}")
    print(f"Адресов: {len(keys)}")
    for k in keys:
        print(f"  {k['address']}  (создан {k['created_at']})")

    bal = chain.balances(element_dir, addrs, confirmations)
    print("\nБалансы:")
    if not bal:
        print("  (пусто)")
    for a, b in bal.items():
        print(f"  {a[:16]}…  доступно {b['available']:>10.2f}  "
              f"pending {b['pending']:>8.2f}  всего {b['total']:>10.2f}")

    print("\nТранзакции:")
    rows = _transactions(element_dir, addrs)
    if not rows:
        print("  (нет)")
    for r in rows:
        if r["received"]:
            sign = f"+{r['received']:.2f}"
        else:
            sign = f"-{r['sent']:.2f}"
        print(f"  блок {r['block']:>3}  {r['type']:<8} {sign:>10}  "
              f"подтв. {r['confirmations']:>3}  {r['txid'][:16]}…"
              + (f"  комиссия {r['fee']:.8f}" if r["fee"] else ""))
    return 0


def backup_db(db_path: str, dest: str) -> str:
    """Копия базы кошельков (sqlite backup API) — страховка единственной копии ключей."""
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
    print(f"Кошелёк «{wallet.name}»")
    print(f"  цепочка : {element} (results/{element})")
    print(f"  высота  : {max(0, chain.next_seq(element_dir) - 1)}")
    print(f"  адресов : {len(wallet.keys())}")
    print(f"  доступно: {money.fmt(totals['available'])} {money.TICKER}"
          f"  pending: {money.fmt(totals['pending'])}"
          f"  всего: {money.fmt(totals['total'])}")
    return 0


def show_balance(wallet, element_dir: str, confirmations: int) -> int:
    totals = _totals(element_dir, wallet.addresses(), confirmations)
    print(f"available={money.fmt(totals['available'])} "
          f"pending={money.fmt(totals['pending'])} "
          f"total={money.fmt(totals['total'])} {money.TICKER}")
    return 0


def show_unspent(wallet, element_dir: str, confirmations: int) -> int:
    """Выходы кошелька: сколько подтверждений и можно ли их тратить сейчас."""
    next_height = chain.next_seq(element_dir)
    rows = []
    for (txid, vout), info in sorted(chain.utxo_set(element_dir).items()):
        if info["address"] not in wallet.addresses():
            continue
        need = chain.COINBASE_MATURITY if info.get("coinbase") else max(0, confirmations)
        ready = info["height"] + need <= next_height
        rows.append(f"  {txid[:16]}…:{vout:<3} {money.fmt(info['value']):>14}  "
                    f"подтв. {max(0, next_height - 1 - info['height']):>3}  "
                    f"{info['address'][:16]}…  "
                    + ("доступен" if ready else "ждёт подтверждений")
                    + ("  coinbase" if info.get("coinbase") else ""))
    if not rows:
        print("  (непотраченных выходов нет)")
    for r in rows:
        print(r)
    return 0


def send_coins(wallet, element_dir: str, to: str, amount: int, fee: int,
               masters: list[str], confirmations: int,
               to_policy: dict | None = None,
               secrets: dict | None = None,
               include: list[tuple[str, int]] | None = None) -> int:
    """
    Перевод из CLI: собрать, подписать и отправить на мастеров.

    Раньше эта функция вызывалась, но не была написана — `--send-to` из CLI
    падал с NameError. Суммы приходят уже в базовых единицах (их разобрал
    `money.parse` в main()).
    """
    problems = chain.policy_problems(to_policy) if to_policy else []
    if problems:
        print("✗ policy выхода: " + "; ".join(problems), file=sys.stderr)
        return 1
    tx = chain.build_wallet_transfer(
        wallet, element_dir, to or "", amount, fee=fee,
        confirmations=confirmations, to_policy=to_policy, secrets=secrets,
        include=include)
    if tx is None:
        print("✗ недостаточно подтверждённых средств", file=sys.stderr)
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

    target = (chain.policy_label(to_policy) if to_policy else f"{to[:16]}…")
    print(f"Перевод {money.fmt(amount, ticker=True)} на {target}, "
          f"комиссия {money.fmt(fee)} {money.TICKER}")
    print(f"  txid: {tx.get('txid')}")
    print(f"  принят мастерами: {accepted}/{len(masters)}")
    for e in errors:
        print(f"  ✗ {e}")
    return 0 if accepted else 1


def show_tx(element_dir: str, wallet, txid: str) -> int:
    """Детали транзакции из блоков: входы (с адресами), выходы, комиссия."""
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
            print(f"Транзакция {tid}")
            print(f"  блок {b['seq']}   тип {tx.get('type')}")
            total_in = 0
            for i in tx.get("inputs", []):
                if i.get("coinbase"):
                    print("  ← coinbase (новые монеты)")
                    continue
                value = _output_value(element_dir, i["txid"], int(i["vout"]))
                owners_of = owners.get((i["txid"], int(i["vout"]))) or set()
                total_in += value
                mark = " (наш)" if owners_of & addrs else ""
                shown = ", ".join(sorted(owners_of))[:32] or "—"
                print(f"  ← {money.fmt(value):>14}  {shown}…{mark}")
            total_out = 0
            for n, o in enumerate(tx.get("outputs", [])):
                total_out += int(o["value"])
                policy = o.get("policy") or {}
                owners_of = chain.policy_addresses(policy)
                mark = " (наш)" if owners_of & addrs else ""
                print(f"  → #{n:<2} {money.fmt(o['value']):>12}  "
                      f"{chain.policy_label(policy)}{mark}")
            if tx.get("type") != "coinbase" and total_in:
                print(f"  комиссия: {money.fmt(total_in - total_out)} {money.TICKER}")
            return 0
    print(f"✗ транзакция {txid} не найдена в блоках цепочки "
          f"{os.path.basename(os.path.normpath(element_dir))}")
    print("  если перевод только что отправлен — он ещё в мемпуле у мастера")
    return 1


def show_address(wallet, element_dir: str, address: str, confirmations: int) -> int:
    key = next((k for k in wallet.keys() if k["address"] == address), None)
    print(f"Адрес {address}")
    if key:
        print(f"  наш: ключ #{key['id']} (создан {key['created_at']})")
    else:
        print("  наш: нет (чужой адрес — только баланс по цепочке)")
    bal = chain.balances(element_dir, {address}, confirmations).get(address)
    if bal:
        print(f"  доступно {money.fmt(bal['available'])}, "
              f"pending {money.fmt(bal['pending'])}, "
              f"всего {money.fmt(bal['total'])} {money.TICKER}")
    else:
        print("  баланс: пусто")
    return 0


def main():
    ap = argparse.ArgumentParser(
        description="Кошелёк: создание, балансы, переводы, смена пароля")
    ap.add_argument("--db", default=DEFAULT_DB,
                    help=f"база кошельков (по умолчанию {DEFAULT_DB})")
    ap.add_argument("--list", action="store_true", help="список кошельков (имена)")
    ap.add_argument("--create", metavar="NAME", default=None,
                    help="создать кошелёк с этим именем (пароль — --password или запрос)")
    ap.add_argument("--wallet", "--name", dest="wallet", default=None,
                    help="имя кошелька для операций с балансом")
    ap.add_argument("--password", default=None,
                    help="пароль кошелька (иначе запрос); виден в ps — "
                         "лучше --password-env")
    ap.add_argument("--change-to", default=None,
                    help="новый пароль для этого кошелька")
    ap.add_argument("--element", "--system", dest="element", default=None,
                    help="элемент/система: цепочка results/<element> "
                         "(по умолчанию system.name из config.json)")
    ap.add_argument("--confirmations", type=int, default=None,
                    help="подтверждений до доступности баланса (по умолчанию из config.json)")
    ap.add_argument("--set-confirmations", type=int, default=None,
                    help="сохранить число подтверждений в config.json "
                         "(для мастеров применится при следующем запуске)")
    ap.add_argument("--send-to", default=None, help="адрес получателя")
    ap.add_argument("--multisig", metavar="M:KEY1,KEY2,...", default=None,
                    help="получатель — m-of-n мультисиг из открытых ключей (hex)")
    ap.add_argument("--lock-until", type=int, default=None, metavar="HEIGHT",
                    help="получатель сможет потратить не раньше этой высоты")
    ap.add_argument("--policy-json", default=None, metavar="JSON",
                    help="policy получателя целиком (p2pkh/m_of_n/timelock/"
                         "hashlock/or)")
    ap.add_argument("--preimage", default=None, metavar="HEX",
                    help="секрет для траты hashlock-выхода (32 байта hex)")
    ap.add_argument("--spend", action="append", default=None,
                    metavar="TXID:VOUT",
                    help="обязательно потратить этот UTXO (HTLC-claim)")
    ap.add_argument("--amount", default=None,
                    help=f"сумма перевода в {money.TICKER} (например 12.5)")
    ap.add_argument("--fee", default=None,
                    help=f"комиссия в {money.TICKER} (по умолчанию "
                         f"{money.fmt(chain.DEFAULT_FEE)})")
    ap.add_argument("--master", action="append", default=None,
                    help="URL мастера для отправки tx (можно несколько)")
    ap.add_argument("--new-address", action="store_true",
                    help="добавить новый адрес (ключ) в кошелёк")
    ap.add_argument("--rename", metavar="NEW", default=None,
                    help="переименовать кошелёк (ключи и пароль не меняются)")
    ap.add_argument("--info", action="store_true",
                    help="сводка: имя, цепочка, высота, адресов, баланс")
    ap.add_argument("--balance", action="store_true",
                    help="только числа баланса (available=/pending=/total=)")
    ap.add_argument("--unspent", action="store_true",
                    help="непотраченные выходы кошелька (listunspent)")
    ap.add_argument("--tx", metavar="TXID", default=None,
                    help="детали транзакции из блоков")
    ap.add_argument("--address", metavar="ADDR", default=None,
                    help="информация об адресе (или адрес для подписи)")
    ap.add_argument("--backup", metavar="PATH", default=None,
                    help="копия базы кошельков (пароль не нужен)")
    ap.add_argument("--sign-message", metavar="TEXT", default=None,
                    help="подписать текст ключом адреса (--address или последний)")
    ap.add_argument("--verify-message", metavar="TEXT", default=None,
                    help="проверить подпись для адреса из этого кошелька")
    ap.add_argument("--signature", default=None,
                    help="подпись в hex для --verify-message")
    args = ap.parse_args()

    if args.set_confirmations is not None:
        value = int(args.set_confirmations)
        if value < 0:
            print("✗ --set-confirmations не может быть отрицательным", file=sys.stderr)
            sys.exit(2)
        _save_confirmations(value)
        print(f"✓ coinbase_confirmations = {value} "
              f"(применится к следующему запуску мастера)")
        return

    conn = wallet_store.open_db(args.db)

    if args.list:
        rows = wallet_store.list_wallets(conn)
        if not rows:
            print("кошельков нет — создайте: python3 src/wallet/wallet.py --create NAME")
            return
        for w in rows:
            print(f"  {w['name']:<24} адресов {w['keys']:>3}   создан {w['created_at']}")
        return

    if args.create:
        password = args.password or _prompt("Новый пароль: ")
        if not args.password:
            if _prompt("Повторите пароль: ") != password:
                print("✗ пароли не совпадают", file=sys.stderr)
                sys.exit(2)
        try:
            made = wallet_store.create_wallet(conn, args.create, password)
        except wallet_store.WalletError as e:
            print(f"✗ {e}", file=sys.stderr)
            sys.exit(2)
        print(f"✓ кошелёк «{made.name}» создан, адрес {made.latest_key()['address']}")
        return

    if args.backup:
        try:
            dest = backup_db(args.db, args.backup)
        except FileExistsError:
            print(f"✗ файл уже существует: {args.backup}", file=sys.stderr)
            sys.exit(2)
        print(f"✓ копия базы кошельков: {dest}")
        return

    if not args.wallet:
        print("✗ нужно имя кошелька: --wallet NAME "
              "(список — --list, создать — --create NAME)", file=sys.stderr)
        sys.exit(2)

    password = args.password or _prompt(f"Пароль кошелька «{args.wallet}»: ")
    try:
        wallet = wallet_store.open_wallet(conn, args.wallet, password)
    except wallet_store.WalletError as e:
        print(f"✗ {e}", file=sys.stderr)
        sys.exit(1)

    if args.rename:
        try:
            renamed = wallet_store.rename_wallet(conn, wallet.name, args.rename)
        except wallet_store.WalletError as e:
            print(f"✗ {e}", file=sys.stderr)
            sys.exit(2)
        print(f"✓ кошелёк «{wallet.name}» переименован в «{renamed['name']}»")
        return

    if args.new_address:
        key = wallet.add_key()
        print(f"✓ новый адрес: {key['address']} (ключ #{key['id']})")
        return

    if args.sign_message is not None:
        addr = args.address or (wallet.latest_key() or {}).get("address")
        if not addr:
            print("✗ в кошельке нет адресов", file=sys.stderr)
            sys.exit(2)
        print(f"адрес: {addr}")
        print(f"подпись: {sign_text(wallet, addr, args.sign_message)}")
        return

    if args.verify_message is not None:
        if not args.signature:
            print("✗ нужна --signature HEX", file=sys.stderr)
            sys.exit(2)
        addr = args.address or (wallet.latest_key() or {}).get("address")
        ok = verify_text(wallet, addr, args.verify_message, args.signature)
        print("✓ подпись верна" if ok else "✗ подпись не совпадает")
        sys.exit(0 if ok else 1)

    if args.change_to:
        wallet.change_password(password, args.change_to)
        print(f"✓ Пароль кошелька «{wallet.name}» изменён")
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
            print(f"✗ {e}", file=sys.stderr)
            sys.exit(2)
        if amount_units <= 0:
            print(f"✗ Нужна положительная сумма: --amount (в {money.TICKER})",
                  file=sys.stderr)
            sys.exit(2)
        if fee_units < 0:
            print("✗ Комиссия не может быть отрицательной", file=sys.stderr)
            sys.exit(2)
        if not chain.is_address(str(args.send_to)):
            print("✗ Адрес получателя должен быть dft1… (bech32 с чексуммой)",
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
                print("✗ --preimage должен быть 32 байта hex", file=sys.stderr)
                sys.exit(2)
            if len(raw) != 32:
                print("✗ --preimage должен быть 32 байта hex", file=sys.stderr)
                sys.exit(2)
            secrets = {chain.htlc_hash(raw): pre}

        policy = None
        if args.policy_json:
            try:
                policy = json.loads(args.policy_json)
            except ValueError as e:
                print(f"✗ --policy-json: {e}", file=sys.stderr)
                sys.exit(2)
        elif args.multisig:
            try:
                m_text, keys_text = args.multisig.split(":", 1)
                policy = {"type": "m_of_n", "m": int(m_text),
                          "keys": [k.strip().lower()
                                   for k in keys_text.split(",") if k.strip()]}
            except ValueError:
                print("✗ --multisig ждёт M:KEY1,KEY2,...", file=sys.stderr)
                sys.exit(2)
        elif args.send_to:
            policy = {"type": "p2pkh", "address": args.send_to}
        if args.lock_until is not None:
            if policy is None:
                print("✗ --lock-until нужен получатель (--send-to или --multisig)",
                      file=sys.stderr)
                sys.exit(2)
            policy = {"type": "timelock", "not_before": int(args.lock_until),
                      "inner": policy}
        if policy is None:
            print("✗ нужен --send-to или --multisig", file=sys.stderr)
            sys.exit(2)
        include = None
        if args.spend:
            include = []
            for item in args.spend:
                try:
                    txid, vout = item.split(":", 1)
                    include.append((txid.strip().lower(), int(vout)))
                except ValueError:
                    print("✗ --spend ждёт TXID:VOUT", file=sys.stderr)
                    sys.exit(2)
        sys.exit(send_coins(wallet, element_dir, args.send_to or "", amount_units,
                            fee_units, masters, confirmations,
                            to_policy=policy, secrets=secrets,
                            include=include))

    sys.exit(show(wallet, element_dir, confirmations, element))


if __name__ == "__main__":
    main()
