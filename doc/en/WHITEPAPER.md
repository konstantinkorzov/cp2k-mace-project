# CP2K-MACE: a network of verifiable DFT calculations

**Whitepaper · protocol v24 (tx v6) · November 2026**

> [README](../../README.md) · [Audit](AUDIT.md) · [Measurements](MEASUREMENTS.md) · [Publishing](PUBLISHING.md)

---

## Abstract

The network performs electronic-structure calculations of molecules and clusters of
arbitrary composition (Cu, Al2O3, NaCl, ...) in CP2K by independent participants and
writes accepted results into a block chain with a UTXO economy. The goal is
**verifiable** data without trusting either the executor or its machine.

Verification is built on the state file: a worker sends `-RESTART.wfn`, the master
drives the SCF to convergence itself and takes energy, forces and observables only from
its own run. The chain is arranged so that the content of every block is part of the
**input** of the next calculation: rewriting K blocks costs K new DFT runs. The work is
not spent on hashes - it is the dataset.

---

## 1. Introduction

Distributed computing hits the verification question: how do you know the energy was
computed and not invented? Recomputing everything at the customer side loses the point
of distribution; trusting a number gives up all guarantees.

The protocol solves this in two layers:

1. **Proof of work (the result).** A worker returns a state (density), not a number;
   the master finishes the calculation from it. A forged state either does not converge
   or yields numbers the master does not use anyway.
2. **History binding.** A block is defined by a canonical hash that includes the
   transaction root, the density hash and the result hash. The geometry of the next
   block is derived from that hash, so editing history requires recomputation.

Unlike proof-of-work, the expensive work here is useful: every block is a frame
(geometry + energy + forces + observables) for MACE training.

---

## 2. Threat model and goals

**Adversaries.** A worker (does not want to compute), a peer master (wants to forge
history or consume resources), an external client (flood, auth bypass). The network is
permissionless: anyone may join.

**Assumptions.** The method (functional, grid, tolerances, cell) is fixed by protocol
constants, and the chemistry of the system - the basis, pseudopotential and valence of
each element - is part of the block header (v9): nodes with different element
catalogues cannot compute different chemistry under one `block_id` - the block is
reproducible byte for byte, but the build is not a gate: a foreign block is verified by
recomputation from its `.wfn`, and the numbers within tolerances decide. Honest
participants control most of the computing power - otherwise a 51 % attack is possible,
as in any proof-of-work system.

**Goals.** Verifiability of the result; no cheap history rewrite; integral money without
floating point; flood resistance; dataset reproducibility.

**Out of scope.** Privacy of transactions and structures; instant finality; protection
against the operator of one's own node.

---

## 3. System overview

```mermaid
flowchart LR
    W1["Worker 1"] -->|"wfn + geometry"| M["Master"]
    W2["Worker 2"] -->|"wfn"| M
    M -->|"own SCF from the foreign density"| B[("Block")]
    B -->|"blob reference"| S[("blobs/<sha>.wfn")]
    M <-->|"height, blocks, peers"| P["Another master"]
    U["Wallet"] <-->|"UTXO transactions"| M
    B --> D["MACE dataset"]
```

| Role | Duties | Does not do |
|---|---|---|
| **Master** | queue, geometry generation, acceptance, block writing, relaying | does not trust worker numbers or geometry |
| **Worker** | computes the issued structure to SCF convergence | does not generate or change geometry |
| **Wallet** | signs transfers, shows the balance | does not keep the whole chain |

Task lifecycle: the master picks the size by the height schedule and builds the
geometry -> the worker computes DFT -> the master verifies the state and geometry ->
the block is written, transactions update UTXO. The worker is rewarded for an accepted
result.

---

## 4. Proof of the result

### 4.1 A state file instead of a number

The worker returns `-RESTART.wfn` - density expansion coefficients per spin channel.
The master writes its own CP2K input (its basis, pseudopotentials, cell, functional)
and runs the SCF **from the submitted density**. Only a state that converges within
`RESTART_VERIFY_SCF = 3` steps is accepted: this means the density is stationary for the
master's task. A random or foreign density needs dozens of steps.

Energy, forces, HOMO-LUMO, magnetic moment, dipole and charges come from the master's
run; the worker's numbers are telemetry and do not affect the result.

### 4.2 Geometry

The master builds the geometry from `seed = H(prev_id || nonce)` and the system
parameters (composition, diameter); the worker does not choose it: no templates, no
external structures. The submitted geometry is compared with the issued one before DFT;
additionally a physical minimum of `0.5 A` between atoms applies.

`atom_diameter` is a consensus header field (protocol v7+): a string with **exactly
three decimals** (`"2.560"`), one diameter per chain, minimum `0.5 A`
(`MIN_DIAMETER_ANG`). A JSON number does not keep the trailing zero, so 2.56 and 2.560
would give different `block_id`s; the string rules that out. Extra digits are discarded
on write (truncation, not rounding); a block with a foreign diameter is a foreign block.

---

## 5. Chain and history binding

### 5.1 Block v18

```
block_id   = sha256("cp2k-block-v3\0" || Wire(header without block_id))
txid       = sha256("cp2k-tx-v1\0"    || Wire(tx without txid, pq, witness, branch,
                                              preimage, signatures and keys))
dft_sha256 = sha256("cp2k-dft-v2\0"   || Wire(dft.json))
tx_root    = Merkle(txid)               # leaves H(0x00||txid), nodes H(0x01||L||R)
prev_id    = block_id of the previous block
```

`Wire` is the strict binary canon (see [FORMAT](FORMAT.md)): JSON remains the storage
format, but a typed encoding goes into the hash - map keys sorted, floats in nano-units
by truncation, `-0.0` = `0`, NaN/Inf have separate tags. The same data therefore gives
the same `block_id` in any implementation and on any architecture.

`header_commit` includes the element, size, dimension, `atom_diameter`, `chemistry`
(basis, pseudopotential and valence of each element), `geom_version`, the CP2K build
fingerprint and the method parameters. The density file is not put into the block: it is
stored once in `blobs/<sha256>.wfn` (content-addressed storage), the header keeps only a
reference and the hash.

### 5.1.1 Hybrid signatures: the v2 address and the `pq` field (v23+, tx v6)

Since v23 a wallet address commits to **two** keys: Ed25519 and ML-DSA-65
(FIPS 204). A v1 address is 32 bytes `sha256("cp2k-addr-v1"|ed)` (62 characters);
a v2 address is 33 bytes `0x02 || sha256("cp2k-addr-v2"|ed|pq)` (63 characters).
Spending a v2 output needs both signatures: Ed25519 in the `witness` (as before)
and one `{"key","signature"}` entry in the transaction field `pq` - an ML-DSA-65
signature (1952 and 3309 bytes) over the `txid` bytes.

`pq` is witness data: it is not part of `txid`, the address provides authenticity.
An entry must therefore reproduce that address together with the witness Ed25519
key; an entry that answers no spent output is rejected, and the list is capped at
8 entries - one per spent address, not per input. An `m_of_n` policy may carry
`pq_sha256`, a commitment to the policy's own PQ key (the coordinator's),
independent of the participants: spending it needs the m Ed25519 signatures and
one entry with that key.

v1 outputs (32-byte address) keep the Ed25519-only rule, so one chain holds both
kinds. Exact rules, reason codes and vectors: [FORMAT](FORMAT.md).

### 5.2 Seed and the reproduction rule

```
seed(N)     = H(prev_id(N-1) || nonce)
geometry(N) = Canonical3(Generate(seed, n, dim, atom_diameter, composition, geom_version))

Canonical3 - truncation of every coordinate to 3 decimals (A), no rounding. The
generator uses float arithmetic (sqrt/pow/sums), and the last bits may differ across
architectures; dft_sha256 includes geometry, so a ULP difference would give another
block_id for the same geometry. Truncation removes this (like atom_diameter:
"2.560", truncation, not rounding).
```

A peer verifying block N regenerates the geometry from `prev_id` and `nonce` and
requires it to match `dft.json` (tolerance 1e-6 A). `nonce` is an ordinary 64-bit number,
not proof-of-work: it lets different workers compute different structures at the same
height.

### 5.3 Cost of a rewrite

Suppose block N is changed (a transaction removed, numbers substituted). Then:

1. `tx_root` or `dft_sha256` changes -> `block_id(N)` changes;
2. block N+1 gets another `prev_id` -> `seed(N+1)` changes;
3. the geometry of N+1 must change, the old `wfn` is invalid for it -> a new DFT is
   needed;
4. and by induction for all following blocks.

**Consequence.** Rewriting K blocks costs K DFT runs - as much as creating them. A master
signature does not change that: the key signs the new `block_id` just like the old one.

The newest block is protected only by the work of the next one (0 confirmations) - the
standard confirmation model; the rewrite cost grows with depth.

### 5.4 Header format

23 fields with fixed types; an extra or missing field makes the block invalid.

| Field | Purpose |
|---|---|
| `version`, `seq`, `system`, `composition`, `dim`, `n_atoms`, `atom_diameter` | block and generation parameters |
| `chain_id` | identity of the chain: the `block_id` of block 1 (v24), repeated by every later block; it is in every `txid`, so two chains of one element are different chains |
| `chemistry` | `{element: {basis, potential, valence}}` - the system chemistry; another basis/potential means another chain (v9) |
| `charge`, `multiplicity` | system charge (a chain property) and the block spin state (depends on n) - calculation input, not a node setting (v10) |
| `prev_id`, `block_id` | link and identity |
| `tx_root`, `dft_sha256`, `state_sha256` | commitments to transactions, results, density |
| `nonce`, `geom_version` | geometry reproducibility |
| `cp2k_version`, `cp2k_build`, `cp2k_params` | method and build |
| `created_at`, `state_path` | time and blob reference |

---

### 5.5 Block time and the adaptive schedule (v17, rules wired)

The history already has a per-block timestamp (`created_at`, part of `block_id`),
but nothing checked it. v17 makes it consensus data:

- a block's time must stay within one day of the previous block, strictly after
  the median of the last 11, and no more than 2 hours ahead of the local clock;
- the schedule stops being a function of height alone. The first 170 blocks keep
  the v16 staircase (2, 3, 4, 5 atoms); afterwards the chain moves in epochs of
  10 blocks and the expected `n` follows the measured block time: the cost of a
  block grows about as `n^3`, so the rule predicts `T(m) = T * (m/n)^3` for the
  neighbouring sizes and takes a step only when the neighbour is at least 15 %
  closer to the 10-minute target (in log terms). A decrease needs two slow
  epochs in a row, because cheaper work is the profitable direction to fake.

This is difficulty adjustment for a network whose "difficulty" is the size of
the molecule: more workers or faster hardware -> bigger clusters; a lone node
sits at the floor of 2 atoms and accepts slower blocks.

A block heavier than the schedule (`expected + 1`) is still valid - work done is
never thrown away - but at most one step, and such blocks are left out of the
epoch measurement so a generous miner cannot move the difficulty.

## 6. Registry

### 6.1 UTXO and integral units

Money is integers only: fractional arithmetic in consensus drifts and bypasses checks.
Emission per block is 50 000 000 units, the worker reward is 25 000 000, the default fee
is 100 000.

```mermaid
flowchart LR
    I["input: 50 100 000"] --> TX["transfer - Ed25519 signatures"]
    TX --> O1["25 000 000 -> worker"]
    TX --> O2["25 000 000 -> change"]
    TX -.->|"fee 100 000"| CB["coinbase of the next block"]
```

Transaction validity: inputs exist and are unspent, signatures match addresses, every
amount is a positive integer, the sum of inputs is not less than the sum of outputs. The
difference is the miner fee. The coinbase cannot exceed the subsidy plus the block fees;
its outputs mature after `COINBASE_MATURITY` blocks.

### 6.2 Mempool

Bitcoin-style policy:

- limit `MEMPOOL_MAX_TX = 2 000`; when full, the transaction with the lowest fee is
  evicted;
- a conflict (the same input) is replaced only by a transaction with a higher fee;
- up to `MAX_TXS_PER_BLOCK = 2000` transfers enter a block in descending fee order; the
  rest wait for the next block;
- the mempool is persistent, disk writes are debounced.

---

## 7. Acceptance

Checks run from cheap to expensive:

1. header schema, recomputation of `block_id`, `prev_id`, `tx_root`, `dft_sha256`;
2. regeneration of the geometry from `seed(prev_id, nonce)` and comparison with the
   block;
3. transactions: UTXO, signatures, fees, maturity, transfer limit;
4. blob: `sha256` of the state file;
5. DFT: read the `wfn` header, run the SCF from it, compare energy and observables with
   `dft.json`.

A peer verifies a foreign block the same way, including a full DFT recomputation.
Comparison tolerances: energy 0.02 eV, gap 0.01 eV, magnetic moment 0.05 uB, dipole
0.01 D.

---

## 8. Network

- **Gossip.** Masters ping each other (`/chain/height`), keep live ones at the top of the
  list and, when too few are alive, broadcast `GET /get_masters` (the answer contains
  live peers only). Workers learn masters through the same `get_masters`, and since a
  worker is a client without a port, it passes the live masters it knows together with
  a result submission. Worker registration is confirmed by a one-time nonce signature -
  otherwise a foreign address could be "occupied" and tasks withdrawn.
- **Catch-up and reorg.** The longer valid branch is chosen; when switching, transactions
  of the discarded branch return to the mempool. Every block of the branch passes a full
  check.
- **Blobs.** Densities live in a local content-addressed store and are downloaded from
  peers by hash; garbage from unaccepted blocks is removed.
- **CP2K build.** The build fingerprint is written into the header and is part of
  `block_id` - it shows what computed the block and makes it reproducible byte for byte.
  The build is not a gate: blocks of different builds may live in one chain, because
  every foreign block is verified by its own run from its `.wfn` - the SCF must converge
  within 3 steps and E/forces/gap/magnetic moment must match within tolerances (0.02 eV,
  etc.). A PC and a cluster with different CP2K therefore run one chain while the numbers
  agree. The standard network builds are listed in `CP2K_BUILD_EXPECTED`; your own are
  added via `CP2K_ALLOW_BUILD`, but that is report cosmetics only.
- **Checkpoints (in development).** A periodic `(height, block_id)` signed by a quorum of
  masters or anchored in an external timestamp gives finality to old blocks and lets a
  new node verify only the tail instead of the whole chain.

---

## 9. Security

| Attack | Defence | Residual risk |
|---|---|---|
| Invented numbers | energy and observables come from the master's run | - |
| Foreign or random wfn | SCF within 3 steps from the state | - |
| Geometry substitution | the master issues the geometry, comparison, physical minimum | the random mode does not promise a distribution |
| History rewrite | `seed(prev_id)`: K blocks = K DFT | 51 % of power |
| Emission through amounts | integers, positive outputs, coinbase <= subsidy + fees | - |
| Double spend | UTXO and Ed25519 signatures | - |
| Worker impersonation | proof-of-key (nonce + signature) | - |
| Flood | rate limits on issuance and acceptance, body limit, fee-based mempool | distributed flood |
| Garbage blocks from a peer | full verification, limits, quarantine | CPU spent on verification |
| Generator desync | `geom_version` in the header | update = new protocol version |

Ed25519 keys are stored encrypted (scrypt + encrypt-then-MAC); a transaction signature
is computed over `txid`, which does not include signatures, so substituting an output
after signing is impossible.

The transaction body carries the **chain identity** (`chain_id`): the `block_id` of
block 1 (v24), repeated by every header, so it is part of every `txid` and of the
signature. A node has one wallet and one address for all systems, so without this field a
transfer signed on one chain was valid on any other chain with the same UTXO. The element
name (`chain`, tx v3) was not an identity: every chain of Cu has it, so two independent Cu
chains accepted each other's signatures (audit 6e0b05f, M-01). Since v24 the identity is
derived from the data (block 1 carries zeros, its hash is the id), nothing is configured,
and an element name in `chain_id` is refused.

### 9.1 Transactions v2: policy outputs

The `version` field in the body is mandatory (`TX_VERSION = 6`) and is part of `txid`:
two formats of one payment cannot give one txid.

An output is `{value, policy}`, where `policy` is a small descriptor with these types:

| policy | Who can spend |
|---|---|
| `{"type":"p2pkh","address":"dft1..."}` | the private key owner (a bech32 address, v1 or v2) |
| `{"type":"m_of_n","m":2,"keys":["<key hex>", ...]}` (may carry `pq_sha256`) | m signatures out of n (n <= 15) |
| `{"type":"timelock","not_before":H,"inner":<policy>}` | via `inner`, but not before height H |
| `{"type":"hashlock","hash":"<sha256>","inner":<policy>}` | knows the preimage (32 bytes) and passes `inner` |
| `{"type":"or","branches":[<policy>, ...]}` | any ONE branch (the witness carries `branch`) |

An `or` may sit under a `timelock`/`hashlock` wrapper (`timelock{or{a,b}}` is a
shared vesting account): the single `branch` index belongs to that `or`. A second
`or` anywhere on a path - directly nested, or under a wrapper inside a branch -
is refused: one index cannot address two `or`s (v19 for the direct case, v20 for
any depth).

An input carries `witness` - a list of `{key, signature}`; the Ed25519 signature hangs
on `txid`, which covers the whole body (all inputs and outputs) and `chain_id`. Signatures
and keys do **not** enter `txid` (otherwise a signature would depend on itself).

This is not a stack interpreter: every type has exactly one verification rule, no loops,
no stored state, no "non-standard but valid" transactions - anything outside the schema
makes the block invalid. Limits: 512 inputs/outputs per tx, 15 keys in a multisig,
timelock nesting depth <= 4.

`timelock` is vesting and conditional deposit built from primitives (the escrow
service itself is not part of the protocol): the recipient (or a multisig) cannot spend
before height `not_before`. Arbitration and the "real money <-> DFT" exchange remain
outside the protocol, as decided.

### 9.2 Atomic swap (HTLC)

`hashlock` + `or` give the classic HTLC: the recipient claims by secret, the sender
refunds by timelock.

```
Alice (Cu) locks 10 DFT:
  or( hashlock(H, p2pkh(Bob)),
      timelock(T1, p2pkh(Alice)) )

Bob (Fe) locks 5 DFT:
  or( hashlock(H, p2pkh(Alice)),
      timelock(T2, p2pkh(Bob)) ),   T2 < T1
```

Alice claims Fe by revealing the preimage (it lands in the witness of her claim
transaction and becomes public). Bob sees the preimage in the Fe block and claims Cu
before T1. If one side stays silent, the other refunds after its own timelock.
`preimage` and `branch` are witness data: they are not part of `txid` and are checked by
policy (`sha256("cp2k-htlc-v1\0" + preimage) == hash`).

Limits: atomicity is probabilistic (reorgs), so T1/T2 are set with a height margin; the
swap protocol itself (exchanging H, monitoring both chains, who reveals the secret when)
is outside consensus.

---

## 10. Economics

Emission is fixed per block and does not depend on difficulty. The subsidy is split
between the master and the worker (`consensus.coinbase_split`, currently 50/50 at the
starting size); mempool fees go to the master.

**Important:** consensus checks only the coinbase sum (<= subsidy + fees). The master
pays the worker's share by its own policy: the worker address is not fixed in the block.
The worker sees the payment after the block (`_check_reward_in_chain`) and may choose
another master; the protocol does not guarantee it - a deliberate decision, not a gap
(see AUDIT, F-07/M-05). The cost of a history attack is proportional to the number of
rewritten blocks and equals the cost of their honest production; there is no external
energy spend - the work becomes a dataset. The value of the network grows with data
quality and volume, not with hash rate.

---

## 11. Limitations and development

- **Syncing a long chain.** Full verification requires DFT for every block. The solution
  is checkpoints and a trusted snapshot with a signature quorum.
- **Finality.** Currently probabilistic (confirmation depth). Quorum checkpoints will
  make it deterministic.
- **Templates.** A template goes into the block and takes part in consensus; different
  templates on different masters are different samples, not a fork.
- **Privacy** of transactions and structures is not provided.
- **Scale.** One calculation per block; growing N increases the block cost
  superlinearly.

---

## Appendix A. Size schedule

Stage `s` corresponds to a cluster `n = start + (s-1)*formula`; the number of blocks per
stage is `B(s) = base * s^1.5` (`base = 10`, `exponent = 1.5`). Growth faster than linear
reflects the growing number of local minima with system size.

| System | Stage for n | Blocks per stage | Total blocks up to n |
|---|---|---|---|
| Cu, n = 55 | 54 | 3 968 | 83 741 |
| Cu, n = 200 | 199 | 28 072 | 2 220 543 |
| Cu, n = 2000 (cap) | 1999 | 893 756 | 715 094 595 |

The numbers are exact sums over the discrete schedule (an earlier revision gave 85 710
for n = 55: that was the integral estimate `int 10*s^1.5`, not a sum).

`max_atoms = 2000` is the cap on the CLUSTER SIZE, not on the number of blocks: after it
stages continue with n = 2000 and the same 50 000 000 subsidy per block. This is a
deliberate decision: "per block" emission does not limit total supply, and moving to
halving/stopping is a separate protocol fork, not a current rule.

Dimensions alternate: `DIM_CYCLE = (3, 2)` - half of the tasks are 3D, half are flat. The
schedule and the cycle are protocol constants, not settings: different values on
masters produce blocks of different sizes at one height.

---

## Appendix B. Protocol constants

| Constant | Value |
|---|---|
| `BLOCK_VERSION` | 24 |
| `TX_VERSION` | 6 (the body carries the forkid `chain_id`; `pq` is witness data) |
| `GEOM_VERSION` | 4 (coordinates canonicalised to 1e-3 A) |
| `COINBASE_VALUE` / `REWARD_VALUE` | 50 000 000 / 25 000 000 |
| `DEFAULT_FEE` (wallet policy, not consensus) | 100 000 |
| `COINBASE_MATURITY` | 1 block |
| `MAX_TXS_PER_BLOCK` / `MEMPOOL_MAX_TX` | 2 000 / 2 000 |
| `RESTART_VERIFY_SCF` | 3 steps |
| Geometry tolerance | 1e-6 A |
| Peer comparison: E / gap / mag / dipole | 0.02 eV / 0.01 eV / 0.05 uB / 0.01 D |
| `MIN_ATOM_DISTANCE_ANG` / `MIN_DIAMETER_ANG` | 0.5 A |
| CP2K profile (`cutoff`, `rel_cutoff`, `eps_*`, `max_scf`, cell, solver) | consensus, checked at a peer |
| `chemistry` (basis, pseudopotential, valence) | consensus v9: in the header and `block_id`, one per chain |
| `mpi_ranks`, `omp_threads`, `print_level` (v8) | **local node execution**, not written to the block |
| `DIAMETER_DECIMALS` | 3 (string `"2.560"`, truncation) |
| `READY_QUOTA_PER_HOUR` / `TOTAL` / `PER_IP` (node policy) | 12 / 60 / 24 |
