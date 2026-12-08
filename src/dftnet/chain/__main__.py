"""Verify the block chain of one element directory, or install a snapshot.

    python3 -m dftnet.chain results/Cu
    python3 -m dftnet.chain results/Cu --install-snapshot utxo-002500.json [--trust]

Exit code 0 when the chain is intact (or the snapshot is installed), 1 when it
is not: the tool is meant to be used from a script or a CI step, not only read
by eye. The report is JSON, so `used_blobs` (a set) is printed as a sorted list -
it used to raise `TypeError: Object of type set is not JSON serializable` on
every call.

`--install-snapshot` is the deliberate operator action: the snapshot is checked
against the header of the block on disk and, unless `--trust` says otherwise,
the block must already be DFT-verified on this node (`dft_status.json`). A
snapshot proves the SET matches the header, not that the history is real;
trusting a foreign history needs an anchor, which `--trust` states explicitly.
"""

import argparse
import json
import os

from . import apply_snapshot, verify_chain


def _verified_status(element_dir: str):
    """The local verification map as an `is_verified` object (or all-False)."""
    path = os.path.join(element_dir, "dft_status.json")
    try:
        with open(path, encoding="utf-8") as f:
            blocks = (json.load(f) or {}).get("blocks") or {}
    except (OSError, ValueError):
        blocks = {}

    class _Status:
        def is_verified(self, seq: int, block_id: str) -> bool:
            rec = blocks.get(str(int(seq))) or {}
            return (bool(rec.get("verified"))
                    and str(rec.get("block_id")) == str(block_id))

    return _Status()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Verify or repair an element chain")
    ap.add_argument("element_dir", help="element directory, e.g. results/Cu")
    ap.add_argument("--install-snapshot", metavar="FILE",
                    help="install a verified /utxo/snapshot JSON into the index")
    ap.add_argument("--trust-snapshot", action="store_true",
                    help="install even if this node did not verify block N "
                         "(an explicit trust anchor)")
    args = ap.parse_args(argv)

    if args.install_snapshot:
        try:
            with open(args.install_snapshot, encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, ValueError) as e:
            print(json.dumps({"ok": False, "problems": [f"snapshot: {e}"]}))
            return 2
        result = apply_snapshot(args.element_dir, doc,
                                status=_verified_status(args.element_dir),
                                allow_unverified=args.trust_snapshot)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    element = os.path.basename(os.path.normpath(args.element_dir))
    result = verify_chain(args.element_dir, element)
    report = dict(result)
    report["used_blobs"] = sorted(result.get("used_blobs") or ())
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
