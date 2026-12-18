# Threat model

What this network protects, whom it does not trust, and where the checks live.
Read it before changing an acceptance rule, an HTTP route or a limit; the table
at the end is the map "attack surface -> test".

Russian version: [ru/THREAT_MODEL.md](../ru/THREAT_MODEL.md).

## Assets

1. **Emission** - coins paid for work. A fake or repeated result must not be paid.
2. **Dataset** - MACE frames (geometry + master-computed E/forces/gap/mag from
   `dft.json`). Poisoned or orphaned frames destroy training value.
3. **History** - the block chain: blocks, `block_id`, UTXO, the reorg rules.
4. **Worker identity** - a `worker_id` is a right to spend master CPU on DFT.
5. **Node resources** - disk, memory, CP2K wall-clock, the verification slot.

## Trust boundaries

| Boundary | Who is on the other side | What we assume |
|---|---|---|
| worker -> master (`/get-template`, `/submit-template-result`, `/submit-state`) | untrusted client with a key | it lies about numbers, replays, uploads garbage, withdraws and re-sends |
| peer -> master (`/chain/*`, `/chain/announce`) | untrusted node | it announces a longer chain, serves broken blocks, redirects, sends zip bombs |
| master -> peer (outbound sync, gossip) | untrusted node address | an address from gossip points at cloud metadata, localhost services, admin API |
| panel/CLI -> master (`/admin/*`) | operator, sometimes over a LAN | the token can leak; a loopback proxy must not be treated as local |
| master -> CP2K (child process) | our own subprocess | input is built by us; the state file is foreign and must be parsed safely |
| filesystem (`blobs/`, `incoming/`, block zips) | data written from the network | sizes, counts, compression ratios, record structure are attacker-controlled |

## Supply chain (dependencies and image build)

The code is only as trustworthy as what `pip` puts into the image and into CI.

1. **Declared dependencies are pinned exactly** - one `==` per line:
   `requirements.txt` (master + offline checks), `requirements-worker.txt`
   (MACE/ASE, plus everything above), `requirements-dev.txt` (ruff, mypy,
   pip-audit). The image and CI install the hashed locks
   (`requirements.lock`, `requirements-dev.lock`) with `--require-hashes`:
   a wheel whose sha256 is not listed is refused, and transitives cannot
   drift between two builds of one commit; `test/test_locks.py` keeps the
   locks and the pins in agreement. Bump deliberately: change the pin, `make test`, `make audit-deps`,
   and if the package can move numbers (numpy, MACE, torch) record it in
   `doc/en/CONSENSUS.md`.
2. **torch is pinned in the Dockerfile** (`TORCH_VERSION`), not in a requirements
   file: its CUDA wheel comes from `download.pytorch.org`, and swapping the build
   changes the arithmetic behind every energy in the ledger.
3. **The base image is pinned by digest** (`CP2K_IMAGE`); the digest reaches
   `header.json` through `CP2K_BUILD`, so a frame names the build that produced it.
4. **`pip-audit` gates the declared pins** (`make audit-deps`, CI step). The
   runtime is Python 3.12: the CP2K base image (Ubuntu 22.04) only ships 3.10,
   which is past end of life and cannot install the fixed `pillow`/`filelock`
   wheels, so a self-contained CPython is installed next to it (via uv,
   python-build-standalone) and the runtime lives in a venv on `PATH`. Those two
   transitives are pinned to the releases that clear the audit
   (`pillow==13.0.0`, `filelock==4.2.4`).
   `make audit-deps-env` prints the full picture.
5. Neither of those two packages is on our data path: nothing in `src/` imports
   `PIL` (MACE uses it for visualisation only) and `filelock` is used by
   `torch.hub`, not by the pipeline.

## Invariants

Each invariant has an owner module and a check; a violation is a finding.

1. **Numbers come from the master.** E/forces/gap/mag/props are taken from the
   master's own CP2K run from the submitted state; the worker's numbers are
   telemetry (log only). Owner: `master.acceptance`, `master.verification`.
2. **Geometry is issued, not chosen.** The master builds coordinates from
   the template draw (`template_hash` -> seed -> geometry/species); the worker must
   return them unchanged (tolerance 1e-6). The generator version and the CP2K
   profile are bound in the template hash and the header (`geom_version`,
   `cp2k_params`).
   Owner: `protocol.geometry` (dispatching to `geometry_v301` / `geometry_v8`),
   `master.templates`, `chain.verify`.
3. **A block is written before a frame, and a blob is "used" only by an accepted
   block.** Otherwise free disk without history, or public file sharing.
   Owner: `master.blocks`, `master.blobs`.
4. **One work unit is paid once.** Dedup by template hash and by the structure
   fingerprint happens before CP2K. Owner: `master.templates`, `master.result_accept_problems`,
   `protocol.fingerprint`.
5. **Every acceptance attempt is charged** (worker, IP, node windows, new-key
   pool), and the charge happens after cheap checks but before CP2K.
   Owner: `master.quotas`, `master.state_quota`, `master.policy`.
6. **Money is integer, fees and subsidies are consensus.** No float reaches an
   amount. Owner: `core.money`, `protocol.tx`, `protocol.consensus`.
7. **Admin API is local or token-authenticated**, never via query string, and a
   proxy in front of loopback is external. Owner:
   `src/dftnet/master/http/guards.py`.
8. **A peer cannot make the master fetch arbitrary URLs**: scheme/host policy for
   outbound calls, no redirects on downloads, no admin paths. Owner:
   `core.netpolicy`, `master.peer_http`.
9. **Bounded work per request**: body size and read timeout, blob and block size,
   reorg depth/bytes/time, per-hour peer recompute budget. Owner:
   `master.http.guards`,
   `master.reorg`, `master.sync`, `master.peer_budget`.
10. **A branch switch is justified only by verified work.** Only work this node
    recomputed (keyed by the exact `block_id` in `dft_status`) defends the chain
    or earns a reorg; a structural fast-sync tail is provisional, and a claimed
    `n³` pays for the deep check, nothing else. Owner: `master.forks`,
    `master.dft_status`, `master.sync`.
11. **The header commits to the UTXO trie.** `utxo_root` must equal the root of
    the path-compressed Patricia trie over the unspent set after the block; a
    snapshot or proof is used only if it rebuilds to that root, and installing
    one is gated by a verified head or an explicit trust flag. Owner:
    `chain.utxo_trie`, `chain.utxo_commit`, `chain.verify`.

## Attack surfaces -> tests

| Surface | Threats | Mitigation | Test / ID |
|---|---|---|---|
| `/submit-template-result` | lying numbers, geometry/template drift, replay, cheap replacement | master rerun from the state, template hash and draw check, base window, novelty before CP2K | `attack_suite`, `test_v301_service`, `test_v301_templates`, T-1..T-8 |
| `/submit-state` | chunked body without length, oversized state, quota burn | quota charged before first byte, `.part` + sha rename, state size from the largest open template | `test_v301_route`, `test_v301_assembly`, T-9 |
| gossip with our own address | a peer returns our own address (public, LAN, loopback); the node pings and syncs with itself, wasting a peer slot and a wake | the candidate is refused by the transport key of the signed `/secure/hello`, not by the URL; a one-time sweep removes it from peers.json / the worker's list | `test_self_address`, `test_peer_exchange` |
| `/tx/submit`, `/tx/mempool`, `/tx/by-id`, mempool, tx sync | free fees, mempool flooding, replacement below fee, a peer injecting through gossip or pull | shape check, UTXO view, replacement/eviction rules; a gossiped or pulled tx is revalidated by the same route, dedup by txid (no loops), fan-out/queue/timeout caps, retry only for busy/429; a pulled body must hash to the id we asked for; pull cycle capped (8 peers, 64 bodies, refused ids remembered); `MASTER_TX_GOSSIP=0` / `MASTER_TX_PULL=0` disable | `mempool_policy` group, `test_tx_gossip`, `test_tx_pull`, T-10 |
| peer block | broken zip, zip bomb, foreign chemistry, tinted dft.json | guards before blob/DFT, recompute, all observables compared | `audit17/19`, `peer_budget`, T-11..T-14 |
| catch-up / `/chain/push` | forged block written without hashes/transactions, a 1-byte POST pausing template offers, a structural lie freezing template issuing | `verify_block` on the structural path, CP2K deferred only; pause set after acceptance, bounded; push state is a private temp file published only after acceptance; a PROVEN unverifiable block rolls the unverified tail back to the last CP2K-verified head; tasks are issued only when the last 30 blocks are CP2K-verified; a reorg checks the last 30 blocks of the branch by DFT first (ascending), then older blocks at random, and applies the branch as soon as the CP2K-verified work exceeds the active chain's verified work (early switch); only the checked blocks are marked verified and verification continues after the switch (rest of the tail, then random older blocks) until every block is checked, with a proven lie restoring the saved branch; one unverified long branch at a time (visible in the panel), and the old verified branch is saved (`rollback.json`) and restored if the new branch is later proven fake; a newborn chain (<= 64 blocks) or a stale one (no block for 6 h, peer longer by more than the window) is rolled back to join a longer chain only after the whole branch passed a structural/money precheck (headers, transactions, coinbase, UTXO), the peer proved a structural prefix (1 / 8 blocks) and its last 30 blocks passed CP2K | `audit_20261208` (C-1, H-1), `audit_20261209` (H-02, H-03) |
| branch claims (`/chain/header`, announce) | fake heavy branch with a claimed `n³`, equal-height churn | ranking by verified work only, deep pass before apply, ties first-seen | `forks` group (9.1), T-15 |
| `/utxo/snapshot`, `/utxo/proof` | forged set, tampered leaf/root/path, response amplification, installing an unverified snapshot | root rebuilt against the header, server self-check, the INDEX is the fast path (files only as fallback), proof entry taken from the set the root accepts, 60 s cache + actual serialized byte budget, install only with a verified head or `--trust` | `utxo_commit` group, `audit_20261208` (H-2), `audit_20261209` (H-01, M-01, L-01) |
| `/chain/announce`, reorg | reorg spam, endless fork search, rollback without data | single-flight sync, bounded search, precheck before rollback | `reorg`, `sync`, T-15, T-16 |
| gossip / `/admin/peers` | SSRF to metadata or localhost, admin path | `netpolicy.url_allowed`, signed `/secure/hello` | `audit10 M6`, `audit15`, T-17 |
| peer key change (TOFU re-pin) | a rebuilt node (a master peer or a worker's master) vs node substitution disguised as a rebuild | re-pin only with operator confirmation: master `/admin/trust/rekey`, worker `worker-cli.py trust rekey`, both exposed in the panel; the new key comes from a verified `/secure/hello`, the old/new pair is shown before `confirm`, nothing is written without it; a running worker reloads `worker_trust.json` and drops a stale hello cache | `test_peer_rekey.py`, `test_worker_rekey.py` |
| `/register-*` | free worker_ids, Sybil keys, registration flood, one address filling the registry, a claimed payout address | nonce signature (the node key, or the address key in wallet mode), per-IP window, new-key quotas; a pool-style claim may name any payable address - the reward goes there, so a wrong address costs the worker, not the master; a live worker is (address, node key from the envelope), so one address may run several workers but not more than `max_workers_per_address` | `registration_guard`, `worker_registry`, T-18 |
| `/admin/*` | remote config change, pause, key exfiltration | loopback or `X-Admin-Token`, header only | `guards`, `test_zero_trust` (F9), T-19 |
| transport | plaintext on 0.0.0.0, replay across chains, a wallet change posing as node substitution, replay-cache flood by arbitrary keys, env-proxy DNS bypass | refusal to start without encryption, AAD binds method/path/from/to/ts, `forkid` in txid/signature; the node key is separate from wallets, so TOFU pins the node, not a wallet; ReplayGuard keeps unknown keys in a bounded share and never evicts a known sender's nonce; the pinned session ignores env proxies and refuses proxies | `test_secure`, `node_identity`, T-20, `attack_suite` A-11/A-15 |
| dependencies, image build | hijacked or unpinned package, silent rebuild, CVE in a transitive dep | exact pins, digest-pinned base image, `pip-audit` gate | `make audit-deps`, CI `Dependency audit` |

## Working rules

- **Before changing a rule**: find its row here, change the owner module, keep the
  refusal a `reasons.py` code, and make the test assert the code, not the text.
- **After fixing a finding**: add a check named after the finding ID (in
  `attack_suite.py` when it is a network/consensus attack, in
  `test_zero_trust.py` when it is a rule), and extend the row above. A finding
  without a regression check silently comes back - this has already happened
  twice: `sync.reorg_locked` named a global that does not exist there, and the
  registration guard lost `getattr`, disabling the per-IP limit.
- **New route**: it needs a row here, a body/size limit if it parses a body
  (`guards.BODY_GUARD_PATHS`), and a rate limit if it is public.
- The audit report itself is written in Russian: see `doc/en/AUDIT_PROMPT.md`.
