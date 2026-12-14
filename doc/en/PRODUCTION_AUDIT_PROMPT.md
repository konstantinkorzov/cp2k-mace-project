# Independent production-readiness audit brief (v30.1, 2026-12-14)

This file is a ready prompt. Hand it to an auditor (human or agent) as is.

## 0. Role

You are an independent auditor hired before the network goes into production.
Your job is not "find as many bugs as possible" but to give the owner a
defensible answer: **can this ship, what blocks it, and what must be done**.
Vulnerabilities are part of the answer, not the whole of it: operations, data,
upgrades, observability and process count too.

The audit is read-only with respect to the repository and the live chain. The
report is in Russian (the owner's language). Every finding must carry evidence:
file:line plus a reproducing command or script.

## 1. Project state on this date (verify it yourself; numbers drift)

- Repository: `/home/papa/cp2k-mace-project-zerotrust` (git), branch `v30.1`,
  `HEAD 8980925` when this brief was written, **60+ commits not pushed**
  (base `origin/main = 0527be9`); verify the numbers yourself.
  The tree should be clean; if it is not, say in the report what you audited.
- Test container: `cp2k-mace-cpu-312`, project at `/workspace` (bind mount of
  the same directory), Python 3.12.16, CP2K 2024.3.
- Live container: `cp2k-mace-cpu`, CP2K 2026.2, master on port 8000, panel
  8443. Live chain on 2026-12-14: 18 blocks (`results/Cu/blocks`), the template
  path is on (`enable_templates: true`), `dim_policy: auto`,
  `auto_snapshot: true`.
- What is done: v30.1 (a worker's result survives a new block), the live
  two-node stand (delivery to another master, duplicate refusal, reorg across a
  fork), the 2026-12-14 external audit almost fully closed (S2-1..S4-15),
  S4-11 (2D/3D policy) and 9.2 (snapshot at a verified block).
  Challenge/slashing is design only and **out of the plan**.
- Baseline checks: `check_project` with CP2K - PASS=80, FAIL=0 (~700 s);
  `--no-cp2k` - 73 PASS and one known `test_pidstate.js` flake under load (it
  passes in isolation); `ruff check src test` - clean; `mypy src` - 64 errors
  (ratchet: do not grow).
- Command line for your runs:
  `wsl bash -lc "docker exec cp2k-mace-cpu-312 bash -lc 'cd /workspace && ...'"`.

## 2. What "production" means here

A network of independent masters and workers building one chain and computing
physics; the master pays the worker, each side re-checks the work with its own
CP2K. In production all of this must hold at once:

1. **Money and consensus are safe** - no stolen payout, no forged block, no
   bypassed DFT check, no cheap request that takes the network down.
2. **Data survives** - chain, UTXO indexes, wallets, queues and state files
   survive a crash, a restart, a reorg and disk corruption.
3. **Operations are real** - clear start/stop/rotate/upgrade, logs, metrics,
   alerts, backups, restore, disk limits.
4. **Compatibility is managed** - protocol and data format versions,
   migrations, mixed-version nodes, no downgrade into an incompatible state.
5. **The process is sound** - CI on the exact commit, pinned dependencies, no
   secrets in the repo, docs match the code, licenses are in order.

## 3. Rules of engagement

- Do not change the repository. Your scripts and copies live only in the
  container (`/tmp`).
- The live chain (`results/`) is read-only. Do not start a second master, do
  not `reset`, do not delete blocks, do not touch the live `src/config.json`.
- Do not switch `BLOCK_VERSION` or change consensus constants, even "for a
  minute": use temp directories inside `/tmp` for experiments.
- Do not push anything. The branch is not pushed; `git push` is forbidden.
- If a check needs CP2K, use `cp2k-mace-cpu-312` only.
- Do not reopen findings closed by earlier audits without a new reason: see
  "What is already checked and holds".

## 4. Invariants that must hold (these are not findings)

Verify that they really hold; breaking one is a finding.

1. The payout address comes from the template hash; any field edit changes the
   hash and `block_id`.
2. The master does not trust the worker: a block is written only with a
   `dft.json` the master computed itself from `state_sha256`; tolerances and
   `E_iso` are the existing ones.
3. `worker_id` comes from the session; the request body cannot name another.
4. The template base window is 10 blocks; it must not be widened (the reorg
   reuse bound).
5. `dim` is part of the template and its hash; the node's `dim_policy`
   (auto/3d/2d) is not consensus, peers accept 2 and 3 in one chain.
6. A snapshot is applied automatically only at a block this node already
   verified with its own CP2K and only when leaves and root match the header.
7. Coinbase: the worker gets REWARD in at least one output, the rest is one
   output, emission is capped. A double payment to one address is legal (worker
   and assembler may be one address) - the owner's decision, not a finding.
8. `DEADLINE_SEC = 2700` and "accept the losses" are the owner's decisions.
9. One master per node (the panel and the API refuse a second one).
10. Logs are events through the shared sink, reason codes instead of text
    comparison.

## 5. Audit areas and checklists

### 5.1. Consensus and money
- The full template path: issue -> accept -> queue -> assemble -> `verify_block`
  -> `verify_chain`. Hunt for rule bypasses: substituted `base`,
  `worker_address`, `n`, `dim`, `nonce`; double payout; emission over the cap;
  spending before maturity.
- Quotas and novelty: global by `n`, the master's counts equal the peers', a
  duplicate cannot be pushed through two masters/branches.
- Format: `header_commit`, `block_id`, canonical ordering, `STATE`/`dft`
  hashes, parser robustness against garbage and huge numbers.
- Transactions: signatures (Ed25519 + ML-DSA), policy, HTLC/timelock, fees,
  sizes, per-block/per-tx limits.

### 5.2. DFT acceptance (the trust core)
- Can a worker make the master accept foreign/stale physics, substitute the
  state, reuse a `.wfn`, bypass the deadline or the force tolerance?
- What happens on SCF divergence, a missing `.wfn`, a broken state blob, a
  state re-upload, a CP2K version change between nodes.
- Can the master issue work that can never become a block (quota/novelty
  checked before issuing).
- Match the documented tolerances with the code; confirm "the master never
  relaxes" is actually true.

### 5.3. Network, transport, isolation
- Worker and master authentication, hello signing, node key not derived from
  the wallet seed.
- SSRF/redirect/forbidden addresses in peering, state and blob download; admin
  paths unreachable from peers; request/byte limits on every heavy route.
- Storm resistance: registration, signatures, `chain_read`, `/utxo/*`, state
  upload; what burns CPU before a signature is checked.
- Reorg: a branch without CP2K must not win; depth and frequency are bounded;
  a peer cannot excuse a lie with "busy".

### 5.4. Data and integrity
- Atomic writes: wallet, `dft_status`, template queue, config, index; what
  happens if the process dies mid-write.
- Index: recovery after deletion/corruption (SQLite), UTXO set compared with
  the files, snapshots and their installation, no silent loss of outputs.
- Blobs and `.wfn`: GC, `mark_used`, "no state file" at startup, the lazy
  verifier; what breaks if a blob of an accepted block is deleted.
- Backup/restore: what is enough to copy (chain + `wallets/` +
  `results/templates/queue.json`?), how to restore on a clean machine. Test it
  practically on a copy of the directory.

### 5.5. Keys, wallet, panel
- Key and wallet files: permissions, atomicity, password (Argon2id), what
  reaches the logs, backup, rotation, a lost password.
- Panel: authentication, default password, cookie/CSRF, root privileges,
  process spawning, log exposure, network exposure, what is visible signed out.
- Secrets in the repository and its history (keys, passwords, `results/`,
  `.env`), `.gitignore`/`.dockerignore`, what lands in the image.

### 5.6. Operations
- Start/stop/rotate the master and worker, one master per node, panel behaviour
  with foreign processes.
- Logs: levels, NDJSON, events with codes, rotation, disk growth, what must
  never be logged (secrets, too many addresses).
- Metrics/alerts: what exists (panel, `/api/*`), what on-call is missing; how
  to notice "the network is stalled", "workers get no tasks", "the master is
  behind", "the disk is filling".
- Upgrades: how a release is made, format compatibility
  (`BLOCK_VERSION`/`TX_VERSION`/`GEOM_VERSION`), migrations, rollback, what to
  do with the chain on an incompatible bump; the instruction must match the
  code.
- Resources: index and cache memory, state sizes (up to 0.6 GB per state), CP2K
  concurrency, behaviour at 10k+ blocks and `n=2000`.

### 5.7. Process, dependencies, documentation
- CI (`.github/workflows/ci.yml`): what it actually checks, does it cover the
  branch (it is unpushed, so CI never ran on it - say so), `pip-audit`, hash
  locks, pinned CP2K/base image.
- Tests: flaky ones (`test_pidstate.js` under load), coverage gaps (golden
  vectors for template/geometry, "restart -> assembly", "CP2K under the lock",
  "4031 from the first master, the second accepts" - check whether closed).
- Documentation vs code: README/README_RU, QUICKSTART, FORMAT, WHITEPAPER,
  V30_1_CONSENSUS, AGENTS.md; claimed numbers (PASS, mypy, sizes, limits) must
  match reality.
- Licenses and third parties (CP2K, MACE, Python packages), notices,
  commercial-use restrictions.

## 6. What is already checked and holds (do not reopen without a reason)

- Signatures, UTXO, maturity, policy - closed by earlier audits (2026-12-03,
  12-04, 12-08, 12-14); `check_project` + `attack_suite` green.
- Template path: payout from the hash, `worker_id` from the session, the master
  recomputes with CP2K, window 10, peer-side novelty, duplicate refusal,
  delivery to another master without recomputation, reorg across a fork.
- 2D policy: `dim` inside the template and its hash, `dim2_fits_cell`
  fallback, peers accept 2 and 3 (`test_v301_dim`).
- Auto snapshot: only at a locally verified block, leaves/root checked against
  the header, otherwise replay (`test_snapshot_sync`).
- Known and accepted limits: one master per node; `DEADLINE_SEC` 2700; the
  quota refusal was never seen live; the panel sees only its own processes;
  `mypy` 64 is the baseline.

If a finding overlaps this list, show what changed.

## 7. Severity and the release criterion

- **Blocker** - loss/theft of money, consensus forgery, loss of the chain/keys,
  remote code execution, secret leak. Release forbidden.
- **High** - invariant bypass, node crash from a cheap action, silent loss of
  paid work, inability to recover after a failure.
- **Medium** - bounded DoS, degradation, wrong limits, gaps in observability or
  operations.
- **Low** - cosmetics, documentation, minor mismatches.
- **Info** - remarks and ideas.

Shipping is possible when: no Blocker, every High fixed or accepted in writing
by the owner, a green `check_project` on the exact commit, a restore drill
done, a runbook exists and the rollback path is known.

## 8. Evidence requirements

For every finding: file:line, scenario, the **command or script** that
reproduces the behaviour in `cp2k-mace-cpu-312` (the repository is not
modified), expected and actual. Scripts go into one attachment (e.g.
`audit_prod_repro.py`), run:
`docker cp ... cp2k-mace-cpu-312:/tmp/ && docker exec ... python3 /tmp/...`.

If it cannot be reproduced (needs a stand or time), mark it "theoretical" and
describe what is needed to check it.

## 9. Report format

1. **Verdict**: Go / No-Go and one sentence why.
2. **Summary**: a table "area -> Blocker/High/Medium/Low" and what was checked.
3. **Findings** by severity: id, severity, area, file:line, scenario, repro,
   expected/actual, impact, minimal fix, effort.
4. **What is checked and holds** (a short list with commands).
5. **Missing for production** (metrics, alerts, backups, runbook, CI on the
   commit, release checklist, ...) with priority.
6. **Pre-release plan**: steps, who/what, order.
7. **Residual risks** accepted deliberately.

## 10. Acceptance checklist (Go / No-Go)

- [ ] No Blocker; High fixed or accepted in writing by the owner.
- [ ] `check_project` (with CP2K) and `--no-cp2k` green on the exact commit.
- [ ] CI ran on this commit (the branch is pushed, or a local run with the
      same steps).
- [ ] Dependencies pinned by hash, `pip-audit` clean, no secrets in git.
- [ ] Restore from backup tested practically.
- [ ] A tested runbook: start, stop, rotate, upgrade, rollback.
- [ ] The action on an incompatible version bump is clear (new chain/genesis).
- [ ] Logs and alerts let on-call work without the developer.
- [ ] Accepted limits are documented (one master per node, deadline, loss on
      timeout, quotas).

## 11. Tone and boundaries

Be direct: "this is a blocker", "this is an accepted risk", "I am not sure
here, and this is why". Do not invent findings for count and do not soften
real ones. The audit does not include: changing code, pushing, restarting the
live node, cutting a release.
