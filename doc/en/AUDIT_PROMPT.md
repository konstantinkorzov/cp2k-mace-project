# Independent audit assignment: zero-trust DFT calculation network

> Protocol security and correctness audit. For production readiness use
> `doc/en/PRODUCTION_AUDIT_PROMPT.md`.

> Copy this file into the auditor as is. The report must be in Russian.

## 0. Role

You are an independent security and correctness auditor of distributed systems.
You audit the **implementation**, not the design. Your job is to find holes and
discrepancies, not to confirm that everything is fine. Every High finding needs
an executable repro (file:line plus a command or script).

Audit the **current HEAD as a whole**. Do not trust this brief: read the code,
check constants and test counts yourself; the numbers below are a snapshot and
drift. Documentation may lag behind code; a discrepancy is an Info finding, not
an excuse.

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

- **Protocol version:** `PROTOCOL_VERSION = "v30.2"`, `BLOCK_VERSION = 30`,
  `TX_VERSION = 8`, `TEMPLATE_VERSION = 3`. Constants live in
  `src/dftnet/protocol/consensus.py` and `template.py`.
- **Blocks:** block 1 is the deterministic consensus genesis (no DFT, no state,
  no coinbase, fixed `GENESIS_NONCE`/`GENESIS_TIME`, config-derived system,
  composition, chemistry, charge, multiplicity, atom diameter; **23 header
  fields**). Every later block is a **template block**: the same header plus
  `template_hash`, `base` and `worker_address` (**26 fields**). Block 1 uses
  `geom_version = 5`; template blocks use `geom_version` 7, 8 or 9 (7 scatter,
  8 compact bounded — default new templates, 9 fragment-mode opt-in; peers accept
  all three, each block verifies with its own version).
- **Template:** unsigned
  `{version: 3, system, composition, dim, n_atoms, nonce, base_id,
  worker_address, geom_version, cp2k_params, template_hash}`;
  `template_hash = sha256("cp2k-template-v1\0" + Wire(body))`;
  `seed = int(sha256("cp2k-template-seed-v1\0" + template_hash bytes))`.
  `base_id` must be an ancestor within `TEMPLATE_WINDOW_BLOCKS = 10`.
  `worker_address` is inside the hash; a template cannot pay another address
  without changing the structure and hash. `cp2k_params` is also inside the
  hash and header.
- **Geometry:** deterministic draw of the template seed; species from the
  composition; coordinates truncated to 1e-3 Å; homonuclear bond jitter breaks
  symmetric trimers; `atom_diameter` in the header is derived from the drawn
  structure (`draw_diameter`), the config `system.atom_diameter` sets the draw
  scale. Results with the CP2K WAVELET boundary warning (`Density non-zero on
  the edges of the unit cell`, printed with exit code 0!) are rejected by the
  worker and by master/peer verification; the cell rule is `box_padding >= 4 Å`,
  `min_cell_size >= 12 Å`.
- **CP2K profile:** the consensus fixes the Hamiltonian (PBE-D3(BJ),
  basis/potential from chemistry, WAVELET/PERIODIC NONE, cell/vacuum rule,
  charge, multiplicity rule) and a quality floor; the master chooses a numerical
  profile inside `profile_valid`: cutoff 400..800, rel_cutoff 50..100,
  0 < eps_default <= 1e-10, 0 < eps_scf <= 1e-5, max_scf 1..2000, box_padding
  4..12, min_cell_size 12..24, whitelisted OT keys, or a validated final SMEAR
  solver (`scf_solver: SMEAR`, 0 < smear_temperature <= 300 K, mixer/alpha/beta/
  added_mos bounds; SMEAR total energy includes the electronic entropic term
  -T*S). Peers validate with `profile_valid` and recompute with the header
  profile.
- **Acceptance:** template shape/hash/payout, base window, draw for the block's
  `geom_version`, size quota, structure novelty (`NOVELTY_DELTA_ANG = 0.1 Å`),
  deterministic multiplicity (`protocol/spin.py`), CP2K from the submitted state
  with the exact header profile: SCF converged within **3 steps for OT / 6 steps
  for SMEAR** (`RESTART_VERIFY_SCF` / `RESTART_VERIFY_SCF_SMEAR`), E/forces/
  observables from the master's own run, isolated-atom map only in the first
  computed block, no WAVELET boundary warning. Coinbase: at least one plain
  `p2pkh` output of exactly `REWARD_VALUE` to the template address and at most
  one other output with the remainder plus fees to the assembler (when the
  worker address is also the assembler, the block carries two such outputs to
  it: reward + remainder).
- **Worker physics:** the local SCF ladder (baseline OT DIIS -> OT DIIS FULL_ALL
  -> SMEAR preparation -> OT CG variants -> consensus polish, each with a phase
  share of the template deadline; a template SMEAR profile uses local OT FULL_ALL
  prep then exact SMEAR) never changes the final block profile; the final state
  is always checked with `restart_verify_steps(cfg)` = 3 OT / 6 SMEAR; a WFN
  with extra SMEAR columns is a preparation only and must be rejected as a final
  result.
- **Money:** UTXO, integer base units (`1 DFT = 1 000 000` units), hybrid
  Ed25519 + ML-DSA-65 signatures, bech32 `dft1...` addresses, `forkid = block_id
  (block 1)` in every transaction, `COINBASE_MATURITY = 30`,
  `COINBASE_VALUE = 50 000 000`, `REWARD_VALUE = 25 000 000`. Policies:
  `p2pkh`, `m_of_n` (<= 15 keys), `timelock`, `hashlock`, `or` (<= 4 branches,
  at most one `or` on a spendable path). UTXO set committed by `utxo_root`
  (Patricia trie, snapshots and proofs). `MAX_TXS_PER_BLOCK = 2000`;
  `max_state_bytes(n) = max(64 MiB, 4096*n^2)`.
- **Fork choice and reorg (current rule):** only **CP2K-verified work**
  (`sum n_atoms^3` above the common ancestor) ranks a branch; a tie keeps the
  first-seen branch. The normal reorg deep pass checks the **last 30 branch
  blocks first (ascending)**, then older blocks at random; it accumulates only
  verified work and, as soon as verified work strictly exceeds the active
  chain's verified work, applies the branch **early** with only the checked
  heights marked verified (`verified_seqs`). Verification does **not** stop at
  the switch: the lazy verifier continues with the rest of the tail window
  (newest first) and then random older blocks until every block is checked; the
  old verified branch is saved (`rollback.json`) and restored if a later check
  proves a lie. The newborn/stale reset path (branch longer than 64 blocks, or
  a stale head) is separate: structural prefix proof (1 block newborn / 8 stale)
  and the last 30 blocks must pass CP2K before the reset.
- **Worker history and quotas:** acceptance is quota-limited per worker, IP and
  node; keys without accepted history have a small pool (2 ready / 2 normal /
  15 node total / 4 per IP per hour). Accepted **template** blocks feed
  `results/workers_history.json` (`HISTORY.note_accepted` in template wiring);
  if the file is missing it is rebuilt from the chain headers
  (`History.backfill_from_chain` on `worker_address`). A lost file must not turn
  an established worker into a "new key".
- **Network:** encrypted transport off loopback (X25519 + HKDF-SHA256 +
  AES-256-GCM, replay guard), signed `/secure/hello`, node key in
  `<results>/node/` separate from wallet keys and not derived from a wallet
  seed; TOFU pins and explicit re-pin; mempool tx push/pull; peer sync and push;
  lazy CP2K verification pool (`verify_max_concurrent`), last 30 blocks gate for
  template offers; structural fast sync with `dft_status.json`.
- **Worker and state:** `/get-template`, `/submit-state` (streamed binary with
  one-time ticket or loopback), `/submit-template-result`; local outbox per
  worker; per-master state upload; a result moves to another master while its
  base is fresh without recomputing CP2K. Registration uses a one-time nonce
  proof and a session; heartbeats every 30 s.
- **References:** `doc/en/FORMAT.md`, `doc/en/CONSENSUS.md`,
  `doc/en/WHITEPAPER.md`, `doc/en/ARCHITECTURE.md`, `doc/en/THREAT_MODEL.md`.

## 3. Where to look

- Repository in WSL: `~/cp2k-mace-project-zerotrust`; run everything in the
  runtime container that mounts it at `/workspace` (for example
  `cp2k-mace-cpu-312`; check `docker ps`).
- Layout: layered `src/dftnet/` (`core` -> `protocol` -> `chain`/`transport` ->
  `wallet` -> `worker`/`master`; enforced by `test/test_imports.py`). Entry
  points: `src/master/main.py`, `src/master/startup.py`,
  `src/master/master-cli.py`, `src/worker/template_worker.py`,
  `src/worker/worker-cli.py`, `src/wallet/{wallet,webwallet}.py`. The panel is
  `src/webserver/`.
- Master modules: `master/templates.py`, `template_service.py`,
  `template_wiring.py`, `verification.py`, `acceptance.py`, `blocks.py`,
  `workers.py`, `states.py`, `state_quota.py`, `quotas.py`, `rate.py`,
  `blobs.py`, `mempool.py`, `peer_blocks.py`, `sync.py`, `reorg.py`, `forks.py`,
  `push.py`, `lazy_verify.py`, `snapshot_sync.py`, `http/*`.
- Worker modules: `worker/template_client.py`, `template_runner.py`,
  `template_http.py`, `template_compute.py`, `runner.py`, `client.py`,
  `cp2k.py`, `cp2k_input.py`, `cp2k_run.py`, `cp2k_verify.py`, `cp2k_log.py`,
  `scf_ladder.py`, `scf_canary.py`, `profile_policy.py`, `status.py`.
- Chain/protocol: `protocol/{consensus,template,geometry,geometry_v301,
  geometry_v8,geometry_v9,block,tx,wire,hashing,fingerprint,spin,genesis}.py`,
  `chain/{blocks,verify,novelty,schedule,utxo_commit,utxo_trie,index*,queries,
  files_views}.py`.
- Tests: `test/test_zero_trust.py` (551 checks), `test/attack_suite.py` (23),
  `test/test_secure.py` (17), `test/test_reorg_window.py` (97),
  `test/test_scf_ladder.py` (89), `test/test_v301_service.py` (52),
  `test/test_branch_rollback.py` (27), `test/test_newborn_sync.py` (37),
  `test/test_push_sync.py` (20), `test/check_project.py --no-cp2k` (PASS=95) and
  full with CP2K (PASS=101), `test/test_docs.py` (100%), `ruff check src test`.

## 4. Invariants that must hold (not findings; violations are)

1. Numbers come from the master: E/forces/gap/mag/dipole/charges are taken only
   from the master's CP2K run starting from the submitted state; worker
   telemetry is log-only.
2. Geometry is the template draw for the block's `geom_version`, never
   worker-chosen; `template_hash` covers system, composition, dim, n_atoms,
   nonce, base, worker_address, geom_version and the full `cp2k_params`.
3. A block is written only after its physics passed on this node: the SCF
   converges within 3 steps (OT) or 6 (SMEAR) with the exact header profile, the
   WAVELET boundary warning is absent, and blobs are "used" only by a verified
   block.
4. One work unit is paid once: dedup by template hash and structure fingerprint
   before CP2K; exact reward output to the template address only.
5. Acceptance is charged (worker/IP/node quotas, new-key pool) after cheap
   checks and before CP2K; state uploads charge quota before the first byte;
   worker history is recorded for template blocks and survives a missing file
   via chain backfill.
6. Money is integer; emission and maturity are consensus; `utxo_root` matches
   the set after every block.
7. Fork choice uses CP2K-verified work only. A normal reorg checks the last 30
   branch blocks first (ascending), then older blocks at random; early switch
   happens only when verified work exceeds ours, only the checked heights are
   marked verified, and verification continues in the lazy verifier until all
   blocks are checked; a proven lie restores `rollback.json`. The newborn/stale
   reset keeps its own proof and tail-30 gate.
8. Admin API is loopback or token-authenticated; proxy headers are not trusted;
   transport off loopback is encrypted; `/submit-state` is ticket/loopback only;
   node transport keys are not derived from wallet seeds.
9. A peer cannot force an arbitrary URL, blob, oversized body or unbounded
   recomputation; limits cover block, blob, state, archive, reorg, fork search,
   CP2K deadlines and queue caches.
10. Chain identity is the genesis `block_id`; every transfer carries `forkid`;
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
- Templates: rewriting `worker_address`/`base`/`n_atoms`/`geom_version`/
  `cp2k_params` breaks `template_hash` and `block_id`; payout inside hash; base
  outside the 10-block window; base in another branch; duplicate structure
  rejected before CP2K.
- Quotas/history: size quota `min(80, round(10*s^1.5))`, floor never falls onto
  a closed size, reservations and queue/pending counts, no bypass by a new key
  or IP; template blocks recorded in `workers_history.json`; missing history
  backfilled from chain headers; quota refund on transient rejection.
- Reorg/fork choice:
  - tail-30 order (ascending) then older random; no linear prefix-from-ancestor
    verification; work accumulated only from CP2K-checked blocks;
  - early switch only when verified work strictly exceeds our verified work;
    only checked heights marked verified; verification continues (tail remainder
    newest-first, then random older) and does not stop;
  - old branch saved before switch (`rollback.json`), restored on a proven lie;
  - newborn/stale reset path prechecks the WHOLE branch structurally (headers,
    transactions, coinbase rules, UTXO, utxo_root, novelty/base window) BEFORE
    any CP2K or reset, then keeps the structural proof (1/8 blocks) and the full
    last-30 CP2K window;
  - tie keeps first-seen; a claimed heavier branch cannot skip the deep pass;
  - block substitution in the index/status after reorg.
- Snapshots/proofs: forged leaf, foreign root, wrong `seq`, proof for another
  key, installing without a verified head or `--trust`.

### 5.2 Header, hashes, serialisation

- Canonical `Wire`: key order, `-0.0` vs `0.0`, `400` vs `400.0`, NaN/Inf,
  unbounded ints, nested maps/lists; same object = one hash.
- Header field set: 23 fields for genesis (`HEADER_FIELDS`) vs 26 for template
  blocks (`HEADER_FIELDS_V301`); version, `block_id`, `prev_id`, `tx_root`,
  `utxo_root`, `dft_sha256`, `geom_version`, `template_hash`, `base`,
  `worker_address`; unknown/missing fields refused.
- Recompute hashes after any change; check `dft.json`: finite numbers, species/
  geometry/size/charge/multiplicity/diameter consistency, first-computed-block-
  only isolated-atom map, E_binding derivation.

### 5.3 DFT acceptance (the trust core)

- Template profile validation (`profile_valid`): Hamiltonian fixed, bounds and
  type strictness, unknown keys, OT keys, SMEAR key set completeness/forbidden
  stale keys, SMEAR temperature cap 300 K, `added_mos` bounds.
- State upload size/quota before first byte; state hash pinned to the verified
  file; no inline base64 bypass; `max_state_bytes(n)`; gzip storage keeps
  `state_sha256` over uncompressed bytes.
- CP2K verdict: SCF 3 steps (OT) / 6 (SMEAR); restart actually read (no ATOMIC
  GUESS fallback); nao/columns/nspin, open-shell occupied columns, SMEAR columns
  `n_occ + added_mos`, canonical WFN consistency; a SMEAR **preparation** WFN is
  never accepted as final.
- WAVELET boundary warning rejection in worker, master and peer paths (CP2K
  exit code 0 is not success!); cell rule `box_padding >= 4`, `min_cell_size >= 12`.
- Tinted E/forces/gap/mag/dipole; NaN/Inf; foreign species; wrong geometry;
  `n_atoms` above cap; wrong `dim`/cell; SMEAR energy includes -T*S and reports
  the profile's temperature.
- Verification slots and `BUSY`: a slow CP2K must not block `/get-template`,
  offers, queue commits or the event loop; timeout/busy must not lose paid work.
- SCF ladder: phase deadlines, `max_scf` continuation, flat-tail vs divergence,
  SMEAR prep never submitted, final consensus profile applied, stats JSONL
  bounded; a failed local check is reported as SCF failure before upload.
- Kernel/CPU build differences: tolerances; `.verified.json` marker not trusted
  blindly by `verify_chain(deep=False)`.

### 5.4 Network, transport, admin

- TOFU and signed `/secure/hello`; X25519/HKDF-SHA256/AES-256-GCM envelope AAD
  (from/to/method/path/ts), replay of nonce/ts, ciphertext substitution, key
  change; node key is not a wallet key; explicit re-pin paths (master-cli, worker
  trust, panel) verify the new key before replacing the pin.
- `/get-template` and `/submit-template-result` require a valid session; body
  cannot name another `worker_id`; `/submit-state` ticket is one-time, TTL-bound,
  no session exposed; state quota and size limit before the stream.
- Worker sessions: registration nonce one-time, TTL, replay refused; heartbeat
  session check; silent worker eviction; a restarted master does not let a stale
  session through; several workers per wallet by node key.
- Worker outbox: a finished result moves between masters while its base is fresh;
  transient refusals keep work and try the next master; final invalid results
  are dropped; per-master state upload cached; missing state reported.
- `workers_history.json`: template blocks feed history; backfill from chain;
  history file permissions/atomic write; no way to reset history by recreating
  a key/worker or deleting the file.
- Peers: gossip and candidate caps, SSRF/`netpolicy`, peer URL normalisation,
  own-address refusal by transport key, signed hello, push/pull mempool, bounded
  sync/reorg budgets, push applied only after verification, lazy rollback.
- Admin: loopback or `MASTER_ADMIN_TOKEN`, no `?token=`, proxy headers ignored;
  panel update only a signed tag (allowlist mounted read-only), verification
  before stop, detached restart, local `config.json`/`worker.json` merge keeps
  owner and canonical formatting.
- Panel: session/CSRF/password policy (12 chars), XSS escaping, static file
  scope, `PANEL_BIND` default and TLS; no secrets in logs or git.

### 5.5 Availability and limits

- JSON/zip bombs, huge bodies, block/state/blob sizes, compression ratio,
  `incoming` trim, blob GC; memory and disk exhaustion; state size vs
  `max_state_bytes(n)`.
- `/submit-state` quota charged once (worker/IP/node), reservation race (N
  parallel chunked uploads), refund on timeout/oversize/empty.
- Registration flood, 200 free keys, per-IP window, Sybil/history/new-key pool.
- Mempool count+bytes, fee eviction, replacement rule, tx push/pull limits.
- CP2K wall-clock and concurrency limits; deadline cancellation; no lock held
  across CP2K in template service; lazy verifier pool bounds.
- Template prefix cache bounded (one entry per chain); block index cache
  invalidation; corrupted `index.db` fallback; corrupted template queue
  preserved (not silently emptied).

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
  wallet files and backups never in git; reward-address mode does not need
  wallet keys.

### 5.8 Protocol-adjacent off-chain parts

- MACE pipeline and light client read the chain; a structural "hash trust"
  client must not claim physics verification without CP2K (`physics_verified`).
- Dumps/backups contain no secrets.

## 6. Reproduction requirements

Run inside the container (use the default Cu system in `src/config.json`; the
offline suite builds Cu fixtures):

```bash
python3 test/check_project.py --no-cp2k
python3 test/check_project.py
python3 test/test_zero_trust.py
python3 test/attack_suite.py
python3 test/test_secure.py
python3 test/test_reorg_window.py
python3 test/test_scf_ladder.py
python3 test/test_v301_service.py
python3 test/test_imports.py
python3 test/test_architecture.py
python3 test/test_docs.py
python3 test/test_logs.py
python3 test/test_types.py
ruff check src test
```

Snapshot at the time of writing: `test_zero_trust` 551 checks, `attack_suite` 23,
`test_secure` 17, `test_reorg_window` 97, `test_scf_ladder` 89,
`test_v301_service` 52, `test_branch_rollback` 27, `test_newborn_sync` 37,
`test_push_sync` 20, `test_docs` 100%, `check_project --no-cp2k` PASS=95,
full with CP2K PASS=101, `ruff` clean; mypy ratchet in `test/test_types.py`.
Re-run and record the real numbers; a finding about a rule needs a new repro; if
the rule is already checked, show the executable counterexample.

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
