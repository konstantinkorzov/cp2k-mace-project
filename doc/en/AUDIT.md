# Security and resilience audit — history (summary)

Full Russian history with per-round details: [../ru/AUDIT.md](../ru/AUDIT.md).
This file is a summary by round; it is not a substitute for the code.

The log covers audit rounds from 2026-11-26 to 2026-11-30. Each round has a
revision, the findings and what was changed. Internal rounds were partly written
by the same agent as the code, so they are not independent; an external audit is
required before running the network with real value (see `doc/en/AUDIT_PROMPT.md`).

## Rounds at a glance

| Round | Theme | Outcome |
|---|---|---|
| 1 | First pass over consensus, money, attack suite | base invariants formalised; external audit requested |
| 2-8 | External reviews (2026-11-27/28) | UTXO and maturity checks, block/header validation, wallet and panel fixes, tx format v2 |
| 12 | Encrypted transport (v7) | X25519 + HKDF + AES-GCM envelope, TOFU, fail-closed without `cryptography` |
| 16-18 | Merge of `_check_txs` into both paths, field ownership | one rule function for mempool and history; `mpi_ranks`/`omp_threads` are node-local |
| 19 | External audit written for v8, checked on v9 | multi-component systems, chemistry in the header |
| 20 | DoS surface | body limits, slots, rate limits before parsing |
| 21 | Protocol v11 | binary canonical encoding for hashes instead of JSON text |
| 22 | DoS via block, tx, peers, request body | element limits, early exits, per-IP budgets |
| 23 | State binding, signatures, workers, reorg, gossip | `state_sha256` commitment, worker sessions, branch precheck |
| 24 | Quota on cheap refusals, broken index, mempool | quota charged after cheap checks; index rebuilt from files |
| 25 | `dft.json` observables, image, off-chain market, UTXO invariant | all recomputable observables compared; docs/API alignment |
| 26 | Blobs on disk, worker payout, chunked quota | deferred blob deletion, reward check, quota before streaming |
| 27 | `n_atoms` in a reorg branch, payout check, `/admin` filter | branch `n_atoms` gated by the schedule; admin URL filter |
| 28 | Zip ceiling, body slots, tx dedup, frame export | archive guards, replay dedup, incremental export |
| 29 | Worker refusal: whose fault | `reason_kind` separates system failures from task failures |
| 30 | `wfn` > 64 MiB, peer block recompute budget | streaming parse, per-node/per-peer budgets |
| 31 | Cross-chain replay, SSRF via redirect, 2D, frame dedup | `chain` in txid/signature, `allow_redirects=False`, geometry and dedup fixes |
| 32 | CP2K cell | dynamic cell instead of the 100 A static ceiling |
| 33 | Waves A-C: availability, acceptance, index | quotas, cache invalidation, state sizes |
| 34 | Transactions v2: policy outputs | `p2pkh`/`m_of_n`/`timelock`/`hashlock`/`or` |
| 35 | Address with a checksum | bech32 `dft1...`, migration of old 64-hex keys |
| 36 | HTLC | hashlock + or, claim/refund semantics |
| 37 | Gossip v2 | liveness, `get_masters`, masters reported by workers |
| 38 | Policy in the UTXO snapshot, quotas from state size | reorg precheck keeps `policy`; quotas derived from `max_state_bytes(n)` |
| 39 | Sybil budget, restart proof, honest money tests | key history and new-key pools; `read_ok` semantics; attack suite sets `chain` |

## Current state (v24 / tx v6)

Later rounds (v21-v24, the hybrid signatures, the 2026-12-04 audit and the
data-derived identity) are in the full history: [../ru/AUDIT.md](../ru/AUDIT.md).

| Item | Value |
|---|---|
| `BLOCK_VERSION` / `TX_VERSION` / `GEOM_VERSION` | 24 / 6 / 4 |
| `test_zero_trust.py` | 1034/1034 |
| `attack_suite.py` | 21/21 |
| `test_secure.py` | 15/15 |
| `test_audit_fixes.py` / `test_audit_repro.py` | 13/13, 46/46 |
| `check_project.py --no-cp2k` | PASS=27 WARN=0 FAIL=0 |

## Latest independent audit (2026-12-03, HEAD `9237b29`)

The audit covered protocol v19/tx v4 and found one High in the policy schema, two
Low on the HTTP surface and three Info. Reproductions:
`audit_20261203_repro.zip`, regressions: `test/test_audit_repro.py`.

| ID | Severity | Issue | State |
|---|---|---|---|
| A-01 | High | Only a *directly* nested `or` was refused: `or[a, timelock{n, or[b, c]}]` kept two `or`s on one path, and the single `branch` index was read by both. b's witness went into c, b could not spend, c could spend b's branch | **fixed**: the schema tracks "an `or` was already seen on this path" (any depth); `BLOCK_VERSION = 20` |
| A-02 | Low | `{"inputs": 5}` in `/tx/submit` raised `TypeError` inside `tx_shape_problems` -> HTTP 500 | **fixed**: `inputs`/`outputs` are typed before iteration, the verdict is "inputs is not a list" |
| A-03 | Low | `/submit-state` streamed the body without a per-chunk timeout or a total deadline, so a stalled upload kept a `.part` file, a connection, a reserved quota and a task | **fixed**: `asyncio.wait_for` per chunk plus `STATE_UPLOAD_TOTAL_TIMEOUT`, 408 and a quota refund |
| A-04 | Info | Comment in `consensus.py` said v17 was not wired and `BLOCK_VERSION` stays 16 | **fixed**: comment rewritten |
| A-05 | Info | Audit history ended at v16/tx v3, 889 tests; the brief was older still | **fixed**: this section, current numbers above, FORMAT/CHANGELOG rows for v18-v20 |
| A-06 | Info | The stand in the brief used the removed `chain=` keyword of tx v3 | **fixed in the brief**: `chain_id`, tx v4 |

## Earlier independent audit (2026-11-30, `3b3af94`)

The audit at revision `3b3af94` found:

| ID | Severity | Issue | State |
|---|---|---|---|
| H-01 | High | `verify_block(utxo=...)` dropped `policy` from the snapshot, so a reorg branch spending `m_of_n`/`hashlock` outputs was rejected | **fixed**: shallow `dict(utxo)` copy, `_check_txs` works on its own copy |
| H-02 | High | `/submit-state` quota 2 GiB per worker vs the consensus state budget (n=1000 ~3.8 GiB, n=2000 ~15 GiB) | **fixed**: quotas derived from `max_state_bytes(n)`, env overrides |
| M-01 | Medium | 60 free worker ids burned the node acceptance budget | **fixed**: key history (`workers_history.json`), separate new-key pools |
| L-01 | Low | `check_restart_reading` accepted the input echo as proof of a restart read | **fixed**: `configured`/`fallback`/`mentioned` semantics, `read_ok` |
| L-02 | Low | `attack_suite.transfer()` created transactions without `chain`, so attacks were rejected by an unrelated rule | **fixed**: `chain="Cu"`, canonical outputs, expected-reason checks |
| I-01 | Info | Docs/versions and the `400/400.0` comment lagged the code | **fixed**: FORMAT/WHITEPAPER v16/tx3, wire canon comment |
| I-02 | Info | `wire` integer handling on huge values | **fixed**: `INT_MAX = 2^63-1` |
| I-03 | Info | Peer verification budget is charged before DFT but not on a structural branch precheck | **open** (limited impact; tracked in the prompt) |

## Reproduce

Inside the container (`docker exec cp2k-mace-cpu bash -lc 'cd /workspace && ...'`):

```bash
python3 test/test_zero_trust.py
python3 test/attack_suite.py
python3 test/test_secure.py
python3 test/check_project.py --no-cp2k
```

The audit assignment, report format and the requirement that the report is
written in Russian: [AUDIT_PROMPT.md](AUDIT_PROMPT.md).
