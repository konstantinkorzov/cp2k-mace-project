# Architecture overview

> [README](../../README.md) · [Whitepaper](WHITEPAPER.md) · [Consensus](CONSENSUS.md) ·
> [Threat model](THREAT_MODEL.md)

This document provides a map of the codebase: where components are located,
where changes should be made, and which properties must be preserved. Russian
version: [ru/ARCHITECTURE.md](../ru/ARCHITECTURE.md).

## 1. Layer structure (imports are unidirectional)

```
core(0) <- protocol(1) <- chain(2), transport(2) <- wallet(3) <- worker(4), master(4) <- entry points
```

The layer structure is verified by `test/test_imports.py` (no cycles and no
top-level facades). The FastAPI boundary resides inside the master layer as
`dftnet/master/http/`: the package can be imported without `src/master` on
`sys.path`, and that directory is the only place that imports `fastapi`.

## 2. Component map

| Task | File |
|---|---|
| Binary format, hashing, ids | `dftnet/protocol/{wire,hashing}.py` |
| Consensus constants, stages, dimensions, state size | `dftnet/protocol/consensus.py` |
| Block header rules | `dftnet/protocol/block.py` |
| Transactions, policies, fees, HTLC | `dftnet/protocol/tx.py` |
| Ed25519, hybrid addresses, key ids | `dftnet/protocol/crypto.py` |
| Block zip, guarded reads, sizes | `dftnet/chain/store.py` |
| Block write, rollback, balances | `dftnet/chain/blocks.py` |
| UTXO views and queries | `dftnet/chain/{queries,files_views}.py` |
| Chain verification | `dftnet/chain/verify.py` |
| Checkpoints: pinned prefix verified by block hashes | `dftnet/chain/checkpoints.py` |
| Block times and the atom-count schedule | `dftnet/chain/schedule.py` |
| SQLite index: public API and block cache | `dftnet/chain/index.py` |
| Index connection, schema, meta counters | `dftnet/chain/index_db.py` |
| Applying transactions to UTXO, rebuilds | `dftnet/chain/index_utxo.py` |
| UTXO commitment: Patricia trie, snapshot and proofs | `dftnet/chain/utxo_commit.py` |
| Trie nodes, keys, incremental updates, path proofs | `dftnet/chain/utxo_trie.py` |
| Tx builders and signing | `dftnet/chain/txbuild.py` |
| Public chain API | `dftnet/chain/__init__.py` (`python3 -m dftnet.chain <dir>`) |
| Secure envelope, HTTP client, node identity key | `dftnet/transport/` |
| Keys, wallet operations, panel adapter | `dftnet/wallet/` |
| CP2K input template, cell and kinds rendering | `dftnet/worker/cp2k_input.py` |
| Starting CP2K: argv/env, build fingerprint, run loop | `dftnet/worker/cp2k_run.py` |
| Acceptance run (state → E/forces) and E_iso reference | `dftnet/worker/cp2k_verify.py` |
| Structure loop, fail cache, result records | `dftnet/worker/cp2k.py` |
| CP2K log/forces/SCF parsing | `dftnet/worker/cp2k_log.py` |
| Template compute: run_task over a draw | `dftnet/worker/runner.py`, `dftnet/worker/template_compute.py` |
| Template client: offers, outbox, delivery | `dftnet/worker/template_client.py`, `dftnet/worker/template_runner.py` |
| Worker client: registration, state upload, heartbeat | `dftnet/worker/client.py` |
| Master state (registries, locks) | `dftnet/master/state.py` (`app_state()`) |
| Mempool storage/policy | `dftnet/master/mempool.py` (`app_mempool()`) |
| Blob bookkeeping and GC | `dftnet/master/blobs.py` |
| Worker registry and sessions | `dftnet/master/workers.py` |
| Templates: offers, acceptance, queue | `dftnet/master/templates.py`, `dftnet/master/template_service.py` |
| Template drawing (geometry, species; version dispatch) | `dftnet/protocol/geometry.py` (`geometry_v301.py`, `geometry_v8.py`) |
| Uploaded state files | `dftnet/master/states.py` |
| Block assembly and write | `dftnet/master/blocks.py` |
| Acceptance helpers (multiplicity, species, verdict) | `dftnet/master/acceptance.py` |
| State-file verification: master rerun, geometry binding, nao, verdict | `dftnet/master/verification.py` |
| HTTP routes, wiring | `src/master/main.py` (shrinking) |
| Startup gates and report (charge, chemistry, build, wallet, chain) | `src/master/startup.py` (`StartupContext`) |
| Peer liveness (last answer, failures) | `dftnet/master/peers.py` (`app_peers()`) |
| Peer block acceptance: gates, blob, CP2K rerun, write | `dftnet/master/peer_blocks.py` |
| Reorg: ancestor search, branch precheck, apply under the lock | `dftnet/master/reorg.py` |
| Competing branches: headers, work, first-seen | `dftnet/master/forks.py` |
| Catch-up, fork handling, the three reorg passes | `dftnet/master/sync.py` |
| Gossip: candidate addresses and their caps | `dftnet/master/gossip.py` |
| Mempool sync: tx push to peers, tx pull from peers | `dftnet/master/tx_gossip.py`, `dftnet/master/tx_pull.py` (`Puller`) |
| Peer HTTP and the signed hello check | `dftnet/master/peer_http.py` |
| Public chain routes (/chain/*, /utxo/*, /tx/mempool, /tx/by-id) | `dftnet/master/http/chain_routes.py` (`ChainContext`) |
| Admin API (/admin/*) | `dftnet/master/http/admin_routes.py` (`AdminContext`) |
| FastAPI app object, request bodies | `dftnet/master/http/app.py` |
| Panel | `src/webserver/` |

## 3. Invariants

- Monetary amounts are integers only; no floating-point values appear in amounts
  or consensus parameters.
- The master does not trust numerical results reported by workers: it re-runs
  CP2K from the submitted electronic state.
- No data enters the chain before its numerical results have been recomputed.
  Reorganisation preserves this rule and moves only the write lock: pass 1
  verifies hashes, links and rules; pass 2 re-runs CP2K block by block without
  holding the chain lock and without setting the busy state (the node continues
  to accept work); pass 3 acquires the lock only for the time required to roll
  back and move the verified files. A branch is charged once against the
  per-peer budget and once per block against the node budget.
- A state file is written to `blobs/` before any block references it; a blob is
  considered used only after the block has passed its own verification.
- Limits (quotas, sizes, counts) are passed to modules on every call; modules do
  not read `CONFIG` or environment variables. The numerical limits of a node
  reside in a single `policy.NodeLimits` object (`policy.app_limits()`), which
  the admin API updates in place, so a test or an operator cannot modify a name
  that the code no longer reads.
- Fork choice is node policy rather than consensus: the branch with greater
  verified work wins, where work is `sum(n_atoms^3)` above the common ancestor.
  Work is counted only when CP2K has recomputed that exact block on this node; a
  structurally synchronised tail is provisional and can neither defend the local
  chain nor justify a reorganisation. Claimed work of a branch buys a deep
  check, not a switch; the same rule is applied again under the lock after pass
  2. Equal work retains the first-seen tip. A chain with another genesis
  (another `forkid`) is a branch from height 0: it is ranked in the same way and
  may replace the whole chain when it is heavier. A competing branch is stored
  as headers only (bounded to 8 branches, 64 headers and 24 hours) and is never
  written or served as chain data before its numerical results have been
  recomputed.
- One entity, one access path: there are no aliases between `main` and modules.

## 4. Logging

One line per event, from `dftnet/core/log.py`:

```
log.event("[Master] template result queued ...", event="template.result",
          worker=w_id, template=template_hash)
```

The default output is a human-readable sentence. `CP2K_LOG_JSON=1`
turns every line into one NDJSON object (`ts`, `level`, `event`, `code`, the
fields, `msg`), so a long run can be grepped and counted instead of read;
`CP2K_LOG_LEVEL=warn` drops the info lines. Event names are stable dotted
identifiers (`template.result`, `block.written`, `reorg.switched`, `mempool.trimmed`):
a search is a query, not a guess. The sink never raises - a broken field degrades
to `str()`, and a failing stream is ignored.

`test/test_logs.py` keeps the `print()` count in `src/` from growing and refuses
a module that mixes `print()` with the sink. It also counts **silent exception
handlers** - `except` whose body is only `pass`, `continue` or `return None` - and
that number may only go down: a silent handler is fine for cleanup (removing a
temp file), but not where the failure changes a decision, because then the node
keeps running on a guess. Two real bugs came from exactly this: a swallowed
`NameError` disabled the per-IP registration limit, and a missing `getattr` broke
`sync.reorg_locked`.

The modules that decide (templates, blocks, sync, mempool, blobs, frames, policy
and the routes) log events; CLI report output (`wallet`, `master-cli`, worker
banners) stays `print()` on purpose - it is UI, not an event.

## 5. Architecture ratchet

`test/test_architecture.py` fails when `src/master/main.py` grows, a function gets
longer than the recorded maximum, the alias/wrapper count grows, or `dftnet`
imports the entry point. After a successful refactoring commit lower the baseline:

```
python3 test/test_architecture.py --update
```

## 6. Tests (in the container)

```
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_zero_trust.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/attack_suite.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_secure.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/check_project.py --no-cp2k'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_imports.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_architecture.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_logs.py'
```
