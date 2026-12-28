# Independent production-readiness audit brief

This file is a ready prompt. Hand it to an auditor (human or agent) as is. The
report must be in Russian.

## 0. Role

You are an independent auditor hired before the network goes into production.
Your job is not "find as many bugs as possible" but to give the owner a
defensible answer: **can this ship, what blocks it, and what must be done**.
Vulnerabilities are part of the answer, not the whole of it: operations, data,
upgrades, observability and process count too.

**The main question of the report:** is the project ready for production?
Answer directly - `Go` (can ship), `Go with caveats` (can ship after the listed
conditions) or `No-Go` (cannot ship) - and justify it. With no Blocker/High but
open Medium/Low findings the verdict is `Go with caveats` with an explicit list
of what must be fixed before release.

The audit is read-only with respect to the repository and the live chain. Every
finding must carry evidence: file:line plus a reproducing command or script.

### Breadth-first mandate (read before anything else)

Previous audits, this brief's history notes and the list "what is already
checked and holds" are **orientation and regression anchors, not the audit
scope**. An audit that mainly re-verifies parameters already discussed in
earlier reports and returns variations of earlier findings is a failed audit.

- Start from the assets, components, entry points, files, processes and operator
actions of the current HEAD, not from the previous report's table of findings.
- Inspect the code delta since the previous audited tag first (`git log`, `git
diff`) together with un-reviewed or rarely reviewed surfaces: shell/update
scripts, panel JavaScript, metrics/report tooling, error and recovery paths,
concurrency/races, file permissions and resources.
- Treat every previous fix and every "already checked" claim as a hypothesis to
verify **once** with concrete evidence. Spend **at most 25%** of the effort on
regressions of known findings; spend **at least 75%** on fresh breadth-first
search for vulnerabilities nobody has reported before.
- Build a **coverage matrix**: every checklist area (§5.1–§5.7) × attack classes
(forgery, authentication/authorisation, replay, resource exhaustion,
race/concurrency, crash/restart/recovery, secrets/keys, supply chain,
operator/UI/update). For every cell state: tested (with command), finding, or
not tested (with reason and residual risk).
- Formulate and test **at least 8 new candidate hypotheses** per audit in at
least **5 distinct subsystems**, including at least **3 hypotheses in areas
where previous reports recorded no findings**. Record rejected hypotheses too;
a clean, genuinely tested area is a valid result.
- Hunt for real exploit chains and state-machine violations, not for cosmetic
wording or for a deeper discussion of a parameter that earlier audits already
discussed. Ask how an attacker, a broken peer, a lost key, a restarted process
or a mistaken operator crosses a trust boundary end to end.
- Separate clearly: new findings (not in previous reports), regressions of
known fixes, verified-clean areas, and areas not checked. If the report has no
section of genuinely new hypotheses, it is incomplete regardless of the
verdict.

## 1. Project state (verify it yourself; numbers drift)

- Repository: `/home/papa/cp2k-mace-project-zerotrust` (git); verify the branch,
  HEAD and whether the tree is clean. If it is not clean, say what you audited.
  Snapshot (2026-12-28): branch `v30.1`, `origin/main` = tag `v32.0.54`
  (`443b110 feat(transport): sealed exchange/panel channel, block-meta and
  CP2K flag`). Verify yourself: `git log -1`, `git tag --points-at HEAD`,
  `git status -sb`, signature; record an untagged/dirty HEAD as an open release
  item.
  Fork `v32` (2026-12-20): genesis (`GENESIS_NONCE = 2083236895`,
  `GENESIS_TIME = 2026-12-20T00:00:00Z`), `PROTOCOL_VERSION = "v32"`,
  `BLOCK_VERSION = 32`, `PROPS_VERSION = 2`; profile floor cutoff 600..800 Ry
  and box_padding 5..12 A (400/4 are rejected; a stale local profile is
  replaced by the release profile in `scripts/merge_local_settings.py`).
  v32 includes `geometry_v8` scalene-trimer redraw (sides differ by >= 3 %),
  the 5400 s template deadline (`worker.json`, `template_compute.DEADLINE_SEC`),
  patient rungs capped by `patient_until` (`ot_diis_full` 0.65,
  `smear_finalize` 0.95), `smear_finalize` OT DIIS + FULL_ALL, the consensus
  no-override `consensus_polish`, and the v31 deterministic gap pass.
  Changes after v32.0.0 that must be inspected as recent code (not only
  re-checked from old reports):
  - `v32.0.32–v32.0.54` (2026-12-28, HEAD `443b110`): difficulty schedule
    fixes (block-time catch-up split, per-block/floor measurement, cached
    prefix counts), 2D/3D size quota split and min-size mode, light structural
    acceptance with lazy CP2K verdict and verified-work cache, checkpoints
    (`BLOCK_CHECKPOINT = 4035`), trusted masters and `X-CP2K-Verified` claim
    refresh, genesis CP2K claim, two-day unreachable-address cleanup across all
    settings/panel, sealed panel/exchange channel (`secure_clients`,
    `require_secure_reads`, `/chain/block-meta`, sealed headers), node-key
    publication, panel update check/settings whitelist, MACE/QCD final DFT.
    Treat as the newest surface: see `doc/en/AUDIT_PROMPT.md` §2.13.
  - `v32.0.10` (`186c6c7`): wallet master probes and mempool bodies
    are fetched concurrently (the panel info deadline); `/password` is behind
    session auth. `v32.0.9` (`0cc44fc`): metrics field/line bounds and rotation,
    untrusted `template_hash`/`n_atoms` validation; strict JSON in
    `paper_metrics.py`; `run.sh` trap cleanup and bounded `sg` re-exec;
    `update_remote.sh` saves/restores all roles; concurrent hello in
    `dedupe_masters`; ruff clean. Verify fixes and look for bypasses.
  - `v32.0.8` (`7daab2f`): append-only NDJSON metrics (`src/dftnet/core/metrics.py`,
    `scripts/paper_metrics.py`, `test/test_metrics.py` 27 checks) written to
    `<output_dir>/metrics.jsonl` (master chain directory only; worker SCF timings
    come from `results/scf_stats.jsonl`); check failure isolation, thread/process
    concurrency, file growth/rotation, path handling, absence of secrets and
    robustness of the report aggregator against malformed input.
  - `v32.0.7` (`d8603aa`): revert of `f6f622f` — the 10-step
    `no_convergence` worker guard is **not** in current code; do not report its
    absence as a defect.
  - `v32.0.6` (`12bb320`): `run.sh` Docker installation across distributions
    (detection from `/etc/os-release`, apt/dnf/yum/pacman/zypper, stale apt
    source cleanup); audit shell quoting, privilege and fallback paths.
  - `v32.0.5` (`847eba2`): documentation/whitepaper rewrite (docs vs code).
  - `v32.0.4` (`8f67f2b`): worker dedupe of master URL aliases and dropping
    stale-base results after a reorg.
  - **v32.0.12–v32.0.31 (2026-12-23/24, see section 2.12 of AUDIT_PROMPT):**
    `eeb3584` - loopback worker trusted only with `X-Local-Token` (0600
    `<results>/node/local_worker.token`, fail closed), proxy headers rejected;
    `11e4e3a` - local worker held busy until one lazy verification attempt
    (<=600 s); `53cf928` - runtime settings in `results/config.local.json`/
    `worker.local.json` (`core/local_config.py`), tracked files unwritten,
    update/migrate via overlay; `58319b4` - CP2K 2026.2: `ADDED_MOS=-1`,
    smearing rungs skipped on 2026.2, 0-byte WFN/`.bak-1` fallback, no
    fail-cache on restart-read; `37b7224`, `7f5fe36`, `9a8145f` - last 10%
    past deadline (1.5x cap) with hang guard, Reset task (`<pid>.reset` +
    `started_at`), rung cancel on 5 conv rises, projection from the first
    5-step window; `53166b1` - serve chains of other elements from disk
    (`element`/`X-Chain-Element`); `fd4ecfc` - blob owners chain/backup;
    `6587142` - memory estimate and quota refund on system failure; `1505bac`,
    `faf6593` - lazy verify: fully verified chain never reset, fresh tail
    priority; MACE pipeline and panel (Stop/one-MACE, final DFT, checkpoints)
    are off-protocol surface.
- Operational state (containers, live nodes, chain height, head, roles, peers)
  changes between sessions: observe and record it yourself; do not trust the
  examples in this brief. A fresh chain keeps the `chain_stalled` alert on
  until the head time catches up with the clock (up to 23 h per block) - expected.
  Verify the signed tag on HEAD (`git tag --points-at HEAD`, signature, publish
  state); if no signed tag points at HEAD, record an open release item, not a
  code finding.
- Previous audits are history, not the task list. The last reports of
  2026-12-20 (e.g. HEAD `d595323`: `Go with caveats`, 2 Medium A-1/A-2, 1 Low,
  2 Info; see section 2.10 of `AUDIT_PROMPT` and `doc/en/AUDIT.md`) may be read
  only to identify regressions. Confirm such regressions with concrete commands
  (`test_v301_service`, `test_v301_client`, `test_v301_runner`, `test_v301_route`,
  `test_pidstate.js`), then spend the bulk of the effort on new surfaces.
- Test container: `cp2k-mace-cpu-312`, project at `/workspace` (bind mount of
  the same directory), Python 3.12, CP2K 2024.3.
- Live container (if present): `cp2k-mace-cpu`, CP2K 2026.2, master on port
  8000, panel 8443. Live chain in `results/Cu`; if the chain directory is from
  another genesis, record the fact (a chain with another genesis is another
  network and must be archived before starting a fresh one).
- What exists at the current revision (protocol `v32`): a template-based
  zero-trust network (genesis block 1 with 23 header fields + template blocks
  with 26), a master that re-runs CP2K from the submitted state with the exact
  template profile (3 SCF restart steps for OT, 6 for SMEAR), geometry
  generators v7 (scatter), v8 (compact bounded, default new templates) and v9
  (fragment mode, opt-in), a validated flexible CP2K profile and SMEAR final
  solver, a worker with a local SCF ladder and persistent outbox with
  cross-master delivery, a UTXO chain with a Patricia UTXO commitment, encrypted
  transport with TOFU pins and explicit re-pin, a web panel with signed-tag
  updates (local settings merged across an update), health/metrics endpoints,
  backup/restore scripts, a runbook, and a MACE pipeline fed by accepted frames.
  Challenge/slashing is a parked design and out of the plan.
- Reorg and finality rule (local master policy, no consensus change): branches
  are ranked only by CP2K-verified work (`sum n_atoms^3`) strictly above the
  common ancestor; checked from the tip downward until a strict win, with no
  absolute window and no separate newborn/stale reset (long/newborn/stale/adult
  follow one work gate); cheap claimed-work gate, streaming structural precheck
  of the whole branch without state blobs + byte binding, old branch in
  `rollback.json`; missing blob = peer quarantine, lazy verifier counts per
  branch. Wallet money is local policy `dft_finality` (`wallet.json`:
  block/warn/off) over `dft_status.json`: a UTXO is final only with a
  contiguously verified ancestry on THIS node (`chain/finality.py`,
  `awaiting_dft`, `max_utxo_height`); the consensus UTXO set is unchanged.
  Tests: `test_work_gated_branch` (37), `test_local_finality` (17),
  `test_reorg_window` (96), `test_newborn_sync` (38).
- Recent fixes (audit 2026-12-19; regressions in `attack_suite`): `netpolicy`
  unwraps IPv4-mapped/6to4/Teredo addresses; huge JSON integers and non-object
  tx `inputs`/`outputs` produce coded verdicts (not `OverflowError`/
  `AttributeError`/HTTP 500); `state_path` must be
  `blobs/<state_sha256>.wfn`; cluster `eps_scf` references match v30.2 (`1e-5`).
  Second round: worker outgoing requests resolve addresses (`fetch_allowed`),
  NAT64/IPv4-compatible embeds are blocked, NaN/Infinity JSON is rejected at
  parse, huge/Infinity header/geometry/DFT values are coded problems,
  `result_shape_problems` validates worker claims before CP2K, and pool worker
  history survives losing `workers_history.json` via
  `results/workers_bindings.json`. Third round: worker redirects are disabled,
  `TemplateService.issue()` draws outside the lock, `/chain/height` garbage is
  a verdict, `invalid_outputs` handles non-dict input, and connections pin the
  validated DNS address (no rebinding). Fourth round: task_cfg and peer
  recompute use the consensus/header multiplicity, ReplayGuard keeps unknown
  keys in a bounded share and does not evict other senders, and pump()
  re-checks queued items by their stored fingerprint (no geometry redraw under
  the lock). Fifth round: ReplayGuard protects known senders from arbitrary-key
  floods, verdict functions treat non-list containers as coded problems,
  verify_snapshot validates leaf types, and the pinned session ignores or
  refuses proxies (`attack_suite` A-11..A-15). Live fixes after round 5:
  `a572301` pins saved-branch state blobs through GC/restart; `aa4ccff`/`55ad850`
  drop stale fork candidates on restart and take the long-branch ancestor from
  headers; `6a7ea8e` shows the task master address on the worker card;
  `a844010` logs progress of the final 3/6-step check; `0ff3a2c` adds
  `make update` / `scripts/update_remote.sh`.
- **v31: HOMO-LUMO gap fixed (verify).** The old instability came from the
  random `ot_eigensolver` for virtual orbitals and the minimum of per-spin gap
  lines. In v31 OT computes energy/forces/density, and a separate ENERGY-only
  diagonalization pass (`DIAGONALIZATION`, `ADDED_MOS = 8`, `MAX_SCF = 1`,
  `WRITE_CUBE F`, `NLUMO 1`) supplies the spectrum and the global gap
  `min(LUMO_a, LUMO_b) - max(HOMO_a, HOMO_b)`; `gap_alpha_ev`/`gap_beta_ev` are
  stored; `PEER_TOL_PROP` compares the deterministic fields. SMEAR profiles
  (fractional occupations) store no integer-occupation gap.
- **Double spend through a huge unverified prefix (owner finding 2026-12-19)
  is fixed by local master policy (no consensus change).** Only CP2K-verified
  work above the common ancestor is compared, from the tip downward until a
  strict win; no absolute window and no separate newborn/stale reset
  (long/newborn/stale/adult follow one work gate); cheap claimed-work gate;
  full structural precheck of a long branch without state blobs + byte binding;
  old branch in `rollback.json`. A missing state blob is a peer quarantine; in
  `lazy_verify` failures are counted per branch (tip `block_id`) and after
  `MAX_TRANSIENT_TRIES` the branch is rolled back/restored. Wallet money is
  local policy `dft_finality` (`wallet.json`: block/warn/off) over
  `dft_status.json`: a UTXO is final only with a contiguously verified ancestry
  on THIS node (`chain/finality.py`, `awaiting_dft`, `max_utxo_height`); the
  consensus UTXO set is unchanged. See `doc/en/AUDIT_PROMPT.md` §2.8 and §5.9;
  regressions `test_work_gated_branch` (37), `test_local_finality` (17).
- Worker acceptance history is persisted in `results/workers_history.json`,
  fed by template blocks and rebuilt from chain headers if the file is missing.
- Results with the CP2K WAVELET boundary warning (`Density non-zero on the
  edges of the unit cell`, exit code 0) are rejected in worker/master/peer
  paths.
- The worker card shows the master address the current task was taken from
  (Task = `shortUrl(master)`), and the final local 3/6-step check logs
  start/finish/heartbeat progress. One-command node update: `make update` →
  `scripts/update_remote.sh` (SSH key in a 0600 temp file, tag signature checked
  before roles stop, roles restored from the saved `/proc/<pid>/cmdline`).
- Baseline checks (snapshot; re-run and record the real numbers):
  `check_project` with CP2K - PASS=108 (v32 profile); `--no-cp2k` - PASS=101, FAIL=0 (re-run; v32.0.10 added the password-auth node test);
  `test_zero_trust` 551 checks; `attack_suite` 89; `test_secure` 24;
  `test_reorg_window` 96; `test_scf_ladder` 92; `test_v301_service` 59;
  `test_branch_rollback` 43; `test_newborn_sync` 38;
  `test_work_gated_branch` 37; `test_local_finality` 17; `test_push_sync` 20;
  `test_v301_templates` 71; `test_v301_protocol` 53; `test_v301_block` 31;
  `test_v301_audit` 12; `test_audit_fixes` 12; `test_lazy_parallel` 22;
  `test_snapshot_sync` 25; `test_v301_client` 42; `test_v301_runner` 19;
  `test_v301_compute` 21; `test_worker_status` 16; `test_v31_gap` 30;
  `test_metrics` 27;
  `test_geometry_v8` 48; `test_geometry_v8_chemistry` 61;
  `test_geometry_v8_dispatch` 38; `test_geometry_v9` 34; `test_profile_v3` 49;
  `test_update_settings` 19; `test_genesis` 22;
  `test_docs` 100%; `ruff check src test` and the mypy/type ratchet in
  `test/test_types.py` are checked only where the tools are installed: the
  runtime image may lack them (`test_types` -> `SKIP`, not a PASS).
- Command line for your runs:
  `wsl bash -lc "docker exec cp2k-mace-cpu-312 bash -lc 'cd /workspace && ...'"`.
  Use the default **Cu** system in `src/config.json`: the offline suite builds
  Cu fixtures.

## 2. What "production" means here

A network of independent masters and workers building one chain and computing
physics; the master pays the worker, each side re-checks the work with its own
CP2K. In production all of this must hold at once:

1. **Money and consensus are safe** - no stolen payout, no forged block, no
   bypassed DFT check, no cheap request that takes the network down.
2. **Data survives** - chain, UTXO indexes, wallets, template queues, worker
   history and state files survive a crash, a restart, a reorg and disk
   corruption.
3. **Operations are real** - clear start/stop/rotate/upgrade, logs, metrics,
   alerts, backups, restore, disk limits.
4. **Compatibility is managed** - header/hash changes are protocol changes, a
   chain with another genesis is not continued, updates apply only signed tags.
5. **The operator knows what is running** - panel state, process adoption,
   health of the master and workers, no hidden secrets in files or logs.

## 3. Rules of engagement

- Do not modify the repository or the live chain; temporary scripts live in
  `/tmp` inside the test container.
- No destructive attacks on the live master without the owner's permission;
  quota/traffic tests run against a local fixture master.
- Every claim is proved by code or a run; a test that cannot fail is not proof.
- Record the exact command and output for every finding.

## 4. Invariants that must hold (not findings; violations are)

1. Worker reward is at least one plain `p2pkh` output of exactly `REWARD_VALUE`
   to the template's `worker_address`; at most one other output carries the
   remainder plus fees to the assembler (if worker_address is also the
   assembler, the block carries two outputs to it: reward + remainder).
2. The master takes E/forces/gap/mag/observables only from its own CP2K run from
   the submitted state; the SCF converges within 3 steps (OT) or 6 (SMEAR) with
   the exact header profile, and the WAVELET boundary warning is absent.
3. Geometry and species are the template draw for the block's `geom_version`
   (7/8/9); `template_hash` binds system, composition, dim, n_atoms, nonce,
   base, payout, geom_version and the full `cp2k_params`; `base` is within 10
   blocks.
4. Novelty and size quotas are checked on the chain prefix, queue and offers in
   flight before CP2K; duplicates never pay.
5. One work unit is paid once; state/blob is written exactly as verified.
6. UTXO is integer, `forkid` binds every transaction to the chain, coinbase
   maturity is 30 blocks, `utxo_root` matches the set after every block.
7. Fork choice uses only CP2K-verified work above the common ancestor,
   checked from the tip downward until a strict win, with no absolute window
   and no separate newborn/stale reset; a long branch passes a full structural
   precheck without state blobs + byte binding, rollback only after a work win;
   only checked heights are marked verified and lazy verification continues;
   `rollback.json` restores on a proven lie; a missing blob is a peer quarantine
   counted per branch; the wallet neither credits nor spends coins above the
   locally verified prefix under `dft_finality=block` (see §1).
8. Admin API is loopback or token-authenticated; transport off loopback is
   encrypted; `/submit-state` is ticket/loopback only; node transport keys are
   separate from wallet keys and not derived from wallet seeds.
9. No unbounded memory/disk/CPU on request: body, block, blob, state, archive,
   reorg, fork search, CP2K deadline and queue caches are bounded.
10. Upgrades apply only a signed tag; verification happens before roles stop; a
    failed update leaves the node running; local `src/config.json`/
    `src/worker.json` settings survive an update without losing owner or
    canonical formatting. `make update` / `scripts/update_remote.sh` leaves no
    key on disk (0600 + trap), quotes `CONTAINER`/`UPDATE_TAG`, restores roles
    only after a successful `panel_update.sh`, returns non-zero if any server
    fails and never prints secrets.

## 5. Audit areas and checklist

### 5.1 Consensus and money

- Template hash/payout/base/geom_version/cp2k_params binding, base window,
  novelty fingerprint and size quota `min(80, round(10*s^1.5))`, floor/queue/
  reservation accounting, deterministic multiplicity rule.
- Coinbase: exact `p2pkh` worker reward, one coinbase, emission cap, fees,
  maturity; `or`/`timelock` cannot hide or freeze the reward.
- Transactions: hybrid Ed25519+ML-DSA-65, integer values, double spend, txid
  commitment, forkid, policies (`m_of_n`, `timelock`, `hashlock`, one `or` per
  path), HTLC claim/refund race; garbage shapes (non-object `inputs`/`outputs`
  -> `TX_SHAPE`, non-string `txid`, non-dict tx, huge JSON integers) must give a
  coded problem, not `OverflowError`/`AttributeError`/HTTP 500.
- Fork choice/reorg: only CP2K-verified work above the common ancestor; tip-down
  verification; no absolute window and no separate newborn/stale reset (long,
  newborn and adult follow one work gate); the cheap claimed-work gate refuses a
  lighter branch with no CP2K; `verified_seqs` marks only checked heights and
  lazy verification continues to full coverage; the old branch is saved before a
  switch (`rollback.json`) and restored on a proven lie; a long branch passes a
  full structural precheck without state blobs + byte binding before
  CP2K/rollback; a missing blob is a peer quarantine counted per branch; index
  rebuild after rollback.
- Quotas/history: template blocks feed `workers_history.json`; missing file
  backfilled from chain headers (`worker_address`); new-key pool cannot be reset
  by losing the file or recreating a worker; address-keyed trust only for a
  wallet-proven payout, a pool claim keyed by node identity; live offers:
  trusted 4/worker, untrusted 1/worker + 2/address + 4/IP + 16 node total
  (oldest evicted); quota refund on transient refusal.
- UTXO commitment: trie roots, proofs, snapshots, `--trust`, forged/foreign root.

### 5.2 DFT acceptance (the trust core)

- Recent trust changes (`v32.0.32–v32.0.54`): light structural acceptance and
  lazy CP2K verdict/quota; verified-work cache after reorg; checkpoints
  (`verify_prefix`, `source=checkpoint`, `BLOCK_CHECKPOINT`); trusted masters
  claim exact `block_id` (genesis always a claim; checkpoint/trusted never
  re-claimed; claim refresh via `/chain/block-meta`); difficulty schedule
  floor/measurement/catch-up markers; 2D/3D quota split and min-size floor;
  MACE/QCD final DFT and panel changes. Re-verify on live code, not by constant
  names.
- Profile validation (`profile_valid`): fixed Hamiltonian, ranges/types, OT
  keys, SMEAR key completeness/stale keys, temperature cap 300 K, `added_mos`;
  huge JSON integers in integer fields return bounds problems, not
  `OverflowError`/HTTP 500.
- State upload size/quota before first byte; state hash pinned to the verified
  file; no inline base64 bypass; `max_state_bytes(n)`.
- CP2K verdict: SCF 3 steps (OT) / 6 (SMEAR), restart read (no ATOMIC GUESS
  fallback), nao/columns/nspin, open-shell occupied columns, SMEAR columns
  `n_occ + added_mos`, canonical WFN consistency; SMEAR preparation WFN never
  accepted as final.
- WAVELET boundary warning rejection in worker, master and peer paths (CP2K
  exit code 0 is not success); cell rule `box_padding >= 5`, `min_cell_size >= 12`.
- Tinted E/forces/observables, NaN/Inf, foreign species/geometry, `n_atoms` cap,
  isolated-atom map only in the first computed block; SMEAR energy includes
  -T*S and reports the profile temperature.
- Verification slots: a slow CP2K must not block `/get-template`, offers, queue
  commits or the event loop; busy/unreachable/timeout must not lose paid work.
- Worker SCF ladder: phase deadlines, `max_scf` continuation, flat-tail vs
  divergence, SMEAR prep never submitted, final consensus profile applied,
  stats JSONL bounded.
- v32 profile and ladder: `profile_valid` rejects cutoff < 600 and box_padding
  < 5; a stale local `cp2k_profile` (400/4) is replaced by the release profile
  during settings merge; `geometry_v8` never emits near-equilateral homonuclear
  trimers (sides differ by >= 3 %); `patient_until` must stop a patient rung at
  its share of the deadline (0.65 for `ot_diis_full`, 0.95 for
  `smear_finalize`) so the smear/CG rungs get time; `smear_finalize` uses
  FULL_ALL and the final `consensus_polish` uses the consensus profile without
  overrides; the local 3-step precheck stays consensus.
- Reproducibility: the same block/profile/state yields the same E/forces/
  observables within tolerances; the v31 deterministic gap pass
  (`DIAGONALIZATION` from the converged WFN) gives the same global and spin
  gap on different nodes/threads; the OT path never uses the random
  `ot_eigensolver` for virtual orbitals.
- Restart/crash: accepted queue survives a master restart (verdict preserved or
  re-verified); corrupted queue file is preserved, not silently emptied.
- Worker outbox: transient refusals keep work and try the next master; per-master
  state upload cached; missing local state reported; final invalid result dropped.
- Local worker: every result, local (loopback) included, is verified with
  CP2K by the master - there is no trusted-local verdict. `X-Local-Token`
  (0600 `<results>/node/local_worker.token`; fail closed, proxy headers
  rejected) only identifies this computer's own worker for queue priority and
  the local verification hold; after a local block the local worker is held
  busy until one verification attempt (<=600 s). CP2K 2026.2: smearing rungs skipped (`Wrong
  ncol value`), `ADDED_MOS=-1`, 0-byte WFN/`.bak-1` fallback; `max_scf` not a
  stopping rule, last 10% past deadline up to 1.5x with hang guard, Reset task
  via `<pid>.reset` + `started_at`, rung cancel on 5 conv rises.

### 5.3 Network, transport, isolation

- TOFU, signed `/secure/hello`, X25519+HKDF-SHA256+AES-256-GCM envelope AAD/replay,
  node key separate from wallet keys; fail-closed without cryptography off
  loopback; explicit re-pin paths (master-cli, worker trust, panel) verify the
  new key before replacing the pin.
- Peer URLs/SSRF/`netpolicy` (URL string and resolved address; IPv4-mapped/
  6to4/Teredo addresses unwrapped), own-address refusal, signed hello,
  sync/push/reorg budgets, lazy verifier rollback, watermark/priority of verified
  work.
- Sealed panel/exchange channel (`443b110`): response header map `h` and
  `SecureResponse.headers`; `X-CP2K-Verified`/`cp2k_verified` only inside
  AES-GCM; blocks, headers and the mempool (`/chain/header`, `/chain/block*`,
  `/tx/mempool`, `/tx/by-id`) are public plaintext reads (wallets sync and see
  pending transactions without encryption); `require_secure_reads` (default
  false) is opt-in hardening closing the mempool routes off loopback with 426; `secure_clients` X25519 keys: whitelist
  (read-only GET only), known replay-guard sender, per-key byte/route budgets
  (not shared NAT IP buckets), `401/426` not enveloped, binary zip in base64
  within `RESPONSE_MAX_BYTES`; node keys `/admin/node-keys`/`master-cli
  node-keys` and TOFU re-pin. Attempt whitelist/method/encoding bypass, IP
  budget sharing, response/body size bypass, plaintext flag leak, node/wallet
  key confusion.
- Registration: one-time nonce, per-IP window, session credential, heartbeat,
  silent-worker eviction, multiple workers per wallet by node key.
- `/get-template`, `/submit-template-result`, `/submit-state`, `/heartbeat`
  auth/session/ticket; `/tx/*` body/rate/signature limits; pull amplification.
- Admin: loopback/token, proxy headers ignored, `?token=` forbidden; panel
  session/CSRF/XSS, static scope, `PANEL_BIND`/TLS, signed-only updates, local
  settings merge across update.
- `scripts/update_remote.sh` (`make update`): SSH key in a 0600 temp file with
  trap cleanup, `BatchMode=yes`/`ConnectTimeout=15`/
  `StrictHostKeyChecking=accept-new`, `CONTAINER`/`UPDATE_TAG` quoted with
  `printf %q`, signature before roles stop, roles restored only after a
  successful `panel_update.sh`, non-zero exit if any server fails, no secrets/
  key in logs.

### 5.4 Data and integrity

- Atomic writes and durability (`fsync`), block zip guards, zip bombs, blob GC
  and missing blob demotion, index parity/rebuild, corrupted `index.db`.
- Snapshot installation only on verified head or `--trust`; proof and cache
  bounds; template prefix cache bounded per chain.
- Template queue persistence, state incoming trim vs fresh uploads, worker
  history file permissions/backfill, backup/restore drill: copy chain + blobs +
  wallets + queue + status + config to a clean dir and verify the chain;
  restore a wallet and spend.
- Reorg rollback removes orphan transactions from frames and returns valid txs to
  the mempool; no unverified frame remains in the dataset.
- Unreachable-address cleanup (`abb028e`): master persisted `down_since`
  (`results/peer_downtime.json`) and ~48 h backoff ladder; cleanup of
  `peers.json`, `peers_candidates.json`, `master_trust.json`,
  `worker_trust.json`, `config.local.json` (`peers`/`trusted_masters`),
  `panel_masters.json`, `panel_processes.json`; panel TTL, `/api/network`
  stale filtering/gossip/orphan pins, `/api/overview` filtering, loopback
  protection. Check re-add races, deletion vs live peer, config/panel
  divergence and pin removal.
- Runtime settings: `results/config.local.json`/`worker.local.json`
  (`core/local_config.py`), tracked `src/config.json`/`worker.json` unwritten;
  merge/update/migrate (`merge_local_settings.py`, `migrate_local_overlay.py`);
  permissions/symlinks/secrets/update conflicts; local profile still passes
  `profile_valid`. `Blobs` track chain/backup owners (`fd4ecfc`); `/chain/*`
  serve foreign elements from disk by `element`/`X-Chain-Element` (`53166b1`) -
  path traversal/symlink/DoS.

### 5.5 Keys, wallet, panel

- Argon2id + ChaCha20-Poly1305, AAD address binding, wrong password, tampered
  seed/file, password change, wallet backup/restore, rename/delete; no secrets in
  git/logs/process args.
- Reward-address mode needs no wallet; wallet keys are never transport keys.
- Panel password policy (8 chars; wallet password 12 chars), session cookie,
  CSRF, login rate limit,
  static files and report page path confinement; update script runs as repo
  owner, verifies tag before stopping roles, merges local settings, restarts
  detached; `make update`/`scripts/update_remote.sh` invokes the same
  `panel_update.sh` on the node — check for signature bypasses and key leaks.
  Runtime settings overlay (`results/*.local.json`) and migration of old dirty
  nodes; 0600 local worker token and `results/node/` permissions; panel
  Stop/one-MACE/Reset task (`<pid>.reset` with `started_at`), live SCF
  projection, update error.

### 5.6 Operations

- Start/stop/rotation/upgrade/rollback runbook; one master per node; container
  restart policy, log rotation, disk limits; health/metrics/alerts (chain stalled,
  master behind peers, queue depth, free disk, block age); `/health` and
  `/metrics` loopback-only.
- Live chain audit: all headers/UTXO verify, dft status consistency, blobs in use,
  peers, no duplicate structures, panel sees adopted processes; old genesis chain
  archived safely (not deleted) before a fresh chain starts; protocol version of
  all nodes matches (`v32`).
- Updates and observability: `make update` (SSH) checked on `--dry-run`/a
  signature failure/an unreachable server; roles do not stay stopped after a
  failure; the worker card shows the task master address (Task), final-check
  logs are bounded and contain no secrets.
- Metrics (v32.0.8): the `metrics.jsonl` writer never fails a request or a
  block, lines are not interleaved in the thread pool, file growth is bounded or
  rotated, no keys/secrets/sensitive paths appear in metrics; `scripts/paper_metrics.py`
  tolerates malformed rows and paths and does not follow external symlinks.
- MACE pipeline (`mace_pipeline/`: composition-generic selection/validate/
  search/final DFT, checkpoints) and panel: command/path/name injection, XSS in
  the HTML report, arbitrary write, secrets, process boundaries; live SCF
  projection.

### 5.7 Process, dependencies, documentation

- CI on the production CP2K image (pinned digest), cross-build acceptance check,
  `pip-audit` over hashed locks, mypy ratchet scope, docs vs code (FORMAT,
  WHITEPAPER, ARCHITECTURE, CONSENSUS, README/RU, QUICKSTART, PUBLISHING,
  AUDIT_PROMPT) and claimed numbers; `scripts/update_remote.sh` is documented
  in PUBLISHING and enforces the same update invariants.
- Panel surface (`v32.0.32–v32.0.54`): `MASTER_VISIBLE` settings whitelist
  (Language/Peers/internal fields hidden; check `/api/config` bypass),
  `/api/update/check?force=1` on page load + in-flight dedupe, Master CP2K
  console, local block explorer, worker element filter, Node keys card
  (x25519/ed25519 fingerprints), MACE final-DFT/QCD report escaping and
  secrets. Panel update trust anchor: allowlist is mounted read-only from the host
  (explicit `ALLOWED_SIGNERS_FILE`, `~/.config/cp2k/allowed_signers`, else repo
  `allowed_signers`); analyze force-push/old-tag attacks.

## 6. What is already checked and holds (regression anchors only)

Template payout binding, master CP2K rerun with exact profile (3 OT / 6 SMEAR),
hybrid signatures, UTXO commitment and snapshots, template draw/novelty/quotas,
WAVELET boundary rejection, worker SCF ladder and SMEAR preparation, early-switch
reorg with lazy continuation and rollback, worker history backfill, signed
updates with local settings merge, encrypted transport, wallet encryption, MACE
derivation from verified blocks, worker observability (task master address,
verification progress) and the one-command `make update` are regression
anchors. Verify a claim once with concrete evidence; if it holds, move on. Do
not turn this list into the whole audit and do not reopen it without a
concrete counterexample - but absence of a counterexample here is not proof
that the rest of the system is safe. New code and never-audited surfaces (see
§0 breadth-first mandate and the coverage matrix) have priority.

### 6.1 Practical finality and double spend

- Verify the work gate: verified-only work above the common ancestor, tip-down
  verification, no absolute window/newborn-stale exceptions, cheap refusal of a
  lighter branch, full structural precheck and byte binding before CP2K/rollback
  (`sync.py::_reorg_from_peer_impl`, `_verify_tail_before_reset`,
  `_reset_to_ancestor`).
- Missing state blob is a peer fault/quarantine: check the branch reorg and
  `lazy_verify.py` (count per tip `block_id`, `MAX_TRANSIENT_TRIES`, rollback or
  restore); no endless per-seq transient.
- Local money finality (`chain/finality.py`, `wallet.json` `dft_finality`,
  `available_utxos(max_utxo_height=...)`, `web.collect/send`, `views`): coins
  above the locally verified prefix are neither credited nor spent under
  `block`; `status_file=False` leaves only genesis final; the consensus UTXO
  rules are unchanged and other masters decide for themselves.
- Quantify time-to-finality and attack cost for the chosen policy; push/initial
  sync bypass; a proven lie restores the old branch.

## 7. Severity and the release criterion

- **Blocker** - money theft/free emission, practical double spend through an
  unverified prefix/lazy-verification window, bypass of DFT verification,
  remote code execution, chain forgery, irreversible data loss.
- **High** - a realistic network-wide denial of service, secret/key compromise,
  silent loss of paid work or wrong recovery path.
- **Medium** - data/operational gaps with a workaround; **Low** - hygiene;
  **Info** - docs/tests/process.

Release is **Go** only when there are no Blocker/High findings, every Medium has
an owner and a plan, and the baseline checks are green on the release commit.

## 8. Evidence requirements

- file:line and an executable repro for every Blocker/High.
- For availability: the exact request/load and observed resource/time.
- For data: the directory state before/after and the command that restores it.
- For docs: quote the sentence and the code that contradicts it.

## 9. Report format (Russian)

```
ID | Severity | Area | Where | Scenario | Fact | Expected | Repro | Fix
```

The first line of the report is the direct answer to the main question: is
the project ready for production (`Go` / `Go with caveats` / `No-Go`).
Required sections: verdict (Go/No-Go); coverage matrix (checklist area × attack
class: tested/finding/not tested + reason); **A. New findings** (not present in
previous reports); **B. Regressions and verification of known fixes**;
**C. Hypotheses tested with no finding** (commands and results, including the
at least 8 fresh hypotheses across 5 subsystems); **D. Not checked** and why;
summary table; release checklist; three first fixes. State explicitly which new
files/subsystems (including the v32.0.8 metrics code) were inspected.

## 10. Acceptance checklist (Go / No-Go)

- [ ] The report contains a completed coverage matrix and at least 8 fresh
      candidate hypotheses across >= 5 subsystems (>= 3 outside previous
      reports) with commands and outcomes; new code since the previous audited
      tag (including v32.0.8 metrics and v32.0.6 `run.sh`) was inspected.
- [ ] New findings are separated from regressions of earlier fixes.
- [ ] No Blocker/High open, including a practical double spend through an
      unverified prefix / lazy-verification window.
- [ ] `check_project` (CP2K) green on the release commit; `attack_suite` green;
      `test_reorg_window` and `test_scf_ladder` green.
- [ ] Backup/restore drill passed on a copy; wallet restore and spend passed.
- [ ] Live node starts from a clean chain, panel sees master/worker, a template
      result reaches a block and pays the worker address; SCF verification
      (3 OT / 6 SMEAR) and boundary rejection behave as documented.
- [ ] Signed release tag published; the panel update path and `make update` /
      `scripts/update_remote.sh` (signature, settings merge, roles restart and
      restoration, failures not masked) verified.
- [ ] The v32 profile is verified: floor 600 Ry / 5 A (400/4 rejected), fresh
      v32 genesis, scalene geometry_v8 trimers, 5400 s ladder/deadline with
      patient_until and smear_finalize FULL_ALL.
- [ ] The deterministic gap pass (v31, kept in v32) is verified: global formula,
      repeatability, no random `ot_eigensolver`, SMEAR stores no invented gap.
- [ ] Metrics/health/alerts and runbook exist; disk/log limits set.
- [ ] Known accepted risks recorded in docs.

## 11. Tone and boundaries

Be direct and evidence-driven. Do not report style preferences as risks. Do not
attack third-party hosts. Do not include secrets or private keys in the report.
If something could not be checked, say so explicitly rather than guessing. Do
not pad the report with a deeper retelling of earlier audits: a short,
evidence-backed sweep of a new attack surface is worth more than pages about an
already-fixed parameter.
