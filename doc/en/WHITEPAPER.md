# CP2K-MACE: an immutable decentralized blockchain database of verifiable density functional theory calculations

**Papa** · CP2K-MACE project · Protocol version v32

> [README](../../README.md) · [Consensus](CONSENSUS.md) · [Format](FORMAT.md) ·
> [Threat model](THREAT_MODEL.md) · [Audit](AUDIT.md) · [Measurements](MEASUREMENTS.md) ·
> [Publishing](PUBLISHING.md)

---

## Abstract

Density functional theory (DFT) is the workhorse of modern computational
materials science, chemistry and biophysics: it supplies the energies, forces
and electronic observables on which structure prediction, reaction modelling
and machine-learned interatomic potentials depend. Yet a single converged DFT
calculation can consume hundreds of core-hours, and the aggregate cost of the
millions of calculations required for statistically meaningful datasets
exceeds the resources of any single laboratory. Two consequences follow.
First, most published calculations are expensive to re-run and therefore
rarely reproduced independently; numerical settings (basis, cut-off,
integration grid, smearing, cell) are often under-documented, so the same
nominal level of theory can yield different numbers in different hands.
Second, the data that do exist are dispersed across private archives and
supplementary material rather than accumulated in a single, citable,
append-only record.

This paper describes CP2K-MACE, a permissionless network that turns that
record into an **immutable, decentralized, open blockchain database of DFT
calculations**, extended by independent, mutually distrusting nodes on
ordinary computers, clusters and supercomputers. A calculation is proposed by
a *master* as an unsigned template; a *worker* performs the calculation with
CP2K and submits the resulting electronic state; the master does not trust the
submitted numbers but re-runs CP2K from the state itself and commits only
verified results into a UTXO blockchain. A cryptographic commitment binds the
geometry (drawn deterministically from the template hash), the numerical
profile, the payout address and the chain position of every calculation, so
neither a worker can forge a result nor a master can steal the worker's
reward. Fork choice is governed by CP2K-verified work, and every block is
independently re-checkable by any participant from its header and state file
alone. To align incentives, the protocol issues a native cryptocurrency: a
worker is paid the fixed block subsidy for each accepted calculation and
community members may purchase coins on the open market, funding further
mining. The accumulated verified results form a training corpus for the MACE
interatomic potential, which can in turn propose and pre-screen new structures
for the database. We give the full protocol, its threat model and security
argument, the economic design, and the expected practical impact for MACE-based
materials modelling.

**Keywords:** density functional theory · blockchain · decentralized
computing · verifiable computation · reproducibility · machine-learned
interatomic potentials · MACE · CP2K

---

## 1. Introduction

### 1.1 The problem: DFT is necessary, expensive and hard to reproduce

DFT in the Kohn–Sham formulation is the standard first-principles method for
predicting the electronic structure of matter at a cost that scales as the
cube of the number of atoms with a plane-wave or local-orbital basis
[1,2,23]. It is indispensable in research: properties of catalysts, defects in
semiconductors, clusters of transition-metal oxides, adsorption energies and
finite-temperature free energies are all routinely computed from first
principles, and the resulting data feeds the construction of machine-learned
interatomic potentials (MLIPs) [3,4].

Three limitations are structural rather than incidental.

1. **Cost.** A converged calculation of a few dozen atoms may take hours to
   days of CPU time; a systematic study of a material requires tens of
   thousands of such calculations. The barrier is high enough that independent
   groups cannot reproduce each other's databases, and journals rarely have the
   means to ask for re-execution.
2. **Reproducibility.** DFT is an approximation whose result depends on
   numerous numerical choices — basis set, plane-wave cut-off, auxiliary
   grids, convergence thresholds, treatment of the periodic cell and of
   electronic smearing. Inter-code deviations of a few kcal/mol are well
   documented even for identical stated level of theory [5]. Without the
   complete numerical record and the possible outcome of re-running it
   independently, a reported number is difficult to trust.
3. **Fragmentation.** Even when data are shared, they live in separate project
   archives (e.g. Materials Project [6], OQMD [7], AFLOW [8]) with different
   chemistry, conventions and access terms. There is no common append-only
   ledger in which each entry is both the description of a calculation and the
   proof that it was performed.

### 1.2 The proposal: a decentralized open database

We address all three limitations in the same way: by making the database of
DFT calculations *decentralized* and *immutable*. The database is a blockchain.
Each block commits to one calculation: the composition and geometry of the
system, the full CP2K input profile, the resulting electronic state file,
telemetry, and a coin transfer paying the worker. Because the database is
maintained by independent nodes rather than by a single operator, no one can
silently alter or delete an entry, and any participant can audit the entire
history by re-executing it.

Decentralized computation is what makes this economically viable. Instead of
one group paying for a supercomputer, *any* node — a laboratory workstation, a
university cluster, a data-centre allocation — can pull a calculation, run it,
and have its result accepted into the chain. Because many independent nodes
work in parallel, the database grows faster and at lower marginal cost than
any single centre could achieve. The network is open: joining requires no
permission, only the software and a CPU.

### 1.3 Incentives: a native coin

Volunteer computing has shown that donated cycles can solve very large
problems [9,10], but sustained contribution needs an incentive. CP2K-MACE
introduces a native cryptocurrency as an integral part of the protocol, not as
an add-on:

- **Workers earn coins for verified calculations.** Each block carries a fixed
  coinbase subsidy; half of it goes to the `worker_address` committed in the
  calculation's template, and the remainder plus transaction fees goes to the
  master that assembled the block. Payment requires the master's CP2K
  re-run to succeed: a worker is paid for verified work, never for a claimed
  number.
- **The coin is scarce and conserved.** Supply is integer base units governed
  by fixed, auditable consensus rules (UTXO model, no floating point, no
  per-address minting). The block subsidy is the only issuance rule; changing
  it requires a protocol change.
- **Community members can buy coins.** Researchers, laboratories and
  companies that benefit from the database can purchase coins on the open
  market and later spend them, or simply hold them; the demand this creates
  is the market price that rewards miners today in exchange for the work
  already committed. Buying a coin is economically equivalent to
  pre-purchasing verified DFT data, and it funds further mining by enthusiasts
  and small operators without any central grant.

### 1.4 Contributions

This paper specifies CP2K-MACE as a complete protocol and states its design
rationale. The contributions are:

1. A **zero-trust result protocol**: workers submit the CP2K wavefunction
   file rather than a number; masters restart CP2K from that density and
   recompute all observables, accepting a result only after three (OT) or six
   (SMEAR) SCF steps within the template's exact numerical profile.
2. A **deterministic geometry commitment**: the structure of a calculation is
   a canonical draw of the template hash, so no worker chooses the geometry
   and a rewrite of the chain requires re-doing real DFT work.
3. A **CP2K-verified fork choice** in which the heaviest branch is measured
   by verified work (Σ n³) above the common ancestor and verified from the tip
   downward, removing the reorg-without-recomputing attack surface of purely
   structural chains.
4. An **incentive-compatible economy**: fixed subsidy, payout address inside
   the template hash, a novelty rule and per-size quotas that price the
   scarcity of useful data.
5. A concrete plan for the **MACE application**: the verified records form a
   curated training corpus for the MACE interatomic potential, closing a loop
   in which the network mines the very data that the potential needs.

### 1.5 Outline

Section 2 positions the work relative to volunteer computing, blockchains with
"useful work" and atomistic databases. Section 3 gives the system overview
and the threat model. Section 4 describes how masters issue tasks. Section 5
describes how workers compute and submit. Section 6 describes how masters
verify results. Section 7 describes the chain, consensus and synchronisation
between masters. Section 8 details the economics. Section 9 analyses security.
Section 10 discusses practical application with MACE. Section 11 states
limitations and future work, Section 12 concludes. Appendix A lists the
consensus constants.

---

## 2. Related work

### 2.1 Volunteer and decentralized computing

BOINC [9] federates volunteer computing projects and successfully
supplied millions of CPU-years, and Folding@home [10] demonstrated
distributed molecular-dynamics simulations at unprecedented scale. These
systems rely on a trusted project server that issues work units, stores
results and performs (or delegates) validation; the record of what was
computed is kept by the project, not by a decentralized ledger. Cloud and
HPC resource pools add further examples of pooled computation, but without an
independent audit trail. CP2K-MACE retains the *worker template* model of
distributed jobs, replaces the trusted server with a permissionless set of
masters that verify each other, and makes the record of every unit a
block on a public chain.

### 2.2 Blockchains and incentive mechanisms

Bitcoin [11] introduced the proof-of-work blockchain and Nakamoto consensus;
Ethereum [12] generalised the state machine to a smart-contract platform and
defines the UTXO/account models in detail [13]. A family of proposals
attempts to tie mining to useful computations: Primecoin mines prime chains,
CureCoin and FoldingCoin reward Folding@home contributions, and protocols such
as TrueBit [14] and verifiable computation systems verified outsourced work
cryptographically (SNARK-based proofs and the "verification game"). General
proofs of arbitrary quantum-chemistry code are, however, not feasible in
practice: the prover cost is orders of magnitude larger than the computation
itself. CP2K-MACE therefore adopts a **direct re-execution** model — the
verifier itself runs CP2K from the submitted electronic state — and uses a
secondary consensus mechanism (verified work) rather than a proof-of-proof.

### 2.3 DFT databases and reproducibility

Materials Project [6], OQMD [7] and AFLOW [8] provide large computed
databases but are centralised in curation and access, with calculations
produced by one group or by submitted workflows. The problem of
reproducibility across codes and settings is documented by [5]. CP2K-MACE
differs in three ways: the geometry and numerical profile of every calculation
are cryptographically fixed, the state file is kept so that re-verification
is cheap (seconds of SCF, not a full calculation), and the database grows by
independent workers paid to contribute.

### 2.4 Machine-learned interatomic potentials

MLIPs map atomic neighbourhoods to energies and forces; starting from
Behler–Parrinello [15] and graph networks [16,17], the MACE architecture [3]
achieves state-of-the-art accuracy and is the basis of the MACE-MP-0
foundation model [4], trained on large DFT corpora. Their principal
limitation is the cost and coverage of the underlying DFT data; Section 10
discusses how the verified records of CP2K-MACE address this.

---

## 3. System overview

### 3.1 Roles

**Table 1.** Roles in the network.

| Role | Responsibility | Key material |
|---|---|---|
| **Master** | Keeps a chain, issues templates, verifies results, assembles blocks, synchronises with peers, serves the admin API | node transport key (separate from wallet) |
| **Worker** | Pulls templates, runs CP2K, keeps finished results in a local outbox, submits them to any master | node transport key (or wallet key in legacy wallet mode) |
| **Wallet** | Holds hybrid Ed25519 + ML-DSA-65 keys and signs coin transfers | wallet key |
| **Panel** | Operator interface over the master and local processes | — |

A master is *not* a trusted authority: any node can act as a master, every
master verifies the chain itself, and any master can verify any result. A
worker is *not* trusted either: its numbers are never written into a block
without recomputation.

### 3.2 Protocol flow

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

A **template** is an unsigned offer containing all the data a worker needs to
perform a calculation and all the data the master needs to verify it:

```
{ version, system, composition, dim, n_atoms, nonce, base_id,
  worker_address, geom_version, cp2k_params, template_hash }
```

`template_hash` is the hash of every other field. In protocol v32 there is a
single template format (`version: 3`), in which both `geom_version` and the
complete `cp2k_params` profile are part of the body and thus of the hash;
legacy v1/v2 formats are not accepted. Because anyone may issue a template and
anyone may submit its result, the network needs no central task record: the
acceptance procedure re-derives everything from the template itself.

### 3.3 Goals and threat model

**Assets:** the chain and its UTXO set; the accumulated dataset; coins; the
master's CPU, disk and network; the worker's CPU time and its reward.

**Adversaries:** a worker that lies about energies or uploads a foreign state;
a master that steals the worker's reward, withholds payment, serves a forged
block or fills the chain with cheap invalid work; a peer that sends malformed
data or floods requests; a stranger claiming another worker's public id.

**Properties the system must guarantee:**

- **P1 (verified physics).** A block is accepted only after its physics was
  recomputed by the accepting node, and a worker is paid only for a template
  whose payout address it controls.
- **P2 (portable work).** A worker can compute a template without revealing
  private keys and can move a finished result between masters without
  recomputing CP2K.
- **P3 (sound money).** Coins are integer, conserved between blocks and
  spendable only by their owner.
- **P4 (determinism).** Any node with the same files reaches the same block
  hashes and the same UTXO root.
- **P5 (bounded cost).** The network runs on commodity hardware, and losses
  caused by an adversarial peer are bounded by policy (quotas, quarantine,
  deadlines).

Section 9 states how each property is enforced.

---

## 4. Task issuance by masters

### 4.1 Templates as self-contained offers

A master issues a task by publishing a template through `/get-template`. The
template fixes everything that defines the job:

- **system and chemistry** — the element, composition, charge and spin
  multiplicity rule, and the CP2K basis/potential set of the chain;
- **size** — `n_atoms` and the dimensionality `dim`;
- **geometry seed** — the template hash itself;
- **numerical profile** — the complete `cp2k_params`, with the Hamiltonian and
  the allowed profile floor (Section 4.2);
- **chain binding** — `base_id`, a recent block against which the work is
  ordered;
- **payment** — `worker_address`, the address that will receive the worker
  reward.

The template is *unsigned*: no master signature is needed, and no master can
therefore censor another's templates. Hashing the body yields `template_hash`,
which binds all the fields together and into the block header (Section 7.1).

### 4.2 Numerical profile and the Hamiltonian

The consensus fixes the Hamiltonian — PBE-D3(BJ) [18,19], the basis and
potential of the chain's chemistry, WAVELET/PERIODIC NONE electrostatics, the
cell/vacuum rule, and the charge and multiplicity rule — and imposes a
quality floor. Within that floor the issuing master chooses a validated
numerical profile (`profile_valid`):

- plane-wave cut-off 600–800 Ry and relative cut-off 50–100;
- `eps_default ≤ 1e-10`, `eps_scf ≤ 1e-5`;
- cell padding `box_padding` 5–12 Å and minimum cell size 12–24 Å;
- a whitelisted set of OT keys, or a validated final SMEAR solver with
  `smear_temperature ≤ 300 K`.

The worker can reject a template that violates the profile floor *before*
spending CPU time, but cannot modify it: `cp2k_params` enters the template
hash. A SMEAR profile is a validated final solver; the total energy it defines
is the finite-temperature free energy at `smear_temperature`, including the
electronic entropic term −T·S, and the profile hash binds the temperature
(300 K is the consensus cap). The solver's local preparation ladder is never
submitted (Section 5.2).

### 4.3 Geometry is a deterministic draw

The geometry is not chosen by the worker, nor stored as a list of coordinates
in the template. Instead it is derived from the template:

```
template_seed = int(sha256("cp2k-template-seed-v1\0" + template_hash bytes))
geometry      = Canonical3(Generate(template_seed, n_atoms, dim, cfg))
species       = deterministic shuffle from composition and template seed
```

`Canonical3` truncates coordinates to 10⁻³ Å, and the seed has no dependency
on the chain head, so the draw is stable for as long as the template hash is
the same. The generator is selected by the block's `geom_version`:

- **7** (`geometry_v301`) — the earlier scatter sampler, retained for old v7
  blocks;
- **8** (`geometry_v8`) — the compact bounded sampler and default for new
  templates: atoms inside a bounded ball or ellipse, cells around 12–15 Å,
  chemistry-aware bond lengths based on covalent radii; for CuO (n=2) the
  bond is about 1.8 Å; homonuclear trimers are kept scalene (sides differ by
  at least 3 %);
- **9** (`geometry_v9`) — fragment-mode compact sampler, opt-in: independent
  v8 molecules (H₂O, CO₂, …) at van der Waals separations, falling back to
  v8 elsewhere.

Because the structure is a function of the hash, changing the payout address,
the base, the geometry version or any parameter of the profile changes the
hash and with it the structure. The header's `atom_diameter` is not a free
setting: it is derived from the drawn structure (`draw_diameter`, twice the
farthest atom–centroid distance, canonical three-decimal string), and
peers recompute it and reject mismatches.

### 4.4 Schedule, quotas and novelty

Task issuance is shaped by three consensus mechanisms that keep the database
useful and prevent flooding:

- **Timing and size schedule.** The expected cluster size follows the measured
  block time: a target of 600 s per block, epochs of ten blocks, a one-atom
  step, a 15 % margin, growth after a fast epoch and a decrease only after two
  slow epochs. `created_at` is consensus data: strictly after the median of
  the last (up to) 11 blocks, within one day of the previous block and at most
  two hours ahead of the local clock.
- **Size quotas.** A size closes when the number of accepted results for it
  reaches `min(80, round(10·s^1.5))`, where `s = (n − n₀)/step + 1` and
  `n₀ = max(2, formula_size)`; for Cu this gives 10, 28, 52 and 80 results for
  n = 2…5. The floor for a block is the first open size at or above the
  scheduled size.
- **Novelty.** A structure fingerprint (composition, charge, multiplicity and
  sorted interatomic distances by element pair, tolerance 0.1 Å) must be new
  in the chain prefix and in offers and results in flight. Duplicates are not
  paid.

Among the first three open sizes a master applies local policy (50/25/25) to
spread work; this choice is not consensus and does not affect validity.

---

## 5. Computation and submission by workers

### 5.1 The worker lifecycle

A worker authenticates to a master with a one-time challenge signed by its
node key (or by the wallet key in legacy wallet mode), receives a session and
sends heartbeats every 30 s. `worker_id` is public; the session is the
credential for `/get-template`, `/heartbeat`, `/submit-template-result` and
state tickets. One wallet may run several workers identified by their node
keys, bounded by `max_workers_per_address`.

The computation proceeds as follows:

1. pull a template from a master;
2. rebuild species and geometry from `template_seed(template_hash)` and the
   template's `geom_version`;
3. run CP2K with the template's exact `cp2k_params`;
4. check the result locally (SCF convergence, observables, absence of a
   WAVELET boundary warning);
5. upload the state file to the master through `/submit-state`, authorised by
   a one-time ticket;
6. submit the result (template, geometry, species, `state_sha256`, telemetry)
   through `/submit-template-result`.

The worker keeps a local **outbox**. It uploads the state to the master it is
about to ask and submits the result there; if that master is busy,
unreachable or refuses the result for a temporary chain reason, the next
master is asked with the same local state file. No second CP2K run is needed.
Thus work already done is never lost to a master's downtime, and several
masters can compete to include a result.

### 5.2 The local SCF ladder

The template fixes the solver of the final state, not the path by which the
worker reaches it. A worker's own SCF ladder is a local execution policy and
not consensus: baseline OT DIIS, OT DIIS FULL_ALL, SMEAR preparation, OT CG
variants, and a consensus polish, each with a share of the template deadline.
The final state is always checked against the template profile. A state that
fails the local check is reported as an SCF failure instead of being uploaded
and rejected. A run that reaches `max_scf` is continued from its state with
`max_scf` doubled; a flat SCF tail is not treated as divergence unless the
residual is growing. If the residual does not improve on the best value of the
current rung (by at least 1%) for ten consecutive SCF steps, the worker cancels
the calculation (`reason=no_convergence`), abandons the template without trying
the remaining ladder rungs and requests a new template from the master.

### 5.3 Rejected outcomes

Results whose CP2K log contains the WAVELET boundary warning (`Density non-zero
on the edges of the unit cell: wrong results in WAVELET solver`) are rejected
both by the worker and by master/peer verification, even though CP2K may exit
with code 0: with a too-small cell the numbers are meaningless. The cell rule
enforces `box_padding ≥ 5 Å` and `min_cell_size ≥ 12 Å`.

A deadline cancels runs that make no progress; because the draw of one size
can be much more expensive than another, the deadline protects the worker
against pathological cases.

---

## 6. Verification of results by masters

### 6.1 Zero trust: state instead of number

A worker submits not a number but the CP2K restart wavefunction
(`−RESTART.wfn`) together with telemetry (energy, gap, magnetic moment). The
master streams the file to disk, hashes it, and runs its own CP2K **from that
density** on the template geometry with **the exact `cp2k_params` profile from
the template hash**. The master then requires:

- **SCF convergence within three steps** (`RESTART_VERIFY_SCF`) for an OT
  profile, or **six steps** (`RESTART_VERIFY_SCF_SMEAR`) for a SMEAR profile
  (CP2K rebuilds smeared occupations on restart and needs a few more steps at
  the 300 K cap);
- **observables taken only from the master's own run** — energy, forces, gap,
  magnetic moment, dipole and charges are read from the verifying CP2K output,
  never from the worker's message;
- **state consistency with the system** — basis size (`nao`), spin channels
  and the number of occupied columns (`n_occ + added_mos` per spin for SMEAR);
  a corrupt, foreign or too-small-cell state is refused;
- **binding of the state** — the file written into the block is exactly the
  file that was verified (`state_sha256`).

A worker cannot get paid for a number: a wrong state either fails to converge
within the step limit or produces different observables. A busy verifier
does not destroy work, because the worker keeps its outbox and retries or asks
another master.

### 6.2 The acceptance procedure

A template result contains the template, geometry, species, `state_sha256`,
energy telemetry and the isolated-atom map for the first computed block. Any
master accepts it without a task record, by checking:

1. template shape/hash and the payout address;
2. that `base` is an ancestor and within 10 blocks (`TEMPLATE_WINDOW_BLOCKS`);
3. that geometry and species are the template draw for its `geom_version`;
4. that `n_atoms` and `dim` are valid and the size quota is open;
5. that multiplicity follows the deterministic rule (`protocol/spin.py`) and
   the structure fingerprint is new in the chain prefix and in the queue and
   offers in flight;
6. that CP2K from the submitted state converges within 3 steps (OT) or 6
   (SMEAR) with the exact header profile, that energies, forces and
   observables pass the tolerances, and that the WAVELET warning is absent;
7. that the coinbase pays `worker_address` exactly `REWARD_VALUE` as a plain
   `p2pkh` output and the remainder to the assembler.

Accepted results are queued until a block can be written; the queue is
re-checked against the fresh chain before assembly. A result accepted by one
master may be delivered to another while its base is fresh. Acceptance is
limited per worker, per IP and per node — new keys have a smaller pool (two
per hour), with history persisted in `results/workers_history.json` and
rebuilt from the chain if the file is missing.

### 6.3 Verifying a block from its header

Because geometry is a draw of the template hash, a third party can verify a
block using only its header, the referenced state file and a CP2K
installation. From a header alone every node can:

1. check the header field set, `block_id`, `prev_id`, `tx_root`,
   `dft_sha256` and the schema;
2. rebuild the template from the header and check `template_hash`;
3. recompute species and geometry from `template_seed(template_hash)` using
   the header's `geom_version`;
4. check that the header diameter equals `draw_diameter(geometry)`;
5. check the base window and novelty against the chain prefix and the quotas;
6. run CP2K from the referenced state with the header's `cp2k_params` and the
   profile's step limit (3 OT / 6 SMEAR), then compare the observables.

This is the precise sense in which the database is **independently
reproducible**: every entry carries enough information to be re-executed and
checked by anyone, and verification costs seconds to minutes rather than a
full calculation.

---

## 7. Blockchain, consensus and synchronisation

### 7.1 Blocks and the genesis

Block 1 is the **consensus genesis**, a plain header built from the node
configuration (system, composition, chemistry, charge, multiplicity, atom
diameter) with fixed `GENESIS_NONCE` and `GENESIS_TIME`, no DFT, no state
file and no coinbase. Its `block_id` is the chain identity (`forkid`): two
chains of the same element with different parameters are different networks.

Every later block is a **template block**. The header has 26 fields: the 23
common ones (`version`, `seq`, `system`, `composition`, `chemistry`, `charge`,
`multiplicity`, `n_atoms`, `dim`, `atom_diameter`, `prev_id`, `created_at`,
`state_sha256`, `state_path`, `cp2k_version`, `cp2k_build`, `cp2k_params`,
`tx_root`, `utxo_root`, `nonce`, `dft_sha256`, `geom_version`, `block_id`)
and three template fields:

- `template_hash` — hash of the template body;
- `base` — a recent block id the work is ordered against;
- `worker_address` — the payable address that receives the worker reward.

A base is valid while it is an ancestor and `seq(block) − seq(base) ≤ 10`. A
result computed against a recent base can therefore be included in any later
block while the base is fresh, even if new blocks arrive in the meantime;
this is what allows parallel work without losing results.

The block archive carries `header.json`, `dft.json`, the transactions
(`tx-<i>-<type>.json`) and the state blob by reference (`blobs/<sha>.wfn`).
`tx_root` is a Merkle root of transaction ids; `utxo_root` is a Patricia-trie
root of the unspent set *after* the block; `dft_sha256` is the hash of
`dft.json`.

### 7.2 Signatures and addresses

Keys are hybrid: Ed25519 [20] + ML-DSA-65 (FIPS 204) [21]. A payable address
is bech32 [22] `dft1…`, 33 bytes:

```
0x02 || sha256("cp2k-addr-v2" + ed25519_public + ml_dsa_65_public)
```

Spending a `p2pkh` output requires both signatures. Transactions carry
`version = 8` and `forkid = block_id(block 1)`; both enter `txid` and the
signature, so a signed transaction cannot be replayed on another chain.
Witness data (signatures, keys, `branch`, `preimage`) is not part of `txid`.

### 7.3 Why rewriting history is expensive

Rewriting K blocks requires K new `block_id`s, K new template draws and K new
DFT runs. The geometry of each block is a draw of its own template hash, so
changing a header breaks its draw; the header, template hash, base, payout
address and profile are all inside `block_id`, and the next block links to it
through `prev_id`. Structural rewriting is therefore impossible without
either valid state files or recomputation, and the state files themselves are
checked by CP2K.

### 7.4 Fork choice by verified work

A branch is ranked only by **CP2K-verified work**, defined as Σ n_atoms³ over
blocks strictly above the common ancestor; a node counts only blocks verified
locally. The branch is verified from the **tip downward** (`remote,
remote−1, …`): once the verified work strictly exceeds the node's own verified
work above the ancestor, the branch is applied (only checked heights marked
verified) and the lazy verifier continues the remainder of the branch to its
end. If even the branch's total *claimed* work is not above the node's
verified work, no CP2K is spent — a longer but lighter branch never wins.

There is no absolute reorg window and no separate newborn/stale reset: a long
branch, a newborn with one block and an adult chain all pass one work gate —
a streaming structural/money precheck of the whole branch without state blobs,
byte binding, then CP2K verification from the tip downward, with rollback to
the ancestor only after a verified work win. The old branch is saved
(`rollback.json`); a proven lie in a later unchecked block discards the fake
branch and restores the saved one without re-running CP2K. A tie keeps the
current branch. A peer that fails to provide a blob is quarantined
(`peer did not give blob`); the lazy verifier counts faults per branch (tip
`block_id`) and, after `MAX_TRANSIENT_TRIES`, drops the unverified tail or
restores the saved branch.

**Local money finality** (wallet policy, not consensus) is tracked by
`dft_finality` in `src/wallet.json` (`block` default, `warn`, `off`). A UTXO is
final for a wallet only when its creating block and the ancestry to genesis
are contiguously CP2K-verified on that node (`chain/finality.py` over
`dft_status.json`); above it, it is "confirmed, DFT not verified"
(`awaiting_dft`), and under `block` it is neither credited nor spent. Consensus
UTXO rules do not change: each master decides for itself.

### 7.5 Synchronisation and transport

Masters synchronise blocks over HTTP, accept pushes, announce new heights and
gossip peer addresses. A peer proves its node key with a signed
`/secure/hello`, and candidate addresses are filtered against link-local and
metadata ranges. Blocks are re-verified lazily and an unverified tail is
dropped when a block is proven invalid.

Transport encryption is mandatory off loopback: requests are sealed with
X25519 + HKDF-SHA256 + AES-256-GCM with a replay guard (AAD binds from/to,
method, path and time). Keys are pinned on first contact (TOFU); a rebuilt
peer key is replaced only by an explicit re-pin (`master-cli peers rekey`,
worker trust rekey, or the panel). `/submit-state` is the only streamed binary
path; it is authorised by a one-time ticket or loopback and never exposes a
session. The node transport key is separate from wallet keys and is not
derived from a wallet seed.

---

## 8. Economic model and incentive design

### 8.1 The UTXO registry

Coins are integer base units; no floating point is used anywhere. A
transaction spends outputs by `(txid, vout)` and creates `{value, policy}`
outputs. Policies are `p2pkh`, `m_of_n` (n ≤ 15), `timelock`, `hashlock` and
`or` (N ≤ 4); there is no scripting VM and no "non-standard" output: an
unknown field makes the transaction invalid. Fees are inputs minus outputs.
The mempool is node-local and bounded by count and bytes; a transaction is
checked for shape and UTXO validity, conflicts are replaced only by a strictly
higher fee, and cheap transactions are evicted when full. Transactions are
pushed to peers and pulled by them through the public `/tx/*` routes, and
every node re-validates a received transaction by the same rules.

### 8.2 Issuance and payment

The block subsidy is fixed at `COINBASE_VALUE = 50 000 000` base units. The
template's `worker_address` receives `REWARD_VALUE = 25 000 000` as a plain
`p2pkh` output; the assembler receives the remainder plus transaction fees
(if the worker address is also the assembler, both outputs go to that
address). Coinbase outputs mature after `COINBASE_MATURITY = 30` blocks. There
is no halving rule active: changing emission is a protocol change.

Formally, for block *b* with subsidy *S* and fees *F*:

```
worker_reward(b) = R                    (R = 25 000 000, fixed)
assembler_reward(b) = (S − R) + F(b)
```

subject to the consensus check that a coinbase output of exactly `R` goes to
`worker_address(b)` as `p2pkh`.

### 8.3 Where the value comes from

The coin is valuable because the database is valuable: verified DFT entries
with a complete numerical profile are directly useful to researchers and to
MLIP training (Section 10). Community participants — laboratories, groups,
companies, individuals — **purchase coins on the open market** with fiat or
other assets; the resulting price compensates workers and masters for the
verified work they have already contributed. This closes the incentive loop:

1. a worker performs a calculation and is paid in coins;
2. the coins are bought by users of the database, who thereby pay for the
   data;
3. the price rewards further mining by enthusiasts and small operators, which
   grows the database;
4. a larger, more useful database raises demand for the coin.

Ordering and fiat payment happen off chain (ordinary UTXO transfers on chain)
and are not part of consensus. Size quotas limit how many results of a size
are paid, and novelty makes each paid result distinct, so the subsidy is
shared over genuinely new data rather than over redundant computation.

### 8.4 Policy outputs and conditional transfers

`p2pkh` pays a hybrid address; `m_of_n` requires m distinct Ed25519
signatures and may carry a policy post-quantum key; `timelock` adds
`not_before`; `hashlock` pays against a SHA-256 preimage; `or` selects one
branch by index. A spendable path has at most one `or`; witnesses are checked
against the policy and the signed transaction body.

An atomic swap (HTLC) is expressed as
`or{ hashlock(H, buyer), timelock(T, seller) }`: the buyer claims with the
preimage before T, the seller refunds after T; the preimage is revealed only
in the claim. This allows coin-for-other-asset exchange without a trusted
escrow; the swap procedure itself is outside consensus.

---

## 9. Security analysis

### 9.1 Properties and their enforcement

- **P1 (verified physics).** No trusted worker numbers: the master recomputes
  physics from the submitted state, with at most 3/6 SCF steps, using the
  profile bound to the hash. No worker-chosen geometry or profile either: the
  template hash determines the draw, species, base, payout and `cp2k_params`;
  a worker can only refuse a bad template locally. No stolen reward: the
  payout address is inside the template hash, and the coinbase check requires
  a plain `p2pkh` to that address for exactly `REWARD_VALUE`.
- **P2 (portable work).** The state file is a local artefact; a one-time
  ticket authorises upload to whichever master is asked, without revealing
  wallet keys or the worker session. The master verifies from the state, not
  from the worker's identity.
- **P3 (sound money).** UTXO with integer values; `forkid` and version in
  both `txid` and signature prevent replay across chains; hybrid
  Ed25519 + ML-DSA-65 signatures defend against both classical and
  future quantum forgery; witnesses are excluded from `txid`.
- **P4 (determinism).** Geometry, species, diameter, template hash, merkle
  and trie roots are all deterministic functions of the block data; a node
  with the same files computes the same hashes and the same UTXO root.
- **P5 (bounded cost).** Quotas, template reservations, size quotas and
  novelty bounds prevent flooding; registration is rate-limited, keys are
  free but run quotas are not. Parsing is bounded: limits on body, block, blob
  and archive sizes, record counts and compression, with streaming uploads and
  the quota charged before the first byte. Admin routes are loopback-only or
  token-protected, and proxy headers are not trusted. Keys are separated:
  wallet keys, node transport key and worker payout proof are distinct
  identities.

### 9.2 Resistance to specific attacks

**Forged result.** A worker submits an arbitrary state; on restart CP2K either
fails to converge in the step budget or yields different E/forces/observables,
and the result is rejected. A worker submits a state computed at different
settings: the master's run uses the header profile, so observables differ or
convergence fails; a state from another system is rejected by shape (nao,
spin channels, occupied columns).

**Cell cheating.** A too-small cell with the WAVELET solver yields meaningless
but convergent numbers. This is detected by the consensus cell rule and by
the WAVELET boundary warning, rejected both locally and during verification.

**Reward theft by a master.** A master can only include the result by
constructing a coinbase that pays `worker_address` exactly `REWARD_VALUE`;
the payout address is inside the template hash, which is inside the block id.
Skipping the payout invalidates the block for every other master. Censorship
is bounded by openness: any other master can take the same result while its
base is fresh (≤ 10 blocks), and a worker can submit to several masters.

**Fake chain / reorg-to-censor.** Accepted only if CP2K-verified work above
the common ancestor strictly exceeds the node's own; the verification starts
at the tip and stops spending CPU as soon as it is clear that the branch
cannot win. A proven lie restores the saved branch without recomputation.

**Sybil and spam.** New identities get a small pool (two results per hour);
the novelty rule prevents re-submission of the same structure; quotas per
worker, IP and node bound acceptance; work quotas, not keys, are the scarce
resource.

**State-blob withholding / denial of service.** Missing blobs are attributed
to the peer, which is quarantined; the lazy verifier counts faults per branch
and restores the saved branch after `MAX_TRANSIENT_TRIES`. Size, record and
compression limits, streaming uploads and pre-charged quotas bound resource
consumption.

**Network attacker.** Off loopback, mandatory X25519+HKDF+AES-256-GCM sealing
with a replay guard and AAD binding of sender, receiver, method, path and time;
TOFU-pinned node keys; admin routes unreachable from the network.

### 9.3 Known limitations of the security model

- Challenge/slashing is a parked design, not part of the protocol: a master
  verifies a block with its own CP2K before writing it and peers re-verify the
  blocks they care about; an unverified reward is not slashed on chain.
- Reorg depth is bounded by search, download budgets and deadlines rather than
  by an absolute window.
- The chain is tied to one chemistry per system: changing basis, potential or
  charge starts another chain with another genesis.
- `v9` (fragment mode) is opt-in and must be enabled on all nodes together
  before any master issues it.
- The economics relies on a market for the coin; the protocol guarantees
  payment for verified work, not a particular price.

---

## 10. Practical application: potential of MACE for structure prediction

### 10.1 What the database provides to a potential

The end product of the network is not only a ledger but a **curated DFT
dataset**. Every accepted block contributes a record with:

- element, composition, charge and multiplicity;
- a deterministic, novelty-checked geometry (3-decimal canonical
  coordinates, compact cells, chemistry-aware bond lengths);
- the complete numerical profile and CP2K version/build;
- a converged wavefunction and, from the verifying run, energy, forces, gap,
  magnetic moment, dipole and charges;
- a provenance trail: template hash, base block, worker payout address and
  block position.

These are exactly the quantities consumed by a machine-learned interatomic
potential. MACE [3] is an equivariant message-passing architecture whose
accuracy on energies and forces is competitive with the underlying DFT; its
foundation-model variant MACE-MP-0 [4] demonstrates transfer across chemistry
from large DFT corpora. Training a MACE potential requires, however, energies
and forces on a diverse set of structures — precisely the data whose
production is the bottleneck of the field (Section 1.1).

### 10.2 Why a blockchain corpus is different

Ordinary datasets are snapshots under a curator's control: duplicates,
mislabelled settings and silent revisions are possible. The corpus built by
CP2K-MACE is:

- **append-only and versioned**: each entry is a block with a hash chain, so
  provenance is unique and tampering is detectable;
- **self-describing**: the numerical profile is inside the hash, so every
  record is exactly reproducible; there is no ambiguity about the level of
  theory or convergence criteria;
- **diverse**: every size in the schedule, every legal composition and charge,
  multiple dimensionalities and fragment mode; the quota schedule enforces
  coverage across sizes rather than concentrating on the cheapest structures;
- **auditable**: a third party can re-verify any record in seconds of SCF from
  the stored state.

### 10.3 The closed loop: potential proposes, network disposes

The relation between the two systems is not one-directional. A trained MACE
potential is cheap enough to evaluate millions of candidate structures, while
DFT remains the ground truth. The network can therefore operate an
active-learning loop:

1. **sampling** — the MACE potential (or a committee of potentials) proposes
   structures around the current data distribution, e.g. by relaxation,
   molecular-dynamics snapshots or uncertainty-driven search;
2. **screening** — candidates are scored by the potential's predicted energy
   and uncertainty; only informative structures are requested;
3. **issuance** — a master issues a template for a selected structure, or the
   geometry generator of v32 (v8 compact sampler / v9 fragment mode) supplies
   a deterministic draw whose distribution is tuned to the chemistries of
   interest;
4. **verification** — workers compute the DFT data; masters verify and commit
   it;
5. **retraining** — the potential is retrained or fine-tuned on the expanded
   corpus.

Because the network issues many small calculations in parallel and the
potential makes candidate selection cheap, the loop is faster and more
targeted than brute-force enumeration, and every step is recorded and paid
for on chain.

### 10.4 Structures and chemistry

The current chain chemistry is CuO/Cu clusters (Cu n = 2…5 and related
compositions), with sizes grown by the 600 s schedule. The geometry rules were
designed for structural realism and for the kind of structural variety a
potential must cover: compact bounded cells of 12–15 Å, covalent radii-based
bond lengths (Cu–O ≈ 1.8 Å at n = 2), scalene homonuclear trimers, and, under
`geom_version` 9, non-covalently bound dimers such as (H₂O)₂ and (CO₂)₂ at
van der Waals separations. A MACE potential trained on such a corpus is
expected to describe cluster energetics, isomer ranking, adsorption on small
oxide motifs and weak intermolecular binding — tasks for which pure
first-principles search is too expensive and pure empirical models are too
inaccurate.

### 10.5 Potentials for structure prediction

Once trained, the MACE potential serves as a structure predictor and a
first-pass evaluator:

- **relaxation and isomer search** — relaxing thousands of candidate
  geometries at a fraction of DFT cost, then verifying the best candidates
  with DFT on the network;
- **screening before expensive calculations** — ranking candidates for
  template issuance so that expensive CP2K runs are spent on promising
  structures;
- **dynamics and thermal effects** — sampling finite-temperature behaviour
  that is intractable in DFT for larger clusters, with the network expected
  to cover the finite-temperature free-energy definition of SMEAR profiles
  consistently;
- **interpolation** — predicting observables (gap, magnetic moment, dipole)
  for structures whose DFT data would be too costly to obtain one by one.

The long-term vision is a self-reinforcing cycle: the network mines the DFT
data, MACE distils it into a fast surrogate, the surrogate proposes the next
structures, and the network continues to produce verified ground truth.

---

## 11. Discussion, limitations and future work

**Cost of verification.** Each accepted result is re-verified by the
accepting master from the stored state; the 3/6-step SCF restart makes this
cheap relative to a full calculation, and lazy re-verification spreads the
cost across peers. The design intentionally trades a bounded amount of
verification computation for the absence of any trusted number.

**Dataset bias.** The corpus is shaped by the schedule and quotas: sizes at
the frontier, compositions permitted by the chain, and structures drawn by the
v8/v9 generators. Coverage of reaction paths, surfaces, liquids and
nanoparticles requires geometry generators or template geometries designed
for those cases; the protocol permits this because the draw is a function of
the template and an explicit geometry mode may be added by a protocol
version.

**Economics.** The fixed subsidy does not adapt to the market; a changing
value of the coin changes the attractiveness of mining without changing
protocol rules. Because emission changes are protocol changes, the community
should treat the subsidy as a governance parameter.

**Verification depth and finality.** Finality is local wallet policy
(`dft_finality`), not a consensus checkpoint. A participant that needs strong
finality waits until the ancestry is CP2K-verified on its own node. Protocol
extensions could add periodic checkpoints, but the present design keeps
verification permissionless.

**Parked designs.** Challenge/slashing for rewards remains a parked design.
Fragment mode `v9` remains opt-in.

---

## 12. Conclusion

CP2K-MACE turns the production of density functional theory data into an open,
immutable and decentralized database: independent nodes contribute
calculations, masters verify them by re-running CP2K from the electronic state
itself, and the verified results are committed as blocks of a UTXO blockchain
whose geometry, numerical profile and payout are bound by a single hash. The
resulting record is independently reproducible, tamper-evident and grown in
parallel by anyone with compute. A native coin pays workers for verified work,
and the ability of the community to purchase coins ties the value of the
database back to those who extend it. The accumulated corpus is a natural
training substrate for the MACE interatomic potential, closing the loop
between first-principles data generation, machine-learned surrogates and
structure prediction. We believe the combination of zero-trust verification
and tokenised incentives offers a practical path to datasets of a size and
quality that no single laboratory could reproduce alone.

---

## Appendix A. Consensus constants

| Constant | Value |
|---|---|
| `PROTOCOL_VERSION` | `"v32"` |
| `BLOCK_VERSION` | 32 |
| `TX_VERSION` | 8 |
| `TEMPLATE_VERSION` | 3 (one format: `geom_version` + full `cp2k_params` in the hash) |
| `GEOM_VERSION` (genesis) | 5 |
| `GEOM_VERSION_V301` | 7 (scatter sampler, accepted) |
| `GEOM_VERSION_V8` | 8 (compact bounded sampler, default for new templates) |
| `GEOM_VERSION_V9` | 9 (fragment-mode compact sampler, opt-in) |
| `cp2k_profile` floor | PBE-D3(BJ); cutoff 600..800; rel_cutoff 50..100; eps_default ≤ 1e-10; eps_scf ≤ 1e-5; box_padding 5..12; min_cell_size 12..24; SMEAR temperature ≤ 300 K |
| `COINBASE_MATURITY` | 30 blocks |
| `COINBASE_VALUE` / `REWARD_VALUE` | 50 000 000 / 25 000 000 base units |
| `MAX_TASK_ATOMS` | 2000 |
| `TEMPLATE_WINDOW_BLOCKS` | 10 |
| `NOVELTY_DELTA_ANG` | 0.1 Å |
| size quota | `min(80, round(10·s^1.5))` |
| target block time | 600 s, epoch 10 blocks, +1 atom step, 15 % margin |
| state verification | SCF convergence within 3 steps (OT) / 6 (SMEAR) |
| fork choice | CP2K-verified work `Σ n_atoms³` above the common ancestor; tip-down verification; early switch when verified work > ours; no absolute window or newborn/stale exceptions |

---

## References

[1] W. Kohn and L. J. Sham, "Self-consistent equations including exchange and
correlation effects," *Physical Review*, vol. 140, no. 4A, pp. A1133–A1138,
1965.

[2] J. VandeVondele, M. Krack, F. Mohamed, M. Parrinello, T. Chassaing, and
J. Hutter, "Quickstep: Fast and accurate density functional calculations using
a mixed Gaussian and plane waves approach," *Computer Physics Communications*,
vol. 167, no. 2, pp. 103–128, 2005.

[3] I. Batatia, D. P. Kovács, G. N. C. Simm, C. Ortner, and G. Csányi, "MACE:
Higher order equivariant message passing neural networks for fast and accurate
force fields," in *Advances in Neural Information Processing Systems (NeurIPS)*,
vol. 35, 2022.

[4] I. Batatia et al., "A foundation model for atomistic materials chemistry,"
arXiv:2401.00096, 2024.

[5] K. Lejaeghere et al., "Reproducibility in density functional theory
calculations of solids," *Science*, vol. 351, no. 6280, aad3000, 2016.

[6] A. Jain et al., "Commentary: The Materials Project: A materials genome
approach to accelerating materials innovation," *APL Materials*, vol. 1,
011002, 2013.

[7] A. E. Saal, S. Kirklin, M. Aykol, B. Meredig, and C. Wolverton,
"Materials design and discovery with high-throughput density functional theory:
the Open Quantum Materials Database (OQMD)," *JOM*, vol. 65, pp. 1501–1509,
2013.

[8] S. Curtarolo et al., "AFLOW: An automatic framework for high-throughput
materials discovery," *Computational Materials Science*, vol. 58, pp. 218–226,
2012.

[9] D. P. Anderson, "BOINC: A system for public-resource computing and
storage," in *Proceedings of the 5th IEEE/ACM International Workshop on Grid
Computing*, pp. 4–10, 2004.

[10] M. Shirts and V. S. Pande, "Screen savers of the world united!,"
*Science*, vol. 290, no. 5498, pp. 1903–1904, 2000.

[11] S. Nakamoto, "Bitcoin: A peer-to-peer electronic cash system," 2008.

[12] V. Buterin, "Ethereum whitepaper: A next-generation smart contract and
decentralized application platform," 2014.

[13] G. Wood, "Ethereum: A secure decentralised generalised transaction
ledger," *Ethereum Project Yellow Paper*, 2014.

[14] J. Teutsch and C. Reitwießner, "A scalable verification solution for
blockchains," arXiv:1708.04755, 2017.

[15] J. Behler and M. Parrinello, "Generalized neural-network representation
of high-dimensional potential-energy surfaces," *Physical Review Letters*,
vol. 98, 146401, 2007.

[16] K. T. Schütt, H. E. Sauceda, P.-J. Kindermans, A. Tkatchenko, and
K.-R. Müller, "SchNet – A deep learning architecture for molecules and
materials," *The Journal of Chemical Physics*, vol. 148, 241722, 2018.

[17] S. Batzner et al., "E(3)-equivariant graph neural networks for
data-efficient and accurate interatomic potentials," *Nature Communications*,
vol. 13, 2453, 2022.

[18] J. P. Perdew, K. Burke, and M. Ernzerhof, "Generalized gradient
approximation made simple," *Physical Review Letters*, vol. 77, pp. 3865–3868,
1996.

[19] S. Grimme, J. Antony, S. Ehrlich, and H. Krieg, "A consistent and
accurate ab initio parametrization of density functional dispersion correction
(DFT-D) for the 94 elements H–Pu," *The Journal of Chemical Physics*, vol. 132,
154104, 2010; S. Grimme, S. Ehrlich, and L. Goerigk, "Effect of the damping
function in dispersion corrected density functional theory," *Journal of
Computational Chemistry*, vol. 32, pp. 1456–1465, 2011.

[20] D. J. Bernstein, N. Duif, T. Lange, P. Schwabe, and B.-Y. Yang,
"High-speed high-security signatures," *Journal of Cryptographic Engineering*,
vol. 2, pp. 77–89, 2012.

[21] National Institute of Standards and Technology, "Module-Lattice-Based
Digital Signature Standard (ML-DSA)," FIPS 204, 2024.

[22] P. Wuille, "Bech32: Base32 encoding for BIP-173," Bitcoin Improvement
Proposal 173, 2017.

[23] J. Hutter, M. Iannuzzi, F. Schiffmann, and J. VandeVondele, "CP2K:
Atomistic simulations of condensed matter systems," *WIREs Computational
Molecular Science*, vol. 4, pp. 15–25, 2014.

---

*Protocol version v32. Consensus constants in Appendix A are informative and
follow the implementation; the normative definitions live in the repository.*
