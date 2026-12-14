# Architecture map

One page for humans and AI agents: where things live, where to change them, and
what must not be broken. Russian version: [ru/ARCHITECTURE.md](../ru/ARCHITECTURE.md).

## Layers (imports go one way only)

```
core(0) <- protocol(1) <- chain(2), transport(2) <- wallet(3) <- worker(4), master(4) <- entry points
```

Checked by `test/test_imports.py` (no cycles, no legacy top-level imports). The
FastAPI edge lives inside the master layer as `dftnet/master/http/`: the package
can be imported without `src/master` on `sys.path`, and that directory is the
only place importing `fastapi`.

## Where to change what

| Task | File |
|---|---|
| Binary format, hashing, ids | `dftnet/protocol/{wire,hashing}.py` |
| Consensus constants, stages, dimensions, state size | `dftnet/protocol/consensus.py` |
| Block header rules | `dftnet/protocol/block.py` |
| Transactions, policies, fees, HTLC | `dftnet/protocol/tx.py` |
| Geometry from seed | `dftnet/protocol/geometry.py` |
| Ed25519, hybrid addresses, key ids | `dftnet/protocol/crypto.py` |
| Block zip, guarded reads, sizes | `dftnet/chain/store.py` |
| Block write, rollback, balances | `dftnet/chain/blocks.py` |
| UTXO views and queries | `dftnet/chain/{queries,files_views}.py` |
| Chain verification | `dftnet/chain/verify.py` |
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
| Template drawing (geometry, species) | `dftnet/protocol/geometry_v301.py` |
| Uploaded state files | `dftnet/master/states.py` |
| Block assembly and write | `dftnet/master/blocks.py` |
| Acceptance rules (multiplicity, ready keys) | `dftnet/master/acceptance.py` |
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

## Invariants

- Money is integer only; no floats in amounts or consensus values.
- The master never trusts worker numbers: it re-runs CP2K from the submitted state.
- Nothing enters the chain before its numbers were recomputed. A reorg keeps that
  rule and moves only the LOCK: pass 1 checks hashes, links and rules, pass 2
  reruns CP2K block by block WITHOUT the chain lock and without BUSY (the node
  keeps accepting work), pass 3 holds the lock just long enough to roll back and
  move the verified files in. A branch is charged once against the per-peer
  budget and once per block against the node budget.
- A state file is written to `blobs/` before any block references it; a blob is
  "used" only after the block passed its own verification.
- Limits (quotas, sizes, counts) are passed to modules on every call; modules do
  not read `CONFIG` or environment. The numeric limits of a node live in one
  `policy.NodeLimits` object (`policy.app_limits()`), which the admin API updates
  in place - a test or an operator cannot patch a name that the code no longer
  reads.
- Fork choice is node policy, not consensus: the branch with more VERIFIED work
  wins, where work is `sum(n_atoms^3)` above the common ancestor. Work counts
  only when CP2K recomputed that exact block on this node: a structurally
  fast-synced tail is provisional, so it can neither defend our chain nor give a
  branch the right to a reorg. A branch's claimed work buys it a deep check, not
  a switch - the same rule runs again under the lock after pass 2. Equal work
  keeps the first-seen tip. A chain with another genesis
  (another `forkid`) is another branch from height 0: it is ranked the same way
  and may replace the whole chain when it is heavier. A competing branch is kept as headers (bounded:
  8 branches, 64 headers, 24 h) and is never written or served as chain data
  before its numbers were recomputed.
- One entity, one way to reach it: no aliases between `main` and modules.

## Logging

One line per event, from `dftnet/core/log.py`:

```
log.event("[Master] OK ready result ...", event="submit.accept",
          worker=w_id, task=sid)
```

The default output is a human-readable sentence. `CP2K_LOG_JSON=1`
turns every line into one NDJSON object (`ts`, `level`, `event`, `code`, the
fields, `msg`), so a long run can be grepped and counted instead of read;
`CP2K_LOG_LEVEL=warn` drops the info lines. Event names are stable dotted
identifiers (`submit.accept`, `reorg.switched`, `task.issued`, `mempool.trimmed`):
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

Migration is incremental: the modules that decide (submit, blocks, sync, tasks,
mempool, blobs, frames, policy, the routes) are done; CLI report output
(`wallet`, `master-cli`, `worker` banners) stays `print()` on purpose - it is UI,
not an event.

## Architecture ratchet

`test/test_architecture.py` fails when `src/master/main.py` grows, a function gets
longer than the recorded maximum, the alias/wrapper count grows, or `dftnet`
imports the entry point. After a successful refactoring commit lower the baseline:

```
python3 test/test_architecture.py --update
```

## Tests (in the container)

```
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_zero_trust.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/attack_suite.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_secure.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/check_project.py --no-cp2k'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_imports.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_architecture.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_logs.py'
```
