# Threat model

> [README](../../README.md) · [Whitepaper](WHITEPAPER.md) · [Consensus](CONSENSUS.md) ·
> [Audit](AUDIT.md)

This document defines the assets protected by the network, the trust boundaries
between its components, the invariants that enforce security, and the mapping
from attack surfaces to verification tests. It should be consulted before
modifying an acceptance rule, an HTTP route or a resource limit.

## 1. Assets

1. **Emission** — coins paid for work. A forged or repeated result must not be
   rewarded.
2. **Dataset** — MACE records (geometry and the master-computed energy, forces,
   gap and magnetic moment stored in `dft.json`). Poisoned or orphaned records
   reduce training value.
3. **History** — the block chain: blocks, `block_id`, the UTXO set and the
   reorganisation rules.
4. **Worker identity** — a `worker_id` is the right to consume master CPU time
   for DFT calculations.
5. **Node resources** — disk space, memory, CP2K wall-clock time and the
   verification slot.

## 2. Trust boundaries

| Boundary | Counterparty | Assumption |
|---|---|---|
| worker → master (`/get-template`, `/submit-template-result`, `/submit-state`) | untrusted client holding a key | may misreport observables, replay messages, submit malformed data, or repeatedly withdraw and resubmit |
| peer → master (`/chain/*`, `/chain/announce`) | untrusted node | may announce a longer chain, serve corrupted blocks, redirect requests or send excessive-compression archives (zip bombs) |
| operator-trusted master (`trusted_masters`) | a master IP the operator listed locally | its CP2K claim (`X-CP2K-Verified` / push `verified=<block_id>`) skips local CP2K for blocks from that IP; a wrong or compromised trusted master can poison the chain/data without a local check. Empty by default; local policy, never consensus |
| master → peer (outbound synchronisation, gossip) | untrusted address | an address obtained through gossip may point to cloud metadata services, localhost services or the admin API |
| panel/CLI → master (`/admin/*`) | operator, sometimes over a LAN | the token may leak; a proxy in front of loopback is not local |
| master → CP2K (child process) | local subprocess | the input is constructed locally; the state file is external and must be parsed safely |
| filesystem (`blobs/`, `incoming/`, block archives) | data received from the network | sizes, record counts, compression ratios and record structure are attacker-controlled |

## 3. Supply chain (dependencies and image build)

The trustworthiness of the code is bounded by the trust placed in the packages
installed by `pip` into the image and into CI.

1. **Declared dependencies are pinned exactly** — one `==` per line in
   `requirements.txt` (master and offline checks), `requirements-worker.txt`
   (MACE/ASE and all of the above) and `requirements-dev.txt` (ruff, mypy,
   pip-audit). The image and CI install the hashed lock files
   (`requirements.lock`, `requirements-dev.lock`) with `--require-hashes`: a
   wheel whose SHA-256 is not listed is refused, and transitive dependencies
   cannot drift between two builds of the same commit. `test/test_locks.py`
   keeps the locks and the pins consistent. Updates are deliberate: change the
   pin, run `make test` and `make audit-deps`, and if the package can affect
   numerical results (numpy, MACE, torch), record it in `doc/en/CONSENSUS.md`.
2. **torch is pinned in the Dockerfile** (`TORCH_VERSION`) rather than in a
   requirements file: its CUDA wheel is obtained from `download.pytorch.org`,
   and replacing the build changes the arithmetic behind every energy in the
   ledger.
3. **The base image is pinned by digest** (`CP2K_IMAGE`); the digest reaches
   `header.json` through `CP2K_BUILD`, so each record identifies the build that
   produced it.
4. **`pip-audit` gates the declared pins** (`make audit-deps`, a CI step). The
   runtime is Python 3.12: the CP2K base image (Ubuntu 22.04) ships only Python
   3.10, which is past end of life and cannot install the fixed `pillow` and
   `filelock` wheels. A self-contained CPython (via uv, python-build-standalone)
   is therefore installed alongside it, and the runtime lives in a virtual
   environment on `PATH`. The two transitive packages are pinned to releases
   that clear the audit (`pillow==13.0.0`, `filelock==4.2.4`).
   `make audit-deps-env` prints the full picture.
5. Neither of those packages lies on the data path: nothing in `src/` imports
   `PIL` (MACE uses it only for visualisation), and `filelock` is used by
   `torch.hub`, not by the pipeline.

## 4. Invariants

Each invariant has an owner module and a check; a violation constitutes a
finding.

1. **Numerical results originate from the master.** Energy, forces, gap,
   magnetic moment and electronic properties are taken from the master's own
   CP2K run started from the submitted state; the worker's numbers are
   telemetry only. Owner: `master.acceptance`, `master.verification`.
2. **Geometry is issued, not chosen.** The master constructs coordinates from
   the template draw (`template_hash` → seed → geometry/species); the worker
   must return them unchanged (tolerance 1e-6). The generator version and the
   CP2K profile are bound to the template hash and the header (`geom_version`,
   `cp2k_params`). Owner: `protocol.geometry` (dispatching to `geometry_v301` /
   `geometry_v8`), `master.templates`, `chain.verify`.
3. **A block is written before a dataset record, and a blob is considered used
   only by an accepted block.** Otherwise disk space could be exhausted without
   history, or files could be shared publicly. Owner: `master.blocks`,
   `master.blobs`.
4. **One unit of work is paid once.** Deduplication by template hash and by
   structure fingerprint occurs before CP2K. Owner: `master.templates`,
   `master.result_accept_problems`, `protocol.fingerprint`.
5. **Every acceptance attempt is charged** (worker, IP and node windows, and the
   new-key pool); the charge occurs after inexpensive checks but before CP2K.
   Owner: `master.quotas`, `master.state_quota`, `master.policy`.
6. **Money is integer; fees and subsidies are consensus rules.** No
   floating-point value reaches an amount. Owner: `core.money`, `protocol.tx`,
   `protocol.consensus`.
7. **The admin API is local or token-authenticated**, never authenticated via a
   query string; a proxy in front of loopback is treated as external. Owner:
   `src/dftnet/master/http/guards.py`.
8. **A peer cannot make the master fetch arbitrary URLs**: scheme and host
   policy for outbound calls, no redirects on downloads, no admin paths. Owner:
   `core.netpolicy`, `master.peer_http`.
9. **Work per request is bounded**: body size and read timeout, blob and block
   size, reorganisation depth, bytes and time, and a per-hour peer recomputation
   budget. Owner: `master.http.guards`, `master.reorg`, `master.sync`,
   `master.peer_budget`.
10. **A branch switch is justified only by verified work.** Only work
    recomputed by this node (keyed by the exact `block_id` in `dft_status`)
    defends the chain or earns a reorganisation; a structurally fast-synced tail
    is provisional, and claimed `n³` buys only a deep check. Owner:
    `master.forks`, `master.dft_status`, `master.sync`.
11. **The header commits to the UTXO trie.** `utxo_root` must equal the root of
    the path-compressed Patricia trie over the unspent set after the block; a
    snapshot or proof is used only if it rebuilds to that root, and installing
    one is gated by a verified head or an explicit trust flag. Owner:
    `chain.utxo_trie`, `chain.utxo_commit`, `chain.verify`.
12. **A checkpoint is a hash anchor, not a peer claim.** The checkpoint table
    is a code constant (`chain.checkpoints`), never read from config, a peer or
    the network. A prefix is trusted only after every block hash and `prev_id`
    link from block 1 to the pinned height is recomputed and the block at that
    height equals the pinned `block_id`; a block contradicting a pinned height
    is refused (`BLOCK_CHECKPOINT`). The trust skips CP2K and `.wfn` files for
    that prefix only; the active tail still needs CP2K before tasks are issued.
    Owner: `chain.checkpoints`, `chain.verify`, `master.peer_blocks`.
13. **A trusted master is an explicit local exception.** `trusted_masters` is
    an operator setting (empty by default), matched by the sender's IP. A block
    is marked verified without CP2K only when the sender's message carries the
    matching `block_id` claim (`X-CP2K-Verified` / push `verified`) and the
    source IP is listed; the block still passes every structural, transaction,
    UTXO and novelty check, and a checkpoint/trusted block is never re-advertised
    as CP2K-verified. The flag itself is not signed: trusting an address is
    trusting the network path to it. Owner: `master.trusted_masters`,
    `master.peer_blocks`, `master.push`, `master.http.chain_routes`.

## 5. Attack surfaces and verification tests

| Surface | Threats | Mitigation | Test / ID |
|---|---|---|---|
| `/submit-template-result` | misreported observables, template or geometry substitution, replay, inexpensive replacement | master rerun from the state, template hash and draw verification, base window, novelty check before CP2K | `attack_suite`, `test_v301_service`, `test_v301_templates`, T-1..T-8 |
| `/submit-state` | chunked body without length, oversized state, quota exhaustion | quota charged before the first byte, `.part` file renamed by SHA-256, state size bounded by the largest open template | `test_v301_route`, `test_v301_assembly`, T-9 |
| Gossip advertising the node's own address | a peer returns the node's own address (public, LAN or loopback); the node contacts and synchronises with itself, wasting a peer slot | the candidate is rejected by the transport key of the signed `/secure/hello`, not by the URL; a one-time sweep removes it from `peers.json` and the worker list | `test_self_address`, `test_peer_exchange` |
| `/tx/submit`, `/tx/mempool`, `/tx/by-id`, mempool, transaction synchronisation | zero-fee transactions, mempool flooding, replacement below fee, injection through gossip or pull | shape validation, UTXO view, replacement and eviction rules; a transaction received from a peer (push or pull) is revalidated by the same route; deduplication by `txid` without loops; caps on fan-out, queue and timeout; retry only for busy/429; a pulled body must hash to the requested identifier; a pull cycle is capped (8 peers, 64 bodies, refused identifiers remembered); `MASTER_TX_GOSSIP=0` and `MASTER_TX_PULL=0` disable the mechanisms | `mempool_policy` group, `test_tx_gossip`, `test_tx_pull`, T-10 |
| Peer block | corrupted archive, zip bomb, foreign chemistry, manipulated `dft.json` | guards before blob handling or DFT, recomputation, comparison of all observables | `audit17/19`, `peer_budget`, T-11..T-14 |
| Catch-up and `/chain/push` | forged block without hashes or transactions, a one-byte POST pausing template issuance, structural falsehood freezing issuance, an excessively long unverified prefix | `verify_block` on the structural path with CP2K deferred only; bounded pause after acceptance; push state in a private temporary directory; a proven unverifiable block rolls back the unverified tail; tasks are issued only when the last 30 blocks are CP2K-verified; reorganisation is ranked only by CP2K-verified work above the common ancestor and verified from the tip downward until a strict win; no absolute window and no separate newborn/stale reset; an inexpensive gate rejects a lighter branch; a long branch passes a streaming structural precheck of the whole branch without state blobs plus byte binding; `_reset_to_ancestor` only after a verified work win; the old branch is saved in `rollback.json` and restored on a proven falsehood; a missing blob causes peer quarantine and is counted per branch (tip `block_id`); wallet finality is local (`chain/finality.py`, `dft_finality`: block/warn/off, `awaiting_dft`, `max_utxo_height`), while the consensus UTXO set is unchanged | `test_work_gated_branch` (37), `test_local_finality` (17), `test_reorg_window`, `test_newborn_sync`, `test_branch_rollback` |
| Branch claims (`/chain/header`, announce) | a fictitious heavy branch with claimed `n³`, equal-height churn | ranking by verified work only, deep pass before application, ties resolved first-seen | `forks` group (9.1), T-15 |
| `/utxo/snapshot`, `/utxo/proof` | forged set, tampered leaf/root/path, response amplification, installation of an unverified snapshot | root rebuilt against the header, server self-check, the index is the fast path (files only as fallback), the proof entry is taken from the set accepted by the root, 60 s cache plus actual serialized byte budget; installation only with a verified head or `--trust` | `utxo_commit` group, `audit_20261208` (H-2), `audit_20261209` (H-01, M-01, L-01) |
| `/chain/announce`, reorganisation | reorganisation spam, unbounded ancestor search, rollback without data | single-flight synchronisation, bounded search, precheck before rollback | `reorg`, `sync`, T-15, T-16 |
| Gossip and `/admin/peers` | SSRF to metadata services or localhost, admin-path access | `netpolicy.url_allowed`, signed `/secure/hello` | `audit10 M6`, `audit15`, T-17 |
| Peer key change (TOFU re-pin) | a rebuilt node (master peer or worker master) versus node substitution disguised as a rebuild | re-pin only with operator confirmation: master `/admin/trust/rekey`, worker `worker-cli.py trust rekey`, both exposed in the panel; the new key is obtained from a verified `/secure/hello`; the old/new pair is shown before `confirm`, and nothing is written without confirmation; a running worker reloads `worker_trust.json` and discards a stale hello cache | `test_peer_rekey.py`, `test_worker_rekey.py` |
| `/register-*` | free worker identifiers, Sybil keys, registration flooding, one address filling the registry, a claimed payout address | nonce signature (the node key, or the address key in wallet mode), per-IP window, new-key quotas; in pool mode any payable address may be named — the reward goes there, so an incorrect address costs the worker, not the master; a live worker is identified by (address, node key from the envelope), so one address may operate several workers up to `max_workers_per_address` | `registration_guard`, `worker_registry`, T-18 |
| `/admin/*` | remote configuration change, pause, key exfiltration | loopback or `X-Admin-Token`, header only | `guards`, `test_zero_trust` (F9), T-19 |
| Transport | plaintext on 0.0.0.0, cross-chain replay, a wallet change masquerading as node substitution, replay-cache flooding with arbitrary keys, DNS bypass through environment proxies | refusal to start without encryption; AAD binds method, path, sender, receiver and timestamp; `forkid` in `txid` and signature; the node key is separate from wallets, so TOFU pins the node rather than a wallet; `ReplayGuard` keeps unknown keys in a bounded share and never evicts a known sender's nonce; the pinned session ignores environment proxies and refuses proxies | `test_secure`, `node_identity`, T-20, `attack_suite` A-11/A-15 |
| Dependencies and image build | hijacked or unpinned package, silent rebuild, CVE in a transitive dependency | exact pins, digest-pinned base image, `pip-audit` gate | `make audit-deps`, CI `Dependency audit` |

## 6. Working rules

- **Before changing a rule**, locate its row in the table, modify the owner
  module, express the refusal as a `reasons.py` code, and assert the code rather
  than the message in the test.
- **After fixing a finding**, add a check named after the finding identifier (in
  `attack_suite.py` for network or consensus attacks, in `test_zero_trust.py`
  for rules) and update the corresponding row. A finding without a regression
  check recurs silently; this has already occurred twice: `sync.reorg_locked`
  referenced a global absent from the module, and the registration guard lost
  `getattr`, silently disabling the per-IP limit.
- **For a new route**, add a row, a body-size limit if the route parses a body
  (`guards.BODY_GUARD_PATHS`), and a rate limit if the route is public.
- Audit reports are written in Russian; see `doc/en/AUDIT_PROMPT.md`.
