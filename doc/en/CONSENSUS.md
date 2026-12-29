# Consensus: computation templates on the chain

> [README](../../README.md) · [Whitepaper](WHITEPAPER.md) · [Format](FORMAT.md) ·
> [Threat model](THREAT_MODEL.md)

This document specifies the consensus rules of protocol v32: block structure,
templates, rewards, acceptance, quotas, chain identity and fork choice. Normative
definitions are given by the implementation; this document describes them in
narrative form.

## 1. Scope and terminology

The protocol defines a single block form: a deterministic **genesis** (block 1)
and **template blocks** (every block from sequence number 2 onward). Each block
commits to exactly one accepted calculation.

A **template** is an unsigned offer of work. It binds the geometry and the payout
address to a recent **base block**; consequently, a result produced by a worker
is not lost when new blocks appear, provided its base remains fresh.

## 2. Block structure and genesis

The block header contains 23 common fields: `version`, `seq`, `system`,
`composition`, `chemistry`, `charge`, `multiplicity`, `n_atoms`, `dim`,
`atom_diameter`, `prev_id`, `created_at`, `state_sha256`, `state_path`,
`cp2k_version`, `cp2k_build`, `cp2k_params`, `tx_root`, `utxo_root`, `nonce`,
`dft_sha256`, `geom_version` and `block_id`. A template block adds three fields:

- `template_hash` — the hash of the template body;
- `base` — the identifier of a block of this chain within the last
  `TEMPLATE_WINDOW_BLOCKS = 10` blocks;
- `worker_address` — the payable address that receives the fixed worker reward.

The template is not stored as a separate archive member: `template_from_header`
reconstructs it from the header fields, and `template_hash_of` must equal
`template_hash`. Modifying any header field invalidates the hash, which every
peer detects without additional data.

`atom_diameter` is not a generation parameter. The geometry is produced from
covalent radii and the template seed, and the header value is derived from the
drawn structure (`draw_diameter`, twice the distance from the centroid to the
farthest atom). Template blocks carry `geom_version` 7 (`GEOM_VERSION_V301`, the
scatter sampler) or 8 (`GEOM_VERSION_V8`, the compact bounded sampler); the
genesis uses `GEOM_VERSION = 5`. The generator is selected by the header's
`geom_version`; peers accept versions 7, 8 and 9.

## 3. Template

A template has the following canonical JSON fields:

```
version, system, composition, dim, n_atoms, nonce, base_id,
worker_address, geom_version, cp2k_params, template_hash
```

- `template_hash = sha256("cp2k-template-v1\0" + wire(body))`. Since protocol
  v31 there is one template format (`version: 3`): `geom_version` (7, 8 or 9)
  and the complete `cp2k_params` profile always belong to the body and to the
  hash. Old v1/v2 formats and old chains are not supported. A node selects the
  geometry generator and profile with `template_geometry_version` and
  `cp2k_profile`; versions 7, 8 and 9 are accepted (version 9 is opt-in).
- `seed = int(sha256("cp2k-template-seed-v1\0" + template_hash bytes))`.
- `base_id` is the identifier of a block of this chain: the block against which
  the work is ordered (the head at issue time is the normal choice).
- `worker_address` receives the fixed worker reward.
- `cp2k_params` must satisfy `consensus.profile_valid`. The Hamiltonian and the
  cell rules are fixed; the following bounds apply: cutoff 600..800, rel_cutoff
  50..100, eps_default ≤ 1e-10, eps_scf ≤ 1e-5, box_padding 5..12,
  min_cell_size 12..24, and OT keys from a whitelist. The optional final SMEAR
  solver is bounded as well (`scf_solver: SMEAR`, temperature ≤ 300 K, ranges for
  mixer/alpha/beta/added_mos; the magnetic moment is given by integer per-spin
  electron counts derived from `MULTIPLICITY`). No list of trusted masters or
  profiles exists: any profile satisfying this public rule is valid; a worker
  may reject a profile locally according to its own resources, and the master
  and peers verify the wavefunction with the exact profile from the header
  (SMEAR wavefunction columns: `n_occ + added_mos` per spin).

Since protocol v31, verification retains OT for energy, forces and density and
computes the orbital spectrum and the HOMO–LUMO gap in a separate deterministic
ENERGY-only diagonalization pass (`DIAGONALIZATION`, `ADDED_MOS 8`, `MAX_SCF 1`,
`&MO_CUBES WRITE_CUBE F NHOMO 1 NLUMO 1`) starting from the converged
wavefunction. The observables are defined as
`homo_ev = max(occ_a, occ_b)`, `lumo_ev = min(unocc_a, unocc_b)` and
`homo_lumo_gap_ev = lumo_ev − homo_ev` (the global open-shell gap); spin-resolved
gaps `gap_alpha_ev` and `gap_beta_ev` are stored as well (`props_version = 2`).

Restart verification permits 3 SCF steps for OT and 6 for SMEAR
(`RESTART_VERIFY_SCF` / `RESTART_VERIFY_SCF_SMEAR`). For a SMEAR profile, the
CP2K total energy includes the electronic entropic term (printed as
`Electronic entropic energy`, −T·S); the header energy is therefore the
finite-temperature free energy at `smear_temperature`. The temperature is bound
by the profile hash, and a master should choose the lowest temperature at which
SCF converges.

A template carries no signature: anyone may issue a template and anyone may
submit the result it produced. The address, the base and the drawing parameters
are part of the hash and hence of the geometry seed.

A worker checks the shape, hash and payout address of a template before spending
CP2K time. A result is valid while its base is an ancestor of the including
block and `seq(block) − seq(base) ≤ 10`.

## 4. Reward and coinbase

The consensus fixes `REWARD_VALUE = 25 000 000` to `worker_address`; the
remainder of `COINBASE_VALUE` (50 000 000) plus the actual transaction fees goes
to the block assembler. Each block contains one coinbase transaction with at
least one output of exactly `REWARD_VALUE` as a plain `p2pkh` output to the
template's `worker_address` and one output carrying the remainder to the
assembler. Peers verify the worker output, the policy form and both values.

## 5. Acceptance procedure

A result consists of the template, geometry, species, telemetry, the
`e_isolated_atom` map for the first computed block, and `state_sha256`. Any
master may accept a result without a task record by checking:

1. the shape and hash of the template and the payout address;
2. that `base` is an ancestor no more than 10 blocks old;
3. that the geometry and species equal the draw produced from the template seed;
4. that `n_atoms` and `dim` are valid, `n ≥ floor`, and the size quota is open;
5. that the multiplicity follows the deterministic open-shell rule
   (`protocol/spin.py`: high spin for a partially filled d shell, electron
   parity otherwise; see `FORMAT.md`), and that the structure fingerprint
   (composition/species, charge, multiplicity, sorted pairwise distances by
   element pair, `NOVELTY_DELTA_ANG = 0.1 Å`) is new in the chain prefix, the
   queue and offers in flight;
6. that CP2K started from the submitted state converges within 3 steps (OT) or
   6 steps (SMEAR), and that energies, forces and observables pass the
   tolerances;
7. that the coinbase pays the template address exactly `REWARD_VALUE` and the
   remainder to the assembler.

Steps 1-5 and 7 are the light acceptance: they are checked when the result
arrives. Step 6 is the heavy CP2K check and is done lazily: the result enters
the queue with no verdict yet, a background verifier runs CP2K in a
verification slot, and a block is written only after the verdict PASS (a proven
refusal drops the queued item). A busy slot or low RAM therefore never refuses
the worker's result. The acceptance quota (per worker, IP and node, with the
Sybil pool for new keys) is charged when the result enters the queue, not at
the lazy CP2K run, and at most `LAZY_PENDING_MAX` (64) results may wait without
a verdict: a further result is answered busy before any quota is spent, so a
busy verifier cannot be used to grow the queue without bound. Accepted results
are re-checked against the fresh chain before assembly. The worker client transfers a result to another master in case
of a busy, unreachable, unauthorised or transiently refusing master without
recomputation: the outbox retains the local state file, and each master
receives its own upload (ticket and session).

## 6. Size schedule, floor and quotas

Growth is governed by the adaptive atom-count schedule: `ATOM_SCHEDULE`
(start = 2, base = 10, exponent 1.5, max = 2000), target block time 600 s,
epochs of 10 blocks, a one-atom step, and a 15 % margin; a decrease requires two
slow epochs.

The block floor is
`floor = first_open_size(counts, start = scheduled_n, step = formula_size)`:
the schedule sets the minimum by cadence, while quotas prevent the floor from
falling back to a closed size and raise it once small sizes are exhausted.

The quota for a size is defined with `s = (n − n0) / step + 1` and
`n0 = max(2, formula_size)`:

```
q(s) = round(10 * s^1.5)
```

The quota grows monotonically with the size and has no flat cap: for Cu n=2 → 10,
n=3 → 28, n=4 → 52, n=5 → 80, n=6 → 112, n=7 → 147, n=8 → 185, n=9 → 226,
n=10 → 270, ... (the size cap is n=2000). Compounds use the same row in formula
units (Al2O3: n=5 → 10, 10 → 28, 15 → 52, 20 → 80, 25 → 112). A size is closed
when `count(n) ≥ q(s)` and does not reopen.

The choice among the first three open sizes (floor, +1, +2) with probabilities
50/25/25 is master policy, not consensus.

Inside each size the master also splits the quota between 2D and 3D — master
policy, not consensus. The 2D share of the size quota is 50 % up to 6 atoms,
40 % for 7–8 atoms and 30 % from 9 atoms; the rest goes to 3D, because a flat
cluster needs a cell growing as sqrt(n) rather than n^(1/3). An offer takes the
subspace chosen by `dim_policy`; when that subspace's share is full the other
subspace of the same size is offered, and a size with both shares full is
skipped for the next open one. The chain keeps one global quota per `n`; peers
do not check the split.

## 7. Dimensionality and duplicates

`dim` is part of the template and the header and denotes a sampling mode rather
than a separate structure space. Quotas and novelty are global over `n`;
`dim_policy` in `config.json` (`auto`/`3d`/`2d`) selects only the drawing
subspace, with a fallback to 3D when a planar cluster does not fit the CP2K
cell. A master may steer the 2D/3D balance inside a size by a local share of its
quota (§6); this is not consensus and does not affect block validity.

The fingerprint is the consensus definition of structural identity: composition,
charge, multiplicity, n and sorted interatomic distances per element pair with
tolerance `NOVELTY_DELTA_ANG = 0.1 Å`. Every result must be new relative to the
chain prefix. Duplicate structures are rejected during acceptance (before CP2K
where possible), during block assembly and during peer validation of a block.

## 8. Chain identity

The chain identity (`forkid`) is the `block_id` of the genesis block. The genesis
is built deterministically from the node configuration (system, composition,
chemistry, charge, multiplicity, atom diameter); a different configuration or
element produces a different genesis and therefore a different network. A chain
is not extended by a chain with another genesis: a peer with a foreign genesis
is ignored as belonging to another network.

## 9. Fork choice and finality (local master policy)

A branch is ranked solely by CP2K-verified work (`Σ n_atoms³`) **above the common
ancestor**; the common prefix cancels, and the local side counts only blocks
verified on this node. Verification proceeds from the **tip downward** until a
strict win; the branch is then applied and the lazy verifier completes it to its
end. A proven falsehood restores the saved old branch (`rollback.json`). A
longer but lighter branch is rejected by a cheap claimed-work gate without
invoking CP2K. There is no absolute reorganisation window and no separate
newborn/stale reset: a long branch, a newborn branch of one block and a mature
chain pass the same work gate — a structural precheck of the whole branch
without state blobs, byte binding, CP2K verification from the tip downward, and
rollback to the ancestor only after a verified work win. A missing state blob is
a peer fault: the peer is quarantined, faults are counted per branch (tip
`block_id`), and after the limit the branch is rolled back or restored. State
files of a pushed branch that were copied into `blobs/` by the staged fetcher
are removed again (and unpinned) when the branch is refused, lighter or kept
only for a retry; only states referenced by the applied chain remain.

**Wallet finality** is local policy rather than consensus: `dft_finality` in
`src/wallet.json` (`block`/`warn`/`off`). A UTXO is final when the block that
created it and the ancestry to the genesis are contiguously verified on this
node (`dft_status.json`, `verified=true`); above that point it is `awaiting_dft`,
and under the `block` policy such coins are neither credited nor spent. The
consensus UTXO set is unchanged. Finality follows the local `verified` decision
and includes explicit local trust decisions: a prefix trusted by checkpoint
hashes (`source="checkpoint"`) and an operator-trusted master's claim
(`source="trusted:<ip>"`). This is intentionally broader than
`DftStatus.cp2k_verified()`, which reports only blocks recomputed by CP2K on
this node and is what the external `X-CP2K-Verified` claim advertises.
