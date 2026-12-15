#!/usr/bin/env python3
"""worker-cli.py - manage the worker's own files from the console or the panel.

The worker has no listening port: it is a client, so this CLI talks to its
files directly. The file it manages today is `results/worker_trust.json`, the
TOFU book of master node keys (the same role `master_trust.json` plays for a
master):

    trust list                         pinned master URLs and their keys (JSON)
    trust rekey --url URL              compare the pin with a verified /secure/hello
    trust rekey --url URL --confirm    accept the new key of a rebuilt master

The running worker reloads worker_trust.json when it changes on disk and drops
a stale hello cache on the first rejected envelope, so a re-pin takes effect
without a restart.

Output is JSON (the panel parses it; a human can read it too).

Examples:
    python3 src/worker/worker-cli.py trust list
    python3 src/worker/worker-cli.py trust rekey --url http://2.58.127.22:8000
    python3 src/worker/worker-cli.py trust rekey --url http://2.58.127.22:8000 --confirm
"""

import argparse
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))          # src/

from dftnet.master import peer_trust  # noqa: E402
from dftnet.transport import secure  # noqa: E402
from dftnet.worker import runner  # noqa: E402


def results_root(explicit: str | None = None) -> str:
    """The worker's results directory: --results-dir, env, worker.json, default."""
    if explicit:
        return os.path.abspath(str(explicit))
    worker_cfg = runner.load_worker_config(None) or {}
    rel = (os.environ.get("WORKER_RESULTS_DIR")
           or worker_cfg.get("results_dir") or "results")
    return os.path.join(runner.PROJECT_ROOT, str(rel))


def trust_path(explicit_results: str | None = None) -> str:
    """Path of the worker's TOFU book."""
    return os.path.join(results_root(explicit_results), "worker_trust.json")


def cmd_trust(args) -> int:
    path = trust_path(args.results_dir)
    store = secure.TrustStore(path)
    if args.action == "list":
        pins = [{"url": url, "key": key}
                for url, key in sorted(store.entries().items())]
        print(json.dumps({"ok": True, "path": path, "pins": pins},
                         ensure_ascii=False))
        return 0
    if not args.url:
        print(json.dumps({"ok": False, "reason": "url_required",
                          "error": "--url is required"},
                         ensure_ascii=False))
        return 2
    res = peer_trust.rekey(args.url, trust=store, confirm=bool(args.confirm))
    res["path"] = path
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("verified") and res.get("pinned") else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Manage the worker's files (master key pins)",
        epilog=("Examples: trust list | trust rekey --url http://host:8000 "
                "[--confirm]"))
    ap.add_argument("--results-dir", default=None,
                    help="worker results directory (default: worker.json/env)")
    sub = ap.add_subparsers(dest="command", required=True)
    p_trust = sub.add_parser("trust", help="master keys pinned by the worker")
    p_trust.add_argument("action", choices=["list", "rekey"])
    p_trust.add_argument("--url", default=None, help="master URL for rekey")
    p_trust.add_argument("--confirm", action="store_true",
                         help="accept the new node key of a rebuilt master")
    p_trust.set_defaults(func=cmd_trust)
    return ap


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
