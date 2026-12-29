# Independent audit assignment: zero-trust DFT calculation network

> Protocol security and correctness audit of the **whole current HEAD**. This is
> not a delta review of the last commits and not a re-check of earlier audit
> reports: treat every prior report, changelog and "already fixed" note as a
> lead, never as the audit scope. The report must be in Russian.

> **Snapshot (2026-12-29):** branch `v30.1`, HEAD `3dd9859` (untagged; nearest
> tag `v32.0.58` at `a440613`, `origin/main` at `a440613`). Verify
> `git log -1`, `git tag --points-at HEAD`, `git status -sb`, the tag signature
> and the test counts yourself; an untagged/dirty HEAD is an open release item,
> not a code finding. Fork `v32`: `PROTOCOL_VERSION = "v32"`,
> `BLOCK_VERSION = 32`, `TX_VERSION = 8`, `TEMPLATE_VERSION = 3`,
> `PROPS_VERSION = 2`; genesis `GENESIS_NONCE = 2083236895`,
> `GENESIS_TIME = 2026-12-20T00:00:00Z`; CP2K floor cutoff 600 Ry, box_padding
> 5 Å. Constants live in `src/dftnet/protocol/{consensus,template}.py`.

## 0. Role, scope and method

You are an independent security and correctness auditor of distributed
systems. You audit the **implementation**, not the design statements in the
documentation. Find real holes, broken invariants and dangerous operator
paths; do not confirm that everything is fine. The report answers directly:
**is the project ready for production?** (`Go` / `Go with caveats` /
`No-Go`, with rationale).

**Fresh, from-scratch audit.** Start from the assets, entry points, routes,
processes, files and operator actions of the current HEAD. The repository
contains earlier audit reports and historical notes; read them only as leads
and spend no more than a small fraction of the effort on them. Most of the
effort must go to fresh, independent hypotheses across the whole system.
Every high severity finding needs an executable repro (file:line plus a
command or script and its output). A finding about a rule that is already
covered by a test still needs a concrete counterexample; inspect tests for
tautology and gaps.

**Rules of engagement.** Read-only with respect to the repository and live
chains: temporary scripts in `/tmp` inside the test container, destructive
tests only on local fixtures, no attacks on third-party hosts or live servers
without the owner's permission. Record the exact HEAD, branch, date and
container/image in the report. Never copy private keys or passwords into the
report.

**Method (do all of it).**

1. Map assets and trust boundaries: keys, seeds, UTXO/money, chain files,
   `dft_status`, checkpoints, template queue, worker outbox, wallet stores,
   trust pins, config overlays, logs/metrics, panel sessions, process control.
2. Map entry points: HTTP routes (master/worker/panel), peer push/sync/pull,
   CLI tools, panel subprocesses, shell scripts, update path, MACE controls.
3. Build a **coverage matrix**: every checklist area (§5.1–§5.10) × attack
   class (forgery, authn/authz, replay, resource exhaustion, race/concurrency,
   crash/restart/recovery, secrets/keys, supply chain, operator/UI/update,
   privacy/visibility). For every cell: tested (with command), finding, or not
   tested (reason and residual risk).
4. Formulate and test **at least 8 new candidate hypotheses** in at least
   **5 distinct subsystems**. Record rejected hypotheses; a genuinely tested
   clean area is a valid result.
5. Hunt cross-component exploit chains: attacker → peer → lazy verifier /
   trusted claim / cancellation; operator action → panel → master/wallet/MACE;
   crash or restart in the middle of a write, update, reorg, claim, retry or
   pause; a MITM on plaintext public data; a trusted-master key rotation.
6. Verify the safety of every "public" or "trusted" shortcut: what exactly is
   exposed in plaintext, what a trusted IP may assert, what a local overlay or
   trust file may change.
7. Separate clearly: new findings; tests of prior leads (brief); rejected
   hypotheses; areas not checked.

## 1. Project goal

A decentralised network of scientific DFT calculations on ordinary PCs,
clusters and supercomputers:

1. masters issue **templates** and verify results with their own CP2K;
2. independent workers compute the draw of a template and submit the state;
3. masters may be many and concurrent; a worker may use any master;
4. accepted results form a UTXO blockchain whose fork choice uses
   CP2K-verified work;
5. coins are transferred safely; fiat purchase and work ordering are outside
   the protocol and must not be promised by it.

The audit answers: do the findings break these properties; are the properties
actually implemented (not merely designed); can a participant steal coins,
avoid the DFT check, freeze the network, corrupt data or make an operator
believe something false at bounded cost.

## 2. System model and current behaviour (verify it in code)

### 2.1 Components and trust boundaries

- **Master** (`src/master/main.py`, `startup.py`, `master-cli.py`, package
  `src/dftnet/master/`): issues templates (`template_service.py`,
  `template_wiring.py`), accepts worker results after its own CP2K run
  (`verification.py`, `acceptance.py`), assembles and writes blocks
  (`blocks.py`), maintains mempool (`mempool.py`), quota/rate accounting
  (`quotas.py`, `rate.py`, `workers.py`, `states.py`, `state_quota.py`,
  `blobs.py`), peer sync/push/reorg (`sync.py`, `reorg.py`, `forks.py`,
  `push.py`, `peer_blocks.py`, `peer_http.py`, `peerloop.py`, `tx_pull.py`,
  `tx_gossip.py`), lazy CP2K verification (`lazy_verify.py`), chain
  checkpoints (`chain/checkpoints.py`), `dft_status.py`, verified-work cache
  (`verified_cache.py`), trusted-master claims and cancellation
  (`trusted_masters.py`, `verify_cancel.py`), HTTP routes (`http/*`), admin
  API and panel-facing endpoints.
- **Worker** (`src/worker/template_worker.py`, `worker-cli.py`, package
  `src/dftnet/worker/`): registration/session, template draw
  (`template_client.py`, `template_compute.py`), SCF ladder
  (`scf_ladder.py`, `scf_canary.py`), CP2K run loop and parsing
  (`cp2k_run.py`, `cp2k_verify.py`, `cp2k_log.py`, `cp2k_input.py`),
  outbox/resume (`runner.py`, `template_runner.py`, `job_store.py`), status
  files.
- **Wallet** (`src/wallet/{wallet,webwallet}.py`, `src/dftnet/wallet/`):
  encrypted key store, addresses, UTXO/balances/transactions, local money
  finality (`chain/finality.py`, `dft_finality` policy), own chain view
  (`sync.py`), mempool view (`remote.py`), sending, sealed transport
  (`transport.py`), panel adapter (`web.py`, `views.py`).
- **Panel / node operations** (`src/webserver/`): session auth, process
  manager (`procs.js`, `pidstate.js`), config overlay and forms
  (`config_overlay.js`, `config_text.js`, `reqHandler.js`), trust/node-key
  views, secure-client key management (`secure_clients.js`), update flow
  (`update.js`, `scripts/panel_update.sh`, `scripts/update_remote.sh`,
  `run.sh`), MACE controls and logs, local worker token.
- **Peers and external secure clients**: peer masters (signed `/secure/hello`,
  TOFU pins in `results/master_trust.json`), workers (TOFU in
  `results/worker_trust.json`), wallets (TOFU in `results/wallet_trust.json`),
  configured exchange/panel X25519 keys (`secure_clients`) with read-only
  route allowlist and per-key budgets.
- **Protocol-adjacent off-chain tools**: MACE pipeline (`mace_pipeline/`),
  light chain client (`mace_pipeline/light/`), metrics (`core/metrics.py`,
  `scripts/paper_metrics.py`), snapshot/backup tooling, config migration
  scripts. They are outside consensus but visible to the operator and share
  the node/filesystem.

### 2.2 Protocol, money and consensus (verify constants and rules in code)

- **Blocks:** block 1 is the deterministic consensus genesis (no DFT, no
  state, no coinbase; fixed nonce/time; system, composition, chemistry,
  charge, multiplicity, atom diameter from config; 23 header fields). Every
  later block is a template block: same header plus `template_hash`, `base`,
  `worker_address` (26 fields). Block 1 has `geom_version = 5`; template
  blocks use `geom_version` 7, 8 or 9, each validated with its own sampler
  (`geometry_v301`, `geometry_v8`, `geometry_v9`); `template_geometry_version`
  defaults to 8, 9 is opt-in; peers accept all three. `state_path` must equal
  `blobs/<state_sha256>.wfn`.
- **Template:** unsigned `{version: 3, system, composition, dim, n_atoms,
  nonce, base_id, worker_address, geom_version, cp2k_params, template_hash}`;
  `template_hash = sha256("cp2k-template-v1\0" + Wire(body))`;
  `seed = int(sha256("cp2k-template-seed-v1\0" + template_hash bytes))`.
  `base_id` must be an ancestor within `TEMPLATE_WINDOW_BLOCKS = 10`;
  `worker_address` and `cp2k_params` are covered by the hash.
- **Geometry and cell:** deterministic draw from the seed, species from
  composition, coordinates canonicalised to 1e-3 Å. v8 grows a compact
  valence-aware cluster (oxidation-state chemistry; no O-O in oxides and no
  Na-Na in salts); v9 keeps v8 for one formula unit and places independent
  molecules at van der Waals separation; v8 redraws a homonuclear trimer whose
  sides differ by less than 3 %. `atom_diameter` is derived from the drawn
  structure. Cell rule: `box_padding >= 5 Å`, `min_cell_size >= 12 Å`;
  results with the CP2K WAVELET boundary warning (`Density non-zero on the
  edges of the unit cell`, exit code 0) are rejected everywhere.
- **CP2K profile:** the consensus fixes the Hamiltonian (PBE-D3(BJ),
  chemistry basis/potential, WAVELET/PERIODIC NONE, cell/vacuum rule, charge,
  multiplicity rule) and a quality floor; the master chooses numerical
  settings inside `profile_valid`: cutoff 600..800, rel_cutoff 50..100,
  `0 < eps_default <= 1e-10`, `0 < eps_scf <= 1e-5`, max_scf 1..2000,
  box_padding 5..12, min_cell_size 12..24 and whitelisted solver keys, or a
  validated final SMEAR profile (0 < smear_temperature <= 300 K, bounded
  mixer/alpha/beta/added_mos; SMEAR energy includes `-T*S`). Default profile:
  cutoff 600, rel_cutoff 50, eps_default 1e-10, eps_scf 1e-5, max_scf 200,
  box_padding 5, OT DIIS + FULL_SINGLE_INVERSE.
- **Acceptance:** template shape/hash/payout, base window, draw for the
  block's `geom_version`, size quota, novelty (`NOVELTY_DELTA_ANG = 0.1 Å`),
  deterministic multiplicity (`protocol/spin.py`), CP2K from the submitted
  state with the exact header profile: SCF converged within **3 steps for OT /
  6 for SMEAR** (`RESTART_VERIFY_SCF` / `RESTART_VERIFY_SCF_SMEAR`), E, forces,
  gap, mag, dipole and other observables only from the master's run;
  isolated-atom map only in the first computed block; no WAVELET warning.
  Coinbase: at least one plain `p2pkh` output of exactly `REWARD_VALUE` to the
  template address and at most one other output with remainder plus fees to
  the assembler (if worker address is also the assembler, two outputs to it).
- **Money:** UTXO, integer base units (`1 DFT = 1 000 000` units), hybrid
  Ed25519 + ML-DSA-65 signatures, bech32 `dft1...` addresses, `forkid =
  block_id(block 1)` in every transaction, `COINBASE_MATURITY = 30`,
  `COINBASE_VALUE = 50 000 000`, `REWARD_VALUE = 25 000 000`. Policies:
  `p2pkh`, `m_of_n` (<= 15 keys), `timelock`, `hashlock`, `or` (<= 4 branches,
  at most one `or` on a spendable path). UTXO roots/trie/proofs/snapshots are
  implemented in `chain/utxo_commit.py`, `utxo_trie.py`, `snapshot_sync.py`.
- **Fork choice and reorg:** work is `sum n_atoms^3` of CP2K-verified blocks;
  a branch is compared only above the common ancestor, from the tip downward,
  with a cheap claimed-work gate (no CP2K for a lighter branch) and a full
  structural/money precheck of a long branch without state blobs before CP2K
  or rollback; there is no absolute reorg window and no separate
  newborn/stale reset. The old branch is saved in `rollback.json` and restored
  on a proven lie. `reorg_from_peer` / `work_gated` logic in `sync.py`,
  `reorg.py`, `forks.py`. A missing state blob is a peer quarantine counted
  per branch in the lazy verifier.
- **Chain checkpoints:** a pinned list `(forkid, height, block_id)` in
  `chain/checkpoints.py` (`CHECKPOINTS`, verifier `BLOCK_CHECKPOINT = 4035`)
  lets a new master trust a pinned prefix by block hashes without CP2K or
  `.wfn` files. Apply/verify functions must bind to the chain `forkid` and
  must never overwrite a record already verified locally (see §4).
- **Lazy verification and status:** structural fast sync writes blocks with a
  `dft_status.json` map `seq -> {block_id, verified, source, checked_at,
  reason}`. The lazy verifier pool (`lazy_verify.py`) verifies the fresh
  window (last `RECENT_WINDOW = 30` blocks, head first, newest first), then
  random older heights; a head failure pauses templates. It calls the same
  `accept_peer_block(write=False, verify_dft=True)` path as peer acceptance.
  `dft_status` distinguishes `verified` (local CP2K, trusted master/checkpoint,
  ...), `is_trusted` (source `checkpoint` or `trusted:*`), `cp2k_verified`
  (local CP2K only; genesis is always a CP2K claim; a legacy chain without a
  status file claims all blocks). Verified-work cache (`verified_cache.py`) is
  keyed by block_id and verifier fingerprint.
- **Difficulty and block time:** consensus schedule and time catch-up rules in
  `protocol/consensus.py` / schedule code; check per-block and floor
  measurement, cached prefix counts and catch-up split.

### 2.3 Stored data, recovery and consistency

- Chain files under `results/<element>/`: `blocks/NNNNNN_<system>_<n>.zip`
  (`header.json`, `dft.json`, `tx-*.json`), `blobs/<sha>.wfn` (possibly
  gzip), `frames/`, `index.db` (SQLite, rebuildable), `dft_status.json`,
  `mempool.json`, `workers_history.json`, `failed_ids`/`verified_ids`,
  `rollback.json` / branch backup, snapshots, `master_cp2k/` live logs.
- Atomic writes and backups (`core/durable.py`, `chain/store.py`,
  `dft_status.py`, `checkpoint.py` in MACE): crash/restart must not leave a
  half-written block, status, index, overlay, trust file or wallet.
- Config overlays: `results/config.local.json` and `results/worker.local.json`
  (`core/local_config.py`, `scripts/merge_local_settings.py`,
  `scripts/migrate_local_overlay.py`); tracked `src/config.json` and
  `src/worker.json` remain release defaults. Merge/update keeps owner and
  canonical formatting; a release-profile change must replace a stale local
  `cp2k_profile`.
- Two-day address cleanup (`peer_cleanup.py`, `master_cleanup.js`): unreachable
  addresses are forgotten across settings/panel by normalised `host:port`;
  loopback addresses and this node's own address are never removed. RFC1918
  addresses (`10/8`, `172.16/12`, `192.168/16`) of OTHER nodes are ordinary
  peers and ARE removed - pinned by `test/test_peer_cleanup.py` and
  `test/test_master_cleanup.js` (audit 2026-12-29, Info).
- Template results are not final while `queued`: the master keeps bounded
  outcomes by `template_hash`; `POST /template-result-status` returns
  `queued|verifying|written|dropped|rejected|unknown`; the worker persists
  `pending_verify: true` outbox entries and polls status. `finality.py` and
  `CONSENSUS.md`: finality follows `verified=true`, including
  `checkpoint`/`trusted:*`.
- Backups/snapshots/GC: `blobs` used/missing/GC rules, snapshots, backup
  scripts (`doc/*/BACKUP.md`), restore from `rollback.json`.

### 2.4 Trusted masters, CP2K claims and cancellation

- `config.json -> trusted_masters` is a local operator list of IPs/hosts
  (`trusted_masters.py`). Only a trusted source may assert a CP2K claim, and
  only for the exact `block_id` it holds.
- Claim transport: `X-CP2K-Verified: <block_id>` on `/chain/block` (inside
  the sealed envelope `h` header map; stripped from plaintext), `verified=
  <block_id>` on peer push (push requires the sealed channel), and
  `cp2k_verified` / `block_id` in `/chain/block-meta/{seq}` (sealed only) for
  the ping-cycle refresh (`sync.refresh_trusted_claims`). The claim is accepted
  only when the source host is in `trusted_masters`, the claimed id equals the
  block's exact id, and the block was not already verified; accepted claims
  are marked `source = "trusted:<host>"` and are **not** a local CP2K claim
  (`cp2k_verified` false). Genesis is always a CP2K claim.
- Refresh: `PeerLoop` ping kicks `_kick_trusted_claims` (`main.py`,
  throttled/single-flight); it asks a trusted master for the newest unverified
  blocks up to a bounded batch (`TRUSTED_CLAIM_BATCH = 30`). A peer 429 stops
  the pass quietly. A claim for another block id at the same height must not
  mark or cancel anything.
- **Cancellation:** when a trusted claim marks a block verified while this
  node is still recomputing that exact block with CP2K (lazy verifier or
  branch/peer acceptance), `verify_cancel.py` cancels the running run by exact
  `block_id`: `peer_blocks.accept_peer_block` runs the CP2K recompute inside
  `verify_cancel.scope(block_id)`; `sync.refresh_trusted_claims` and the
  `trusted_now` path call `verify_cancel.cancel(bid)`; the master verification
  wrapper injects the thread-local cancel event into
  `cp2k_verify.verify_state_from_wfn`, which passes it to both the main and gap
  CP2K runs (`run_cp2k_with_live_log(cancel=...)`, child SIGKILL). A cancelled
  run returns `{ok: False, cancelled: True}` — no verdict, no peer quarantine,
  no system-failure backoff; a pre-cancelled run must not start CP2K; an
  already trusted block skips CP2K entirely (a locally CP2K-verified block is
  still re-run when the verifier fingerprint changes). A claim for another
  `block_id` (for example a branch block at the same height) must change
  nothing.

### 2.5 Transport, visibility and secure clients

- Off loopback, node transport uses X25519 → HKDF-SHA256 → AES-256-GCM with
  AAD (from/to/method/path/ts), replay guard (known/stranger shares), signed
  `/secure/hello`, node transport key in `<results>/node/<role>-<name>.json`
  (0600) separate from wallet seeds; TOFU pins in `results/*_trust.json` and
  explicit re-pin paths (master-cli, worker trust, panel). `/submit-state` is
  the only streamed path without an envelope and is protected by a one-time
  ticket or loopback. `/state-ticket` requires encryption.
- **Public plaintext reads:** blocks are public data. `/chain/header/{seq}`,
  `/chain/block/{seq}`, `/chain/block-meta/{seq}`, `/chain/blob/{sha}` and the
  mempool lookups `/tx/mempool`, `/tx/by-id/{txid}` are readable over plaintext
  from any address so a wallet can sync and see pending transactions without
  encryption. Outside a sealed channel `X-CP2K-Verified` is stripped and
  `cp2k_verified` in JSON is false. `require_secure_reads` defaults to
  **false**; setting it true (or `MASTER_REQUIRE_SECURE_READS=1`) is opt-in
  hardening that closes `/tx/mempool` and `/tx/by-id` to non-loopback
  plaintext with HTTP 426, while blocks/headers stay public.
- **Sealed responses:** `SecureASGIMiddleware` collects and encrypts the inner
  response; `http.response.pathsend` is hidden from the inner app so Starlette
  `FileResponse` streams via `http.response.body`, and a raw pathsend message
  is read defensively with `RESPONSE_MAX_BYTES` (413 on overflow, 500 when
  unreadable); `inner_receive` blocks after the request body until the
  response drains (uvicorn announces ASGI spec 2.3 and FileResponse watches
  `receive()` for a disconnect). 401/426 are returned as plain outer HTTP
  errors, not envelopes. Envelope/body caps: `CONVERT_BYTES_PER_MIN = 512
  MiB/min`, `CONVERT_MAX_BYTES` fits base64 of the 64 MiB zip, `RESPONSE_MAX_
  BYTES = 128 MiB`, `PREAUTH_BYTES_PER_MIN`, route-specific caps.
- **Secure clients (`secure_clients`):** static X25519 public keys (64 hex)
  of panels/exchangers. They are known replay-guard senders, restricted to a
  read-only GET allowlist (`EXCHANGE_READ_PATHS`/`PATTERNS`: `/secure/hello`,
  `/chain/height`, `/chain/header/N`, `/chain/block-meta/N`,
  `/chain/block/N`, `/chain/blob/SHA`, `/tx/mempool`, `/tx/by-id/TXID`,
  `/utxo/snapshot`, `/utxo/proof`, `/peers`), with per-key byte budget
  `EXCHANGE_BYTES_PER_MIN = 2 GiB/min` and per-key `rate_key =
  "exchange:<hex>"`; `/tx/submit` is not in the allowed set. Keys come from
  `config.json`, `MASTER_SECURE_CLIENTS`, or the operator overlay
  (`results/config.local.json`).
- **Admin/panel key management:** `GET/POST/DELETE /admin/secure-clients`
  (loopback or admin token) validates `^[0-9a-f]{64}$` after trim/lower-case,
  rejects duplicates (409) and env keys (409 on delete), updates live
  `CONFIG["secure_clients"]`, persists through `persist_value` to the overlay
  and logs `admin.secure_client_added/removed`. Panel endpoints
  `/api/master/secure-clients` (GET/add/remove) use the live admin API when the
  master answers, otherwise edit the same overlay; the panel card shows env
  keys read-only; invalid/duplicate input is an explicit error and changes
  nothing. Admin token/loopback guards (`http/guards.py`): `/admin` and
  `/admin/*`; proxy headers ignored; no `?token=`.
- Read visibility and side effects: investigate whether any plaintext or
  unauthenticated route can change state, consume budget, leak a CP2K claim,
  or be used as an SSRF/relay.

### 2.6 Wallet

- Key store: Argon2id + ChaCha20-Poly1305, AAD binding address; password policy
  12+ characters; addresses `dft1...`, HD import/export, backup/restore,
  rename, password change, reward-address mode without wallet keys.
- Local view and money finality: wallet keeps `results/.wallet/chain/<system>`
  (local blocks hardlinked, tail fetched from reachable masters); mempool
  bodies cached in `results/.wallet/mempool.json`; mempool and master probes
  are parallel/bounded. `dft_finality` policy (`src/wallet.json`: `block`
  default / `warn` / `off`) uses `chain/finality.py` over `dft_status.json`;
  under `block` a coin is final only when its creating block and ancestry to
  genesis are contiguously verified; above that it is `awaiting_dft`, neither
  credited nor spent. Verify that no consensus rule depends on this local
  policy.
- **Sealed wallet channel (`wallet/transport.py`):** all wallet master calls
  (`sync.py`, `remote.py`, `web.py`, `core.py`: height, header, block, mempool,
  tx/by-id, tx/submit) use `SecureClient` (X25519 + AES-GCM). The wallet owns
  a transport key in `results/node/wallet.json` (0600, not derived from a
  wallet seed). Each master's X25519 key is pinned on first contact in
  `results/wallet_trust.json` (TOFU); a changed key raises `SecureError` and
  never falls back to plaintext; a master without `/secure/hello` (404/405/501)
  is read over plaintext only until a pin exists; once pinned, a broken hello
  must not downgrade. `webwallet.py info` exposes the `transport` block
  (`sealed`, `trust_file`, `node_key_file`, `pins`). The first contact remains
  TOFU (operator compares fingerprints out-of-band); plaintext public reads
  remain available for other clients by design.
- Wallet panel/CLI: `src/wallet/webwallet.py` JSON adapter, password/phrase
  environment variables, master list from CLI/config, dead-master timeout
  bounded, send to all masters in parallel (accepted list survives a dead
  master), transaction details and mempool; no secrets in output/logs.

### 2.7 Panel, process control, configuration and updates

- Panel (`src/webserver/`) runs inside the container as a Node process:
  session/cookie auth, password policy 12 chars (wallet password separate),
  CSRF/session handling, static file scope, TLS on 8443/HTTP on loopback,
  `PANEL_BIND` semantics; XSS escaping for every foreign string (`esc`/`t`),
  no unsafe HTML. Process manager (`procs.js`, `pidstate.js`): one master and
  one MACE pipeline at a time (panel or adopted from `/proc`), lock fields and
  API refusals, stop by PID tree, zombie handling, process registry/logs.
- Master settings UI whitelist (`MASTER_VISIBLE`): only operator master
  settings; trusted masters, `secure_clients`, `require_secure_reads`,
  verbose CP2K, timeouts, system, etc. Saving settings while a master runs is
  refused; settings persist to `results/config.local.json`, not tracked files.
  Trust operations (trusted client keys, node keys, peer trust, rekey) must
  validate, persist and audit; a panel form/API must not be a path traversal,
  command injection, arbitrary file write or privilege escalation via the
  container.
- Panel features added recently and to audit as first-class surfaces: the
  secure-clients card and endpoints; MACE tab (start/stop, **Pause/Resume**,
  final-CP2K table with **Retry**, per-row errors, live CP2K step parsed from
  the newest `.out`/`MAX_SCF`; `/api/mace/pause`, `/api/mace/final`,
  `/api/mace/retry`, retry queue file) and MACE log viewer; node-key
  fingerprints; update check (`GET /api/update/check?force=1`) and the
  signed-tag update flow.
- Updates/ops: `scripts/panel_update.sh`, `scripts/update_remote.sh`,
  `run.sh`: verified signed tag before stopping roles, overlay merge keeps
  local settings/owner/canonical formatting, roles restored only after a
  successful update, non-zero exit on any server failure, SSH key in 0600
  temp file with trap cleanup, `BatchMode=yes`, `ConnectTimeout`, no secrets
  in logs; `make update`.
- Local worker priority: `X-Local-Token` matches 0600
  `<results>/node/local_worker.token`; proxy headers rejected by presence;
  loopback alone does not prove an own worker; local results are CP2K-verified
  like any other; local worker is held busy until one verification attempt.

### 2.8 Protocol-adjacent off-chain tools

- **Light client** (`mace_pipeline/light/`): reads frames from the chain/cache;
  structural "hash trust" must be distinguishable from physics verification
  (`physics_verified`); it must not report CP2K-verified work without a
  verified status.
- **Metrics** (`core/metrics.py`, `scripts/paper_metrics.py`): NDJSON
  append-only, field/line bounds, rotation, strict JSON, no path traversal via
  element/struct_id; metrics are local-only.
- **MACE pipeline** (`mace_pipeline/run_mace.py`, `search.py`, `final_dft.py`,
  `checkpoint.py`, `mace_control.py`, `final_dft_minima.py`,
  `xyz_to_html.py`, `light/`): off-protocol operator tool that trains a MACE
  model on accepted chain frames, searches minima and runs final CP2K on
  relaxed structures. Audit: atomic checkpoints (`mace_state_<system>.json` +
  `.bak`) and crash resume; pause flag (`mace_pause_<system>.flag`, panel
  Pause/Resume, pipeline wait at stage boundaries, CP2K child SIGSTOP/SIGCONT
  and paused time excluded from the CP2K timeout); retry queue
  (`mace_retry_<system>.json`) and `--retry-final`; `RETRY_LADDER` (restart
  FULL_ALL → CG 2PNT → SMEAR preparation → smear finalize → CG 3PNT →
  consensus; bounded steps/time; only solver path, Hamiltonian unchanged);
  non-converged SCF (MAX_SCF without "SCF run converged") is failed, including
  legacy records without `scf_converged` (lookup by project JSON/CP2K log) and
  retry history; panel progress table/step display escapes all strings and
  serves only configured paths; MACE pause/retry/paths cannot read secrets,
  write outside the project/output dir, or affect the master/wallet/consensus.
- **Scripts/tooling** (`run.sh`, `panel.sh`, `scripts/*`, `make` targets):
  quoting/argument injection, symlink/temp races, file permissions, traps,
  backups/restore, container assumptions.

### 2.9 Reference documents

`doc/en/{ARCHITECTURE,THREAT_MODEL,FORMAT,CONSENSUS,WHITEPAPER,MEASUREMENTS,
RUNBOOK,BACKUP,PUBLISHING,AUDIT,CHANGELOG,QUICKSTART}.md` (and their Russian
counterparts). Documentation may lag behind code; verify the code.

## 3. Where to look

- Repository: `/home/papa/cp2k-mace-project-zerotrust` (WSL); run everything in
  the runtime container that mounts it at `/workspace` (for example
  `cp2k-mace-cpu` or `cp2k-mace-cpu-312`; check `docker ps`). The panel is a
  Node process; master/worker are Python processes; tests live in `test/`.
- Layout: layered `src/dftnet/` (`core` -> `protocol` -> `chain`/`transport`
  -> `wallet` -> `worker`/`master`; enforced by `test/test_imports.py`).
  Entry points: `src/master/main.py`, `startup.py`, `master-cli.py`;
  `src/worker/template_worker.py`, `worker-cli.py`;
  `src/wallet/{wallet,webwallet}.py`; `src/webserver/index.js`,
  `reqHandler.js`, `procs.js`, `views/pages/index.ejs`.
- Master modules: `master/templates.py`, `template_service.py`,
  `template_wiring.py`, `verification.py`, `acceptance.py`, `blocks.py`,
  `workers.py`, `states.py`, `state_quota.py`, `quotas.py`, `rate.py`,
  `blobs.py`, `mempool.py`, `peer_blocks.py`, `sync.py`, `reorg.py`, `forks.py`,
  `push.py`, `lazy_verify.py`, `snapshot_sync.py`, `checkpoints.py`,
  `dft_status.py`, `verified_cache.py`, `trusted_masters.py`, `verify_cancel.py`,
  `peer_http.py`, `peerloop.py`, `tx_pull.py`, `tx_gossip.py`, `http/*`.
- Worker modules: `worker/{template_client,template_runner,template_http,
  template_compute,runner,client,cp2k,cp2k_input,cp2k_run,cp2k_verify,cp2k_log,
  scf_ladder,scf_canary,profile_policy,status,wfn}.py`.
- Chain/protocol: `protocol/{consensus,template,geometry,geometry_v301,
  geometry_v8,geometry_v9,block,tx,wire,hashing,fingerprint,spin,genesis,pq}.py`,
  `chain/{blocks,verify,novelty,schedule,checkpoints,utxo_commit,utxo_trie,
  index,index_db,queries,files_views,store,finality,genesis,blob*}.py`.
- Transport/wallet: `transport/{secure,client,http,identity,seen,selfinfo}.py`,
  `wallet/{core,file,hd,mnemonic,remote,scan,settings,store,sync,transport,views,
  web}.py`.
- Protocol-adjacent: `mace_pipeline/` (all modules, including `light/`),
  `core/{metrics,local_config,local_token,durable,paths,reasons,netpolicy}.py`,
  `scripts/*`, `run.sh`, `panel.sh`.
- Panel static/JS: `src/webserver/{auth,config_overlay,config_text,constants,
  i18n,known_masters,mace_report,master_cleanup,pidstate,presets,procs,
  reqHandler,secure_clients,update}.js`, `views/pages/index.ejs`,
  `static_pages/*`, `views/*.ejs` if any.
- Tests and checks (counts are a 2026-12-29 snapshot and drift; re-run and
  record your numbers): `test/check_project.py --no-cp2k` (PASS=126 at this
  snapshot), full CP2K `check_project.py`, `test/attack_suite.py`,
  `test/test_zero_trust.py`, `test/test_secure.py`, `test/test_secure_exchange.py`,
  `test/test_trusted_masters.py`, `test/test_verify_cancel.py`,
  `test/test_wallet_sync.py`, `test/test_wallet_sealed.py`,
  `test/test_wallet_mempool.py`, `test/test_wallet_send_masters.py`,
  `test/test_lazy_parallel.py`, `test/test_reorg_window.py`,
  `test/test_work_gated_branch.py`, `test/test_branch_rollback.py`,
  `test/test_checkpoints.py`, `test/test_local_finality.py`,
  `test/test_scf_ladder.py`, `test/test_worker_resume.py`,
  `test/test_v301_{client,service,runner,templates,protocol,block,audit,route,
  compute}.py`, `test/test_audit_fixes.py`, `test/test_verified_cache.py`,
  `test/test_peer_cleanup.py`, `test/test_master_cleanup.js`,
  `test/test_secure_clients.js`, `test/test_one_master.js`,
  `test/test_one_mace.js`, `test/test_mace_{report,checkpoint,selection,
  validation,search,analysis}.py`, `test/test_mace_final.js`,
  `test/test_mace_retry.py`, `test/test_logs.py`, `test/test_architecture.py`,
  `test/test_docs.py`, `test/test_types.py` (mypy unavailable in the runtime
  image may print SKIP; that is an unverified item, not a PASS), `ruff check
  src test` (may be unavailable in the runtime image; run in a dev/CI image
  and record the result).

## 4. Invariants that must hold (violations are findings)

1. **Numbers come from the master:** E, forces, gap, mag, dipole, charges and
   other observables only from the master's own CP2K run from the submitted
   state; worker telemetry is log-only.
2. **Geometry is the template draw** for the block's `geom_version`;
   `template_hash` covers system, composition, dim, n_atoms, nonce, base,
   worker_address, geom_version and the full `cp2k_params`; `base` within 10
   blocks; no worker-chosen structure.
3. **A block is written only after its physics passed on this node** (except
   a block explicitly accepted by a trusted master's claim or a forkid-bound
   checkpoint): SCF converges within 3 (OT) / 6 (SMEAR) steps with the exact
   header profile, no WAVELET boundary warning, and a blob is "used" only by a
   verified block.
4. **Trusted claim rules:** only a source in `trusted_masters` may claim; the
   claim must come from an authenticated channel (sealed envelope / pushed
   block; never from a plaintext-forged header), must match the exact
   `block_id`, must not mark another block id at the same height, and must be
   recorded as `trusted:*`, not as a local CP2K claim. Genesis is always a
   CP2K claim; a legacy chain without `dft_status.json` claims its blocks.
   A trusted claim for the exact block stops a local CP2K recomputation of
   that block (child killed, cancelled verdict, no peer blame), while a claim
   for another block id at the same height changes nothing and an already
   local-CP2K-verified block is not silently skipped when the verifier
   fingerprint changes.
5. **One work unit is paid once:** dedup by template hash/structure
   fingerprint before CP2K; exact reward `p2pkh` output to the template
   address only; at most one remainder output to the assembler.
6. **Acceptance is charged** (worker/IP/node quotas, new-key pool) after cheap
   checks and before CP2K; state uploads charge quota before the first byte;
   template-result `queued` is not final; history is recorded for template
   blocks and survives a missing file via chain backfill; history cannot be
   reset by recreating a worker or deleting the file.
7. **Money is integer;** emission, maturity and schedule are consensus;
   `utxo_root` matches the set after every block; every transaction carries
   `forkid`.
8. **Fork choice uses CP2K-verified work only**, above the common ancestor,
   from the tip downward, with one work gate for long/newborn/stale/adult
   branches (no absolute window), cheap gate without CP2K for a lighter
   branch, full structural precheck for a long branch, rollback only after a
   work win, `rollback.json` restore on a proven lie, missing blob = peer
   quarantine counted per branch. Local money finality follows the contiguous
   verified prefix under `dft_finality=block` and must not alter consensus.
9. **Admin API is loopback or token-authenticated**, proxy headers are not
   trusted, transport off loopback is encrypted, `/submit-state` is
   ticket/loopback only, node transport keys are separate from wallet keys and
   not derived from a wallet seed. Loopback alone does not prove an own
   worker: local priority needs loopback AND matching `X-Local-Token` (0600
   secret, fail closed, proxy headers rejected by presence); all results,
   local included, are CP2K-verified by the master; the local worker is held
   busy until one verification attempt.
10. **Public data vs sealed claims:** blocks, headers, block-meta, blobs and
    mempool entries are public plaintext reads; `X-CP2K-Verified` and
    `cp2k_verified` are never exposed or trusted outside a sealed channel
    (header stripped, JSON false); `require_secure_reads` opt-in only closes
    the mempool routes with 426. Sealed responses must not lose bytes
    (FileResponse pathsend handled, streaming complete, 413/500 correctly
    returned, no deadlock on receive drain). `secure_clients` keys are
    validated, live-applied to the running master, persisted to the operator
    overlay, env-sourced keys cannot be deleted; an exchange key gets only the
    read-only allowlist and per-key budget; removing a key revokes access
    (immediately or as documented for a stopped master).
11. **Wallet sealed channel:** the wallet's own X25519 node key is not derived
    from a wallet seed; master keys are TOFU-pinned in `wallet_trust.json`; a
    changed key is refused (`SecureError`) with no plaintext downgrade; a
    legacy master without `/secure/hello` is read in plaintext only until a pin
    exists; once pinned a broken hello cannot downgrade; the wallet's chain
    view, mempool, transaction details and submission use this channel; the
    first-contact TOFU limitation is documented and verifiable out-of-band.
12. **No unbounded resource use:** body, block, blob, state, archive, reorg,
    fork search, CP2K deadline, cancellation, lazy pool, queue caches, MACE
    retry/pause files and logs are bounded; a peer/requester cannot force an
    arbitrary URL (SSRF/`netpolicy` including embedded IPv4), huge body, zip
    bomb or unbounded recomputation; redirects are not followed and DNS is
    resolved once to the validated address; no lock is held across CP2K in
    template service or lazy verifier.
13. **Chain identity is the genesis `block_id`;** another genesis is another
    network; `forkid` binds transactions, blocks and checkpoints; a checkpoint
    for another forkid is refused; `apply_status` never overwrites a verified
    record with checkpoint/trusted data.
14. **Malformed data never escapes a verdict function as an exception:** huge
    integers, non-object transaction items, non-string `txid`, `NaN`/`Infinity`
    rejected at JSON parse, bad profile values, wrong `version` type (`8.0`
    vs `8`) produce coded problems (`TX_SHAPE`, `TX_TXID`, `DFT_NUMBER`,
    `BLOCK_COMPOSITION`, `BLOCK_GEOMETRY`, `TEMPLATE_SHAPE`, ...), not HTTP
    500 or a broken loop; cost is bounded.
15. **Spin multiplicity is consensus** (`effective_multiplicity`), never a
    config override; a peer recomputes with the header's multiplicity,
    charge, composition and chemistry.
16. **Recovery is consistent:** crash/restart during a block write, status
    write, checkpoint apply, template result, reorg/rollback, update, secure-
    client key change, wallet trust change or MACE checkpoint/pause/retry
    leaves the node either in the old or the new valid state; completed work
    is not lost; no stale "queued"/"running"/"verified" claim survives a
    rollback or GC (missing `.wfn` demotes the block and re-queues it).
17. **Operator UI/API cannot cross trust boundaries:** panel forms/endpoints
    cannot read/write outside the project or allowed dirs, cannot inject shell
    arguments into subprocesses (master/worker/wallet/MACE/update), cannot
    bypass process locks (one master, one MACE), cannot weaken auth/CSRF/XSS
    protections, and update/reinstall/restore paths never lose local overlay
    settings or stop roles before verification.
18. **Off-chain tools stay off consensus:** MACE/light client/metrics/scripts
    never change consensus rules, never bypass CP2K verification, never expose
    wallet/master secrets, and their local claims (`physics_verified`,
    final CP2K results, step counters) are honest and bounded.

## 5. What to check

### 5.1 Money and consensus
Coinbase shape/emission/fees/maturity, no hidden or frozen worker reward
through `or`/`timelock`/`m_of_n`; transfers: integer values, negative/NaN/
overflow, double spend in/across blocks, missing/foreign/reused signatures,
hybrid Ed25519 + ML-DSA-65, `txid` commitment, `forkid`, witness; policies
(`m_of_n <= 15`, `timelock`, `hashlock`, `or <= 4`, one `or` per path), HTLC
claim/refund race; garbage shapes -> coded problems; fork choice/reorg rules
(verified work only above ancestor, tip-down, precheck, byte binding,
rollback/restore, missing blob per-branch quarantine, index rebuild); size
quota and novelty/reservation accounting; deterministic multiplicity;
difficulty schedule/time catch-up; checkpoints (forkid binding, heights, no
CP2K trust leak, interaction with reorg/rollback/GC); genesis claim rules;
worker history/quotas.

### 5.2 Header, hashes, serialisation
Header field sets (23/26), `block_id` computation matches header content,
`tx_root`, `utxo_root`, `dft_sha256`, `state_path == blobs/<sha>.wfn`,
`geom_version` handling, canonical coordinate/numbers, `TX_VERSION` strictly
int, JSON strictness, huge numbers, duplicate fields/keys if parser permits,
wire format ambiguity; `validate_header` vs block parsing paths; light/snapshot
paths use the same rules.

### 5.3 DFT acceptance (the trust core)
- `verification.py` / `acceptance.py` / `cp2k_verify.py`: input built from
  master config + header profile (never worker values); `profile_valid`
  boundaries and floor; restart from submitted WFN; restart-read confirmation
  (`check_restart_reading`, `require_restart_read_confirmation`); NAO/column
  counts; 3/6 step convergence; `IGNORE_CONVERGENCE_FAILURE` handling;
  WAVELET boundary warning; SMEAR entropic term and added MOs; energy/forces/
  observables tolerances; isolated atom map only on first computed block;
  canonical WFN; gap pass (`_gap_spectrum`) result and cancellation.
- Worker submission path: state ticket/session/quota, stream size/sha,
  structural WFN checks, state quota/refund/race, reject garbage before CP2K,
  no trusted-local verdict; local token priority only.
- Peer recompute path: header profile/chemistry/charge/multiplicity from
  header, verified-work cache hit bound to `block_id` + verifier fingerprint,
  cache invalidation (build/profile/tolerance) and cache poisoning, cache
  remember failure, `accept_peer_block` structure checks with
  `structure_checked=True`, blob materialization/uncompression, tolerance
  checks, quarantine only on proven lies, cancelled runs not blamed.
- Trusted claim/cancellation: `X-CP2K-Verified` / `verified=` / block-meta
  claim source (sealed vs plaintext), exact id and trusted IP, refresh pass
  batching/429/backoff, claim race with local verification and cancellation
  (exact id, no wrong-id cancellation, pre-cancel skip, local-verified record
  recheck on fingerprint change), genesis claim, legacy no-status behavior,
  `cp2k_verified` vs `is_trusted` vs `is_verified` semantics and consistency
  across HTTP responses, push headers and push URLs.
- `verify_cancel.py` / `lazy_verify.py`: scope registry cleanup on exception,
  multiple concurrent verifications of same block id, cancellation of gap pass
  and main run, killed child reaping, cancelled run not counted toward
  transient/retry limits, no temp/log leak, thread-local isolation between
  concurrent acceptor/lazy verifier/branch checks, no cancel of unrelated
  block same seq.

### 5.4 Network, transport, admin, panel
- Envelope: AAD binding (from/to/method/path/ts), seal/open, replay of
  nonce/ts, ciphertext substitution, key change, `/secure/hello` signature,
  node key separation, TOFU and re-pin verification, `/state-ticket` and
  `/submit-state` ticket TTL/one-time/no session exposure, buffer/size caps,
  clock skew, non-empty body handling.
- Public reads and sealing: plaintext `/chain/header`, `/chain/block`,
  `/chain/block-meta`, `/chain/blob`, `/tx/mempool`, `/tx/by-id` availability
  and absence of CP2K flag leak; `require_secure_reads` default false and
  opt-in true behavior (426 only mempool routes), `MASTER_REQUIRE_SECURE_READS`
  override; sealed FileResponse/pathsend/streaming/HEAD/Range behavior,
  receive drain deadlock/ordering, too_big/read_error handling, 401/426 plain
  responses, response header map `h`.
- `secure_clients` / exchange keys: validation (64 hex, trim/lower, duplicate,
  empty), env key immutability, live update/provider reload (request-level
  `exchange` decision), overlay persistence and permissions, admin API auth
  (loopback/token, token leakage, proxy headers), panel card/API live vs
  stopped behavior, read-only allowlist bypass (path normalization, method,
  query, case, trailing slash, encoded slashes), per-key budget correctness,
  shared IP/bucket interactions, removal/revocation, node-key endpoint
  exposure, audit logging (`log.event`, no secrets).
- P2P: peer URL normalization/SSRF (`netpolicy`, IPv4-mapped/6to4/Teredo/
  NAT64/compatible, redirects, DNS rebinding, own address by transport key),
  gossip/candidate caps, signed hello, peer 429/bans/cooldowns, push/pull/
  sync/reorg budgets, push `state_path` and verified claim binding, mempool
  gossip/pull limits, `/peers`/`/get_masters` information leakage, two-day
  address cleanup (`host:port` normalization, loopback/own-node protection
  (RFC1918 peers are removed),
  panel trust lists), max blocks/files/paths in sync.
- Admin & panel: all `/admin/*` routes (status/config/peers/trust/keys/
  secure-clients/passwd/balances/sync/node-keys) auth and side effects; panel
  API routes (process start/stop/reset, config save, trust/node keys,
  secure-clients, MACE plan/run/stop/pause/final/retry/report, update
  check/run, logs, wallet subprocess commands); session/CSRF/password policy;
  process registry adoption/PID reuse/symlink/log path safety; field locks and
  one-master/one-MACE server-side enforcement; settings whitelist and overlay
  merge; update check force flag and update flow signed tag verification;
  shell/script quoting and temp-file/permission safety; `run.sh`,
  `panel_update.sh`, `update_remote.sh`; no secrets in logs/history/env.

### 5.5 Availability and limits
JSON/zip bombs, compression ratio, huge bodies, block/state/blob/archive/
snapshot size caps, `incoming` trim, blob GC; `/submit-state` quota charged
once and race/refund/empty/timeout paths; registration flood
(`max_registered_workers`, `max_workers_per_address`, per-IP window), Sybil/
new-key/history pool; template offers bounds; mempool count/bytes/fee
eviction/replacement; CP2K timeouts/deadlines/verification slots/memory
headroom (`memory.py`), cancellation and SIGSTOP/pause time; lazy verifier
pool/backoff; trusted claim refresh throttling and DoS via repeated claims;
wallet sync batch/timeouts; MACE checkpoint/pause/retry queue/retry ladder
bounded time and disk; logs/metrics rotation and permissions; disk/swap/RAM
exhaustion from remote or local input.

### 5.6 Economics and off-chain market
Transfer fee/confirmations/maturity, atomicity/double spend on reorg, proof
of completion (`block_id + dft.json + signatures`) enough to match payment to
frame, no built-in escrow promise, reward cannot be stolen/frozen by
assembler/master, no over-emission, reorg does not keep unpaid frames, Sybil
quotas, scale (n=2..2000, 10^5 blocks, many masters), HTLC swap
hashlock+or+timelock, preimage only in claim, refund after timelock, claim/
refund race, `forkid` replay.

### 5.7 Wallet files, key storage and sealed wallet channel
Argon2id + ChaCha20-Poly1305, AAD address binding, wrong password, tampered
file/seed, backup/restore, password change, rename/delete, file permissions,
backups not in git, reward-address mode; wallet view sync (local seed, tail,
fork/rebuild rules, MAX_NEW_BLOCKS, structural continuity, no signature/DFT
verification claim), mempool cache, local finality (`dft_finality=block|warn|
off`, `awaiting_dft`, no consensus change), send fan-out; **sealed channel:**
node key path/0600/not from wallet seed, `wallet_trust.json` TOFU entries and
permissions, first-contact/TOFU documentation and re-pin, pin mismatch
`SecureError` no plaintext fallback, legacy 404/405/501 fallback only before a
pin (no downgrade after pin), all master requests routed through sealed
client (`sync`, `remote`, `web`, `core`) and plaintext fallback not reachable
after pin, `info` transport output no secrets, wallet CLI/panel subprocess
argument injection, password/phrase env handling, XSS/wallet tab escaping.

### 5.8 Protocol-adjacent off-chain parts
Light client hash trust vs physics; metrics bounds/rotation/strict JSON/
path safety; MACE (state/checkpoint/resume, pause flag path/perms, SIGSTOP/
SIGCONT and timeout interaction, retry queue and ladder correctness, final_dft
non-converged legacy reconciliation, cache checks, panel table/step XSS and
path restrictions, CLI args `--retry-final`, subprocess handling, resource
limits, no shared secrets/consensus changes); scripts, backups, migration,
`merge_local_settings.py`, `paper_metrics.py`, update tooling; QCD/other tools
if present.

### 5.9 Practical finality, double spend and lazy verification
Branch ranked only by CP2K-verified work above common ancestor, tip-down
strict win; lighter branch refused by cheap gate without CP2K; long branch
structural precheck + byte binding; `rollback.json` restore; the lazy verifier
fresh window and random history, fresh head priority, `MAX_TRANSIENT_TRIES`
branch faults, no per-seq unbounded window; local money finality contiguous
prefix rules, gap/foreign id stops prefix, `available_utxos(max_utxo_height)`,
`dft_finality` `block|warn|off`, `awaiting_dft` in web/CLI/views, no bypass via
push/initial sync/claim; checkpoint prefix (forkid-bound, never overwrites
verified); trusted claims (trusted IP exact id, no propagation as CP2K claim,
no plaintext claim injection, cancellation cannot be abused to DoS a local
verification of another block); estimate time-to-finality and attack cost.

### 5.10 Fresh hypotheses and cross-component abuse cases
Start from assets and ask end-to-end questions, for example: a malicious peer
or MITM on public plaintext data; a trusted-IP claim race with local CP2K
cancellation or rollback; a stolen/rejected `secure_clients` key or panel
session; a wallet trust file/pin change; a crash during reorg/checkpoint/
overlay/update/MACE retry; a symlink or path traversal through config,
element/system name, struct_id, log or MACE file; environment variables
(`MASTER_*`, `CP2K_*`, `WORKER_*`, `WEBUI_*`); race between panel controls
(pause/retry/stop/start) and pipeline processes; resource exhaustion via MACE
retry, HTTP, blob, state, address cleanup or metrics; operator errors in the
update/restore flow; dependency/image supply chain. Record each hypothesis
and its outcome (finding, clean, not tested).

## 6. Reproduction requirements

Run inside the runtime container (default Cu system in `src/config.json`; the
offline suite builds Cu fixtures). Record the exact commands and results:

```bash
python3 test/check_project.py --no-cp2k     # offline suite + ratchets
python3 test/check_project.py               # full suite with CP2K (when available)
python3 test/test_zero_trust.py
python3 test/attack_suite.py
python3 test/test_secure.py
python3 test/test_secure_exchange.py
python3 test/test_trusted_masters.py
python3 test/test_verify_cancel.py
python3 test/test_wallet_sync.py
python3 test/test_wallet_sealed.py
python3 test/test_wallet_mempool.py
python3 test/test_wallet_send_masters.py
python3 test/test_lazy_parallel.py
python3 test/test_reorg_window.py
python3 test/test_work_gated_branch.py
python3 test/test_branch_rollback.py
python3 test/test_checkpoints.py
python3 test/test_local_finality.py
python3 test/test_scf_ladder.py
python3 test/test_worker_resume.py
python3 test/test_v301_service.py
python3 test/test_v301_templates.py
python3 test/test_v301_protocol.py
python3 test/test_v301_block.py
python3 test/test_v301_audit.py
python3 test/test_audit_fixes.py
python3 test/test_verified_cache.py
python3 test/test_peer_cleanup.py
python3 test/test_mace_checkpoint.py
python3 test/test_mace_retry.py
python3 test/test_logs.py
python3 test/test_architecture.py
python3 test/test_docs.py
python3 test/test_types.py
ruff check src test
```

Node tests: `node test/test_mace_final.js`, `test/test_secure_clients.js`,
`test/test_one_mace.js`, `test/test_one_master.js`, `test/test_panel_boot.js`,
`test/test_panel_escape.js`, `test/test_master_cleanup.js`,
`test/test_mace_report.js`.

Snapshot at the time of writing (2026-12-29, HEAD `3dd9859`):
`check_project.py --no-cp2k` PASS=126; `test_verify_cancel` 15/15,
`test_verified_cache` 16/16, `test_trusted_masters` 54/54,
`test_secure_exchange` 70/70, `test_secure` 24/24, `test_wallet_sealed` 15/15,
`test_wallet_sync` 18/18, `test_wallet_send_masters` 9/9,
`test_lazy_parallel` 36/36, `test_v31_gap` 31/31. Re-run everything; numbers
drift and a test that cannot fail is not proof. `test/types` (mypy) and ruff
may be unavailable in the runtime image (`SKIP` is not a PASS); run them in a
dev/CI image and record the result. A finding about an existing rule needs a
new executable counterexample.

## 7. Report (in Russian)

For each finding:

```
ID: A-N
Severity: Blocker / High / Medium / Low / Info
Area: consensus/money | DFT | P2P | data | keys | operations | process | MACE/off-chain
Where: file:line
Scenario: who does what, step by step
Fact: what the code does (quote/run)
Expected: which invariant is violated
Repro: exact command/script and output
Fix: minimal change + regression test
```

Required sections: verdict (`Go`/`Go with caveats`/`No-Go`); HEAD
commit/branch/date and container/image; coverage matrix (checklist area ×
attack class: tested/finding/not tested + reason); **A. New findings** (fresh,
not only re-checked old ones); **B. Re-verification of prior leads/known
fixes** (brief); **C. Hypotheses tested with no finding** (commands and
results, including the >= 8 fresh hypotheses across >= 5 subsystems);
**D. Not checked** and why; summary table; what was actually run (commands
and numbers); the three things to fix first. State explicitly which subsystems
and new files (wallet sealed transport, trusted claims/cancel, secure-clients
panel/admin, public reads, MACE pause/retry/final-DFT, checkpoints/forkid,
lazy verifier, panel/update tooling) were inspected.

## 8. Done

- Every section of §5 covered or explicitly marked "not checked, reason".
- Coverage matrix complete; >= 8 fresh hypotheses across >= 5 subsystems
  documented with commands and outcomes; cross-component abuse cases tested.
- New findings are separated from re-verification of old leads; the report is
  not a delta review.
- Every High/Blocker has an executable repro.
- Invariants verified in code, not only by tests; tests checked for tautology
  and gaps; the real HEAD, tag, test counts and tools recorded.
- Report in Russian; no secrets or private keys copied into it.
