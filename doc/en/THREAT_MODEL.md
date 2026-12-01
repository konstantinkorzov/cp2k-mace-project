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
| worker -> master (`/get-task`, `/submit-*`) | untrusted client with a key | it lies about numbers, replays, uploads garbage, withdraws and re-sends |
| peer -> master (`/chain/*`, `/chain/announce`) | untrusted node | it announces a longer chain, serves broken blocks, redirects, sends zip bombs |
| master -> peer (outbound sync, gossip) | untrusted node address | an address from gossip points at cloud metadata, localhost services, admin API |
| panel/CLI -> master (`/admin/*`) | operator, sometimes over a LAN | the token can leak; a loopback proxy must not be treated as local |
| master -> CP2K (child process) | our own subprocess | input is built by us; the state file is foreign and must be parsed safely |
| filesystem (`blobs/`, `incoming/`, block zips) | data written from the network | sizes, counts, compression ratios, record structure are attacker-controlled |

## Invariants

Each invariant has an owner module and a check; a violation is a finding.

1. **Numbers come from the master.** E/forces/gap/mag/props are taken from the
   master's own CP2K run from the submitted state; the worker's numbers are
   telemetry (log only). Owner: `master.acceptance`, `master.submit`.
2. **Geometry is issued, not chosen.** The master builds coordinates from
   `seed(prev_id, nonce)`; the worker must return them unchanged (tolerance 1e-6).
   Owner: `master.geometry`, `acceptance.recompute_mismatch`.
3. **A block is written before a frame, and a blob is "used" only by an accepted
   block.** Otherwise free disk without history, or public file sharing.
   Owner: `master.blocks`, `master.blobs`, `master.submit`.
4. **One work unit is paid once.** Dedup by `(prev_id, nonce)` and by `struct_id`
   happens before geometry generation. Owner: `state.ready_*`, `master.acceptance`.
5. **Every acceptance attempt is charged** (worker, IP, node windows, new-key
   pool), and the charge happens after cheap checks but before CP2K.
   Owner: `master.quotas`, `master.state_quota`, `master.policy`.
6. **Money is integer, fees and subsidies are consensus.** No float reaches an
   amount. Owner: `core.money`, `protocol.tx`, `protocol.consensus`.
7. **Admin API is local or token-authenticated**, never via query string, and a
   proxy in front of loopback is external. Owner: `src/master/guards.py`.
8. **A peer cannot make the master fetch arbitrary URLs**: scheme/host policy for
   outbound calls, no redirects on downloads, no admin paths. Owner:
   `core.netpolicy`, `master.peer_http`.
9. **Bounded work per request**: body size and read timeout, blob and block size,
   reorg depth/bytes/time, per-hour peer recompute budget. Owner: `guards.py`,
   `master.reorg`, `master.sync`, `master.peer_budget`.

## Attack surfaces -> tests

| Surface | Threats | Mitigation | Test / ID |
|---|---|---|---|
| `/submit-result` | lying numbers, geometry drift, replay, cheap replacement | master rerun, issued geometry, dedup before generation | `attack_suite`, `test_zero_trust` (ready/lease groups), T-1..T-8 |
| `/submit-state` | chunked body without length, oversized state, quota burn | quota charged before first byte, `.part` + sha rename | `attack_suite` (quota, size), T-9 |
| `/tx/submit`, mempool | free fees, mempool flooding, replacement below fee | shape check, UTXO view, replacement/eviction rules | `mempool_policy` group, T-10 |
| peer block | broken zip, zip bomb, foreign chemistry, tinted dft.json | guards before blob/DFT, recompute, all observables compared | `audit17/19`, `peer_budget`, T-11..T-14 |
| `/chain/announce`, reorg | reorg spam, endless fork search, rollback without data | single-flight sync, bounded search, precheck before rollback | `reorg`, `sync`, T-15, T-16 |
| gossip / `/admin/peers` | SSRF to metadata or localhost, admin path | `netpolicy.url_allowed`, signed `/secure/hello` | `audit10 M6`, `audit15`, T-17 |
| `/register-*` | free worker_ids, Sybil keys, registration flood | nonce signature, per-IP window, new-key quotas | `registration_guard`, T-18 |
| `/admin/*` | remote config change, pause, key exfiltration | loopback or `X-Admin-Token`, header only | `guards`, `test_zero_trust` (F9), T-19 |
| transport | plaintext on 0.0.0.0, replay across chains | refusal to start without encryption, chain-id in signed payloads | `test_secure`, T-20 |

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
