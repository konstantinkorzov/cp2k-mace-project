# Architecture map

One page for humans and AI agents: where things live, where to change them, and
what must not be broken. Russian version: [ru/ARCHITECTURE.md](../ru/ARCHITECTURE.md).

## Layers (imports go one way only)

```
core(0) <- protocol(1) <- chain(2), transport(2) <- wallet(3) <- worker(4), master(4) <- entry points
```

Checked by `test/test_imports.py` (no cycles, no legacy top-level imports).

## Where to change what

| Task | File |
|---|---|
| Binary format, hashing, ids | `dftnet/protocol/{wire,hashing}.py` |
| Consensus constants, stages, dimensions, state size | `dftnet/protocol/consensus.py` |
| Block header rules | `dftnet/protocol/block.py` |
| Transactions, policies, fees, HTLC | `dftnet/protocol/tx.py` |
| Geometry from seed | `dftnet/protocol/geometry.py` |
| Ed25519, scrypt, addresses | `dftnet/protocol/crypto.py` |
| Block zip, guarded reads, sizes | `dftnet/chain/store.py` |
| Block write, rollback, balances | `dftnet/chain/blocks.py` |
| UTXO views and queries | `dftnet/chain/{queries,files_views}.py` |
| Chain verification | `dftnet/chain/verify.py` |
| SQLite index | `dftnet/chain/index.py` |
| Tx builders and signing | `dftnet/chain/txbuild.py` |
| Public chain API | `dftnet/chain/__init__.py` (`python3 -m dftnet.chain <dir>`) |
| Secure envelope, HTTP client | `dftnet/transport/` |
| Keys, wallet operations, panel adapter | `dftnet/wallet/` |
| CP2K input/parsing/acceptance run | `dftnet/worker/cp2k.py` |
| Worker loop, registration, uploads | `dftnet/worker/runner.py` |
| Master state (queues, registries, locks) | `dftnet/master/state.py` (`app_state()`) |
| Mempool storage/policy | `dftnet/master/mempool.py` (`app_mempool()`) |
| Blob bookkeeping and GC | `dftnet/master/blobs.py` |
| Worker registry and sessions | `dftnet/master/workers.py` |
| Task leases, attempts, bans | `dftnet/master/tasks.py` |
| Stage schedule, task records | `dftnet/master/taskqueue.py` |
| Task geometry | `dftnet/master/geometry.py` |
| Uploaded state files | `dftnet/master/states.py` |
| Block assembly and write | `dftnet/master/blocks.py` |
| Acceptance rules (multiplicity, ready keys) | `dftnet/master/acceptance.py` |
| HTTP routes, wiring | `src/master/main.py` (shrinking) |
| Peer liveness (last answer, failures) | `dftnet/master/peers.py` (`app_peers()`) |
| Peer HTTP and the signed hello check | `dftnet/master/peer_http.py` |
| Public chain routes (/chain/*, /tx/mempool) | `src/master/chain_routes.py` (`ChainContext`) |
| Admin API (/admin/*) | `src/master/admin_routes.py` (`AdminContext`) |
| FastAPI app object, request bodies | `src/master/app.py` |
| Panel | `src/webserver/` |

## Invariants

- Money is integer only; no floats in amounts or consensus values.
- The master never trusts worker numbers: it re-runs CP2K from the submitted state.
- A state file is written to `blobs/` before any block references it; a blob is
  "used" only after the block passed its own verification.
- Limits (quotas, sizes, counts) are passed to modules on every call; modules do
  not read `CONFIG` or environment.
- One entity, one way to reach it: no aliases between `main` and modules.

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
```
