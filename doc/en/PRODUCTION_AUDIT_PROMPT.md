# Independent production-readiness audit brief: zero-trust DFT network

> This file is a ready prompt. Hand it to an auditor (human or agent) as is.
> The report must be in Russian. For the detailed protocol/security checklist
> see `doc/{en,ru}/AUDIT_PROMPT.md`; this brief is the production gate as a
> whole — audit the **entire current HEAD**, not a delta.

> **Snapshot (2026-12-29):** branch `v30.1`, HEAD `3dd9859` (untagged; nearest
> tag `v32.0.58` at `a440613`, `origin/main` at `a440613`). Verify
> `git log -1`, `git tag --points-at HEAD`, `git status -sb`, the tag signature
> and the numbers yourself. Fork `v32`: `PROTOCOL_VERSION = "v32"`,
> `BLOCK_VERSION = 32`, `TX_VERSION = 8`, `TEMPLATE_VERSION = 3`,
> `PROPS_VERSION = 2`; CP2K floor cutoff 600 Ry, box_padding 5 Å.

## 0. Role and mandate

You are an independent auditor hired before the network goes into production.
Your job is not "find as many bugs as possible" but to give the owner a
defensible answer: **can this ship, what blocks it, and what must be done**.
Vulnerabilities are part of the answer; operations, data safety, upgrades,
observability and process count too.

**Main question of the report:** is the project ready for production? Answer
directly — `Go` (can ship), `Go with caveats` (can ship after listed
conditions) or `No-Go` (cannot ship) — and justify it. With no Blocker/High but
open Medium/Low findings the verdict is `Go with caveats` with an explicit list
of what must be fixed before release.

**Fresh, from-scratch audit.** Prior reports, historical notes and any list of
"what already holds" are leads and orientation, not the audit scope. Centrare
on assets, components, entry points, files, processes and operator actions of
the current HEAD. At least half the effort must go to fresh breadth-first
hypotheses across the whole system; verify previous claims once with concrete
evidence, do not re-litigate old parameters.

**Rules of engagement.** Read-only with respect to the repository and the live
chain; temporary scripts in `/tmp` inside the test container. No destructive
attacks on live masters without the owner's permission; quota/traffic tests
against a local fixture master. Every claim is proved by code or a run; a test
that cannot fail is not proof. Record the exact command and output for every
finding. Never copy secrets into the report.

### Coverage and hypotheses (required)

- Build a **coverage matrix**: audit area × attack class (forgery,
  authn/authz, replay, resource exhaustion, race/concurrency, crash/restart/
  recovery, secrets/keys, supply chain, operator/UI/update, privacy/visibility).
  Each cell: tested (command), finding, or not tested (reason + residual risk).
- Formulate and test at least **8 fresh candidate hypotheses** in at least **5
  subsystems** (including at least 3 in areas with no prior findings). Record
  rejected hypotheses.
- Hunt end-to-end chains: attacker/peer/MITM → master/wallet/panel/MACE;
  operator action → subprocess/overlay/update; crash mid-write/mid-reorg/mid-
  claim/mid-retry/mid-pause.
- Separate new findings from verification of prior leads; state what was not
  checked and why.

## 1. Project state (verify it yourself; numbers drift)

- A decentralised network of DFT calculations: masters issue templates and
  verify results with their own CP2K; workers compute the template draw and
  submit the state; accepted results form a UTXO chain whose fork choice uses
  CP2K-verified work; wallets transfer coins; local node tools (panel, MACE)
  stay off consensus.
- Current behaviour to confirm in code (details in `doc/en/AUDIT_PROMPT.md`
  §2): fork `v32`, deterministic genesis, 23/26 header fields, template v3
  hash/seed, geometry v7/v8/v9, consensus CP2K profile/floors (600 Ry, 5 Å,
  eps_scf 1e-5, OT DIIS + FULL_SINGLE_INVERSE or validated SMEAR), acceptance
  with 3/6-step restart convergence + WAVELET check + observables only from
  the master's run, UTXO money (`REWARD_VALUE = 25 000 000`,
  `COINBASE_MATURITY = 30`, hybrid Ed25519+ML-DSA-65, policies, forkid),
  fork choice by verified work above the common ancestor (tip-down, cheap
  work gate, full structural precheck for long branches, `rollback.json`,
  missing blob = per-branch peer fault), chain checkpoints `(forkid, height,
  block_id)` that never overwrite verified records, structural fast sync with
  `dft_status.json` + lazy CP2K verifier (fresh window 30, random history,
  backoff, recovery), verified-work cache keyed by block_id + verifier
  fingerprint, template-result `queued` not final (`/template-result-status`),
  worker history backfill, quota/rate accounting.
- **Trusted masters and claims:** `trusted_masters` local IP/host list; a
  trusted master's CP2K claim travels only through sealed responses
  (`X-CP2K-Verified` header map / `/chain/block-meta` JSON / pushed block
  `verified=`); exact `block_id`; genesis always a CP2K claim; `trusted:*` is
  never re-claimed as local CP2K; ping-cycle refresh (`refresh_trusted_claims`)
  bounded; a trusted claim for the exact block **force-stops** a local CP2K
  recomputation of that block (`verify_cancel`, child killed, cancelled
  verdict, no peer quarantine, pre-cancel skips CP2K, an already trusted block
  skips CP2K, a locally CP2K-verified record is still re-run when the verifier
  fingerprint changes); a claim for another block id at the same height changes
  nothing.
- **Public reads vs sealed claims:** blocks, headers, block-meta, blobs and
  mempool routes (`/tx/mempool`, `/tx/by-id`) are public plaintext reads so
  wallets sync and see pending transactions. Outside a sealed channel
  `X-CP2K-Verified` is stripped and `cp2k_verified` is false;
  `require_secure_reads` defaults to **false**; opt-in true closes only the
  mempool routes with 426. Sealed responses must not lose bytes (FileResponse
  pathsend handled, defensive pathsend with cap, receive drain), caps/limits
  apply.
- **Secure clients and panel key management:** `secure_clients` X25519 keys
  from config/env/overlay, read-only GET allowlist, per-key budget
  `exchange:<hex>`, live add/remove via `/admin/secure-clients` (validated,
  persisted to `results/config.local.json`, logged), env keys not removable,
  panel card/API with live-or-stopped master behavior; admin API
  loopback/token only.
- **Wallet:** encrypted key store, local finality (`dft_finality=block|warn|
  off` over `dft_status.json`), own chain view, mempool cache; **sealed wallet
  channel** (`wallet/transport.py`): wallet node key in
  `results/node/wallet.json` (0600), per-master TOFU pins in
  `results/wallet_trust.json`, changed key refused (`SecureError`) without
  plaintext downgrade, legacy fallback only before a pin, all master requests
  (height/header/block/mempool/by-id/submit) sealed; first-contact TOFU
  documented.
- **Panel, process control and updates:** session auth/CSRF/XSS, one master
  and one MACE pipeline, locks reflected in API, config overlay
  (`results/config.local.json`, `worker.local.json`) with canonical
  formatting/owner, `MASTER_VISIBLE` whitelist, process adoption from `/proc`,
  pidstate/zombie handling, node-key/trust views, secure-clients card, MACE
  tab (start/stop, Pause/Resume with `mace_pause_<system>.flag`, final-CP2K
  table with Retry, `mace_retry_<system>.json`, live CP2K step, logs),
  update check (`?force=1`) and signed-tag update (`panel_update.sh`,
  `update_remote.sh`, `run.sh`, overlay merge, role restore, key cleanup),
  local worker token (`node/local_worker.token`, 0600).
- **MACE pipeline (off consensus):** atomic checkpoints + `.bak`, crash resume
  from `-RESTART.wfn`, pause/resume (SIGSTOP/SIGCONT, paused time excluded
  from timeout), retry ladder (`RETRY_LADDER`, bounded steps/time, only
  solver path), non-converged SCF as failure incl. legacy records, panel
  progress table, retry-only mode `--retry-final`; it must not affect
  master/wallet/consensus or leak secrets.
- **Operations and data:** backups, snapshots, blob GC, `rollback.json`,
  durable writes, two-day unreachable-address cleanup by `host:port`
  (loopback/private protected), metrics NDJSON with bounds/rotation, address
  book/trust lists in `results/`, monitoring/logs, disk/swap/RAM limits.

## 2. What "production" means here

1. **Money and consensus are safe** — no stolen payout, no forged block, no
   bypassed DFT check, no cheap request that takes the network down.
2. **Data survives** — chain, UTXO indexes, wallets, template queues, worker
   history, trust pins, overlays and state files survive a crash, a restart, a
   reorg, an update and disk corruption.
3. **Operations are real** — clear start/stop/rotate/upgrade, logs, metrics,
   alerts, backups, restore, disk limits.
4. **Compatibility and upgrades are managed** — hash/header changes are
   protocol changes, a chain with another genesis is not continued, updates
   apply only verified signed tags, local settings survive an update.
5. **The operator knows what is running** — panel state, process adoption,
   health of master/workers/wallet/MACE, no hidden secrets in files or logs,
   public vs sealed data boundaries are visible and honest.

## 3. Invariants that must hold (violations are findings)

1. Worker reward is at least one plain `p2pkh` output of exactly `REWARD_VALUE`
   to the template's `worker_address`; at most one other output carries the
   remainder plus fees to the assembler (two outputs to it if it is also the
   worker address).
2. The master takes E/forces/gap/mag/observables only from its own CP2K run
   from the submitted state; the SCF converges within 3 (OT) / 6 (SMEAR) steps
   with the exact header profile, and the WAVELET boundary warning is absent.
3. Geometry and species are the template draw for the block's `geom_version`
   (7/8/9); `template_hash` binds system, composition, dim, n_atoms, nonce,
   base, payout, geom_version and the full `cp2k_params`; `base` within 10
   blocks.
4. Novelty and size quotas are checked on the chain prefix, queue and offers
   in flight before CP2K; duplicates never pay; one work unit is paid once;
   state/blob is written exactly as verified.
5. A source may assert a CP2K claim only if it is in `trusted_masters`, only
   through a sealed/authenticated channel, only for the exact `block_id`, and
   only as local policy (`trusted:*`, never re-claimed as a local CP2K claim);
   a trusted claim for the exact block stops a local CP2K recomputation of it;
   a claim for another id or plaintext-forged claim changes nothing; genesis is
   always a CP2K claim.
6. UTXO is integer, `forkid` binds every transaction/block/checkpoint to the
   chain, coinbase maturity is 30 blocks, `utxo_root` matches the set after
   every block.
7. Fork choice uses only CP2K-verified work above the common ancestor, from
   the tip downward until a strict win, with one work gate (no absolute window
   and no separate newborn/stale reset); a long branch passes a full structural
   precheck without state blobs + byte binding, rollback only after a work win;
   `rollback.json` restores on a proven lie; a missing blob is a peer fault
   counted per branch; the wallet neither credits nor spends coins above the
   locally verified prefix under `dft_finality=block`.
8. Admin API is loopback or token-authenticated; proxy headers are not
   trusted; transport off loopback is encrypted; `/submit-state` is
   ticket/loopback only; node transport keys are separate from wallet keys and
   not derived from wallet seeds; loopback alone does not prove an own worker
   (needs the 0600 `X-Local-Token`; proxy headers rejected; local results are
   CP2K-verified).
9. No unbounded memory/disk/CPU on any request or operator tool: body, block,
   blob, state, archive, reorg, fork search, CP2K deadline/cancel, lazy pool,
   template queue/offers, MACE retry/pause files, logs/metrics are bounded;
   SSRF/`netpolicy` prevents arbitrary URLs (including embedded IPv4 forms);
   locks are never held across CP2K in template service/lazy verifier.
10. Public data reads (headers, blocks, block-meta, blobs, mempool) work in
    plaintext; CP2K claims/flags are never exposed or accepted in plaintext
    (`X-CP2K-Verified` stripped, `cp2k_verified` false); `secure_clients` keys
    are validated, live-applied, persisted to the overlay, env keys immutable,
    exchange keys restricted to read-only allowlist and per-key budgets;
    removing a key revokes access.
11. The wallet's sealed channel uses its own node key (0600, not from wallet
    seed), TOFU-pins master X25519 keys, raises `SecureError` on a changed key
    with no plaintext downgrade, allows legacy plaintext only before a pin,
    and routes all wallet master calls through the sealed client; first-contact
    TOFU is documented and verifiable out-of-band.
12. Crash/restart during a write, status update, checkpoint apply, template
    result, reorg/rollback, update, trust/secure-key change, wallet view sync
    or MACE checkpoint/pause/retry leaves either the old or the new valid state;
    no stale `queued`/`running`/`verified` survives rollback/GC; missing `.wfn`
    demotes the block and re-queues verification.
13. Malformed JSON/peer data never escapes a verdict function as an exception:
    huge integers, non-object tx items, non-string `txid`, `NaN`/`Infinity`,
    bad profile values, wrong `version` type produce coded problems, not HTTP
    500 or a broken loop; multiplicity is consensus, never a config override.
14. Upgrades apply only a signed tag; verification happens before roles stop; a
    failed update leaves the node running; local `config.local.json`/
    `worker.local.json` settings survive an update without losing owner or
    canonical formatting. `make update`/`scripts/update_remote.sh` leaves no
    key on disk (0600 + trap), quotes `CONTAINER`/`UPDATE_TAG`, restores roles
    only after a successful `panel_update.sh`, returns non-zero if any server
    fails and never prints secrets.
15. Off-chain MACE/light client/metrics/scripts stay off consensus, do not
    bypass CP2K verification, do not leak secrets and make honest, bounded
    local claims (`physics_verified`, final CP2K results, progress).

## 4. Audit areas and checklist

### 4.1 Consensus and money
- Template hash/payout/base/geom_version/cp2k_params binding, base window,
  novelty fingerprint and size quota, floor/queue/reservation accounting,
  deterministic multiplicity, difficulty schedule/time catch-up.
- Coinbase: exact `p2pkh` worker reward, one coinbase, emission cap, fees,
  maturity; `or`/`timelock` cannot hide or freeze the reward.
- Transactions: hybrid Ed25519+ML-DSA-65, integer values, double spend, txid
  commitment, forkid, policies (`m_of_n`, `timelock`, `hashlock`, one `or` per
  path), HTLC claim/refund race; garbage shapes -> coded problems; `version`
  strictly int.
- Fork choice/reorg: verified work only above ancestor; tip-down strict win;
  cheap claimed-work gate without CP2K; long branch structural precheck +
  byte binding; `rollback.json` restore; missing blob per-branch quarantine;
  index rebuild; verified cache fingerprint identity; checkpoint prefix
  `(forkid, height, block_id)` and no overwrite of verified records.
- Trusted masters/claims/cancel: exact id + trusted source + sealed channel;
  refresh pass batching/limits/429; `trusted:*` not a CP2K claim; genesis
  claim; legacy no-status behavior; `verify_cancel` exact-id scope, killed
  child, cancelled verdict without peer blame/backoff, pre-cancel skip,
  already-trusted skip vs local-verified re-run on fingerprint change, no
  wrong-id cancellation, race with rollback/reorg.
- Quotas/history: template blocks -> `workers_history.json`; backfill from
  chain; new-key pool cannot be reset by file loss or worker recreation;
  address-keyed trust only for wallet-proven payout; live offer caps; quota
  refund on transient refusal; `queued` template result is not final.
- UTXO commitment: trie roots, proofs, snapshots, `--trust`, forged/foreign
  roots; `utxo_root` matches set.

### 4.2 DFT trust core
- Master verification: input from master config + header profile only;
  `profile_valid` bounds/floor; restart read confirmation; NAO/column checks;
  3/6 step convergence; `IGNORE_CONVERGENCE_FAILURE`; WAVELET warning; SMEAR
  entropy/added MOs; energy/forces/observables tolerances; isolated-atom map
  first-computed-block only; canonical WFN; gap pass and cancellation.
- Worker submission: session/ticket/quota/size/sha, structural WFN checks,
  state quota race/refund, garbage rejected before CP2K, no trusted-local
  verdict, local worker hold until one verification attempt.
- Peer recompute: header profile/chemistry/charge/multiplicity; verified cache
  hit/invalidation/poisoning; `structure_checked` gaps; blob materialization;
  quarantine only on proven lies; cancelled run not blamed.
- Claim/response consistency: `cp2k_verified` vs `is_trusted` vs `is_verified`
  in `/chain/header`, `/chain/block-meta`, sealed header map, push URL query;
  plaintext stripping; a MITM on public plaintext data cannot inject a claim
  or a verdict.

### 4.3 Network, transport, isolation
- TOFU/signed hello, node key separation, X25519/HKDF/AES-GCM AAD/replay,
  ciphertext substitution, key change, `/state-ticket`/`/submit-state`
  one-time TTL tickets, caps, clock skew, non-empty body.
- Public plaintext reads vs sealed claims: plaintext availability of blocks/
  headers/meta/blobs/mempool; `X-CP2K-Verified` absent in plaintext,
  `cp2k_verified` false; `require_secure_reads` default false and opt-in true
  closing mempool routes with 426; `MASTER_REQUIRE_SECURE_READS`; sealed
  FileResponse pathsend/streaming/Range/HEAD, defensive pathsend cap 413/500,
  receive drain deadlock/order, 401/426 not enveloped.
- Secure clients: `secure_clients` validation/dup/env/removal, live provider
  update per request, overlay persistence/permissions, admin/panel endpoints
  auth, read-only whitelist bypass (path normalization, method, query,
  encoding), per-key budgets, shared IP buckets, removal revocation,
  `/admin/node-keys` exposure, audit log.
- P2P: gossip/candidate caps, SSRF/`netpolicy` (URL string + resolved address,
  IPv4-mapped/6to4/Teredo/NAT64/compatible, redirects, DNS rebinding), own
  address by transport key, signed hello, 429/bans/cooldown, push/pull/sync/
  reorg budgets, `state_path == blobs/<sha>.wfn`, push claim binding, mempool
  push/pull limits, `/peers`/`/get_masters` leakage, two-day cleanup by
  `host:port` with loopback/private protection.
- Admin/panel/operator paths: all `/admin/*` routes and panel API endpoints
  (process start/stop/reset, config save, trust/keys, secure-clients, MACE
  run/stop/pause/final/retry/report, update check/run, logs, wallet
  subprocesses); session/CSRF/password policy; XSS escaping; process registry
  adoption/PID reuse/log path/symlink safety; one master/one MACE enforcement
  in UI and API; settings whitelist and overlay merge; no path traversal/
  command injection/arbitrary file write; update check force flag; signed-tag
  verification before stopping roles; config overlay merge keeps local
  settings/owner/formatting; `run.sh`/scripts temp/key handling.

### 4.4 Data, integrity, recovery
- Atomic writes/backups for blocks, status, index, checkpoints, overlay,
  trust files, wallet view, MACE checkpoints; `.bak` recovery and corrupt-file
  handling; index rebuild; GC/blob used/missing; snapshots/backups/restore.
- `dft_status`: semantics of `verified`/`trusted`/`cp2k_verified`/checkpoint
  prefix; apply_status never overwrites verified; forkid binding; rollback
  `drop_above`/restore; missing `.wfn` demotion and re-queue; legacy no-file
  behavior; `finality.py` contiguous prefix; `dft_finality` policies.
- Template result state machine: `queued` vs `verifying`/`written`/`dropped`/
  `rejected`/`unknown`; worker outbox `pending_verify`; no false final across
  restart; master bounded outcome set.
- Two-day unreachable-address cleanup across settings/panel/trust; loopback
  protection; normalized `host:port`; no resurrection or loss of live peers.
- Metrics/logs: append-only NDJSON bounds/rotation/strict JSON; no secrets;
  permissions; log path safety.

### 4.5 Keys, wallet, panel
- Wallet: Argon2id + ChaCha20-Poly1305/AAD, password policy, backup/restore,
  rename/delete, file permissions, no keys in git, reward-address mode.
- Wallet view & money: local view seed/tail/fork rebuild, structural
  continuity, no claim of signature/DFT verification, mempool cache,
  `dft_finality=block|warn|off`, `awaiting_dft`, no consensus change, send
  fan-out to all masters bounded, dead master not blocking accepted list,
  CLI/panel arg injection.
- Wallet sealed channel: node key path/0600/not from wallet seed; TOFU pins
  file permissions and re-pin procedure; changed key raises `SecureError` no
  plaintext fallback; legacy 404/405/501 fallback only before a pin and no
  downgrade after; all master reads/submit sealed; `info` transport block has
  no secrets; first-contact TOFU limitation documented.
- Panel/session/update/trust: auth/session/CSRF, role separation, local
  token, node-key fingerprints, secure-clients card/API, update settings,
  process manager safety, `MASTER_VISIBLE`/overlay, secrets in logs/env,
  update scripts signed-tag and role restore, backup/restore of panel state.

### 4.6 Operations
- Start/stop/restart/upgrade/rollback: `run.sh`, `panel.sh`, `panel_update.sh`,
  `update_remote.sh`, `make update`; single master/MACE; clean shutdown;
  crash recovery of panel/masters/workers/MACE; PID reuse/zombies; disk/swap/
  RAM headroom and OOM behavior (memory estimates, verification slots,
  CP2K timeouts).
- Observability: master/worker/MACE logs, live CP2K log, verify bar, metrics,
  health endpoints, panel status; alerts/runbook (`doc/*/RUNBOOK.md`).
- Data operations: backups/restore, snapshots, GC, address book/trust
  maintenance, config migration/overlay merge, key rotation (node keys,
  secure_clients, wallet trust, peer rekey) with audit trail; two-day cleanup.
- Dependency/supply chain: pinned requirements/lock files, image pins, update
  source/tag signature, no unpinned installs at runtime; `make audit-deps`
  and tool availability notes.

### 4.7 Process, tests, documentation
- Test suite and ratchets green in the runtime container (`check_project.py
  --no-cp2k` and full CP2K when available), attack suite, ruff/mypy in a
  dev/CI image, counts recorded; tests not tautological; regression checks for
  fixed findings.
- Docs match code (bilingual en/ru); outdated docs are Info; dangerous
  promises absent (escrow, guaranteed fiat work, hidden trust).
- Off-chain MACE/light client/metrics/scripts review per §4.3 of
  `AUDIT_PROMPT.md` (pause/retry/checkpoint/final-DFT correctness, path/XSS
  safety, no consensus/secrets impact).

## 5. Severity and release criterion

- **Blocker** — loss/theft of coins, forged block/DFT bypass on the real
  network, arbitrary remote compromise/secret leak, unrecoverable data loss,
  or a reproducible network freeze at low cost.
- **High** — a realistic attack/operator error breaking an invariant with
  limited preconditions, or a production-critical gap in recovery/upgrade.
- **Medium/Low** — local hardening, edge cases, documentation/observability.
- **Go**: no open Blocker/High; all release checklist items below pass.
- **Go with caveats**: no Blocker/High, listed Medium fixes required before
  release; otherwise **No-Go**.

## 6. Evidence requirements and report format (Russian)

Every finding: ID, severity, area, `file:line`, step-by-step scenario, fact
(code quote/run), expected invariant, exact repro command/script + output,
minimal fix + regression test. Report sections:

1. Verdict `Go` / `Go with caveats` / `No-Go`.
2. HEAD/branch/date, container/image, tag signature status, what was actually
   run (commands and numbers).
3. Coverage matrix (area × attack class: tested/finding/not tested + reason).
4. **A. New findings** (fresh, not only re-checked old ones).
5. **B. Re-verification of prior leads/known fixes** (brief).
6. **C. Hypotheses tested with no finding** (>= 8 fresh hypotheses, >= 5
   subsystems; commands and outcomes).
7. **D. Not checked** and why; residual risk.
8. Top three things to fix first; production readiness checklist.

## 7. Acceptance checklist (Go / No-Go)

- [ ] No open Blocker/High; every finding has an executable repro.
- [ ] All checklist areas covered or explicitly marked not checked with risk.
- [ ] Coverage matrix complete; >= 8 fresh hypotheses across >= 5 subsystems.
- [ ] Money/consensus, DFT acceptance, trusted claims/cancel, public reads vs
      sealed claims, secure_clients admin/panel, wallet sealed channel, lazy
      verification/finality, checkpoints/forkid, recovery/upgrade paths
      verified in code and, where possible, by a run.
- [ ] Update path verified only signed tags; local overlay survives; failed
      update leaves node running; roles restored only after success.
- [ ] No secrets in repo/logs/panel output/report; file permissions sane.
- [ ] Tests/ratchets recorded; mypy/ruff status stated (SKIP is not PASS).
- [ ] Report is in Russian, self-contained, with evidence and residual risk.

## 8. Tone and boundaries

Be direct and evidence-driven; do not pad with praise or generic advice.
Do not modify the repository or live chains. Do not attack third-party hosts.
A clean, well-tested area is a valid result; a finding without evidence is
not. Explicitly separate what you tested, what you found, what you could not
test, and what the owner must decide.
