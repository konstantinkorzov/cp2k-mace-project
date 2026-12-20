# CP2K-MACE: a network of verifiable DFT calculations

> [README](../../README.md) · [Consensus](CONSENSUS.md) · [Format](FORMAT.md) ·
> [Audit](AUDIT.md) · [Measurements](MEASUREMENTS.md) · [Publishing](PUBLISHING.md)

## Abstract

CP2K-MACE is a permissionless network for quantum-chemistry (DFT) calculations
on ordinary computers, clusters and supercomputers. Masters publish jobs as
unsigned **templates**; independent workers compute the draw of a template in
CP2K and submit the resulting electronic state and telemetry; the master does
not trust the submitted numbers: it re-runs CP2K from the state itself and
writes only verified results into a UTXO blockchain. The accumulated results
train a MACE interatomic potential.

The central rule is **zero trust**: a worker cannot choose the geometry or
falsify the energy, and a master cannot take the worker's reward or skip the
recomputation. A template binds structure, payout address, base block and the
numerical CP2K profile into one hash; a result survives the arrival of new
blocks while that base is fresh.

## 1. Introduction

A DFT calculation of a cluster is expensive and its result is useful only if it
is reproducible and paid for. The network separates four roles:

- **master** — keeps a chain, issues templates, verifies results, assembles
  blocks, synchronises with peers and runs the admin API;
- **worker** — pulls templates, runs CP2K, keeps finished results in a local
  outbox and submits them to any master;
- **wallet** — holds Ed25519 + ML-DSA-65 keys and signs coin transfers;
- **panel** — an operator UI over the master and local processes.

There is no central coordinator and no trusted oracle. Every node can verify
the chain and every master can verify any result.

## 2. Threat model and goals

**Assets:** the chain and its UTXO set; the dataset; coins; the master's CPU,
disk and network; the worker's CPU and its reward.

**Adversaries:** a worker that lies about energies or uploads a foreign state;
a master that steals the worker reward, withholds payment, serves a forged
block or crams a chain with invalid work; a peer that sends malformed data or
spams requests; a stranger claiming a public worker id.

**What must hold:**

1. A block is accepted only after its physics was recomputed by the accepting
   node, and a worker is paid only for a template whose payout address it owns.
2. A worker can compute a template without revealing private keys and can move
   its finished result between masters without recomputing CP2K.
3. Money is integer, conserved between blocks and spendable by the owner.
4. The chain is deterministic: any node with the same files reaches the same
   block hashes and the same UTXO root.
5. The network runs on commodity hardware; losses caused by a bad peer are
   bounded.

## 3. System overview

```
 worker ── /get-template ─────────────▶ master (template service)
        ◀── template + physics cfg ────
        ── CP2K draw ──▶ state.wfn
        ── /submit-state ─────────────▶ incoming/<sha>.wfn
        ── /submit-template-result ───▶ template checks ──▶ CP2K rerun
                                                   │
                                                   ▼
                                           accepted queue ──▶ block
 peer master ◀──── /chain/*, /chain/push ─── chain + UTXO
```

A **template** is an unsigned offer:

```
{ version, system, composition, dim, n_atoms, nonce, base_id,
  worker_address, geom_version, cp2k_params, template_hash }
```

`template_hash` covers all other fields. In the v31 fork there is one
template format (`version: 3`): `geom_version` (7, 8 or 9) and the complete
`cp2k_params` profile are always in the body and the hash; old v1/v2 formats are
not supported. The generator of a template block is selected by the header's
`geom_version`. The geometry is the deterministic draw of a seed derived from
`template_hash`; changing the payout address, the base, the geometry version or
any parameter of the profile changes the hash and the structure. Because anyone
may issue a template and anyone may submit its result, the master does not need
a task record: acceptance checks the template itself.

The worker keeps a local outbox. It uploads the state to the master it is about
to ask and submits the result there; if that master is busy, unreachable or
refuses the result for a temporary chain reason, the next master is asked with
the same local state file. No second CP2K run is needed.

## 4. Proof of the result

### 4.1 A state file instead of a number

A worker submits the CP2K state file (`-RESTART.wfn`) and telemetry (energy,
gap, magnetic moment). The master streams the file to disk, hashes it and
runs its own CP2K from that density and the template geometry, using **the exact
`cp2k_params` profile from the template header**:

- the consensus fixes the Hamiltonian (PBE-D3(BJ), basis/potential from the
  chain chemistry, WAVELET/PERIODIC NONE, cell/vacuum rule, charge, multiplicity
  rule) and a quality floor; the master may choose a numerical profile inside
  `profile_valid` (cutoff 600..800, rel_cutoff 50..100, eps_default ≤ 1e-10,
  eps_scf ≤ 1e-5, box_padding 5..12, min_cell_size 12..24, whitelisted OT keys,
  or a validated final SMEAR solver with `smear_temperature` ≤ 300 K);
- the SCF must converge within **3 steps (`RESTART_VERIFY_SCF`)** for an OT
  profile, or **6 steps (`RESTART_VERIFY_SCF_SMEAR`)** for a SMEAR profile
  (CP2K rebuilds the smeared occupations on restart and needs a few more steps
  at the 300 K cap);
- E, forces, gap, magnetic moment, dipole, charges and the other observables
  are taken only from the master's own run;
- the state must match the system: basis size (`nao`), spin channels and the
  number of occupied columns (`n_occ + added_mos` per spin for SMEAR); a
  corrupt, foreign or too-small-cell state is refused;
- the state file written into the block is exactly the file that was verified
  (`state_sha256`).

A SMEAR profile's total energy is the finite-temperature free energy at
`smear_temperature` (it includes the electronic entropic term −T·S); the
profile hash binds the temperature, and 300 K is the consensus cap. SMEAR is a
validated **final** solver; the worker's local preparation rung (diagonalization
with smearing to produce a density guess) is never submitted.

The worker's own SCF ladder is local execution policy, not consensus: baseline
OT DIIS, OT DIIS FULL_ALL, SMEAR preparation, OT CG variants and consensus
polish, each with a share of the template deadline; the final state is always
verified with the exact template profile. A state that still fails the local
check is reported as an SCF failure instead of being rejected after upload. A
run that hits `max_scf` is continued from its state with `max_scf` doubled; a
flat SCF tail is not treated as divergence (only a growing residual is).

Results whose CP2K log contains the WAVELET boundary warning (`Density non-zero
on the edges of the unit cell: wrong results in WAVELET solver`) are rejected by
the worker and by master/peer verification, even though CP2K exits with code 0:
with a too-small cell the numbers are meaningless. The cell rule requires
`box_padding ≥ 5 Å` and `min_cell_size ≥ 12 Å`.

A worker cannot get paid for a number: a wrong state either fails to converge
or produces different observables. A busy verifier does not destroy work: the
worker keeps its outbox and retries or asks another master.

### 4.2 Geometry

The geometry is not chosen by the worker. For a template, `template_hash`
determines a seed and the draw:

```
template_seed = int(sha256("cp2k-template-seed-v1\0" + template_hash bytes))
geometry      = Canonical3(Generate(template_seed, n_atoms, dim, cfg))
species       = deterministic shuffle from composition and template seed
```

`Canonical3` truncates coordinates to 1e-3 Å and the seed includes no head
dependency: the draw is stable while the template hash is the same. The
generator is selected by the block's `geom_version`:

- **7** (`geometry_v301`) — the v30.1 scatter sampler (cells 19–31 Å for Cu
  n=4–5; kept accepted for old v7 blocks);
- **8** (`geometry_v8`) — the compact bounded sampler (default for new
  templates): atoms inside a bounded ball/ellipse, cells ~12–15 Å, covalent/
  valence-aware chemistry, CuO n=2 bond ~1.8 Å; homonuclear trimers are
  kept scalene (≥3 % between sides, v32);
- **9** (`geometry_v9`) — fragment-mode compact sampler (opt-in: all nodes must
  accept 9 before it is issued): independent v8 molecules at a van der Waals
  separation for multi-unit molecules such as (H₂O)₂/(CO₂)₂; v8 elsewhere.

`atom_diameter` is not a generation setting for the header check: geometry uses
covalent radii and the template seed; the header value is derived from the drawn
structure (`draw_diameter`, 2 × the farthest atom from the centroid, canonical
3-decimal string). The config `system.atom_diameter` sets the draw scale.
Peers and the master recompute the draw and the species from the header and
refuse a block whose geometry is not the draw of its template. `template_hash`,
`base` and `worker_address` are part of the block header and of `block_id`.

## 5. Chain and history binding

### 5.1 Block

Block 1 is the **consensus genesis**: a plain header built from the node
configuration (system, composition, chemistry, charge, multiplicity, atom
diameter) with fixed `GENESIS_NONCE` and `GENESIS_TIME`, no DFT, no state file
and no coinbase. Its `block_id` is the chain identity (`forkid`), so two
chains of the same element with different parameters are different networks.

Every later block is a **template block**. Its header carries the common fields
(`version`, `seq`, `system`, `composition`, `chemistry`, `charge`,
`multiplicity`, `n_atoms`, `dim`, `atom_diameter`, `prev_id`, `created_at`,
`state_sha256`, `state_path`, `cp2k_version`, `cp2k_build`, `cp2k_params`,
`tx_root`, `utxo_root`, `nonce`, `dft_sha256`, `geom_version`, `block_id` — 23
fields for the genesis) and three template fields (26 in total):

- `template_hash` — hash of the template body;
- `base` — a recent block id the work is ordered against;
- `worker_address` — payable address that receives the worker reward.

A base is valid while it is an ancestor and `seq(block) - seq(base) <= 10`
(`TEMPLATE_WINDOW_BLOCKS`). A result computed against a recent base can be
included in any later block while its base is fresh, even if new blocks
arrived in the meantime.

The block zip carries `header.json`, `dft.json`, transactions
(`tx-<i>-<type>.json`) and the state blob by reference (`blobs/<sha>.wfn`).
`tx_root` is a Merkle root of transaction ids; `utxo_root` is a Patricia-trie
root of the unspent set **after** the block. `dft_sha256` is the hash of
`dft.json`.

### 5.1.1 Signatures and addresses

Keys are hybrid: Ed25519 + ML-DSA-65 (FIPS 204). A payable address is bech32
`dft1...`, 33 bytes:

```
0x02 || sha256("cp2k-addr-v2" + ed25519_public + ml_dsa_65_public)
```

Spending a `p2pkh` output requires both signatures. Transactions carry
`version = 8` and `forkid = block_id(block 1)`; both enter `txid` and the
signature, so one signed transaction cannot be replayed on another chain.
Witness data (signatures, keys, `branch`, `preimage`) is not part of `txid`.

### 5.2 Reproduction rule

From a header alone every node can:

1. check the header field set, `block_id`, `prev_id`, `tx_root`, `dft_sha256`
   and the schema;
2. rebuild the template from the header and check `template_hash`;
3. recompute species and geometry from `template_seed(template_hash)` using
   the block's `geom_version`;
4. check that the header diameter equals `draw_diameter(geometry)`;
5. check the base window and novelty against the chain prefix and the quotas;
6. run CP2K from the referenced state with the header's `cp2k_params` profile
   and the profile's step limit (3 OT / 6 SMEAR), then compare the observables.

The geometry does not depend on `prev_id`, but the block does: its header,
template hash, base, payout address and profile are inside `block_id`, and the
next block links to it through `prev_id`.

### 5.3 Cost of a rewrite and fork choice

Rewriting K blocks requires K new `block_id`s, K new template draws and K new
DFT runs: the geometry of each block is a draw of its own template hash, so
changing the header breaks it.

A branch is ranked only by **CP2K-verified work** (`sum n_atoms^3`) strictly
**above the common ancestor**; our side counts only blocks verified here. The
branch is verified from the **tip downward** (`remote, remote-1, ...`): once
verified work strictly exceeds our verified work above the ancestor, the branch
is applied (only checked heights marked verified) and the lazy verifier
continues the rest of the branch to its end. If even the branch's whole claimed
work is not above our verified work, no CP2K is spent (longer but lighter never
wins). **There is no absolute reorg window and no separate newborn/stale reset:**
a long branch, a newborn with one block and an adult chain follow one work gate
(streaming structural/money precheck of the whole branch without state blobs,
byte binding, then CP2K from the tip downward; rollback to the ancestor only
after a work win). The old branch is saved (`rollback.json`); a proven lie in a
later unchecked block discards the fake branch and restores the old one without
re-running CP2K. A tie keeps the current branch.

`peer did not give blob` is a peer fault: the branch is not applied and the peer
is quarantined; the lazy verifier counts **per branch** (tip `block_id`) and
after `MAX_TRANSIENT_TRIES` branch faults drops the unverified tail / restores
the saved branch.

**Local money finality** (not consensus): `dft_finality` in `src/wallet.json`
(`block` default / `warn` / `off`). A UTXO is final for the wallet only when its
creating block and the ancestry to genesis are contiguously CP2K-verified on
THIS node (`chain/finality.py` over `dft_status.json`); above it is "confirmed,
DFT not verified" (`awaiting_dft`), and under `block` is neither credited nor
spent (`available_utxos(max_utxo_height=...)`). The consensus UTXO rules do not
change: every master decides for itself.

### 5.4 Timing and size schedule

`created_at` is consensus data: strictly after the median of the last (up to)
11 blocks, within one day of the previous block and at most two hours ahead of
the local clock. After the bootstrap, the expected cluster size follows the
measured block time: target 600 s per block, epochs of 10 blocks, a one-atom
step, a 15 % margin, growth after a fast epoch and a decrease only after two
slow epochs. A block is accepted when `expected <= n <= expected + 1`; every
size-dependent check uses the block's own `n`.

Quotas close a size when the number of its results reaches
`min(80, round(10 * s^1.5))`, where `s = (n - n0) / step + 1` and
`n0 = max(2, formula_size)`; Cu: n=2 → 10, n=3 → 28, n=4 → 52, n=5 → 80.
The floor is the first open size at or above the scheduled size. Master policy
chooses among the first three open sizes 50/25/25; the choice is not consensus.

## 6. Registry

### 6.1 UTXO and integer units

Coins are integer base units (no floats). A transaction spends outputs by
`(txid, vout)` and creates `{value, policy}` outputs. Policies are `p2pkh`,
`m_of_n` (n ≤ 15), `timelock`, `hashlock`, `or` (N ≤ 4); there is no VM and no
"non-standard" output: an unknown field makes the transaction invalid. Fees
are inputs minus outputs; the coinbase subsidy is fixed per block
(`COINBASE_VALUE = 50 000 000`), with `REWARD_VALUE = 25 000 000` to the worker
and at most one other output with the remainder plus fees to the assembler (if
the worker address is also the assembler, both outputs go to that address).
Coinbase outputs mature after
`COINBASE_MATURITY = 30` blocks.

### 6.2 Mempool

The mempool is node-local and bounded by count and bytes. A transaction is
checked for shape and UTXO validity, conflicts are replaced only by a strictly
higher fee, and cheap transactions are evicted when full. Transactions are
pushed to peers and pulled by them through the public `/tx/*` routes; every
node re-validates a received transaction by the same rules.

## 7. Acceptance

A template result contains the template, geometry, species, `state_sha256`,
energy telemetry and the isolated-atom map for the first computed block. Any
master accepts it without a task record:

1. template shape/hash and payout address;
2. `base` is an ancestor and within 10 blocks;
3. geometry and species are the template draw for its `geom_version`;
4. `n_atoms` and `dim` are valid; the size quota is open;
5. multiplicity follows the deterministic rule (`protocol/spin.py`) and the
   structure fingerprint (composition, charge, multiplicity, sorted interatomic
   distances by element pair, tolerance 0.1 Å) is new in the chain prefix and in
   the queue/offers in flight;
6. CP2K from the submitted state converges within 3 steps (OT) or 6 (SMEAR),
   with the exact header profile; E/forces and observables pass the tolerances
   and the WAVELET boundary warning is absent;
7. the coinbase pays `worker_address` exactly `REWARD_VALUE` as a plain
   `p2pkh` output, and the remainder to the assembler.

Accepted results are queued until a block can be written; the queue is
re-checked against the fresh chain before assembly. A result accepted by one
master may be delivered to another while its base is fresh. A quota limits
acceptance per worker, per IP and per node (new keys have a smaller pool,
2/hour; history is persisted in `results/workers_history.json` and rebuilt from
the chain if missing).

## 8. Network

Masters synchronise blocks with each other over HTTP, accept pushes, announce
new heights and gossip peer addresses. A peer must prove its node key with a
signed `/secure/hello`; candidate addresses are filtered against link-local
and metadata ranges. Forks are ranked by CP2K-verified work above
the common ancestor; the branch is checked from the tip downward until a strict
win and then applied, with the lazy verifier continuing to the branch end (a
proven lie restores the saved old branch). Blocks are re-verified lazily and the
unverified tail is dropped when a block is proven invalid. A missing state blob
is a peer fault (quarantine, counted per branch).

Workers register with a one-time challenge signed by their node key (or by the
wallet key in legacy wallet mode), receive a session and send heartbeats every
30 s. `worker_id` is public; the session is the credential for `/get-template`,
`/heartbeat`, `/submit-template-result` and state tickets. One wallet may run
several workers identified by their node key (bounded by
`max_workers_per_address`). A worker may talk to several masters: the same
finished result can be submitted to another master without a second
computation.

Transport encryption is mandatory off loopback: requests are sealed with
X25519 + HKDF-SHA256 + AES-256-GCM with a replay guard (AAD binds from/to,
method, path, time); `/secure/hello` publishes the node key and self-signature.
Keys are pinned on first contact (TOFU); a rebuilt peer key is replaced only by
an explicit re-pin (`master-cli peers rekey`, worker trust rekey, or the panel).
`/submit-state` is the only streamed binary path; it is authorised by a one-time
ticket or loopback and never exposes a session. The node transport key is
separate from wallet keys and is not derived from a wallet seed.

## 9. Security

- **No trusted worker numbers:** the master recomputes physics from the state.
- **No worker-chosen geometry or profile:** the template hash determines the
  draw, species, base, payout and `cp2k_params`; the worker can only refuse a
  bad template/profile locally before spending CP2K.
- **No stolen reward:** the payout address is inside the template hash, and the
  coinbase check requires a plain `p2pkh` to that address for the exact reward.
- **No free work:** quotas, template reservations, size quotas and novelty
  bounds prevent flooding; registration is rate-limited and keys are free but
  run quotas are not.
- **No unbounded parsing:** limits on body, block, blob and archive sizes,
  record counts and compression; streaming uploads with quota charged before
  the first byte.
- **No admin from the network:** admin routes are loopback-only or require a
  token; proxy headers are not trusted.
- **Key separation:** wallet keys, node transport key and worker payout proof
  are separate identities.

### 9.1 Policy outputs

`p2pkh` pays a hybrid address; `m_of_n` requires m distinct Ed25519 signatures
and may carry a policy PQ key; `timelock` adds `not_before`; `hashlock` pays
against a sha256 preimage; `or` selects one branch by index. A spendable path
has at most one `or`; witnesses are checked against the policy and the signed
transaction body.

### 9.2 Atomic swap (HTLC)

`or{ hashlock(H, buyer), timelock(T, seller) }` implements an atomic swap:
the buyer claims with the preimage before T, the seller refunds after T. Both
branches are ordinary transactions; the preimage is only revealed in the claim.
The swap procedure itself (who sends what, monitoring) is outside consensus.

## 10. Economics

The block subsidy is fixed (`COINBASE_VALUE = 50 000 000` base units): the
template's `worker_address` receives `REWARD_VALUE = 25 000 000`, the assembler
receives the rest plus transaction fees. A size quota limits how many results
of a size are paid; novelty makes each result distinct. Coin transfers and
fees are ordinary UTXO transactions; ordering and payment in fiat happen off
chain and are not part of consensus. No halving rule is active; changing
emission is a protocol change.

## 11. Limitations and development

- Challenge/slashing is a parked design, not part of the protocol: a master
  verifies a block with its own CP2K before writing it and peers re-verify the
  blocks they care about; an unverified reward is not slashed on chain.
- Quotas and work ranking are node policy and consensus constants respectively;
  the first three open sizes are a local policy choice.
- A size draw can be much more expensive than another; the worker deadline
  cancels runs that stop making progress.
- Reorg depth is bounded by the window and the fork search budget; the
  there is no absolute reorg window: a long branch, a newborn and an adult chain
  follow one work gate (verified work above the common ancestor, tip-down);
  only search/download budgets and deadlines bound it.
- The chain is tied to one chemistry per system: changing basis, potential or
  charge starts another chain with another genesis.
- `v9` (fragment mode) is opt-in: it must be enabled on all nodes together
  before any master issues it.

## Appendix A. Consensus constants

| Constant | Value |
|---|---|
| `PROTOCOL_VERSION` | `"v32"` |
| `BLOCK_VERSION` | 32 |
| `TX_VERSION` | 8 |
| `TEMPLATE_VERSION` | 3 (one format: `geom_version` + full `cp2k_params` in the hash) |
| `GEOM_VERSION` (genesis) | 5 |
| `GEOM_VERSION_V301` | 7 (scatter sampler, accepted) |
| `GEOM_VERSION_V8` | 8 (compact bounded sampler, default new templates) |
| `GEOM_VERSION_V9` | 9 (fragment-mode compact sampler, opt-in) |
| `cp2k_profile` floor | PBE-D3(BJ); cutoff 600..800; rel_cutoff 50..100; eps_default ≤ 1e-10; eps_scf ≤ 1e-5; box_padding 5..12; min_cell_size 12..24; SMEAR temperature ≤ 300 K |
| `COINBASE_MATURITY` | 30 blocks |
| `COINBASE_VALUE` / `REWARD_VALUE` | 50 000 000 / 25 000 000 base units |
| `MAX_TASK_ATOMS` | 2000 |
| `TEMPLATE_WINDOW_BLOCKS` | 10 |
| `NOVELTY_DELTA_ANG` | 0.1 Å |
| size quota | `min(80, round(10 * s^1.5))` |
| target block time | 600 s, epoch 10 blocks, +1 atom step, 15 % margin |
| state verification | SCF convergence within 3 steps (OT) / 6 (SMEAR) |
| fork choice | CP2K-verified work `sum n_atoms^3` above the common ancestor; tip-down verification; early switch when verified work > ours; no absolute window or newborn/stale exceptions |
