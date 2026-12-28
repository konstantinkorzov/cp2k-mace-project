# Independent audit assignment: zero-trust DFT calculation network

> Protocol security and correctness audit. For production readiness use
> `doc/en/PRODUCTION_AUDIT_PROMPT.md`.

> Copy this file into the auditor as is. The report must be in Russian.

> **Snapshot (2026-12-28):** branch `v30.1`, `origin/main` = tag `v32.0.54`
> (`443b110 feat(transport): sealed exchange/panel channel, block-meta and
> CP2K flag`). Check `git log -1`, `git tag --points-at HEAD`, `git status -sb`
> and the signature yourself; record an untagged/dirty HEAD as an open release
> item, not as a code finding. Fork `v32`
> (2026-12-20): genesis (`GENESIS_NONCE = 2083236895`,
> `GENESIS_TIME = 2026-12-20T00:00:00Z`), `PROTOCOL_VERSION = "v32"`,
> `BLOCK_VERSION = 32`, `TX_VERSION = 8`, `PROPS_VERSION = 2`; profile floor
> cutoff 600 Ry and box_padding 5 A (the v31 CUTOFF 400 grid was not converged
> for forces, MEASUREMENTS section 20). v32 changes and checklist: section 2.9.
> **Code after the previous snapshot (2026-12-21) is a new audit surface**, see
> section 2.12: `v32.0.12–v32.0.31` (local worker token and loopback hardening,
> holding the local worker until verification, runtime settings overlay in
> `results/`, SCF ladder and CP2K 2026.2 behavior, multi-element chain serving,
> blob pinning, MACE pipeline and panel). **Code after the 2026-12-24 snapshot
> is the newest surface**, see section 2.13: `v32.0.32–v32.0.54` (difficulty
> schedule fixes, light acceptance and verified-work cache, checkpoints,
> trusted masters, two-day address cleanup, sealed panel/exchange channel and
> `require_secure_reads`, node-key publication, panel updates, MACE/QCD).
> Verify the real HEAD (`git log -1`), the tag signature, the tree state and the
> numbers yourself; this brief is not evidence.

## 0. Role

You are an independent security and correctness auditor of distributed systems.
You audit the **implementation**, not the design. Your job is to find holes and
discrepancies, not to confirm that everything is fine. Every High finding needs
an executable repro (file:line plus a command or script).

In the report answer directly: **is the project ready for production?**
(`Go` / `Go with caveats` / `No-Go` - with the rationale.)

Audit the **current HEAD as a whole**. Do not trust this brief: read the code,
check constants and test counts yourself; the numbers below are a snapshot and
drift. Documentation may lag behind code; a discrepancy is an Info finding, not
an excuse.

The audit is read-only with respect to the repository and the live chains: keep
temporary repro scripts in `/tmp` inside the test container, do not attack
third-party hosts or the live servers, and run destructive checks on local
fixtures only. Record the exact HEAD (`git rev-parse --short HEAD`), branch,
date and container/image in the report.

### Breadth-first mandate (read before anything else)

Sections §2.1–§2.10, previous audit reports and the list of known fixed issues
are a **historical changelog and regression anchors, not the audit scope**. An
audit that mainly re-verifies parameters already discussed in earlier reports
and returns variations of earlier findings is a failed audit.

- Start from assets, components, entry points, routes, files, processes and
operator actions of the current HEAD, not from the previous report's findings.
- Read the code delta since the previous audited tag first (`git log`, `git
diff`) and inspect rarely reviewed surfaces: new features (metrics v32.0.8,
report aggregator), shell/update scripts (`run.sh`, `update_remote.sh`,
`panel_update.sh`), panel JavaScript, error/recovery paths, concurrency and
races, file permissions and resource limits.
- Treat every previous fix and every "verified" claim as a hypothesis to check
**once** with concrete evidence. Spend **at most 25%** of the effort on
regressions of known findings; spend **at least 75%** on a fresh breadth-first
search for vulnerabilities nobody has reported before.
- Build a **coverage matrix**: every checklist area (§5.1–§5.9) × attack classes
(forgery, authentication/authorisation, replay, resource exhaustion,
race/concurrency, crash/restart/recovery, secrets/keys, supply chain,
operator/UI/update). For every cell state: tested (with command), finding, or
not tested (with reason and residual risk).
- Formulate and test **at least 8 new candidate hypotheses** per audit in at
least **5 distinct subsystems**, including at least **3 hypotheses in areas
where previous reports recorded no findings**. Record rejected hypotheses too;
a clean, genuinely tested area is a valid result.
- Hunt for real exploit chains, state-machine violations and cross-component
interactions, not for spelling or for a deeper discussion of a parameter that
earlier audits already discussed. Ask how an attacker, a broken peer, a lost
key, a restarted process or a mistaken operator crosses a trust boundary end
to end.
- Separate: new findings (not in previous reports), regressions of known fixes,
verified-clean areas, and areas not checked. Without a section of genuinely new
hypotheses the audit is incomplete regardless of the verdict.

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

> **§2.1–§2.10 below are a historical changelog and a regression checklist, not
the audit scope.** They exist so that fixes are not re-broken; do not let them
consume the audit. New surfaces, new code after the previous audited tag and
independent hypotheses from §0 take priority.

- **Protocol version:** `PROTOCOL_VERSION = "v32"`, `BLOCK_VERSION = 32`,
  `TX_VERSION = 8`, `TEMPLATE_VERSION = 3`, `PROPS_VERSION = 2`. Constants live in
  `src/dftnet/protocol/consensus.py` and `template.py`.
- **Blocks:** block 1 is the deterministic consensus genesis (no DFT, no state,
  no coinbase, fixed `GENESIS_NONCE`/`GENESIS_TIME`, config-derived system,
  composition, chemistry, charge, multiplicity, atom diameter; **23 header
  fields**). Every later block is a **template block**: the same header plus
  `template_hash`, `base` and `worker_address` (**26 fields**). Block 1 uses
  `geom_version = 5`; template blocks use `geom_version` 7, 8 or 9 (7 scatter
  with homonuclear bond jitter in `geometry_v301`, 8 compact bounded with
  valence-aware chemistry in `geometry_v8`, 9 fragment-mode molecules in
  `geometry_v9`; `template_geometry_version` in config.json defaults to 8, 9 is
  opt-in; peers accept all three, each block verifies with its own version).
  `state_path` must be exactly `blobs/<state_sha256>.wfn`, checked in
  `validate_header` and before a push is accepted.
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
  composition; coordinates canonicalised to 1e-3 Å; v7 uses the scatter sampler
  and homonuclear bond jitter to break symmetric trimers, v8 grows a compact
  valence-aware cluster (oxidation-state chemistry: no O-O in oxides, no Na-Na
  in salts), v9 keeps v8 for one formula unit and places independent molecules
  at a van der Waals separation for multi-unit molecular systems. Since v32
  `geometry_v8` redraws a homonuclear trimer (n=3, one element) whose sides
  differ by less than 3 % (the v7 rule).
  `atom_diameter` in the header is derived from the drawn structure
  (`draw_diameter`), the config `system.atom_diameter` sets the draw scale.
  Results with the CP2K WAVELET boundary warning (`Density non-zero on the edges
  of the unit cell`, printed with exit code 0!) are rejected by the worker and
  by master/peer verification; the cell rule is `box_padding >= 5 Å`,
  `min_cell_size >= 12 Å`.
- **CP2K profile:** the consensus fixes the Hamiltonian (PBE-D3(BJ),
  basis/potential from chemistry, WAVELET/PERIODIC NONE, cell/vacuum rule,
  charge, multiplicity rule) and a quality floor; the master chooses a numerical
  profile inside `profile_valid`: cutoff 600..800, rel_cutoff 50..100,
  0 < eps_default <= 1e-10, 0 < eps_scf <= 1e-5, max_scf 1..2000, box_padding
  5..12, min_cell_size 12..24, whitelisted OT keys, or a validated final SMEAR
  solver (`scf_solver: SMEAR`, 0 < smear_temperature <= 300 K, mixer/alpha/beta/
  added_mos bounds; SMEAR total energy includes the electronic entropic term
  -T*S). Consensus default `CP2K_PROFILE`: cutoff 600 (v32 floor; was 400),
  rel_cutoff 50, eps_default 1e-10, eps_scf 1e-5 (v30.2 floor; was 1e-6),
  max_scf 200, box_padding 5.0 (v32 floor; was 4.0), min_cell_size 12.0, OT DIIS + FULL_SINGLE_INVERSE. Peers
  validate with `profile_valid` and recompute with the header profile. In v32
  the floor is cutoff >= 600 and box_padding >= 5 (400/4 are rejected; a stale
  local `cp2k_profile` is replaced by the release profile in
  `scripts/merge_local_settings.py`); the block format and the v31 gap pass are
  unchanged.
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
- **Worker physics (v32):** the local SCF ladder (default deadline 5400 s;
  phases 0.45/0.60/0.78/0.93/0.96/0.98/1.0: baseline OT DIIS -> OT DIIS FULL_ALL
  with `patient_until` 0.65 -> SMEAR preparation -> `smear_finalize` (OT DIIS +
  FULL_ALL, `patient_until` 0.95) -> OT CG variants -> consensus polish without
  overrides; a template SMEAR profile uses local OT FULL_ALL prep then exact
  SMEAR) never changes the final block profile; the final state is always
  checked with `restart_verify_steps(cfg)` = 3 OT / 6 SMEAR; a WFN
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
- **Fork choice and finality (local master policy, no consensus change):** a
  branch is ranked only by **CP2K-verified work** (`sum n_atoms^3`) strictly
  **above the common ancestor**; the common prefix cancels and our side counts
  only blocks verified here. The branch is verified from the **tip downward**
  (`remote, remote-1, ...`): once verified work strictly exceeds our verified
  work above the ancestor, the branch is applied (only checked heights marked
  verified, `verified_seqs`) and the lazy verifier continues the rest of the
  branch to its end. If even the branch's entire claimed work is not above our
  verified work, no CP2K is spent (longer but lighter never wins). **There is no
  absolute reorg window and no separate newborn/stale reset:** a long branch
  (`span > REORG_MAX_BLOCKS`) goes through the same work gate (streaming
  structural/money precheck of the whole branch without state blobs, byte
  binding, then CP2K from the tip downward; `_reset_to_ancestor` only after a
  work win); a newborn with one block joins by the same rule. The old branch is
  saved (`rollback.json`) and restored on a proven lie. `peer did not give blob`
  is a peer fault: the branch is not applied and the peer is quarantined; in the
  lazy verifier the refusal quarantines the peer and is counted **per branch**
  (tip `block_id`); after `MAX_TRANSIENT_TRIES` branch faults the unverified
  tail is dropped / the saved branch restored. **Wallet money:** local policy
  `dft_finality` in `src/wallet.json` (`block` default / `warn` / `off`): a
  UTXO is final only when its creating block and the ancestry to genesis are
  contiguously CP2K-verified on THIS node (`chain/finality.py` over
  `dft_status.json`); above that it is "confirmed, DFT not verified"
  (`awaiting_dft`) and under `block` is neither credited nor spent
  (`available_utxos(max_utxo_height=...)`). The consensus UTXO set does not
  change: every master decides for itself.
- **Worker history and quotas:** acceptance quotas are node policy
  (`cluster.limits`): per worker 40 own-task / 12 ready per hour, whole node
  60 per hour, one IP 24 per hour; keys without accepted history get a new-key
  pool of 2 ready / 2 own-task / 15 node total / 4 per IP per hour. Live
  template offers are bounded too: trusted 4 per worker; untrusted 1 per
  worker, 2 per payout address, 4 per IP, 16 untrusted offers on the node
  (oldest evicted). `max_registered_workers = 200`,
  `max_workers_per_address = 8`, `reg_limit_per_ip = 60` per 60 s window
  (config/env overridable). Accepted **template** blocks feed
  `results/workers_history.json` (`HISTORY.note_accepted` in template wiring);
  if the file is missing it is rebuilt from the chain headers
  (`History.backfill_from_chain` on `worker_address`). History is trusted by
  the published address only for a wallet-proven payout; a pool claim is keyed
  by its node identity. A lost file must not turn an established worker into a
  "new key".
- **Network:** encrypted transport off loopback (X25519 + HKDF-SHA256 +
  AES-256-GCM, replay guard), signed `/secure/hello`, node key in
  `<results>/node/` separate from wallet keys and not derived from a wallet
  seed; TOFU pins and explicit re-pin; mempool tx push/pull; peer sync and push;
  lazy CP2K verification pool (`verify_max_concurrent`), last 30 blocks gate for
  template offers (`tail_verified` in `TemplateService`); structural fast sync
  with `dft_status.json` (the lazy verifier checks the tail window newest first,
  then random older blocks; the head and the last 30 must be verified before
  templates are offered; a proven unverifiable block rolls the unverified tail
  back). SSRF policy (`netpolicy`) checks both the URL string and every resolved
  address and unwraps IPv4-mapped, 6to4 and Teredo IPv6 addresses before
  blocking link-local/metadata networks.
- **Worker and state:** `/get-template`, `/submit-state` (streamed binary with
  one-time ticket or loopback), `/submit-template-result`; local outbox per
  worker; per-master state upload; a result moves to another master while its
  base is fresh without recomputing CP2K. Registration uses a one-time nonce
  proof and a session; heartbeats every 30 s.
- **References:** `doc/en/FORMAT.md`, `doc/en/CONSENSUS.md`,
  `doc/en/WHITEPAPER.md`, `doc/en/ARCHITECTURE.md`, `doc/en/THREAT_MODEL.md`.

### 2.1 Fixes from the 2026-12-19 audit (re-verify; regressions in `attack_suite`)

- **A-1 (SSRF):** `netpolicy._address_blocked` unwraps `ipv4_mapped`,
  `sixtofour` and `teredo` before checking `_BLOCKED_NETS`;
  `fetch_allowed("http://[::ffff:169.254.169.254]/...")` must be `False`.
- **A-2 (huge JSON integers):** `profile_valid` does not cast integer profile
  fields to `float`; `_is_finite_number` rejects too-large JSON integers;
  `acceptance.compare_numbers` is hardened. Garbage `10**400` values must yield
  a coded problem, not `OverflowError`/HTTP 500.
- **A-3 (non-object transaction items):** `tx_shape_problems` returns
  `TX_SHAPE` for non-object `inputs`/`outputs`; `tx_root_of`, `_check_txs` and
  `accept_peer_block(structure_checked=True)` no longer call `txid_of` or crash
  on such data.
- **A-4 (docs/constants):** cluster `eps_scf` references and fallback constants
  match the v30.2 consensus (`1e-5`).

`test/attack_suite.py` carries 9 regressions for these (first round). Do not
reopen an A-item without a working counterexample; do look for bypasses around
these fixes and for the same crash class in other verdict functions.

### 2.2 Fixes from the 2026-12-19 second audit round (re-verify; regressions in `attack_suite`)

- **A-1 (worker SSRF):** every outgoing worker request goes through
  `netpolicy.fetch_allowed` (string + resolved address): gossip in
  `worker/masters.py`, registration/heartbeat/outbox in `worker/client.py`
  (`_CheckedRequests`) and `transport/client.py` (`SecureClient.request`,
  `peer_key`, `upload_state`). A DNS name resolving to link-local/metadata must
  not be learned or contacted.
- **A-2 (huge worker claims):** `result_shape_problems` validates `energy_ev`,
  `forces_ev_ang` and `e_isolated_atom` as finite numbers BEFORE CP2K;
  `report_run`, `check_isolated_atoms`, `mean_iso`, `recompute_mismatch` use
  `_finite_float`; `TemplateService.accept` and the template route turn
  unexpected errors into coded 400 responses.
- **A-3 (geometry huge integers):** `template_geometry_problems` in
  `geometry_v301`/`geometry_v8`/`geometry_v9` rejects huge/non-finite
  coordinates as `BLOCK_GEOMETRY`; `TemplateService.accept` catches unexpected
  geometry errors as `BLOCK_GEOMETRY`.
- **A-4 (`_check_txs`):** coinbase/transfer lists filter non-dict items before
  `.get`; a non-object tx item is `TX_SHAPE`, not `AttributeError`.
- **A-5 (Infinity in headers):** `validate_header` treats non-int composition
  counts as `BLOCK_COMPOSITION` without arithmetic; `observe_peer_tip` catches
  header failures as a verdict; peer header/snapshot JSON and template result
  bodies use `parse_constant` to reject `NaN`/`Infinity`.
- **A-6 (`_dft_problems`):** charge/multiplicity/isolated-atom arithmetic is
  guarded (`_is_finite_number`/`_finite_float`); huge or infinite `dft.json`
  values are `DFT_NUMBER`, not `OverflowError`.
- **A-7 (`np.asarray`):** `verify_state_payload`, `check_coords` and
  `_dft_problems` wrap coordinate conversion; a huge coordinate is
  `GEOMETRY_MISMATCH`/`BLOCK_GEOMETRY`, not `OverflowError`.
- **A-8 (NaN geometry):** a non-finite coordinate is `BLOCK_GEOMETRY` at the
  template draw check (all three generators); JSON `NaN`/`Infinity` is rejected
  at parse before it can poison a fingerprint.
- **A-9 (NAT64/IPv4-compatible):** `netpolicy._address_blocked` unwraps
  `64:ff9b::/96`, `64:ff9b:1::/48` and IPv4-compatible `::/96` addresses too
  (alongside mapped/6to4/Teredo).
- **A-10 (pool history):** an accepted pool worker's `node:<id> -> payout`
  binding and count live in the durable sidecar `results/workers_bindings.json`;
  losing `workers_history.json` no longer degrades an established pool worker
  to the new-key pool.
- **A-11 (test flake):** `test_shm_cleanup.py` waits for `/proc/<pid>/cmdline`
  to contain the marker before checking the live process.

### 2.3 Fixes from the 2026-12-19 third audit round (re-verify; regressions in `attack_suite`)

- **A-1 (redirects):** worker `_CheckedRequests.get/post` and every GET in
  `worker/masters.py` set `allow_redirects=False`; a 3xx answer is returned to
  the caller, never followed to an unchecked host.
- **A-2 (`issue` lock):** `TemplateService.issue()` does only cheap checks under
  `_lock`; the O(n^2) geometry draw/fingerprint runs outside, then
  `_issue_commit` re-checks fresh rules, size quota, duplicates and live-offer
  limits under the lock (`issue_cheap_problems`). A slow draw does not make a
  concurrent `accept()` answer `busy`.
- **A-3 (`/chain/height`):** `sync_from_peer` and `peer_heights` require a JSON
  object with an integer `height >= 0`; `sync_all_peers` catches an exception
  from one `sync_one(peer)` and quarantines that peer; `start_sync` logs a pass
  failure instead of dying with a traceback.
- **A-4 (`invalid_outputs`):** a non-dict `tx` returns `TX_SHAPE`, not
  `AttributeError`.
- **A-5 (DNS rebinding):** `requests.Session` is mounted with a pinned urllib3
  adapter: the hostname is resolved once at connect time, every resolved
  address is checked by `_address_blocked`, and the socket connects to the
  validated sockaddr (TLS SNI/cert still uses the hostname). A rebinding name
  cannot pass validation with one IP and connect to another.
- **A-6 (docs):** the `attack_suite` count in §3 was already 57 at `4994ff0`;
  it is now 66 after the round-3 regressions.

### 2.4 Fixes from the 2026-12-19 fourth audit round (re-verify; regressions in `attack_suite`)

- **F-1 (multiplicity in task_cfg):** `TemplateService.task_cfg` copies config
  fields except `multiplicity`; with `n_atoms` it always sets
  `multiplicity_fn(n)` (the consensus `effective_multiplicity`), so
  `config.json` `multiplicity: 0` no longer overwrites the spin state the
  worker computes (`MULTIPLICITY` line in the CP2K input).
- **F-2 (peer recompute spin):** `acceptance.peer_recompute` copies the
  header's `multiplicity`, `charge`, `composition` and `chemistry` into
  `run_cfg`; `recompute_mismatch` checks against the header composition too.
- **F-3 (replay guard):** `ReplayGuard` keeps per-sender buckets; a sender at
  its cap retires only its own oldest nonce; replay is checked before any
  capacity decision, so one authenticated key cannot reopen a victim replay.
  (Extended by A-11 in section 2.5: known senders are protected from a flood
  of arbitrary keys, and a cache full of known senders refuses a stranger.)
- **F-4 (pump lock):** queue items carry the fingerprint; `ready_for_block`
  with the stored `mine` runs only shape/cheap/context checks and never
  redraws O(n^2) geometry; `pump()` under `_lock` no longer blocks
  `/get-template` on a geometry re-draw.
- **F-5 (`validate_tx`):** non-list/non-object `inputs`/`outputs` return
  `TX_SHAPE` before `txid_of`.
- **F-6 (masters gossip):** `absorb_worker_masters` ignores non-list/tuple
  values and non-string items; the template route wraps `absorb_masters` in
  try/except so malformed gossip is never an HTTP 500.
- **F-7 (lazy recovery):** `LazyVerifier._recover` truncates under
  `wiring.chain_lock`, marks the dropped blocks' blobs unused, drops their
  orphan frames and clears `dft_status` above the kept height.
- **D-1 (docs):** the loaded brief was stale; the HEAD brief now carries the
  current counts (89 / 20 / 25, see sections 2.2-2.5).

### 2.5 Fixes from the 2026-12-19 fifth audit round (re-verify; regressions in `attack_suite`)

- **A-11 (High, replay cache flood):** `ReplayGuard` splits capacity between
  known and unknown senders (`unknown_share = 0.5`). Known senders are pinned
  peers (`master_trust.json`) and registered workers (`node_id`), wired in
  `master/main.py` as `known_provider = peer_trust.provider(CONFIG, _STATE)`.
  Unknown keys occupy at most `unknown_max` entries (their oldest nonce is
  retired first), so a flood of arbitrary authenticated keys neither fills the
  whole cache nor blocks/evicts a known sender's nonce. A known sender always
  gets a slot (a stranger slot is reclaimed first; only a cache made entirely
  of known senders retires the oldest entry of its largest bucket); a stranger
  arriving at a cache full of known senders is refused (`envelope: replay
  cache is full`) instead of pushing a known nonce out; replay is still checked
  first. `test/attack_suite.py` A-11 checks + `test_secure.py` A-11 checks.
- **A-12 (Low, verdict crashes):** `_utxo_apply` and `sum_outputs` ignore a
  non-list `outputs`; `_check_txs` iterates only a list `inputs`;
  `_verify_block` converts `n_atoms` inside try; `novelty.block_problems` /
  `_add_block` / `_subtract_block` use the safe `_n_atoms`; `witness_problems`
  returns a `TX_TXID` problem on a non-hex `tid` instead of `ValueError`.
  Garbage `outputs: true` / `inputs: true` is a `TX_SHAPE` verdict.
- **A-13 (Low, snapshot crash):** `verify_snapshot` validates `addresses`
  (list of strings), `value`/`height` (int) and `coinbase` (bool) and returns
  problems; `utxo_trie.value_hash` tolerates a non-list `addresses`;
  `snapshot_sync.maybe_apply` catches an exception from one peer's
  `apply_snapshot` and tries the next peer.
- **A-14 (Info, docs):** the brief now matches HEAD; counts below are updated
  (`attack_suite` 89, `test_secure` 24, `test_snapshot_sync` 25).
- **A-15 (Info, pinned session + env proxy):** `install_pinned_requests` sets
  `Session.trust_env = False` (HTTP_PROXY/HTTPS_PROXY/ALL_PROXY are ignored)
  and `PinnedHTTPAdapter.proxy_manager_for` raises `ValueError`, so an env or
  explicit proxy cannot take a node request out of the pinned DNS pool.
`test/attack_suite.py` now has 89 checks (23 existing + 9 + 25 + 9 + 11 + 12
round-5 regressions).

### 2.6 Live fixes after round 5 and operational changes (re-verify)

- **Saved-branch states (`a572301`, found live):** `branch_backup.save` stores
  `state_path` in the manifest and pins the saved `.wfn` files in `blobs.used`;
  `branch_backup.pin_saved` (called by `startup.check_chain_at_startup`) pins
  them again after a restart; `restore` keeps them used, `clear` releases the
  pins except for restored blocks. Before this, a rollback + restart let the GC
  delete the old branch's states and `check_chain_integrity` demoted the
  restored verified blocks. Regressions: `test/test_branch_rollback.py`
  section 5 and `test/test_blob_recovery.py` section 3.
- **Fork candidates after restart and long branches (`aa4ccff`, `55ad850`):**
  `ForkStore.clear_stale_verifying` (called by
  `startup.check_chain_at_startup`) drops persisted `verifying`/`seen`
  candidates left by the previous process — no thread owns them, a fresh sync
  re-creates the candidate; before this a single `verifying` slot made
  `progress()` return None for a new branch and the panel showed an old tip
  with no progress. `observe_peer_tip` returns `long_branch` and the header
  ancestor for a span > 64 instead of forcing the block-by-block ancestor
  search (which could hit its 120 s budget on a slow peer and quarantine it
  instead of a block-by-block ancestor search); `sync_from_peer` calls
  `reorg_from_peer` directly, where a long branch follows the same work gate
  (tip-down verification). Regressions:
  `test/test_branch_rollback.py` sections 1 and 2b, `test/test_blob_recovery.py`
  section 3.
- **Worker observability (`6a7ea8e`, `a844010`):** the worker card shows the
  master address the current task was taken from (Task = `shortUrl(master)`;
  `template_client._ask` attaches the source, runner → `last_master`,
  `WorkerStatus.working(master=...)`); the final local 3/6-step restart check
  logs start/finish/heartbeat via `run_cp2k_with_live_log`. Check that the
  master address is never treated as evidence/a key and that logs neither leak
  secrets nor grow without a limit.
- **One-command node update (`0ff3a2c`):** `make update` →
  `scripts/update_remote.sh` (SSH): the key is copied to a 0600 temp file with
  trap cleanup; on the server it runs `docker exec -w /workspace <CONTAINER>
  bash scripts/panel_update.sh` (tag signature is verified before stopping
  roles, `config.json`/`worker.json` are merged), then restores roles from the
  saved `/proc/<pid>/cmdline` and prints the `logs/update.log` tail,
  version/commit/roles; `--dry-run`/`SERVERS=local` exist and
  `CONTAINER`/`UPDATE_TAG` pass through `printf %q`. Check injection and
  quoting, `StrictHostKeyChecking=accept-new`, temp keys, role restoration and
  behaviour on a signature/network failure.

### 2.7 v31: deterministic HOMO-LUMO gap (verify)

- **Root cause of the old instability (fixed in v31).** CP2K OT does not
  diagonalize virtual orbitals: `&MO_CUBES NLUMO` calls `ot_eigensolver` with
  a random initial guess, which can converge to a higher virtual state; the old
  `parse_homo_lumo` took the minimum of CP2K's per-spin gap lines. On Cu7
  (block 114) and Cu5 (block 120) this produced false proven lies and branch
  rollbacks.
- **How v31 works:** the OT run no longer requests unoccupied orbitals
  (`print_mo_cubes=False`); after its successful check a separate ENERGY-only
  CP2K pass diagonalizes the KS matrix (`DIAGONALIZATION`, `ADDED_MOS = 8`,
  `MAX_SCF = 1`, `&MO_CUBES NHOMO 1 NLUMO 1 WRITE_CUBE F`) from the same WFN.
  `homo_ev = max(occ_a, occ_b)`, `lumo_ev = min(unocc_a, unocc_b)`,
  `homo_lumo_gap_ev = lumo_ev - homo_ev`; `gap_alpha_ev`/`gap_beta_ev` are
  stored separately. `PEER_TOL_PROP` compares these deterministic fields. SMEAR
  profiles (fractional occupations) store no integer-occupation global gap.
- **What to audit:** repeatability of the gap pass across nodes/threads, the
  global open-shell formula, that the OT path never uses the random virtual
  eigensolver, that `props_version = 2` and the new fields pass validation, and
  that SMEAR blocks do not invent a gap.

### 2.8 Fixed vulnerability: practical double spend through a huge unverified prefix (2026-12-19)

- **What it was.** Without PoW and local verification discipline, an attacker
  without 51% could build a branch with 30 correct last blocks and a huge
  invented but structurally valid prefix; early switch compared only the
  verified tail work with sparse local verified work, and newborn/stale reset
  rolled the chain back after 30 CP2K blocks without a work comparison. The lazy
  verifier counted `peer did not give blob` attempts per `seq`, not per branch,
  so the uncertainty window could be stretched for years.
- **Fixed by local master policy (no consensus, block format, `base` anchor,
  `n^3` metric or genesis change):**
  - work is compared verified-only and only **above the common ancestor**; the
    branch is checked **from the tip downward** until a strict win (`sync.py`);
    a long branch, newborn, stale and adult chain follow one rule
    (`_verify_tail_before_reset` + `_reset_to_ancestor`), no absolute window;
  - a cheap claimed-work gate refuses a longer but lighter branch with no CP2K;
    the branch starts only after a full structural precheck and byte binding;
    the old branch is kept until full coverage;
  - a missing state blob is a peer fault: quarantine; `lazy_verify.py` counts
    branch faults by the tip `block_id`, and after `MAX_TRANSIENT_TRIES` the
    branch is rolled back/restored;
  - local money finality (`chain/finality.py`, `wallet.json`
    `dft_finality = block|warn|off`): a UTXO is available/spent/credited only
    when its block and the ancestry to genesis are contiguously CP2K-verified
    on THIS node (`dft_status.json`); `web.collect`/`send`, CLI and `views` show
    `awaiting_dft` and a warning; this is local policy, the consensus UTXO set
    is unchanged.
- **Regressions:** `test/test_work_gated_branch.py` (37), `test/test_local_finality.py`
  (17), updated `test/test_reorg_window.py` (96) and
  `test/test_newborn_sync.py` (38), `check_project --no-cp2k` PASS=101.
- **Auditor:** verify no path (reorg, reset, push, sync, `sync_from_peer`)
  activates a branch without verified work above the ancestor; that a missing
  blob is quarantined and counted per branch; that the wallet neither credits
  nor spends coins above the locally verified prefix under `dft_finality=block`;
  quantify time-to-finality for the chosen policy.

### 2.9 v32: 600 Ry grid, 5 A padding, 5400 s ladder (2026-12-20)

- **Why.** On fully converged WFNs the v31 profile (CUTOFF 400 Ry) changed the
  energy by 6-27 meV and forces by 0.17-0.47 eV/A (rms 0.08-0.31) at a fixed
  cell; at 600 Ry the pad 4/5/6 dependence drops to 1-6 meV / 0.03-0.07 eV/A rms,
  Fe2O3 is vacuum-converged at pad 5, and the global gap is stable to <= 0.5 meV.
  Details and tables: MEASUREMENTS section 20.
- **What changed (verify in code):**
  - `consensus.CP2K_PROFILE`: cutoff 600, box_padding 5.0; `profile_valid`:
    cutoff 600..800, box_padding 5..12 (400/4 are rejected); `src/config.json`
    defaults to 600/5.0; `scripts/merge_local_settings.py` replaces a stale local
    profile (400/4) with the release profile.
  - `GENESIS_NONCE = 2083236895`, `GENESIS_TIME = 2026-12-20T00:00:00Z`,
    `BLOCK_VERSION = 32`, `PROTOCOL_VERSION = "v32"`; the block format and the
    v31 gap pass are unchanged.
  - `geometry_v8`: a homonuclear trimer (n=3, one element) whose sides differ by
    less than 3 % is redrawn (the v7 rule); after the fix 0/720 near-symmetric in
    a 120-nonce census over Cu/Fe/Au 2D/3D.
  - Worker ladder: `template_deadline_sec` defaults to 5400 s (`worker.json`,
    `template_compute.DEADLINE_SEC`); `LADDER_STEPS` phases 0.45/0.60/0.78/0.93/
    0.96/0.98/1.0; `patient_until` 0.65 (`ot_diis_full`) and 0.95
    (`smear_finalize`); `smear_finalize` runs OT DIIS + FULL_ALL; the local
    3-step check and `consensus_polish` use the consensus profile.
- **Auditor:** verify that old 400/4 profiles are rejected on every path
  (master, worker, peers, `merge_local_settings`), that `patient_until` really
  stops a patient rung (not only `phase`), that `smear_finalize` with FULL_ALL
  cannot submit a non-stationary WFN (the local check is consensus), that the
  genesis/hashes/block format changed only by the version, and that
  `geometry_v8` guarantees a scalene trimer deterministically.
- **Test snapshot:** `test_scf_ladder` 92, `test_geometry_v8` 48,
  `test_profile_v3` 49, `test_update_settings` 19, `check_project --no-cp2k`
  PASS=101, full with CP2K PASS=108 (v32.0.9; re-run).

### 2.10 Audit 2026-12-20 fixes (HEAD d595323): Go with caveats

- **Auditor verdict:** `Go with caveats`; no Blocker/High, 2 Medium (A-1, A-2),
  1 Low (A-3), 2 Info (A-4, A-5). Report:
  `C:/papa/AI/audit_report_zerotrust_2026-12-20_d595323.md`.
- **A-1 (Medium, offer TTL < deadline):** `TemplateService.TTL_SEC` was 3600 s
  while `DEADLINE_SEC = 5400` (v32), so a heavy honest run lost its slot. Now
  `TTL_SEC = 6000`; regression `test_v301_service` (59): TTL > deadline, age
  TTL-1 holds the slot, TTL+1 releases it.
- **A-2 (Medium, undrawable template from a foreign master):** the geometry
  generator's `RuntimeError` (e.g. Fe2O3 n=5 dim=2 gv=8) no longer kills the
  worker: `TemplateClient.run_once` returns `bad_template` (logged
  `template.draw_failed`), `TemplateRunner.run` turns a crashing cycle into an
  `error` answer and continues (`worker.cycle_failed`), `template_worker` has a
  last-resort catch; `RuntimeError` added to `template_geometry_problems`
  (v8/v9/v301), `templates.issue_check`/`result_geometry_problems` and
  `TemplateService.accept`; `/get-template` answers 503 instead of HTTP 500 on
  an issue crash. Regressions: `test_v301_client` (42), `test_v301_runner` (19),
  `test_v301_route` (19).
- **A-3 (Low, `test_pidstate.js` flake):** the PY_GROUP SIGTERM handler called
  `print()` while the main thread could hold the stdout lock inside
  `print("READY")` -> `RuntimeError: reentrant call`, and the test lost its
  verdict; plus the `exit` race. The handler now uses `os.write` + `os._exit`
  and the tests listen to `close`; 30/30 clean runs.
- **A-5 (Info):** `PROPS_VERSION = 2` moved to `protocol/consensus.py`
  (`worker/observables.py` re-exports it).
- **B-1 (found live while working on the report; panel settings writers):**
  switching the panel language (`i18n.saveConfigLang`) and the element preset
  (`presets.applyElementPreset`) rewrote `src/config.json` with plain
  `JSON.stringify`: `5.0`/`1e-05` became `5`/`0.00001` and the trailing
  newline was lost (`test_config_text.js` failed). Both now write through
  `configJsonText` (the preset uses tmp+rename); `test_config_text.js` covers
  both writers.
- **A-4 (Info, no code change):** the time-to-finality and reorg-cost estimate
  on the live v32 chain is in MEASUREMENTS section 21 (verified work 136
  atom^3; above block 2: 72; one honest CP2K block n=5 (125) outweighs blocks
  2-3, n=6 (216) the genesis branch; local blocks are final at once, peer blocks
  after the lazy 3-step check; `dft_finality=block` is not a reorg protection).

### 2.11 Recent code after v32.0.0 to inspect as new surface (2026-12-21)

- **v32.0.8 `7daab2f` — NDJSON metrics and report aggregator.**
  `src/dftnet/core/metrics.py` appends one JSON object per line to
  `<output_dir>/metrics.jsonl` (the master chain directory only; the worker's
  SCF timings come from `results/scf_stats.jsonl`);
  `scripts/paper_metrics.py` aggregates `scf_stats.jsonl`, `metrics.jsonl`,
  block zips and blob sizes into Markdown/JSON; `test/test_metrics.py` has 27
  checks. Already fixed in v32.0.9: field/line bounds, 32 MiB rotation and
  untrusted `template_hash`/`n_atoms` validation; verify the fixes and look for
  bypasses, not only the old repro. Audit: the writer never raises or blocks a request/block; locking in a
  thread pool and across processes (multiple verifier threads and separate
  roles append to the same file); file growth/disk exhaustion; whether metrics
  can leak keys, payout secrets, paths or user data; malformed/hostile JSONL in
  `paper_metrics.py`, symlink/path handling, report output overwrite; whether
  instrumentation changes verdicts or error codes.
- **v32.0.7 `d8603aa` — revert of `f6f622f`.** The 10-step `no_convergence`
  guard is absent by design; verify no half-reverted references remain.
- **v32.0.6 `12bb320` — `run.sh` Docker installation across distributions.**
  `/etc/os-release` parsing, apt/dnf/yum/pacman/zypper branches, stale apt source
  cleanup, `$SUDO` handling, quoting of codenames/URLs, privilege escalation
  and failure modes. Audit as shell code, not only by running `--help`.
- **v32.0.4 `8f67f2b` — worker master URL dedupe and stale-base drop after a
  reorg.** Check alias dedupe against signed hello, identity collisions and
  result-drop conditions.
- **v32.0.5 `847eba2` — documentation/whitepaper rewrite.** Code-vs-docs
  discrepancies are Info unless they mislead an operator into an unsafe action.

### 2.12 Code after the 2026-12-21 snapshot (v32.0.12–v32.0.31) to inspect as a new surface

- **Local worker identification: loopback + token (`aa6de4d`, `eeb3584`,
  `11e4e3a`; trusted-local verdict removed).**
  A loopback worker with the token is "own": its requests do not wait for a
  verification slot and its queued results are assembled first, but **every
  result, local included, is verified with CP2K by the master** - there is no
  trusted-local verdict and no block is built from worker claims alone. Loopback
  alone is not proof: `core/local_token.py` creates a 0600 secret
  `<results>/node/local_worker.token` (atomic; malformed file is an error, never
  regenerated; constant-time check); `template_routes._is_local` requires
  **loopback AND `X-Local-Token`**; the worker reads the token beside its
  results and sends it only to loopback master URLs (including SecureClient);
  missing/wrong token means ordinary CP2K verification (fail closed).
  `guards.is_loopback` rejects any proxy header by presence (`Via`,
  `X-Forwarded-*`, `CF-Connecting-IP`, `True-Client-IP`, `X-Client-IP`). Check
  proxy/forwarder bypass, IPv6/`::ffff:127.0.0.1`, multiple loopback addresses
  and master URLs; token permissions/symlinks/owner, leaks into logs/URLs/errors;
  forged local result without CP2K, stale/forged forces or cached JSON for an old
  result without forces; `11e4e3a`: after a local block the master holds local
  `/get-template` busy until one lazy verification attempt or
  `LOCAL_VERIFY_HOLD_SEC=600` — check hold bypass, deadlock/liveness and memory
  impact; remote workers are not held.
- **Runtime settings overlay (`53cf928`).** Tracked `src/config.json` /
  `src/worker.json` are never written at runtime; panel/admin-API/element
  preset/language/worker.json edits go to `<results>/config.local.json` and
  `<results>/worker.local.json` (`core/local_config.py`: section dicts
  deep-merge, release help wins, a value equal to the default is dropped).
  `panel_update.sh` passes the old HEAD settings as the base to
  `merge_local_settings.py`, which writes the overlay;
  `scripts/migrate_local_overlay.py` migrates existing nodes. Check permissions/
  atomicity/symlinks/owner of the overlay, merge semantics and loss of secrets
  or settings, conflicts across signed-tag update/rollback, panel/master write
  races, path traversal via element/language names, that tracked files stay
  clean and that a local profile is still bounded by `profile_valid` on block
  acceptance.
- **SCF, worker, CP2K 2026.2 (`071246f`, `6e57713`, `1505bac`, `16314eb`,
  `58319b4`, `37b7224`, `9a8145f`, `7f5fe36`, `a98674d`, `6587142`).**
  `max_scf` is no longer a worker stopping rule (legacy header field; CP2K
  `SCF_STEP_CEILING`), grace/eps sync after WFN restart, projection from the
  first 5-step window; `CONV_RISING_STEPS = 5` cancels a rung on 5 consecutive
  conv rises (`scf_rising`, recoverable); the last 10% may finish past the
  deadline (1.5x cap) with a hang guard; Reset task uses a `<pid>.reset` marker
  checked against `started_at`. CP2K 2026.2: auto `ADDED_MOS=-1` for SMEAR;
  2026.2 aborts an OT/diag restart with extra MOs from SMEAR (`Wrong ncol
  value`) — smearing rungs are skipped on 2026.2 (`_smear_prep_supported`),
  0-byte WFN / `.bak-1` fallback (`wfn_usable`), restart-read errors are not
  written to `.failed.json`, a bad main WFN is moved to `.bad`. Check deadline/
  1.5x cap bypass, endless CP2K, forged/corrupt WFN (size-only check!),
  symlinks/paths, fail-cache poisoning, reset-marker injection, cancel/result
  races, `wfn_usable` vs real format, effect on block reproducibility and master
  verification. `a98674d` (v32.0.12): hostile wallet mempool body validation and
  `paper_metrics.py` zip/runtime error robustness. `6587142`:
  `master/memory.py` estimates RAM (3 GB + 0.35 GB/atom x1.2 x cutoff^1.5)
  before acceptance/verification, answers busy without charging quota and
  refunds quota on a system failure — check quota bypass, memory underestimate/
  OOM and refund races.
- **Lazy verification and fresh tail (`1505bac`, `faf6593`, `16314eb`).**
  A fully verified chain is never reset by a lazy failure; a system failure is
  not counted in `MAX_TRANSIENT_TRIES`; the fresh tail (last 30 blocks) has
  priority — old blocks are not picked while the window has unverified blocks
  (even in backoff), fresh system-failure backoff is 20 s. Check starvation/
  deadlock, endless retry, DoS via a fresh block and `_recover` correctness.
- **Blobs (`fd4ecfc`), multi-element chains (`53166b1`), templates
  (`aa6de4d`, `0dfe5e6`).** `Blobs` track owners chain/backup:
  `mark_unused` releases only its owner (otherwise GC deleted a used state);
  `53166b1`: `/chain/height|header|block|blob|forks` take `element` or
  `X-Chain-Element` and serve another element's chain from disk without
  switching the own chain (unknown -> 404/400); check path traversal/symlinks/
  reading foreign chains, DoS and own-chain priority; `0dfe5e6`:
  `template_relevance` answers stale outside the base window before
  `tail_verified`, the worker refreshes masters in the background during CP2K —
  races/stale/spoofed masters, result loss.
- **MACE pipeline and panel (off-protocol but adjacent): `b220df3`, `8c4ea16`,
  `e0ad433`, `7b63b3a`, `a834616`, `7bc349d`, `37b7224`, `ce45fc1`,
  `b13bc07`, `027a147`, `d2331f2`.** Composition-generic MACE pipeline
  (`mace_pipeline/`: selection/validate/search/final DFT on relaxed minima,
  atomic checkpoints), panel Stop/one-MACE, Reset task, live SCF projection,
  update error reporting. Audit as shell/JS/Python surface: command/path/system
  name injection, arbitrary write/XSS in the HTML report, secret leaks, process
  start/stop and one-MACE-per-node guard, log/cache paths, signed-tag-only
  update.

### 2.13 Code after the 2026-12-24 snapshot (v32.0.32–v32.0.54) to inspect as a new surface

- **Difficulty schedule, size quotas and task policy (`82bcb26`, `060b647`,
  `0d6b3c0`, `6aed776`, `bf02c7e`, `322eef0`, `b0180ba`, `2568627`, `1a3159a`,
  `f173184`).** Block-time catch-up was split: write step 23 h
  (`BLOCK_TIME_CATCH_UP_STEP_SEC`) is local writer policy, while 6 h
  (`BLOCK_TIME_CATCH_UP_SEC`) is the difficulty marker (`_is_catchup`); the
  schedule measures each regular block's own interval from the actual quota
  floor (`_mean` normalised by `(base/n)^3`), does not measure while the chain
  catches up, and no longer mutates cached prefix counts (`bf02c7e`). Size
  quota was split between 2D and 3D as master policy (`b0180ba`), a temporary
  `min-size` mode (file `results/master.min_size` / `MASTER_MIN_SIZE_ONLY`)
  keeps the consensus floor and disables only the floor..floor+2 roll
  (`2568627`, `1a3159a`), the worker has an optional `--element-filter`
  (`f173184`). Check: floor bypass in `verify_block`/template acceptance,
  historical heights with `n` below the current floor (blocks 211–359 were
  issued before the fixes — verify they are not accepted as new blocks),
  `Schedule` cache/epoch boundary, MTP/1200 s cap effects, quota/policy races,
  task offer/2D-3D slot accounting and element-filter bypass.
- **Light acceptance, lazy CP2K verdict, replay cache and checkpoints
  (`2959238`, `982c908`, `72957a4`, `44b8bdd`, `143162d`, `02ec619`,
  `6e5398b`).** Results are structurally accepted light and get a lazy CP2K
  verdict; the acceptance quota is charged at light accept and staged branch
  blobs are dropped (`982c908`); a failed lazy tail block keeps the verified
  prefix (`72957a4`); there is no trusted-local verdict (`44b8bdd`);
  verified-work cache survives reorgs by `(block_id + verifier fingerprint)`
  (`02ec619`). Checkpoints (`chain/checkpoints.py`, `BLOCK_CHECKPOINT = 4035`)
  pin a `(height, block_id)` prefix: `verify_prefix` recomputes every
  `block_id/prev_id` from block 1, `apply_status` marks it `source=checkpoint`,
  and a block at a pinned height with another id is refused. Check: forged or
  mutated checkpoint, truncated/corrupt chain prefix, checkpoint/trusted source
  claims, lazy-verifier race/rollback, cache poisoning after reorg, quota
  refund on failure, branch staging cleanup.
- **Trusted masters and the CP2K claim (`cdfa46d`, `0b1946a`, `a874f15`).**
  `config.json -> trusted_masters` lists operator-trusted master IPs; block
  responses carry `X-CP2K-Verified: <block_id>` and push carries
  `verified=<block_id>`; a receiving node in the list marks that exact block
  `source=trusted:<ip>` without CP2K. A claim is accepted only for the exact
  `block_id`, never re-claimed by a later sender, and a checkpoint/trusted
  block is not claimed as CP2K (`cp2k_verified`); the genesis is always a valid
  claim (`a874f15`), and a legacy chain without `dft_status.json` claims its
  blocks. The ping cycle refreshes claims of already accepted blocks via
  `/chain/block/{seq}` Range or `/chain/block-meta/{seq}` (`0b1946a`), and
  catch-up prefers a trusted master on a height tie. Check: IP spoofing/NAT of
  a trusted master (local policy, not consensus), poisoned/forged claim for a
  different block id, stale claim versus reorg/template, header stripping in
  plaintext, checkpoint-trusted block leaking as CP2K, claim refresh DoS/429,
  local `dft_status.json` tampering and trusted-source cleanup.
- **Panel settings, update check and two-day address cleanup (`f54501e`,
  `e0d0b94`, `57bc342`, `abb028e`).** Panel master settings use an operator
  whitelist (`MASTER_VISIBLE`: trusted masters, secure clients, timeouts, CP2K
  log; Language/Peers and internal profile/system/dim fields hidden).
  `/api/update/check?force=1` bypasses the 10-minute server cache; the page
  calls it on every load and concurrent forced checks share one `git fetch`.
  Unreachable addresses are removed after two days: the master persists
  `down_since` in `results/peer_downtime.json` across restarts and uses a
  backoff ladder spanning ~48 h; `peer_cleanup.py` / `master_cleanup.js` remove
  the host from `peers.json`, `peers_candidates.json`,
  `master_trust.json`/`worker_trust.json`, `config.local.json`
  (`peers`/`trusted_masters`), `panel_masters.json`,
  `panel_processes.json`, `peer_downtime.json`; the panel TTL is two days,
  `/api/network` tracks `peers.json`, removes stale addresses from responses
  and gossip, prunes orphan public TOFU pins, `/api/overview` hides stale
  process/master addresses and loopback is never auto-removed. Check:
  re-add via gossip/remote peer lists, deletion race with live peer, panel
  cache/config overlay divergence, trust pin removal after re-key, update
  check cache/SSRF/DoS, UI XSS/escaping and hidden settings bypass through
  `/api/config`.
- **Sealed panel/exchange channel, block metadata and node keys (`443b110`).**
  The AES-GCM response now carries header map `h`; `SecureResponse.headers`
  exposes `X-CP2K-Verified`. `GET /chain/header/{seq}` includes
  `cp2k_verified`; new `GET /chain/block-meta/{seq}` returns `{seq, block_id,
  cp2k_verified, size, sha256}` without downloading the zip. The CP2K flag is
  shown only inside a sealed channel (`secure_channel`) and plaintext responses
  strip `X-CP2K-Verified` (`cp2k_verified` is false). Blocks, headers and the
  mempool are public: `/chain/header`, `/chain/block*`, `/tx/mempool`,
  `/tx/by-id` are readable in plaintext from any address so wallets sync and
  see pending transactions; `require_secure_reads` (default false, config/env
  `MASTER_REQUIRE_SECURE_READS`) is opt-in hardening: when true the mempool
  routes get 426 from non-loopback plaintext clients.
  `config.json -> secure_clients` (or `MASTER_SECURE_CLIENTS`) lists static
  X25519 panel/exchange keys: they are known replay-guard senders, restricted
  to the read-only GET whitelist (`/secure/hello`, `/chain/height`,
  `/chain/header/N`, `/chain/block-meta/N`, `/chain/block/N`,
  `/chain/blob/SHA`, `/tx/mempool`, `/tx/by-id/TXID`, `/utxo/snapshot`,
  `/utxo/proof`, `/peers`), and use per-key byte/route budgets
  (`EXCHANGE_BYTES_PER_MIN`, `exchange:<pubkey>` rate buckets) rather than
  shared NAT IP buckets. Envelope limits were raised (`CONVERT_BYTES_PER_MIN`
  512 MiB/min, `CONVERT_MAX_BYTES` fits base64 of the 64 MiB zip block,
  `RESPONSE_MAX_BYTES` 128 MiB); `401/426` are returned as plain outer HTTP
  errors; peer `fetch_block`/`fetch_block_claim` use SecureClient; master
  transport keys are published on `/admin/node-keys`, `/admin/keys` (`node`)
  and `master-cli node-keys` (panel Node keys card). Check: exchange whitelist
  method/path bypass (`/secure/hello` POST, encoded slash/dot segments),
  known_provider/replay-guard poisoning, per-key budget bypass/shared buckets,
  response-size/zip-bomb memory, base64 expansion and `RESPONSE_MAX_BYTES`
  edge, header map injection/CRLF, plaintext flag leak (`cp2k_verified`,
  `/chain/block` header, push `verified`), loopback/proxy-header detection,
  SSRF/toxic key exposure, TOFU key change/re-pin and node key vs wallet key
  confusion. Limits changed in this commit are security-sensitive: reproduce
  memory/size caps rather than trusting the constants.
- **MACE/QCD, wallet and operations (`910639c`, `354dac3`, `4124618`, `87bfa3b`,
  `15f3754`, `55055bd`, `621d5ef`, `2836d80`, `7479a41`, `ee2546d`,
  `2994e8b`, `40adce5`, `56f9d9f`).** Final DFT batch on existing MACE minima
  and QCD recomputation; refused worker registrations join the master
  quarantine ladder; parallel `/get-template`/registration quarantine behavior;
  mempool/wallet send submits to all masters in parallel with a bounded
  timeout (`2994e8b`), 429 from a peer is a soft rate limit (`40adce5`); SCF
  recent-window projection, swap counted in verification headroom, Master
  CP2K console, local block explorer, default Cu. Audit shell/path/system-name
  injection, HTML/XSS in MACE report, secrets/logs, slot/CPU/memory limits,
  quarantine bypass and wallet timeout handling.

## 3. Where to look

- Repository in WSL: `~/cp2k-mace-project-zerotrust`; run everything in the
  runtime container that mounts it at `/workspace` (for example
  `cp2k-mace-cpu-312`; check `docker ps`).
- Layout: layered `src/dftnet/` (`core` -> `protocol` -> `chain`/`transport` ->
  `wallet` -> `worker`/`master`; enforced by `test/test_imports.py`). Entry
  points: `src/master/main.py`, `src/master/startup.py`,
  `src/master/master-cli.py`, `src/worker/template_worker.py`,
  `src/worker/worker-cli.py`, `src/wallet/{wallet,webwallet}.py`. The panel is
  `src/webserver/`. New key modules of the 2026-12-24 snapshot:
  `core/local_config.py` (runtime overlay), `core/local_token.py` (local worker
  token), `master/memory.py` (RAM estimate), `scripts/migrate_local_overlay.py`,
  `mace_pipeline/` (off-protocol pipeline).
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
- Tests (counts are a 2026-12-24 snapshot; re-check by running them):
  `test/test_zero_trust.py` (551), `test/attack_suite.py` (89),
  `test/test_secure.py`, `test/test_push_fork.py`, `test/test_reorg_window.py`
  (96), `test/test_scf_ladder.py` (120), `test/test_v301_templates.py`,
  `test/test_v301_service.py`, `test/test_v301_protocol.py`,
  `test/test_v301_block.py`, `test/test_v301_audit.py`,
  `test/test_audit_fixes.py`, `test/test_branch_rollback.py` (43),
  `test/test_blob_recovery.py`, `test/test_blob_ops.py`,
  `test/test_multi_element_serving.py` (13), `test/test_newborn_sync.py` (38),
  `test/test_push_sync.py`, `test/test_work_gated_branch.py` (37),
  `test/test_local_finality.py` (17), `test/test_lazy_parallel.py` (36),
  `test/test_v301_client.py`, `test/test_v301_runner.py`,
  `test/test_v301_compute.py`, `test/test_worker_status.py`,
  `test/test_worker_resume.py` (60), `test/test_v31_gap.py`,
  `test/test_metrics.py` (27), `test/test_geometry_v8.py`,
  `test/test_geometry_v8_chemistry.py`, `test/test_geometry_v8_dispatch.py`,
  `test/test_geometry_v9.py`, `test/test_profile_v3.py` (49),
  `test/test_update_settings.py`, `test/test_local_config_overlay.py`,
  `test/test_genesis.py`, `test/test_audit_2026_12_21.py`,
  `test/test_mace_checkpoint.py`, `test/test_mace_selection.py`,
  `test/test_mace_validation.py`, `test/test_mace_search.py`,
  `test/test_mace_analysis.py`, `test/test_health_metrics.py`,
  `test/test_multiplicity_policy.py`, `test/test_template_relevance.py`,
  `test/check_project.py --no-cp2k` (snapshot PASS=111; re-run the full CP2K
  suite), `test/test_docs.py` (100%). `ruff check src test` and the mypy
  ratchet in `test/test_types.py` need mypy/ruff installed: the runtime image
  may lack them (`test_types` prints `SKIP`; that is not a PASS but an
  unverified item). Run them in a dev/CI environment that has the tools and
  record the result; do not quote a mypy counter without re-checking.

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
7. Fork choice uses CP2K-verified work only and only above the common ancestor;
   the branch is checked from the tip downward until a strict win, with no
   absolute window and no separate newborn/stale reset; long/newborn/stale/adult
   follow one work gate; only checked heights are marked verified and lazy
   verification continues; a proven lie restores `rollback.json`; a missing blob
   is a peer quarantine and is counted per branch (see §2.8). Wallet money is
   local policy `dft_finality` over `dft_status.json`.
8. Admin API is loopback or token-authenticated; proxy headers are not trusted;
   transport off loopback is encrypted; `/submit-state` is ticket/loopback only;
   node transport keys are not derived from wallet seeds. Loopback alone does
   not prove an "own" worker: local priority requires loopback AND
   `X-Local-Token` matching the 0600 secret
   `<results>/node/local_worker.token` (fail closed; proxy headers rejected by
   presence); all results, local included, are CP2K-verified by the master; the
   local worker is held busy until one verification attempt (<=600 s).
9. A peer cannot force an arbitrary URL (including IPv4-mapped, 6to4, Teredo,
   NAT64 and IPv4-compatible embedded IPv4 addresses), blob, oversized body or
   unbounded recomputation; redirects are not followed and the connection
   resolves once and connects to the validated address (no DNS rebinding); limits
   cover block, blob, state, archive, reorg, fork search, CP2K deadlines and
   queue caches.
10. Chain identity is the genesis `block_id`; every transfer carries `forkid`;
    another genesis is another network.
11. Malformed JSON/peer data never escapes a verdict function as an exception:
    huge integers, non-object transaction items, non-string `txid`, `NaN`/
    `Infinity` (JSON constants are rejected at parse) and bad profile values
    produce coded problems (`TX_SHAPE`, `TX_TXID`, `DFT_NUMBER`,
    `BLOCK_COMPOSITION`, `BLOCK_GEOMETRY`, `TEMPLATE_SHAPE`, ...), not HTTP 500
    or a broken deep-verification loop; the cost is bounded.
12. Spin multiplicity is consensus date, never a config override: a worker task
    cfg resolves `effective_multiplicity(n, cfg)` (even when config.json has
    `multiplicity: 0`), and a peer block is recomputed with the header's
    `multiplicity`, `charge`, `composition` and `chemistry`.

13. No branch/chain with an unverified prefix above the common ancestor may
    be treated as main/final for payments, tasks or transactions: work is
    compared only over CP2K-verified blocks and only above the common ancestor,
    the branch is checked from the tip downward; there is no special
    newborn/stale reset and no absolute window; a missing state blob is a peer
    fault/quarantine counted per branch; local money finality (`dft_finality=block`)
    does not credit or spend coins from an unverified ancestry. Time-to-finality
    and attack cost are quantified.

## 5. What to check

### 5.1 Money and consensus

- Coinbase: exact worker reward as plain `p2pkh`, single coinbase, emission cap,
  fees, no double payment or trapped output; `or`/`timelock` cannot hide the
  worker reward. Coinbase maturity 30 blocks in `validate_tx` and block gates.
- Transfers: integer values, negative/NaN/overflow, double spend in one block or
  across blocks, missing/foreign/reused signatures, hybrid Ed25519 + ML-DSA-65,
  `txid` commitment, `forkid` binding, witness not in `txid`. Garbage shapes:
  non-object `inputs`/`outputs` -> `TX_SHAPE`, non-string `txid` -> `TX_TXID`,
  non-dict tx, huge JSON integers in `dft.json`/`cp2k_params` -> a coded
  problem, never `OverflowError`, `AttributeError` or HTTP 500; `tx_root_of`
  returns a mismatch for malformed tx.
- Policies: `m_of_n` duplicates/count/PQ key, `timelock`, `hashlock` preimage
  length/hash, `or` branch index and single-`or` rule; unknown fields refused.
- Templates: rewriting `worker_address`/`base`/`n_atoms`/`geom_version`/
  `cp2k_params` breaks `template_hash` and `block_id`; payout inside hash; base
  outside the 10-block window; base in another branch; duplicate structure
  rejected before CP2K.
- Quotas/history: size quota `min(80, round(10*s^1.5))` (`size_slots`, cap 80,
  base 10), floor never falls onto a closed size, reservations and
  queue/pending counts, no bypass by a new key or IP; live template offers:
  trusted 4/worker, untrusted 1/worker + 2/address + 4/IP + 16 node total
  (oldest-first eviction); `tail_verified` gate requires the last 30 blocks
  verified before a template is issued; template blocks recorded in
  `workers_history.json`; missing history backfilled from chain headers
  (`worker_address`); address-keyed trust only for a wallet-proven payout, a
  pool claim keyed by node identity; quota refund on transient rejection.
- Reorg/fork choice (local master policy, no consensus change):
  - verified-only work compared strictly above the common ancestor; tip-down
    verification (`remote, remote-1, ...`), no absolute window and no separate
    newborn/stale reset; one work gate for every branch;
  - a cheap claimed-work gate refuses a longer but lighter branch with no CP2K;
    a long heavy branch passes a streaming structural/money precheck of the
    whole branch without state blobs (headers, transactions, coinbase, UTXO,
    utxo_root, novelty/base window, `check_states=False`) before CP2K/rollback,
    sha256 byte binding, and `_reset_to_ancestor` only after a work win;
  - old branch saved before switch (`rollback.json`), restored on a proven lie;
    tie keeps first-seen;
  - missing blob = peer fault: the branch is not applied and the peer is
    quarantined; the lazy verifier counts branch faults by the tip `block_id`
    and after `MAX_TRANSIENT_TRIES` rolls back/restores;
  - local money finality: `chain/finality.py` + `wallet.json` `dft_finality`
    (`block`/`warn`/`off`), `awaiting_dft`, `max_utxo_height`; the consensus
    UTXO rules do not change;
  - block substitution in the index/status after reorg.
- Snapshots/proofs: forged leaf, foreign root, wrong `seq`, proof for another
  key, installing without a verified head or `--trust`.

### 5.2 Header, hashes, serialisation

- Canonical `Wire`: key order, `-0.0` vs `0.0`, `400` vs `400.0`, NaN/Inf,
  unbounded ints, nested maps/lists; same object = one hash.
- Header field set: 23 fields for genesis (`HEADER_FIELDS`) vs 26 for template
  blocks (`HEADER_FIELDS_V301`); version, `block_id`, `prev_id`, `tx_root`,
  `utxo_root`, `dft_sha256`, `geom_version`, `template_hash`, `base`,
  `worker_address`, `state_path`; unknown/missing fields refused; `state_path`
  must equal `blobs/<state_sha256>.wfn` (also checked by `PushSync.push_block`).
- Recompute hashes after any change; check `dft.json`: finite numbers, species/
  geometry/size/charge/multiplicity/diameter consistency, first-computed-block-
  only isolated-atom map, E_binding derivation.

### 5.3 DFT acceptance (the trust core)

- Template profile validation (`profile_valid`): Hamiltonian fixed, bounds and
  type strictness, unknown keys, OT keys, SMEAR key set completeness/forbidden
  stale keys, SMEAR temperature cap 300 K, `added_mos` bounds; huge JSON
  integers in integer fields (`max_scf`, `cutoff`, ...) return bounds problems,
  never `OverflowError`/HTTP 500; integer fields are not converted to float.
- State upload size/quota before first byte; state hash pinned to the verified
  file; no inline base64 bypass; `max_state_bytes(n)`; gzip storage keeps
  `state_sha256` over uncompressed bytes.
- CP2K verdict: SCF 3 steps (OT) / 6 (SMEAR); restart actually read (no ATOMIC
  GUESS fallback); nao/columns/nspin, open-shell occupied columns, SMEAR columns
  `n_occ + added_mos`, canonical WFN consistency; a SMEAR **preparation** WFN is
  never accepted as final.
- WAVELET boundary warning rejection in worker, master and peer paths (CP2K
  exit code 0 is not success!); cell rule `box_padding >= 5`, `min_cell_size >= 12`.
- Tinted E/forces/gap/mag/dipole; NaN/Inf; foreign species; wrong geometry;
  `n_atoms` above cap; wrong `dim`/cell; SMEAR energy includes -T*S and reports
  the profile's temperature.
- Verification slots and `BUSY`: a slow CP2K must not block `/get-template`,
  offers, queue commits or the event loop; the O(n^2) geometry draw and CP2K
  run happen outside the template-service lock (cheap checks first, re-check
  under the lock); timeout/busy must not lose paid work.
- SCF ladder: phase deadlines, `max_scf` continuation, flat-tail vs divergence,
  SMEAR prep never submitted, final consensus profile applied, stats JSONL
  bounded; a failed local check is reported as SCF failure before upload. In
  v32: `profile_valid` rejects cutoff < 600 and box_padding < 5; `patient_until`
  caps a patient rung at its share of the deadline (0.65/0.95);
  `smear_finalize` uses FULL_ALL and `consensus_polish` has no overrides; the
  default deadline is 5400 s (`template_compute.DEADLINE_SEC`).
- Kernel/CPU build differences: tolerances; `.verified.json` marker not trusted
  blindly by `verify_chain(deep=False)`.
- Coded verdicts: result/geometry/template rejections carry stable codes
  (`TEMPLATE_SHAPE`, `GEOMETRY_MISMATCH`, `STATE_SYNTAX`, `NAO_MISMATCH`,
  `NOT_CONVERGED`, `STATE_TOO_LARGE`, `DFT_SPECIES`, ...); local machine
  failures are retryable (`BLOCK_STATE`), final invalid results are not
  (`FINAL_REJECT`).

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
  a key/worker or deleting the file; address-keyed trust only for a
  wallet-proven payout, a pool claim is keyed by node identity.
- Peers: gossip and candidate caps, SSRF/`netpolicy` (URL string + resolved
  address; IPv4-mapped/6to4/Teredo unwrapped), peer URL normalisation,
  own-address refusal by transport key, signed hello, push/pull mempool, bounded
  sync/reorg budgets, push applied only after verification (including
  `state_path == blobs/<sha>.wfn`), lazy rollback.
- Admin: loopback or `MASTER_ADMIN_TOKEN`, no `?token=`, proxy headers ignored;
  panel update only a signed tag (allowlist mounted read-only), verification
  before stop, detached restart, local `config.json`/`worker.json` merge keeps
  owner and canonical formatting. `scripts/update_remote.sh` (`make update`):
  SSH key in a 0600 temp file with trap cleanup, `BatchMode=yes`,
  `ConnectTimeout=15`, `StrictHostKeyChecking=accept-new`; `CONTAINER`/
  `UPDATE_TAG` quoted with `printf %q`, tag signature verified before stopping
  roles, roles restored from the saved `/proc/<pid>/cmdline` only after a
  successful `panel_update.sh`, non-zero exit code on any server failure,
  secrets/key never printed to logs.
- Local worker: `X-Local-Token` (0600 `<results>/node/local_worker.token`)
  identifies the own loopback worker for priority/hold only; all results,
  local included, are verified with CP2K by the master (no trusted-local
  verdict); proxy headers (`Via`, `X-Forwarded-*`, `CF-Connecting-IP`,
  `True-Client-IP`, `X-Client-IP`) are rejected; after a local block the local
  worker is held busy until one lazy verification attempt (<=600 s).
- Runtime settings: `results/config.local.json`/`worker.local.json`
  (`core/local_config.py`) instead of writing tracked `src/config.json`/
  `worker.json`; update/merge (`panel_update.sh`, `merge_local_settings.py`),
  migration (`scripts/migrate_local_overlay.py`); check permissions/symlinks/
  merge/secrets and that a local profile still passes `profile_valid`.
- Panel: session/CSRF/password policy (8 chars; wallet password 12 chars),
  XSS escaping, static file
  scope, `PANEL_BIND` default and TLS; no secrets in logs or git. Stop/one-MACE
  and Reset task buttons (`<pid>.reset` marker checked against `started_at`),
  live SCF projection, update failure is reported; signed-tag-only update via
  the overlay, tracked settings stay clean.

### 5.5 Availability and limits

- JSON/zip bombs, huge bodies, block/state/blob sizes, compression ratio,
  `incoming` trim, blob GC; memory and disk exhaustion; state size vs
  `max_state_bytes(n)`.
- `/submit-state` quota charged once (worker/IP/node), reservation race (N
  parallel chunked uploads), refund on timeout/oversize/empty.
- Registration flood: `max_registered_workers` (default 200),
  `max_workers_per_address` (default 8), `reg_limit_per_ip` (default 60 per
  60 s window), Sybil/history/new-key pool (2 ready / 2 own-task / 15 node total
  / 4 per IP per hour); live template offers bounded as in §5.1.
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

- MACE pipeline (`mace_pipeline/`) is now composition-generic: selection/
  validate/search/final DFT on relaxed minima, atomic checkpoints (see section
  2.12); the light client reads the chain; a structural "hash trust" client must
  not claim physics verification without CP2K (`physics_verified`). Audit the
  shell/JS/Python surface of the pipeline and panel: command/path/name
  injection, arbitrary write and XSS in the HTML report, secret leaks, process
  boundaries.
- Dumps/backups contain no secrets.

### 5.9 Practical finality, double spend and lazy verification

- Verify that a branch is ranked only by CP2K-verified work and only **above
  the common ancestor**, checked from the tip downward until a strict win
  (`sync.py::_reorg_from_peer_impl`, `_verify_tail_before_reset`,
  `_reset_to_ancestor`). There is no absolute window and no separate
  newborn/stale reset: a long branch, a newborn and an adult chain follow one
  work rule.
- A longer but lighter branch must be refused by the cheap gate with no CP2K; a
  long heavy branch is prechecked structurally in full before CP2K/rollback,
  with byte binding; the old branch is saved (`rollback.json`) and restored on
  a proven lie.
- `peer did not give blob`: verify the reorg does not apply the branch and
  quarantines the peer, while `lazy_verify.py` counts **per branch** (tip
  `block_id`) and after `MAX_TRANSIENT_TRIES` rolls back/restores; a per-seq
  counter must not buy an unbounded window.
- Local money finality: `chain/finality.py` builds a contiguous verified prefix
  from `dft_status.json` (genesis by rule; a gap/foreign `block_id` stops it);
  `wallet.json::dft_finality` = `block|warn|off`; `available_utxos(max_utxo_height=...)`
  hides coins above the prefix under `block`; `web.collect`/`send`, CLI and
  `views` show `awaiting_dft`. Verify this does not change the consensus UTXO
  rules and that other masters decide for themselves.
- Estimate time-to-finality and attack cost for `dft_finality=block` and `warn`;
  check there is no bypass through push or initial sync.

## 6. Reproduction requirements

Run inside the container (use the default Cu system in `src/config.json`; the
offline suite builds Cu fixtures):

```bash
python3 test/check_project.py --no-cp2k
python3 test/check_project.py
python3 test/test_zero_trust.py
python3 test/attack_suite.py
python3 test/test_secure.py
python3 test/test_snapshot_sync.py
python3 test/test_reorg_window.py
python3 test/test_work_gated_branch.py
python3 test/test_local_finality.py
python3 test/test_scf_ladder.py
python3 test/test_v301_service.py
python3 test/test_v301_templates.py
python3 test/test_v301_protocol.py
python3 test/test_v301_block.py
python3 test/test_v301_audit.py
python3 test/test_audit_fixes.py
python3 test/test_lazy_parallel.py
python3 test/test_imports.py
python3 test/test_architecture.py
python3 test/test_docs.py
python3 test/test_logs.py
python3 test/test_types.py
ruff check src test
```

Snapshot at the time of writing (v32 fork, 2026-12-20): `test_zero_trust`
551 checks, `attack_suite` 89, `test_secure` 24, `test_reorg_window` 96,
`test_scf_ladder` 92, `test_v301_templates` 71, `test_v301_service` 59,
`test_v301_protocol` 53, `test_v301_block` 31, `test_v301_audit` 12,
`test_audit_fixes` 12, `test_branch_rollback` 43, `test_newborn_sync` 38,
`test_push_sync` 20, `test_lazy_parallel` 22, `test_snapshot_sync` 25,
`test_v301_client` 42, `test_v301_runner` 19, `test_v301_compute` 21,
`test_worker_status` 16, `test_v31_gap` 30, `test_geometry_v8` 48,
`test_geometry_v8_chemistry` 61, `test_geometry_v8_dispatch` 38,
`test_profile_v3` 49, `test_update_settings` 19, `test_genesis` 22,
`test_work_gated_branch` 37, `test_local_finality` 17, `test_docs` 100%,
`check_project --no-cp2k` PASS=101, full with CP2K PASS=108 (v32 profile; re-run), `ruff`
clean; mypy ratchet in `test/test_types.py` (53 errors <= 55 baseline, 25 files).
`attack_suite`, `test_secure` and `test_snapshot_sync` are run separately from
`check_project` (`make test`).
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

Required sections: verdict (Go/No-Go); HEAD commit/branch/date and
container/image; **coverage matrix** (checklist area × attack class:
tested/finding/not tested + reason); **A. New findings** (not in previous
reports); **B. Regressions and verification of known fixes**; **C. Hypotheses
tested with no finding** (commands and results, including the >= 8 fresh
hypotheses across >= 5 subsystems); **D. Not checked** and why; summary table;
what was actually run (commands and numbers); the three things to fix first.
State explicitly which new files/subsystems (including v32.0.8 metrics and
v32.0.6 scripts) were inspected.

## 8. Done

- Every section of §5 covered or explicitly marked "not checked, reason".
- Coverage matrix complete; at least 8 fresh hypotheses across >= 5 subsystems
  (>= 3 outside previous reports) documented with commands and outcomes; new
  code since the previous audited tag (including v32.0.8 metrics and v32.0.6
  `run.sh`) inspected.
- New findings are separated from regressions; the report does not merely
  re-verify old parameters.
- Every High/Blocker has an executable repro.
- Invariants verified by reading code, not only tests; tests checked for
  tautology/gaps.
- Report in Russian, no secrets or private keys copied into it.
