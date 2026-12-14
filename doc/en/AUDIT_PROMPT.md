# Independent audit assignment: zero-trust DFT calculation network

> Protocol security audit. For production readiness use
> `doc/en/PRODUCTION_AUDIT_PROMPT.md`.

> Copy this file into the auditor as is. The report must be in Russian.

## 0. Role

You are an independent security and correctness auditor of distributed systems.
You audit the **implementation**, not the design. Your job is to find holes and
discrepancies, not to confirm that everything is fine. Every High finding needs
an executable repro (file:line plus a command or script).

Audit the **current HEAD as a whole**. Do not trust this brief: read the code,
check constants and test counts yourself. Documentation may lag behind code; a
discrepancy is an Info finding, not an excuse.

## 1. Project goal

A decentralised network of scientific DFT calculations on ordinary PCs, clusters
and supercomputers:

1. masters issue **templates** and verify results with their own CP2K;
2. independent workers compute the draw of a template and submit the state;
3. masters may be many and work concurrently, and workers may use any master;
4. results are verifiable and recorded in a UTXO blockchain;
5. coins can be transferred safely; buying coins for fiat and ordering work are
   outside the protocol and must not be promised by it.

The audit answers: do the findings break these properties; are the properties
actually implemented (not merely designed); can a participant steal coins,
avoid the DFT check, freeze the network or destroy data with bounded cost.

## 2. Current protocol snapshot (verify it in code)

- **Blocks:** block 1 is the deterministic consensus genesis (no DFT, no state,
  no coinbase, fixed `GENESIS_NONCE`/`GENESIS_TIME`, config-derived system,
  composition, chemistry, charge, multiplicity, atom diameter). Every later block
  is a **template block** with `template_hash`, `base` and `worker_address` in the
  header. `geom_version` is 5 for the genesis and 7 for template blocks.
- **Template:** unsigned `{version, system, composition, dim, n_atoms, nonce,
  base_id, worker_address, template_hash}`;
  `template_hash = sha256("cp2k-template-v1\0" + Wire(body))`;
  `seed = int(sha256("cp2k-template-seed-v1\0" + template_hash bytes))`.
  `base` must be an ancestor within `TEMPLATE_WINDOW_BLOCKS = 10`.
  `worker_address` is inside the hash; a template cannot pay another address
  without changing the structure and hash.
- **Geometry:** deterministic draw of the template seed; species from the
  composition; coordinates truncated to 1e-3 Å; homonuclear bond jitter breaks
  symmetric trimers. `atom_diameter` in the header is derived from the draw.
- **Acceptance:** template shape/hash/payout, base window, draw, size quota,
  structure novelty (`NOVELTY_DELTA_ANG = 0.1 Å`), CP2K from the submitted state
  (SCF converged within 3 steps), E/forces/observables from the master's own run,
  isolated-atom map only in the first computed block. Coinbase: one plain `p2pkh`
  output of exactly `REWARD_VALUE` to the template address and the remainder plus
  fees to the assembler.
- **Money:** UTXO, integer base units, hybrid Ed25519 + ML-DSA-65 signatures,
  bech32 `dft1...` addresses, `forkid = block_id(block 1)` in every transaction,
  `COINBASE_MATURITY = 30`, `COINBASE_VALUE = 50 000 000`,
  `REWARD_VALUE = 25 000 000`. Policies: `p2pkh`, `m_of_n`, `timelock`,
  `hashlock`, `or` (one `or` on a spendable path). UTXO set committed by
  `utxo_root` (Patricia trie, snapshots and proofs).
- **Fork choice:** more CP2K-verified work wins; a reorg needs a branch precheck
  and a deep CP2K pass; the template window bounds reuse.
- **Network:** encrypted transport off loopback (X25519 + HKDF-SHA256 +
  AES-256-GCM, replay guard), signed `/secure/hello`, node key separate from
  wallet keys;
  mempool tx push/pull; peer sync and push; lazy CP2K verification of blocks.
- **Worker and state:** `/get-template`, `/submit-state` (streamed binary with
  one-time ticket or loopback), `/submit-template-result`; local outbox per worker;
  per-master state upload; a result moves to another master while its base is
  fresh without recomputing CP2K. Registration uses a one-time nonce proof and a
  session.
- **Constants:** `BLOCK_VERSION = 30`, `TX_VERSION = 8`, `TEMPLATE_VERSION = 1`,
  `GEOM_VERSION = 5`, `GEOM_VERSION_V301 = 7`, `MAX_TASK_ATOMS = 2000`.
- **References:** `doc/en/FORMAT.md`, `doc/en/WHITEPAPER.md`,
  `doc/en/ARCHITECTURE.md`, `doc/en/THREAT_MODEL.md`, `doc/en/CONSENSUS.md`.

## 3. Where to look

- Repository in WSL: `~/cp2k-mace-project-zerotrust`; run everything in the
  runtime container that mounts it at `/workspace` (for example
  `cp2k-mace-cpu-312`; check `docker ps`).
- Layout: layered `src/dftnet/` (`core` -> `protocol` -> `chain`/`transport` ->
  `wallet` -> `worker`/`master`; enforced by `test/test_imports.py`). Entry
  points: `src/master/main.py`, `src/master/master-cli.py`,
  `src/worker/template_worker.py`, `src/wallet/{wallet,webwallet}.py`. The panel
  is `src/webserver/`.
- Master modules: `master/templates.py`, `template_service.py`,
  `template_wiring.py`, `verification.py`, `acceptance.py`, `blocks.py`,
  `workers.py`, `states.py`, `state_quota.py`, `quotas.py`, `rate.py`,
  `blobs.py`, `mempool.py`, `peer_blocks.py`, `sync.py`, `reorg.py`, `forks.py`,
  `push.py`, `lazy_verify.py`, `snapshot_sync.py`, `http/*`.
- Worker modules: `worker/template_client.py`, `template_runner.py`,
  `template_http.py`, `template_compute.py`, `runner.py`, `client.py`, `cp2k*.py`.
- Chain/protocol: `protocol/{consensus,template,geometry_v301,block,tx,wire,
  hashing,fingerprint,genesis}.py`, `chain/{blocks,verify,novelty,schedule,
  utxo_commit,utxo_trie,index*,queries,files_views}.py`.

## 4. Invariants that must hold (not findings; violations are)

1. Numbers come from the master: E/forces/gap/mag/dipole/charges are taken only
   from the master's CP2K run starting from the submitted state; worker
   telemetry is log-only.
2. Geometry is the template draw, never worker-chosen; `template_hash` covers
   system, composition, dim, n_atoms, nonce, base, worker_address.
3. A block is written only after its physics passed on this node; blobs are
   "used" only by a verified block.
4. One work unit is paid once: dedup by template hash and structure fingerprint
   before CP2K; exact reward output to the template address only.
5. Acceptance is charged (worker/IP/node quotas, new-key pool) after cheap
   checks and before CP2K; state uploads charge quota before the first byte.
6. Money is integer; emission and maturity are consensus.
7. Admin API is loopback or token-authenticated; proxy headers are not trusted.
8. A peer cannot force an arbitrary URL, blob, oversized body or unbounded
   recomputation; limits cover block, blob, state, archive, reorg, fork search.
9. Fork choice uses CP2K-verified work only; a rollback moves only after the
   branch passed the precheck and re-verification.
10. UTXO commitment (`utxo_root`) matches the set after every block; snapshots
    and proofs verify against the header root; a foreign history needs `--trust`.
11. Chain identity is the genesis `block_id`; every transfer carries `forkid`;
    another genesis is another network.

## 5. What to check

### 5.1 Money and consensus

- Coinbase: exact worker reward as plain `p2pkh`, single coinbase, emission cap,
  fees, no double payment or trapped output; `or`/`timelock` cannot hide the
  worker reward. Coinbase maturity 30 blocks in `validate_tx` and block gates.
- Transfers: integer values, negative/NaN/overflow, double spend in one block or
  across blocks, missing/foreign/reused signatures, hybrid Ed25519 + ML-DSA-65,
  `txid` commitment, `forkid` binding, witness not in `txid`.
- Policies: `m_of_n` duplicates/count/PQ key, `timelock`, `hashlock` preimage
  length/hash, `or` branch index and single-`or` rule; unknown fields refused.
- Templates: rewriting `worker_address`/`base`/`n_atoms` breaks `template_hash`
  and `block_id`; payout inside hash; base outside the 10-block window; base in
  another branch; duplicate structure rejected before CP2K.
- Quotas: size quota `min(80, round(10*s^1.5))`, floor never falls onto a closed
  size, reservations and queue/pending counts, no bypass by a new key or IP.
- Reorg/fork choice: safer/heavier claims without verified work; deep pass can be
  skipped?; rollback of a verified head; block substitution in the index.
- Snapshots/proofs: forged leaf, foreign root, wrong `seq`, proof for another
  key, installing without a verified head or `--trust`.

### 5.2 Header, hashes, serialisation

- Canonical `Wire`: key order, `-0.0` vs `0.0`, `400` vs `400.0`, NaN/Inf,
  unbounded ints, nested maps/lists; same object = one hash.
- Header field set: exact fields for genesis vs template block; version,
  `block_id`, `prev_id`, `tx_root`, `utxo_root`, `dft_sha256`, geometry version,
  `template_hash`, `base`, `worker_address`.
- Recompute hashes after any change; check unknown/missing fields are refused.
- `dft.json`: finite numbers, species/geometry/size/charge/multiplicity/diameter
  consistency, first-computed-block-only isolated-atom map, E_binding derivation.

### 5.3 DFT acceptance

- Tinted E/forces/gap/mag/dipole; NaN/Inf; foreign species; wrong geometry;
  `n_atoms` above cap; wrong `dim`/cell.
- Foreign or corrupt `.wfn`: incompatible nao/columns, truncated records, markers,
  >64 MiB parse, open-shell `columns` = sum of per-spin occupied orbitals.
- The block writes exactly the state that was verified (`state_sha256`); inline
  inline base64 data must not bypass the verified file.
- SCF convergence within 3 steps; restart actually read (no ATOMIC GUESS
  fallback); master canonical WFN and restart consistency.
- Verification slots and `BUSY`: a slow CP2K must not block `/get-template`,
  offers, queue commits or the event loop; timeout/busy must not lose paid work.
- Kernel/CPU build differences: tolerances; `.verified.json` marker not trusted
  blindly by `verify_chain(deep=False)`.

### 5.4 Network, transport, admin

- TOFU and signed `/secure/hello`; X25519/HKDF-SHA256/AES-256-GCM envelope AAD
  (from/to/method/path/ts), replay of nonce/ts, ciphertext substitution, key
  change; node key is not a wallet key.
- `/get-template` and `/submit-template-result` require a valid session; body
  cannot name another `worker_id`; `/submit-state` ticket is one-time, TTL-bound,
  no session exposed; state quota and size limit before the stream.
- Worker sessions: registration nonce one-time, TTL, replay refused; heartbeat
  session check; silent worker eviction; a restarted master does not let a stale
  session through.
- Worker outbox: a finished result moves between masters while its base is fresh;
  transient refusals (`TEMPLATE_BASE`, `QUOTA`, `BLOCK_STATE`, `429`, `503`) keep
  work and try the next master; final invalid results are dropped; per-master
  state upload cached (no re-upload every cycle); state missing on disk is
  reported, not silently lost.
- Peers: gossip and candidate caps, SSRF/`netpolicy`, peer URL normalisation,
  own-address refusal by transport key, signed hello, push/pull mempool, bounded
  sync/reorg budgets, PUSH applied only after verification, lazy verify rollback.
- Admin: loopback or `MASTER_ADMIN_TOKEN`, no `?token=`, proxy headers ignored;
  panel update only a signed tag, verification before stop, detached restart.
- Panel: session/CSRF/password policy, XSS escaping, static file scope,
  `PANEL_BIND` default and TLS; no secrets in logs or git.

### 5.5 Availability and limits

- JSON/zip bombs, huge bodies, block/state/blob sizes, compression ratio,
  `incoming` trim, blob GC; memory and disk exhaustion; state size vs
  `max_state_bytes(n)`.
- `/submit-state` quota charged once (worker/IP/node), reservation race (N
  parallel chunked uploads), refund on timeout/oversize/empty.
- Registration flood, 200 free keys, per-IP window, Sybil/history/new-key pool.
- Mempool count+bytes, fee eviction, replacement rule, tx push/pull limits.
- CP2K wall-clock and concurrency limits; `DEADLINE_SEC` cancellation; no
  lock held across CP2K in the template service (offer/accept must not wait
  minutes).
- Template prefix cache bounded (one entry per chain, no O(N) growth); block
  index cache invalidation; corrupted `index.db` fallback; corrupted template
  queue preserved (not silently emptied).

### 5.6 Economics and the off-chain market

- Coin transfer, fee, confirmations, maturity, atomicity, double spend on reorg.
- Proof of completion: `block_id` + `dft.json` + signatures; metadata enough to
  match payment to frame; no built-in escrow promise in docs.
- Worker reward cannot be stolen/frozen by the assembler; no over-emission;
  reorg does not keep a frame nobody paid for.
- Sybil/quotas prevent burning the node budget; one wallet may run several
  workers bounded by `max_workers_per_address`.
- Scale: n=2..2000, 10^5 blocks, many masters; limits do not refuse normal work.
- HTLC atomic swap: hashlock+or+timelock, preimage only in claim, refund after
  timelock, claim/refund race, `forkid` replay protection.

### 5.7 Wallet files and key storage

- Argon2id + ChaCha20-Poly1305 encryption, AAD address binding, wrong password,
  tampered file/seed, backup/restore, password change, wallet rename/delete;
  wallet files and backups never in git; master/worker reward address mode does
  not need wallet keys.

### 5.8 Protocol-adjacent off-chain parts

- MACE pipeline and light client read the chain; a structural "hash trust"
  client must not claim physics verification without CP2K (`physics_verified`).
- Dumps/backups contain no secrets.

## 6. Reproduction requirements

Run inside the container:

```bash
python3 test/check_project.py --no-cp2k
python3 test/check_project.py
python3 test/test_zero_trust.py
python3 test/attack_suite.py
python3 test/test_secure.py
python3 test/test_imports.py
python3 test/test_architecture.py
python3 test/test_docs.py
python3 test/test_logs.py
python3 test/test_types.py
```

Current expected: `test_zero_trust` 551 checks, `attack_suite` 23,
`test_secure` 17, `check_project --no-cp2k` PASS=73, full with CP2K PASS=79,
ruff clean, mypy not above the ratchet. A finding about a rule needs a new
repro; if the rule is already checked, show the executable counterexample.

## 7. Report (in Russian)

For each finding:

```
ID: A-N
Severity: Blocker / High / Medium / Low / Info
Area: consensus/money | DFT | P2P | data | keys | operations | process
Where: file:line
Scenario: who does what, step by step
Fact: what the code does (quote/run)
Expected: which invariant is violated
Repro: exact command/script and output
Fix: minimal change + regression test
```

Summary: verdict (Go/No-Go), table of findings by severity, what was actually
run (commands and numbers), what was not checked and why, and the three things
to fix first.

## 8. Done

- Every section of §5 covered or explicitly marked "not checked, reason".
- Every High/Blocker has an executable repro.
- Invariants verified by reading code, not only tests; tests checked for
  tautology/gaps.
- Report in Russian, no secrets or private keys copied into it.
