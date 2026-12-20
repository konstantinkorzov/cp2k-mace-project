# Consensus: template work on the chain

The protocol has one block form: a deterministic **genesis** (block 1) and
**template blocks** (every block from seq 2). A result computed by a worker is
not lost when another block appears: its geometry and payout are bound to an
unsigned job template, and the template names a recent base block. A result may
be included in any later block while that base is fresh.

## Block

One result per block. The header carries the common fields: `seq`, `system`,
`composition`, `chemistry`, `charge`, `multiplicity`, `n_atoms`, `dim`,
`cp2k_version`, `cp2k_build`, `cp2k_params`, `tx_root`, `utxo_root`,
`created_at`, `state_sha256`, `state_path`, `nonce`, `dft_sha256`,
`geom_version`, `prev_id`, `version` and `block_id`. A template block adds:

- `template_hash` - hash of the template body;
- `base` - a block id of this chain within the last `TEMPLATE_WINDOW_BLOCKS = 10`;
- `worker_address` - payable address that receives the fixed worker reward.

The template is not a separate zip member: `template_from_header` rebuilds it
from the header fields and `template_hash_of` must match `template_hash`.
Editing any header field breaks the hash; every peer detects it without extra
data.

`atom_diameter` is not a generation setting: geometry uses covalent radii and
the template seed; the header value is derived from the drawn structure
(`draw_diameter`, 2 x the farthest atom from the centroid). For template
blocks `geom_version` is 7 (`GEOM_VERSION_V301`, scatter sampler) or 8
(`GEOM_VERSION_V8`, compact bounded sampler); the genesis uses
`GEOM_VERSION = 5`. The generator is selected by the header's `geom_version`,
and 7, 8 and 9 are accepted by peers.

## Template (unsigned, anyone may issue one)

Canonical JSON fields:

    version, system, composition, dim, n_atoms, nonce, base_id,
    worker_address, geom_version, cp2k_params, template_hash

- `template_hash = sha256("cp2k-template-v1\0" + wire(body))`; in the v31
  fork there is one template format (`version: 3`): `geom_version` (7, 8 or 9)
  and the full `cp2k_params` profile are always in the body and the hash.
  Old v1/v2 formats and old chains are not supported. A node chooses the
  geometry generator and profile with `template_geometry_version` and
  `cp2k_profile`; 7, 8 and 9 are accepted by peers (9 is opt-in).
- `seed = int(sha256("cp2k-template-seed-v1\0" + template_hash bytes))`.
- `base_id` is a block id of this chain: the block the work is ordered against
  (the head at issue time is the normal choice).
- `worker_address` receives the fixed worker reward.
- `cp2k_params` must pass `consensus.profile_valid`: the Hamiltonian and cell
  rules are fixed; cutoff 600..800, rel_cutoff 50..100, eps_default <= 1e-10,
  eps_scf <= 1e-5, box_padding 5..12, min_cell_size 12..24 and whitelisted OT
  keys are bounded. The optional final SMEAR solver is bounded too
  (`scf_solver: SMEAR`, temperature <= 300 K, mixer/alpha/beta/added_mos
  ranges; fixed magnetic moment = integer per-spin electron counts from
  MULTIPLICITY). No list of trusted masters or profiles exists: any profile
  satisfying this public rule is valid, the worker may reject it locally by
  its own resources, and the master/peers verify the WFN with the exact
  profile from the header (SMEAR WFN columns: `n_occ + added_mos` per spin).
Restart verification allows 3 steps for OT and 6 for SMEAR
(`RESTART_VERIFY_SCF` / `RESTART_VERIFY_SCF_SMEAR`).
The v31 verification keeps OT for energy/forces/density and computes the
orbital spectrum and the HOMO-LUMO gap in a separate deterministic
ENERGY-only diagonalization pass (`DIAGONALIZATION`, `ADDED_MOS 8`,
`MAX_SCF 1`, `&MO_CUBES WRITE_CUBE F NHOMO 1 NLUMO 1`) from the converged
WFN. `homo_ev = max(occ_a, occ_b)`, `lumo_ev = min(unocc_a, unocc_b)` and
`homo_lumo_gap_ev = lumo_ev - homo_ev` (global open-shell gap); `gap_alpha_ev`
and `gap_beta_ev` are stored too (`props_version = 2`).
For a SMEAR profile CP2K's total energy includes the electronic entropic term
(printed as `Electronic entropic energy`, -T*S): the header energy is the
finite-temperature free energy at `smear_temperature`, which the profile hash
binds; the master should use the lowest temperature that converges.
- There is no signature: anyone may issue a template and anyone may submit the
  result it produced. Address, base and draw parameters are part of the hash and
  therefore of the geometry seed.

The worker checks template shape, hash and payout address before spending CP2K.
A result is valid while its base is an ancestor of the including block and
`seq(block) - seq(base) <= 10`.

## Reward and coinbase

Fixed by consensus: `REWARD_VALUE = 25 000 000` to `worker_address`, the rest of
`COINBASE_VALUE` (50 000 000) plus actual fees to the assembler. The block has
one coinbase: at least one output of exactly `REWARD_VALUE` as plain `p2pkh` to the
template's `worker_address` and one output with the remainder to the assembler.
Peers check the worker output, the policy form and both values.

## Acceptance (any master)

A result is the template, geometry, species, telemetry, `e_isolated_atom` map
for the first computed block and `state_sha256`. Any master may accept it
without a task record:

1. template shape/hash and payout address;
2. `base` is an ancestor, age <= 10 blocks;
3. geometry and species are the draw of the template seed;
4. `n_atoms` and `dim` are valid; `n >= floor`; the size quota is open;
5. the multiplicity follows the deterministic open-shell rule
   (`protocol/spin.py`: high-spin for a partially filled d shell, electron
   parity otherwise; see FORMAT.md), and the fingerprint
   (geometry/species composition, charge, multiplicity, sorted
   distances by element pair, `NOVELTY_DELTA_ANG = 0.1`) is new in the chain
   prefix, the queue and offers in flight;
6. CP2K from the submitted state converges within 3 steps; E/forces and the
   observables pass the tolerances;
7. the coinbase pays the template address exactly `REWARD_VALUE` and the
   remainder to the assembler.

Accepted results are queued until a block can be written and re-checked against
the fresh chain before assembly. The worker client carries a result to another
master on busy/unreachable/auth/transient refusal without recomputation: the
outbox keeps the local state file, and every master receives its own upload
(ticket and session).

## Size floor and quotas

The growth engine is the adaptive atom-count schedule: `ATOM_SCHEDULE`
(start = 2, base = 10, exponent 1.5, max = 2000), target block time 600 s,
epoch 10 blocks, one-atom step, 15 % margin; a decrease needs two slow epochs.

`floor = first_open_size(counts, start = scheduled_n, step = formula_size)`:
the schedule sets the minimum by cadence; quotas keep the floor from falling back
to a closed size and lift it when small sizes are exhausted.

Quota row: `s = (n - n0) / step + 1`, `n0 = max(2, formula_size)`:

    q(s) = min(80, round(10 * s^1.5))

Cu: n=2 -> 10, n=3 -> 28, n=4 -> 52, n=5 -> 80, n>=6 -> 80; compounds use the
same row in formula units (Al2O3: n=5 -> 10, 10 -> 28, 15 -> 52, 20 -> 80). A
size is closed when `count(n) >= q(s)`; it never reopens.

The 50/25/25 choice among the first three open sizes (floor, +1, +2) is master
policy, not consensus.

## 2D and 3D

`dim` is part of the template and the header and is a sampling mode, not a
separate structure space. Quotas and novelty are global by `n`; `dim_policy` in
`config.json` (`auto`/`3d`/`2d`) only selects which subspace to draw from, with
a fallback to 3D when a flat cluster does not fit the CP2K cell.

## Duplicates

The fingerprint is the consensus definition of "the same structure":
composition, charge, multiplicity, n and sorted interatomic distances per element
pair, with tolerance `NOVELTY_DELTA_ANG = 0.1 Å`. Every result must be new
against the chain prefix. Duplicates are rejected at acceptance (before CP2K
where possible), at block assembly, and when a peer validates a block.

## Chain identity

The chain identity (`forkid`) is `block_id` of the genesis block. The genesis is
built deterministically from the node config (system, composition, chemistry,
charge, multiplicity, atom diameter); a different config or element gives another
genesis, hence another network. A chain is not continued from a chain with
another genesis: a peer with a different genesis is ignored as a foreign chain.

## Fork choice and finality (local master policy)

A branch is ranked only by CP2K-verified work (`sum n_atoms^3`) and only **above
the common ancestor**; the common prefix cancels and our side counts only blocks
verified here. Verification goes from the **tip downward** until a strict win;
the branch is then applied and the lazy verifier continues to its end; a proven
lie restores the saved old branch (`rollback.json`). A longer but lighter branch
is refused by a cheap gate without CP2K. There is no absolute reorg window and
no separate newborn/stale reset: a long branch, a newborn with one block and an
adult chain follow one work gate (full structural precheck without state blobs,
byte binding, CP2K from the tip downward, rollback only after a work win). A
missing state blob is a peer fault: quarantine, counted per branch (tip
`block_id`), after the limit the branch is rolled back/restored.

**Wallet money** is not consensus but local policy `dft_finality` in
`src/wallet.json` (`block`/`warn`/`off`): a UTXO is final when its creating block
and the ancestry to genesis are contiguously CP2K-verified on THIS node
(`dft_status.json`); above it is `awaiting_dft`, and under `block` coins are
neither credited nor spent. The consensus UTXO set is unchanged.
