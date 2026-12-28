#!/usr/bin/env python3
"""
master-cli.py - manage a running master (main.py) from the console.

The master runs in the background (FastAPI), the CLI talks to its admin API:

    status            queue, workers and settings
    queue             a short queue summary
    workers           worker list with their active tasks
    config list       show mutable settings
    config get KEY    a setting value
    config set KEY V  change a setting (and save it to config.json)
    pause             stop issuing tasks
    resume            resume issuing tasks
    min-size on|off|status
                      temporary: always offer the smallest allowed size (floor)
    chain [--verify]  element chain blocks (with an integrity check)
    node-keys         transport keys (x25519/ed25519 fingerprints)

Examples:
    python3 src/master/master-cli.py status
    python3 src/master/master-cli.py config set verbose_cp2k false
    python3 src/master/master-cli.py pause
    python3 src/master/master-cli.py min-size on
    python3 src/master/master-cli.py min-size off
    python3 src/master/master-cli.py chain --verify

Master address: --url (or MASTER_URL), default http://127.0.0.1:8000.
If the master runs with MASTER_ADMIN_TOKEN, pass --token (or the same env).
"""

import argparse
import json
import os
import sys

# Layout: this file lives in src/<role>/, while the shared modules (chain,
# consensus, cp2k_runner, crypto...) are in the src root. The entry point adds
# the root and the sibling packages so that bare imports (import chain, import
# wallet_store...) work both when running `python3 src/<role>/<file>.py` and
# when importing from another package.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "master"), os.path.join(_ROOT, "worker"),
           os.path.join(_ROOT, "wallet")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import requests

DEFAULT_URL = os.environ.get("MASTER_URL", "http://127.0.0.1:8000")
DEFAULT_TOKEN = os.environ.get("MASTER_ADMIN_TOKEN", "")


def _request(args, method: str, path: str, **kwargs):
    base = args.url.rstrip("/")
    # The admin token travels in a header: over plain HTTP anyone on the path
    # can take it. Outside loopback we require https (or explicit
    # --allow-plaintext).
    host = base.split("://", 1)[-1].split("/", 1)[0].split(":")[0].lower()
    if (base.lower().startswith("http://")
            and host not in ("127.0.0.1", "localhost", "::1", "[::1]")
            and not getattr(args, "allow_plaintext", False)):
        print(f"FAIL {base}: admin token over plain HTTP outside localhost. "
              f"Use https://... or --allow-plaintext (deliberately).",
              file=sys.stderr)
        sys.exit(2)
    url = base + path
    params = dict(kwargs.pop("params", {}))
    if args.token:
        # a header, not ?token=: the query ends up in logs and proxy history
        headers = dict(kwargs.pop("headers", {}) or {})
        headers["X-Admin-Token"] = args.token
        kwargs["headers"] = headers
    timeout = kwargs.pop("timeout", args.timeout)
    try:
        resp = requests.request(method, url, params=params, timeout=timeout, **kwargs)
    except requests.RequestException as e:
        print(f"FAIL master is unreachable at {url}: {e}", file=sys.stderr)
        sys.exit(2)
    if resp.status_code >= 400:
        print(f"FAIL HTTP {resp.status_code}: {resp.text}", file=sys.stderr)
        sys.exit(1)
    try:
        return resp.json()
    except ValueError:
        return resp.text


def _print_table(rows, headers):
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(str(cell)))
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    print(line)
    print("  ".join("-" * w for w in widths))
    for row in rows:
        print("  ".join(str(c).ljust(widths[i]) for i, c in enumerate(row)))


def cmd_status(args):
    data = _request(args, "GET", "/admin/status")
    print(f"Element     : {data['element']} ({data['potential']})")
    print(f"Paused      : {'YES' if data['paused'] else 'no'}")
    print(f"Queue       : pending={data['pending']} active={data['active']} "
          f"verifying={data['verifying']} completed={data['completed']} failed={data['failed']}")
    print(f"Workers     : {len(data['workers'])}")
    if data["workers"]:
        rows = [(w["worker_id"], w["name"] or "-", (w["pubkey"] + "...") if w["pubkey"] else "-",
                 w["active_task"] or "-", w["age_sec"] if w["age_sec"] is not None else "-")
                for w in data["workers"]]
        print()
        _print_table(rows, ["worker", "name", "pubkey", "task", "age,s"])
    print("\nSettings:")
    for k, v in data["config"].items():
        print(f"  {k} = {v!r}")


def cmd_queue(args):
    data = _request(args, "GET", "/queue-status")
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_workers(args):
    data = _request(args, "GET", "/admin/status")
    if not data["workers"]:
        print("No workers")
        return
    rows = [(w["worker_id"], w["name"] or "-",
             (w["pubkey"] + "...") if w["pubkey"] else "-",
             w["active_task"] or "-", w["age_sec"] if w["age_sec"] is not None else "-")
            for w in data["workers"]]
    _print_table(rows, ["worker", "name", "pubkey", "task", "age,s"])


def cmd_config(args):
    if args.action == "list":
        data = _request(args, "GET", "/admin/config")
        rows = [(k, v["value"], v["type"]) for k, v in data.items()]
        _print_table(rows, ["key", "value", "type"])
    elif args.action == "get":
        data = _request(args, "GET", "/admin/config")
        if args.key not in data:
            print(f"FAIL no setting {args.key!r}; available: {sorted(data)}", file=sys.stderr)
            sys.exit(1)
        print(data[args.key]["value"])
    elif args.action == "set":
        if args.value is None:
            print("FAIL set needs a value: config set KEY VALUE", file=sys.stderr)
            sys.exit(2)
        res = _request(args, "POST", "/admin/config", json={"key": args.key, "value": args.value})
        print(f"OK {res['key']} = {res['value']!r}")


def cmd_pause(args):
    res = _request(args, "POST", "/admin/pause")
    print("Paused: tasks are no longer issued" if res.get("paused") else str(res))


def cmd_resume(args):
    res = _request(args, "POST", "/admin/resume")
    print("Resumed: issuing tasks again" if not res.get("paused") else str(res))


def cmd_chain(args):
    data = _request(args, "GET", "/admin/chain", params={"verify": str(args.verify).lower()})
    blocks = data.get("blocks", [])
    print(f"System {data.get('element') or data.get('system')}: {len(blocks)} block(s)")
    if blocks:
        _print_table([(b["seq"], b["system"], b["n_atoms"], b["name"]) for b in blocks],
                     ["seq", "element", "atoms", "file"])
    if args.verify:
        chk = data.get("chain", {})
        print()
        if chk.get("ok"):
            print(f"OK chain is intact ({chk.get('blocks')} block(s))")
        else:
            print("FAIL problems found:")
            for p in chk.get("problems", []):
                print("  -", p)


def cmd_keys(args):
    if args.action == "new":
        res = _request(args, "POST", "/admin/keys/new")
        k = res["key"]
        print(f"OK created key #{k['id']}: {k['address']}")
        print(f"  public_key : {k['public_key']}")
        print("  (the private key is encrypted with the password and stored in SQLite - not printed)")
        return

    data = _request(args, "GET", "/admin/keys")
    keys = data.get("keys", [])
    if args.action == "current":
        cur = [k for k in keys if k["id"] == data.get("current")]
        print(json.dumps(cur[0] if cur else {}, ensure_ascii=False, indent=2))
        return

    rows = [(k["id"], k["created_at"], k["address"],
             "<- coinbase" if k["id"] == data.get("current") else "") for k in keys]
    _print_table(rows, ["id", "created", "address", ""])


def cmd_node_keys(args):
    data = _request(args, "GET", "/admin/node-keys")
    print(json.dumps(data, ensure_ascii=False, indent=2))
    if data.get("x25519_fingerprint"):
        print(f"\nTrusted-master key (X25519): {data['x25519_fingerprint']}")
    if data.get("ed25519_fingerprint"):
        print(f"hello signing key (Ed25519): {data['ed25519_fingerprint']}")


def cmd_balances(args):
    data = _request(args, "GET", "/admin/balances")
    print(f"Confirmations: {data.get('confirmations')}")
    print("\nMaster:")
    if not data.get("master"):
        print("  (empty)")
    for addr, b in data.get("master", {}).items():
        print(f"  {addr[:16]}...  available {b['available']:>10.2f}  "
              f"pending {b['pending']:>7.2f}  total {b['total']:>10.2f}")
    print("\nWorkers:")
    if not data.get("workers"):
        print("  (empty)")
    for addr, b in data.get("workers", {}).items():
        print(f"  {addr[:16]}...  available {b['available']:>10.2f}  "
              f"pending {b['pending']:>7.2f}  total {b['total']:>10.2f}")


def cmd_passwd(args):
    import getpass
    old = getpass.getpass("Current master password: ")
    new = getpass.getpass("New password: ")
    again = getpass.getpass("Repeat the new password: ")
    if new != again:
        print("FAIL passwords do not match")
        return
    res = _request(args, "POST", "/admin/passwd", json={"old": old, "new": new})
    print("OK master password changed" if res.get("status") == "ok" else str(res))


def cmd_peers(args):
    if args.action == "list":
        data = _request(args, "GET", "/admin/peers")
        print(f"Height: {data.get('height')}")
        if not data.get("peers"):
            print("  (no peers)")
        for p in data.get("peers", []):
            print(f"  {p}")
    elif args.action == "add":
        if not args.peer_url:
            print("FAIL URL required: peers add http://host:port", file=sys.stderr)
            sys.exit(2)
        res = _request(args, "POST", "/admin/peers", json={"url": args.peer_url})
        print("OK peers:", ", ".join(res.get("peers", [])))
    elif args.action == "rekey":
        if not args.peer_url:
            print("FAIL URL required: peers rekey http://host:port [--confirm]",
                  file=sys.stderr)
            sys.exit(2)
        res = _request(args, "POST", "/admin/trust/rekey",
                       json={"url": args.peer_url, "confirm": bool(args.confirm)})
        print(f"old: {res.get('old') or '-'}")
        print(f"new: {res.get('new') or '-'}")
        if res.get("rekeyed"):
            print("OK the new node key is pinned; run: peers add", args.peer_url)
        elif res.get("needs_confirm"):
            print("The node key changed. Re-run with --confirm to accept the new key.")
        else:
            print("OK", res.get("message") or "")
    else:
        if not args.peer_url:
            print("FAIL URL required: peers remove http://host:port", file=sys.stderr)
            sys.exit(2)
        res = _request(args, "DELETE", "/admin/peers", params={"url": args.peer_url})
        print("OK peers:", ", ".join(res.get("peers", [])) or "(none)")


MIN_SIZE_MARKER = "master.min_size"


def _results_root(args) -> str:
    """Master results root for local-file commands (no HTTP needed)."""
    explicit = (getattr(args, "results_dir", None)
                or os.environ.get("MASTER_RESULTS_DIR"))
    if explicit:
        return os.path.abspath(os.path.expanduser(str(explicit)))
    project = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    return os.path.join(project, "results")


def cmd_min_size(args):
    """Temporary smallest-allowed-size switch: touch/remove the local marker.

    The mode keeps the network floor (schedule + quota) and only drops the
    50/25/25 roll: the master always offers the floor itself, so other
    masters accept the result. The marker is read on every /get-template, so
    the mode flips without a restart. Before `off`, finish or reset offers in
    flight if the floor may have risen since they were issued.
    """
    root = _results_root(args)
    path = os.path.join(root, MIN_SIZE_MARKER)
    if args.action == "status":
        print(f"min-size mode: {'ON' if os.path.exists(path) else 'OFF'} "
              f"({path})")
        return
    if args.action == "on":
        os.makedirs(root, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("1\n")
        os.replace(tmp, path)
        print(f"OK min-size mode is ON ({path}); the master picks it up "
              "on the next /get-template (it will offer the floor size only)")
        return
    if os.path.exists(path):
        os.remove(path)
    print(f"OK min-size mode is OFF ({path}); the master returns to the "
          "normal floor and 50/25/25 roll on the next /get-template")


def cmd_sync(args):
    data = _request(args, "POST", "/admin/sync", timeout=max(float(args.timeout), 600.0))
    cu = data.get("catch_up") or {}
    if not cu:
        print("Empty response")
        return 1
    print(f"Catch-up: height {cu.get('height')}, rounds {cu.get('rounds')}, "
          f"blocks accepted {cu.get('accepted')}")
    if not cu.get("ok"):
        print("FAIL could not catch up with the longest chain")
        return 1
    print("OK the local chain is not shorter than any reachable peer's")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Manage a running CP2K+MACE master",
        epilog=("Examples: status | config set verbose_cp2k false | pause | resume | "
                "keys new | balances | chain --verify | peers add http://host:8001 | sync"),
    )
    ap.add_argument("--url", default=DEFAULT_URL, help=f"master address (default {DEFAULT_URL})")
    ap.add_argument("--token", default=DEFAULT_TOKEN, help="admin token (if MASTER_ADMIN_TOKEN is set)")
    ap.add_argument("--timeout", type=float, default=10, help="request timeout, s")
    ap.add_argument("--allow-plaintext", action="store_true",
                    help="allow HTTP outside localhost (the token travels in the clear)")

    sub = ap.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="queue, workers, settings").set_defaults(func=cmd_status)
    sub.add_parser("queue", help="raw /queue-status (JSON)").set_defaults(func=cmd_queue)
    sub.add_parser("workers", help="worker list with their tasks").set_defaults(func=cmd_workers)

    p_conf = sub.add_parser("config", help="view and change settings")
    p_conf.add_argument("action", choices=["list", "get", "set"])
    p_conf.add_argument("key", nargs="?", help="setting name")
    p_conf.add_argument("value", nargs="?", help="new value (for set)")
    p_conf.set_defaults(func=cmd_config)

    sub.add_parser("pause", help="pause task issuing").set_defaults(func=cmd_pause)
    sub.add_parser("resume", help="resume task issuing").set_defaults(func=cmd_resume)

    p_chain = sub.add_parser("chain", help="element chain blocks")
    p_chain.add_argument("--verify", action="store_true", help="verify chain integrity")
    p_chain.set_defaults(func=cmd_chain)

    sub.add_parser("node-keys", help="transport keys (x25519/ed25519 fingerprints)").set_defaults(func=cmd_node_keys)
    p_keys = sub.add_parser("keys", help="master keys (SQLite)")
    p_keys.add_argument("action", choices=["list", "new", "current"])
    p_keys.set_defaults(func=cmd_keys)

    sub.add_parser("balances", help="master and worker balances").set_defaults(func=cmd_balances)
    sub.add_parser("passwd", help="change the master password").set_defaults(func=cmd_passwd)

    p_peers = sub.add_parser("peers", help="other masters (peers)")
    p_peers.add_argument("action", choices=["list", "add", "remove", "rekey"])
    p_peers.add_argument("peer_url", nargs="?", help="http://host:port")
    p_peers.add_argument("--confirm", action="store_true",
                         help="rekey: accept the new node key of a rebuilt peer")
    p_peers.set_defaults(func=cmd_peers)

    p_min = sub.add_parser(
        "min-size",
        help="temporary: always offer the smallest allowed size (the floor)")
    p_min.add_argument("action", choices=["on", "off", "status"])
    p_min.add_argument("--results-dir", default=None,
                       help="master results root (default MASTER_RESULTS_DIR "
                            "or <project>/results)")
    p_min.set_defaults(func=cmd_min_size)

    sub.add_parser("sync", help="pull blocks from peers (with DFT checks)").set_defaults(
        func=cmd_sync)

    return ap


def main():
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
