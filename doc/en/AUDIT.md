# Security and resilience audit — history (summary)

Full Russian history with per-round details: [../ru/AUDIT.md](../ru/AUDIT.md).
This file is a summary by round; it is not a substitute for the code.

The log covers audit rounds from 2026-11-26 to 2026-12-08. Each round has a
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

## Current state (v30 / tx v8 / geom 5)

Rounds v25-v30 (2026-12-06..08) were internal, not an independent audit:
hybrid-only payouts (v25), PBE-D3(BJ) (v26), identity derived from block 1 and
no `chain_id` (v27), coinbase maturity 30 (v28), the UTXO commitment
`utxo_root` with snapshot/proof endpoints (v29), and the incremental Patricia
trie with a verified snapshot installer (v30). The same period added the
structural fast sync (`dft_status`, head gate, lazy verifier), push sync for
masters behind NAT, and fork choice by CP2K-verified work instead of a claimed
`n³`. Details and the open items: [../ru/AUDIT.md](../ru/AUDIT.md).

| Item | Value |
|---|---|
| `BLOCK_VERSION` / `TX_VERSION` / `GEOM_VERSION` | 30 / 8 / 5 |
| `test_zero_trust.py` | 1085/1085 |
| `attack_suite.py` | 23/23 |
| `test_secure.py` | 16/16 |
| `test_audit_fixes.py` / `test_audit_repro.py` | 15/15, 69/69 |
| `test_push_sync.py` / `test_dft_status.py` | 20/20, 6/6 |
| `test_types.py` (mypy) | PASS (55 <= 55) |
| `check_project.py --no-cp2k` | PASS=36 (clean results/; CP2K/`.out` steps SKIP) |

Known open at that time: automatic snapshot adoption (landed 2026-12-14,
TODO §9.2) and optimistic/TrueBit challenges, which the owner parked and
removed from the plan (design notes stay in `doc/en/CHALLENGE.md`). The
first external audit of v30 was performed on 2026-12-08 (below); all its
findings are fixed.

## External audit 2026-12-08 (HEAD `b691640`)

The first independent audit of v30: report `AUDIT_REPORT_2026-12-08.md`, repro
`audit-repro-cp2k-2026-12-08.zip` (7 scripts), regressions
`test/test_audit_repro.py::audit_20261208` (7 checks). Found 1 Critical, 2 High,
1 Low ratchet issue and 2 Info; all fixed in the same HEAD.

| ID | Sev | Issue | State |
|---|---|---|---|
| C-1 | Critical | The catch-up and push paths wrote a peer block after `peer_header_problems` only: `block_id`, `tx_root`, `utxo_root`, `dft_sha256`, geometry and all transactions were unchecked, so a forged coinbase of 10^9 became the head and the node stopped issuing tasks | **fixed**: the structural path (`verify_dft=False`) now runs `verify_block(..., require_state=False)` before writing; regressions: forged coinbase and zero `block_id` refused on the sync/push path |
| H-1 | High | `/chain/push` set the 300 s "syncing" pause BEFORE parsing the body, from an unauthenticated `height`; a 1-byte POST stopped task issuing indefinitely | **fixed**: the flag is set only after an accepted block, capped at 120 s and only for `height <= seq + 64` |
| H-2 | High | `/utxo/snapshot|proof` replayed every zip and rebuilt the trie on every public request (11-14 s CPU at 100k blocks) | **fixed**: the set comes from the index (used only when its root matches the header, files as fallback), the snapshot and trie are cached per `(dir, seq, block_id)` for 60 s, and the routes charge a byte budget |
| L-1 | Low | mypy ratchet red: 57 > baseline 55 | **fixed**: two type errors removed, `test_types` PASS at 55/55 |
| L-2 | Low | `apply_snapshot(status=None)` skipped the "verified here" gate | **fixed**: fail-closed without a status or the explicit trust flag |
| I-1 | Info | README/docstrings promised a full structural check on push/pull that the code did not perform | **fixed** by C-1; the push docstring now states structure+UTXO now, CP2K by the lazy verifier |
| I-2 | Info | `doc/ru/AUDIT.md` said `check_project PASS=36` while the audit container showed 34/1/2 (the mypy failure) | **fixed** by L-1; on a clean `results/` the count is 36 (CP2K/`.out` steps are SKIPped) |

## Latest independent audit (2026-12-05, HEAD `06e4217`)

Protocol v24 / tx v6: 0 Critical, 0 High, 1 Medium (F-01), 3 Low (F-02, F-03,
F-08), 4 Info. Report `AUDIT_REPORT_2026-12-05.md`, reproductions
`audit-repro-cp2k-2026-12-05.zip`, regressions
`test/test_audit_repro.py::audit_20261205` (4 checks). Consensus was not
changed; a block does not become invalid.

| ID | Severity | Issue | State |
|---|---|---|---|
| F-01 | Medium | A branch block's state blob was downloaded and written **before** the block's own hashes were checked (`peer_blocks`, `precheck_branch`): up to `max_state_bytes(n)` per structurally broken block | **fixed**: `verify_block(require_state=False)` + `chain.state_problems()`; blob only after the cheap pass |
| F-02 | Low | A branch above a shared ancestor was prechecked with `chain_id=None`, so its transactions' forkid was checked against nothing | **fixed**: `sync.branch_identity()` (our id for a fork above 0); `_check_txs` problems in the precheck are a refusal |
| F-03 | Low | `requeue_orphan` re-admitted transactions without applying their outputs: a child of a parent in the same discarded branch was lost | **fixed**: outputs are applied to the snapshot |
| F-04 | Info | WHITEPAPER (ru/en) title said v20 | **fixed**: v24 (tx v6) |
| F-05 | Info | This file said 1034 and 46/46 | **fixed**: current numbers above |
| F-06 | Info | WHITEPAPER: "timelock nesting <= 3" (the schema allows 4) and "on-chain escrow" | **fixed**: <= 4; "conditional deposit built from primitives" |
| F-07 | Info | Stale comments (the coinbase `height` *is* in `txid`; parent -> child no longer breaks `verify_chain`) and dead code in `wallet/core.py` | **fixed** |
| F-08 | Low | `netpolicy` blocked link-local/metadata by NAME only: a DNS name resolving to `169.254.169.254` passed (blind SSRF) | **fixed**: `netpolicy.fetch_allowed()` checks the resolved address too |

## Independent audit (2026-12-03, HEAD `9237b29`)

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
| I-03 | Info | Peer verification budget is charged before DFT but not on a structural branch precheck | **fixed**: the branch attempt is charged before `precheck_branch` (`sync.reorg_from_peer`), so a broken branch costs the peer one unit |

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


## Audit 2026-12-09 (HEAD `10b59c0`): index in snapshots, push state, structural-lie rollback

Second independent pass. Repros: `audit-repro-2026-12-09.zip`; regression:
`test/test_audit_repro.py::audit_20261209` (14 checks). Findings: 3 High,
1 Medium, 1 Low, 3 Info.

| ID | Sev | Finding | State |
|---|---|---|---|
| H-01 | High | `_utxo_at` called a non-existent `chain_index.utxo_set`; the `AttributeError` was swallowed, so every `/utxo/snapshot|proof` re-read all block zips (O(chain)) - a regression of H-2 | **fixed**: the index is read through `chain_index.utxo_view(...).items()`, files are the fallback only. Regression: with a populated index and `utxo_set_files` forbidden, snapshot and proof still work |
| H-02 | High | push wrote the state into `blobs/` BEFORE the block check; on refusal `schedule_delete` was not called - up to 6 MiB per request for 1800 s (~21.6 GiB from one IP) | **fixed**: the state goes to a private temp `.push-<pid>` and is published with `os.replace` only after acceptance; every refusal deletes it at once. Regression: a refused push leaves neither `.wfn` nor temp |
| H-03 | High | a structurally valid but physically forged block became the head; `head_verified=false`, `/get-task` answered "busy" forever, no automatic rollback | **fixed**: on a PROVEN mismatch (not busy/blob/timeout) the lazy verifier drops the unverified tail back to the last CP2K-verified head (at most once a minute); tasks resume. If the block cannot be tried at all (no peer serves its state), the tail is dropped after 12 attempts (~1 h). Structural acceptance itself stays deliberate: the head may be unverified until the first CP2K run, and tasks pause meanwhile. Regressions: transient reasons are not lies; a mismatch rolls back both via `_verify` and directly; the transient grace |
| M-01 | Medium | `proof` took the record from the index without checking the root: a corrupted `policy` was returned with `ok:true` and failed `verify_proof` | **fixed**: the record is checked against the path/root; on mismatch it comes from the files, otherwise the answer is refused. Regression: a corrupted index policy never reaches the proof |
| L-01 | Low | the snapshot byte budget was `count * 400`; responses with large `policy` values were undercharged up to ~10x | **fixed**: the actual `json.dumps(snapshot)` length is charged. Regression compares the charge with the serialized size |
| I-01 | Info | the trie docstring promised a non-inclusion proof; the API serves inclusion only (404) | **fixed in the docs**: the trie decides absence too, the public API serves inclusion only |
| I-02 | Info | `AUDIT.md`/THREAT_MODEL called H-2 fixed while the index was unused | **fixed** with H-01; the THREAT_MODEL rows are updated |
| I-03 | Info | no regression covered `_utxo_at` through the index | H-01/M-01/L-01 checks were added to `test_audit_repro.py` |

Regression: `test_audit_repro.py` 81/81, `test_zero_trust` 1114/1114,
`check_project --no-cp2k` PASS=40 FAIL=0, mypy 55 <= 55.
