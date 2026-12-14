# TODO

## Current architecture

- The master and the worker are template-only: block 1 is the consensus genesis,
  every later block is a template block. The task queue, task worker and
  `submit-result` path are gone.
- The template worker keeps a local outbox and delivers a finished result to any
  master while its base is fresh; `/get-template`, `/submit-template-result` and
  streamed `/submit-state` are the worker API.
- Test suite is green on the offline and CP2K paths:
  `test_zero_trust` 551 checks, `attack_suite` 23, `check_project --no-cp2k`
  PASS=73, full `check_project` PASS=79.

## Next, in order

- [ ] **Monitoring:** `/health` + Prometheus-compatible `/metrics` on loopback and
  alerts (chain stalled, master behind peers, queue depth, free disk, block age).
- [ ] **Runbook and backup:** `doc/RUNBOOK.md` + `BACKUP.md`, snapshot script for
  chain + blobs + wallets + template queue + status + config, restore drill.
- [ ] **Blob retention/replication:** policy for recent state files, exchange
  "I do not have blob X" with peers, metric "blocks without a blob".
- [ ] **Durability:** `fsync` file and directory in the atomic writes (blocks,
  dft status, novelty index, wallet files); template queue backup on corrupt JSON.
- [ ] **CI on the production image:** run `check_project` on the pinned CP2K
  image (digest), include a cross-build acceptance check; `pip-audit` over hashed
  locks.
- [ ] **Typing ratchet:** widen mypy from `src/dftnet` to the whole `src/`.
- [ ] **Docker hygiene:** pin the image by digest; verify restart policy and log
  rotation on the live host.
- [ ] **Challenge/slashing:** parked design in `doc/en|ru/CHALLENGE.md`; not in the
  current protocol.

## Known operational notes

- A chain with another genesis is a different network: archive the old `results/<system>`
  directory before starting a node on a new genesis; wallets and node keys live
  outside the chain directory.
- The panel defaults to `0.0.0.0`; use `PANEL_BIND=127.0.0.1` or a firewall where
  appropriate.
- One master per node is enforced by the panel, not by consensus.
- The template worker supports both a reward address (default) and a wallet mode.
