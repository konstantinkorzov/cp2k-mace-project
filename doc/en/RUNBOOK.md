# Runbook: operating a master / worker node

This is the operator checklist for one node of the CP2K/MACE network. Paths are
relative to the project root (in the container: `/workspace`).

## 1. Processes and roles

A node runs up to three processes (the panel starts and adopts them; one master
per node is enforced by the panel, not by consensus):

- **master** - `python3 src/master/main.py` (`--port`, `--results-dir`,
  `--reward-address` or a wallet). It serves the HTTP API, issues templates,
  verifies results with CP2K and builds blocks.
- **worker** - `python3 src/worker/template_worker.py`, gets templates, runs
  CP2K and submits results; its outbox lives in `results/templates`.
- **panel** - `node src/webserver/index.js` (HTTPS on 8443 by default), a thin
  front end for starting/stopping processes, wallet, config and status.

One process serves one role; wallets and node keys live outside the chain
directory (`results/wallets`, `results/.wallet`, `results/node`). The chain is
`results/<system>/` (`blocks/`, `blobs/`, `index.db`, `templates/`).

## 2. Start, stop, restart

- Container entry point: `scripts/container_start.sh` (environment:
  `MASTER_REWARD_ADDRESS` or legacy `MASTER_WALLET`/`MASTER_PASSWORD`,
  `WORKER_REWARD_ADDRESS`/`WORKER_MASTERS`, `RESULTS_DIR`, `MASTER_PORT`,
  `START_PANEL`).
- Run the container with `--restart unless-stopped` and log rotation
  (`--log-opt max-size=50m --log-opt max-file=5`); the panel page and the
  master log are also written under `logs/` (`master.log`, `master.stdout.log`,
  `panel.log`, `worker.log`).
- Stop: panel "Stop" button or `kill <pid>`; a stopped master writes
  `results/main.status.json` (`state: stopped`, `exit_code`).
- Restart the master after changing `src/config.json` / `src/worker.json`: the
  panel blocks settings while a master is running (the API does too).
- Logs are NDJSON or plain sentences via `dftnet.core.log`; check
  `logs/audit_full_check.log` and `logs/check_project.log` for the last checks.

## 3. Monitoring

Two loopback-only endpoints (same rule as the admin API; a request behind a
proxy that adds `X-Forwarded-For` is treated as external and gets 403):

- `GET http://127.0.0.1:<port>/health` - JSON: `protocol`, `element`,
  `height`, `head_block_id`, `head_block_age_sec`, `paused`, `peers_total`,
  `peers_healthy`, `peer_max_height`, `template {pending,active,verifying}`,
  `blocks_without_blob`, `disk_free_bytes`, `disk_total_bytes`, `alerts`.
- `GET http://127.0.0.1:<port>/metrics` - Prometheus text:
  `cp2k_chain_height`, `cp2k_head_block_age_seconds`, `cp2k_peers_total`,
  `cp2k_peers_healthy`, `cp2k_peer_max_height`, `cp2k_template_pending`,
  `cp2k_template_active`, `cp2k_template_verifying`, `cp2k_paused`,
  `cp2k_blocks_without_blob`, `cp2k_disk_free_bytes`, `cp2k_disk_total_bytes`,
  `cp2k_alert_*` and `cp2k_info{protocol,element}`.

Alerts (a gauge per name, 1 when it fires):

| alert | when | first action |
|---|---|---|
| `chain_stalled` | head block older than `HEALTH_STALL_SEC` (default 3600 s) and height > 1 | check master log, peers, `template` queue; missing peers/workers |
| `master_behind` | a peer height from the last ping is above the local height | check `/admin/sync`, network; wait for sync or run it |
| `queue_depth` | `pending` template results >= `HEALTH_QUEUE_HIGH` (default 20) | CP2K verification slow/stuck; check `logs/scf_stats.jsonl` |
| `disk_free` | free space in the results dir < `HEALTH_LOW_DISK_BYTES` (default 1 GiB) | free space, check blob GC, logs |

Example scrape config:

```yaml
scrape_configs:
  - job_name: cp2k-master
    static_configs:
      - targets: ["127.0.0.1:8000"]
```

A fresh chain at height 1 does not fire `chain_stalled` (the genesis time is a
consensus constant, not a mining time). After a fork, at height >= 2 the
`chain_stalled` alert stays on until the head time catches up with the clock:
every block written by an updated master advances it by
`BLOCK_TIME_CATCH_UP_STEP_SEC = 23 * 3600` s (23 h, inside the 1-day
consensus bound; a multi-day lag catches up in a handful of blocks, about 4
blocks from 3.5 days). Old masters keep writing `prev + 600 s` from the new
prev, so their blocks do not roll the step back. `BLOCK_TIME_CATCH_UP_SEC =
6 * 3600` is the separate marker that keeps catch-up steps out of the
difficulty measurement. This is expected, not a fault.

Temporary operator check: `python3 src/master/master-cli.py min-size on`
(or `touch <results_root>/master.min_size`) disables the 50/25/25 roll and
makes this master always offer the floor of the allowed window - the minimum
size the network accepts (schedule + quota, currently 8; the floor is NOT
bypassed, so other masters accept such results). The marker is read on every
offer, so `master-cli.py min-size off` returns to the normal roll on the next
`/get-template` with no restart; `min-size status` shows the state. Finish or
drop in-flight offers before switching it off if the floor may have risen.
A custom results root: `--results-dir DIR` or env `MASTER_RESULTS_DIR`.

### Blob retention and replication

- State files live in `results/<system>/blobs/<sha>.wfn` (content addressed,
  optionally gzip). A file referenced by a canonical block is never deleted by
  the GC. Unreferenced files (a rejected block, a rolled-back branch) are
  removed after `BLOB_PENDING_SEC` (60 s) or `BLOB_ORPHAN_SEC` (1800 s); the GC
  runs every 120 s. `BLOBS_MAX_BYTES` (64 GiB) is a soft budget: exceeding it
  logs `blobs.over_budget` but used blobs are never deleted.
- When a block synced from a peer needs a state file, `/chain/blob/<sha>`
  answers 404 ("I do not have blob X") and the master asks the next configured
  peer from `cfg["peers"]`; every download is checked against the sha256 in
  the block header, so a lying peer cannot plant a different state.
- `blocks_without_blob` (`cp2k_blocks_without_blob`) counts referenced state
  files that are not on disk. These blocks are re-queued by the lazy verifier
  (re-download + CP2K re-run); a growing number means peers lost/pruned blobs
  or downloads keep failing.

## 4. Upgrades and rollback

1. Back up first (see `BACKUP.md`): `scripts/backup.sh`.
2. Publish a signed tag from the release branch: `scripts/publish.sh v30.1.N`
   (signs with `~/.ssh/release_ed25519`; see `doc/en/PUBLISHING.md`).
3. Update every node together from the panel (signature verified) or
   `scripts/panel_update.sh`; all nodes must run the same protocol version.
   Local panel settings (`src/config.json`, `src/worker.json`) are kept across
   the update: the script saves them, checks out the release and merges the
   saved values over the new files (new release keys and help texts win).
   Local edits to other tracked files still refuse the update.
4. Restart the master/worker; the panel shows the protocol version.
5. Cross-build check: `scripts/cross_build_check.sh [IMAGE_A] [IMAGE_B]`
   computes the tiny H2O n=3 v8 case on one CP2K build, accepts the WFN on the
   other and requires |dE| <= 0.02 eV (peer tolerance); run it when a new CP2K
   base image is introduced. CI also has a `production-image` job that builds
   the Dockerfile (CP2K base pinned by digest) and runs the full
   `check_project` with CP2K inside it.
6. Rollback: stop the processes, restore the previous backup archive (and
   `src/config.json`), check out the previous tag, start again. Old blocks of
   another protocol version are a different network.

## 5. Fork / new genesis

A genesis is derived from `src/config.json` (`system`, `charge`,
`atom_diameter`/chemistry) and the consensus profile (`eps_scf`, Hamiltonian).
Changing the profile or system changes the genesis id: peers on the old chain
are another network.

1. Stop master and worker on every node.
2. Archive the old chain directory (never delete it):
   `mv results/<system> results/archive/<system>-<reason>-<date>` and move the
   old worker outbox `results/templates` the same way.
3. Update `src/config.json` on every node (identical system fields!).
4. Start the master: on an empty chain it writes block 1 (genesis) and prints
   `Genesis: seeded block 1 <id>...`; the chain integrity check must pass.
5. Verify: `/health` height 1, `/admin/chain?verify=true`, then let workers and
   templates produce block 2.

## 6. Incidents

- **Chain integrity failure at start** (`FAIL chain is damaged`): stop and
  restore the chain directory from the last backup; do not delete `index.db`
  blindly (it is derived, but a damaged block file is not).
- **Master behind peers**: check `/admin/peers`, `/admin/sync`; a peer that
  times out is quarantined temporarily; a foreign genesis is ignored.
- **CP2K verification keeps failing**: check `logs/scf_stats.jsonl` (strategy,
  outcome, reason) and the last `.out` under `results/<system>/`; a killed CP2K
  (OOM/SIGKILL) is not a verdict on the block.
- **Wallet/key mistakes**: wallet files are encrypted (Argon2id + AEAD) and
  bound to the address; wrong password is refused. Node keys are in
  `results/node/<role>-<name>.json` (0600). Rebuilt node: re-pin its new key
  from the panel after confirming the old/new pair.
- **Workers get no templates** ("[Worker] no template: rejected: cp2k profile
  is not valid ..."): the master's `src/config.json` `cp2k_profile` has
  non-canonical JSON number spellings (`4` instead of `4.0`); the profile is
  compared by exact type because it is hashed. The current master normalises
  those integers and validates the profile at startup (a really invalid
  profile stops the start with `cp2k_profile is not valid: ...`); on an older
  master stop it and fix the floats in `src/config.json`.
- **Admin API**: loopback only, or `MASTER_ADMIN_TOKEN` in `X-Admin-Token`
  (plain HTTP - keep it on a trusted network or behind TLS).

## 7. Security checklist

- `src/config.json` and `src/worker.json` are trusted local files; keep the
  owner/permissions (the panel preserves the file owner when saving).
- Do not expose `/admin/*` or the monitoring endpoints beyond loopback; the
  panel binds `0.0.0.0` by default (`PANEL_BIND=127.0.0.1` or a firewall).
- Backups contain node keys and encrypted wallets: `0600`, copy off the node.
