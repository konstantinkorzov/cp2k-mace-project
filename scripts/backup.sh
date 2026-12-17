#!/usr/bin/env bash
# Backup one node: chain + blobs + wallets + template queue + status + config.
#
#   scripts/backup.sh [--out DIR] [--results DIR]
#
# Writes DIR/cp2k-mace-backup-<UTC timestamp>.tar.gz with:
#   results/            the whole results root (chain blocks/blobs/templates,
#                       node keys, wallets, status and trust json files)
#   src/config.json     node/system configuration (needed to derive the genesis)
#   src/worker.json     worker-local settings (if present)
# logs/ are not included (they are recreated); temp files (*.tmp) are skipped.
# The archive holds secrets (encrypted wallet files, node keys): mode 600,
# keep it off the node.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="$ROOT/backups"
RESULTS="$ROOT/results"
while [ $# -gt 0 ]; do
  case "$1" in
    --out) OUT="$2"; shift 2 ;;
    --results) RESULTS="$2"; shift 2 ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

mkdir -p "$OUT"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
archive="$OUT/cp2k-mace-backup-$stamp.tar.gz"
members=()
if [ -d "$RESULTS" ]; then
  abs_results="$(cd "$RESULTS" && pwd)"
  case "$abs_results" in
    "$ROOT"/*) members+=("${abs_results#"$ROOT"/}") ;;
    *) echo "results dir must be inside the project ($ROOT)" >&2; exit 1 ;;
  esac
fi
if [ -f "$ROOT/src/config.json" ]; then
  members+=("src/config.json")
fi
if [ -f "$ROOT/src/worker.json" ]; then
  members+=("src/worker.json")
fi
if [ ${#members[@]} -eq 0 ]; then
  echo "nothing to back up (no results/config)" >&2
  exit 1
fi

tmp="$archive.tmp"
tar --exclude='*.tmp' --exclude='*.pyc' --exclude='__pycache__' \
    -czf "$tmp" -C "$ROOT" "${members[@]}"
chmod 600 "$tmp"
mv "$tmp" "$archive"
sum="$(sha256sum "$archive" | awk '{print $1}')"
printf '%s  %s\n' "$sum" "$(basename "$archive")" > "$archive.sha256"
n="$(tar -tzf "$archive" | wc -l | tr -d ' ')"
echo "backup: $archive ($n entries, $(du -h "$archive" | cut -f1))"
echo "sha256: $sum"
