# Backup and restore

> [README](../../README.md) · [Runbook](RUNBOOK.md) · [Publishing](PUBLISHING.md)

This document describes the data that must be backed up, the snapshot procedure
and the restore drill for a node.

## 1. Data to back up

Everything a node cannot recreate from git lives in `results/` (git-ignored):

- `results/<system>/` - the chain: `blocks/` (zip blocks), `blobs/` (WFN
  state files), `index.db` (derived index), `templates/`, `incoming/`,
  `rollback/`, `.verified.json`;
- `results/node/` - node transport keys (`<role>-<name>.json`, 0600);
- `results/wallets/`, `results/.wallet/` - encrypted wallet files and the
  wallet chain view;
- `results/*.json` - `main.status.json`, `master_trust.json`,
  `worker_trust.json`, `peers.json`, `peers_candidates.json`,
  `workers_history.json`, `panel_masters.json`;
- `results/templates/` - worker outbox and quota;
- `results/webui.db` - panel database;
- `src/config.json` and `src/worker.json` - system, node and worker settings
  (the genesis id is derived from `config.json`, so a restore without it can
  produce a different chain identity).

Logs (`logs/`) are not backed up; they are recreated.

## 2. Snapshot procedure

```bash
scripts/backup.sh                 # -> backups/cp2k-mace-backup-<UTC>.tar.gz
scripts/backup.sh --out /mnt/usb  # another directory
scripts/backup.sh --results results   # explicit results root (inside project)
```

The archive contains `results/`, `src/config.json` and (when present)
`src/worker.json`; temp files (`*.tmp`), `__pycache__` and `*.pyc` are skipped.
Next to the archive the script writes `<archive>.sha256`.

The archive holds secrets (node keys, encrypted wallets). It is created with
mode `0600`; copy it off the node and do not put it in a public place.

Retention: keep at least one archive before every upgrade or fork, and daily
archives for the last week (a chain + blob set is small: a few MB per node
today, but count the blobs when it grows).

## 3. Restore drill

1. Stop the master, worker and panel on the node.
2. Verify the archive checksum and contents:

   ```bash
   sha256sum -c backups/cp2k-mace-backup-<stamp>.tar.gz.sha256
   tar -tzf backups/cp2k-mace-backup-<stamp>.tar.gz | head
   ```

3. Extract over the project root (the archive paths are relative to it):

   ```bash
   tar -xzf backups/cp2k-mace-backup-<stamp>.tar.gz -C /workspace
   ```

   If the node has a newer `results/`, move it aside first
   (`mv results results.before-restore`), never overwrite a live chain in place.

4. Check the chain:

   ```bash
   python3 - <<'PY'
   import os, sys
   sys.path.insert(0, "src")
   from config_loader import Config
   from i18n import tr
   from dftnet.master import config_load
   from dftnet import chain
   cfg = config_load.load(Config.load("src/config.json"), "results", tr=tr)
   blocks = chain.list_blocks(cfg["output_dir"])
   print("blocks:", len(blocks), "head:", blocks[-1]["seq"] if blocks else 0)
   print("forkid:", (chain.forkid(cfg["output_dir"]) or "")[:16])
   PY
   ```

   or start the master and check `/admin/chain?verify=true`.
5. Restore file owner/permissions if needed (the chain belongs to the node
   user; node keys `results/node/*.json` must stay `0600`), then start the
   master and worker.
6. Confirm `/health`: `height` matches the backup and no `chain_stalled` alert
   for a chain that was current when the backup was taken.

## 4. Notes

- On a fork or a new genesis, archive the old chain directory
  (`results/archive/<system>-<reason>-<date>`) instead of deleting it; the same
  goes for the old `results/templates` outbox.
- The `index.db` is derived: it is rebuilt from `blocks/` when stale. A corrupt
  index is not a reason to discard the blocks.
- Wallet passphrases are never stored in backups; without them the encrypted
  wallet files cannot be opened.
