# v30.1 — template work on the v30 chain (consensus notes)

Status: design frozen 2026-12-12. Branch `v30.1` starts from `origin/main`
(v30, 0527be9); the v31 receipts implementation is preserved on branch
`v31-receipts`.

The goal is one thing: a result computed by a worker must not be lost when
another block appears. With every other v30 rule kept (transfers, fees,
master CP2K verdict as the dataset, fixed 50/50 reward, 2D/3D sampling), this
is done by a **job template**: the geometry is bound to the template hash, the
template names a stable `base` block, and a result may be included in any later
block while its base is fresh.

## Block

One result per block, as in v30. The header keeps the v30 fields (seq, system,
composition, chemistry, charge, multiplicity, n_atoms, dim, cp2k version/build/
params, tx_root, utxo_root, created_at, block_id) and adds three:
`template_hash`, `base` (the template's `base_id`) and `worker_address` (the
template's payout). The v30 header without them stays valid under the same
`version`; the field set tells the two forms apart, so an old chain and its
verifier are untouched.

The template is NOT a separate zip member: `template_from_header` rebuilds it
from the header (system, composition, dim, n_atoms, nonce, base, worker_address)
and `template_hash_of` must match `template_hash`. Editing any of them in a
written block breaks the hash, and every peer sees it without extra data.

`atom_diameter` is no longer part of the draw: geometry uses the covalent-radii
bond range, and the header value is derived from the drawn structure
(`draw_diameter`, 2 x the farthest atom from the centroid) so it cannot be used
to draw another cluster. `geom_version` is `GEOM_VERSION_V301` (7); a v30 block
keeps 5.

## Template (unsigned, anyone may issue one)

Canonical JSON fields:

    version, system, composition, dim, n_atoms, nonce, base_id,
    worker_address, template_hash

- `template_hash = sha256("cp2k-template-v1\0" + wire(body))`.
- `seed = int(sha256("cp2k-template-seed-v1\0" + template_hash bytes))`.
- `base_id` is a block id of this chain: the block the work is ordered against
  (the head at issue time is the normal choice).
- `worker_address` is the payable dft1 address that receives the fixed worker
  reward (see below).
- No signature: anyone may issue a template, and anyone may submit the result
  it produced. The address and base are part of the hash, hence of the
  geometry seed; changing the payout or the base changes the structure.

The worker checks the template before computing (`template_problems`) and keeps
the result until it is included. A result is valid while its base is an
ancestor of the including block and `seq(block) - seq(base) <= 10`.

## Reward and coinbase

Fixed by consensus, as v30: 25M to the worker, the rest of `COINBASE_VALUE`
plus actual fees to the assembler. The assembler is whichever node writes the
block; there is no master reward in the template. The block has one coinbase:
one output of 25M to `worker_address` from the template, one output with the
remainder to the assembler. Peers check the worker output and both values.

## Acceptance (any master)

A result is `T`, geometry, species, dft claim, `state_sha256`. Any master may
accept it, without a task record:

1. template shape/hash and payout address;
2. `base_id` is an ancestor, age <= 10 blocks;
3. geometry is the draw of the template seed (species from composition);
4. `n_atoms` and `dim` are valid; `n >= floor`; the size quota is open;
5. the fingerprint (geometry/species/charge/multiplicity) is new in the chain
   prefix and in the master's pending set;
6. CP2K from the submitted state converges; E/forces are checked as v30;
7. coinbase pays the template address exactly 25M and the remainder to the
   assembler.

Accepted results are queued until a block can be written; `deliver_result`
carries a result to another master on busy/unreachable, while its base is fresh.

## Size floor and quotas

The v30 v17 schedule remains the growth engine: `ATOM_SCHEDULE` (start = 2,
base = 10, exponent 1.5, max = 2000), `V17_TARGET_SEC = 600`, epoch 10 blocks,
one-atom step, 15 % margin, a decrease only after two slow windows.

`floor = first_open_size(counts, start = v17_n, step = formula_size)`: the v17
size sets the minimum by cadence; quotas keep the floor from falling back to a
closed size and lift it when small sizes are exhausted.

Quota row (B), `s = (n - n0) / step + 1`, `n0 = max(2, formula_size)`:

    q(s) = min(80, round(10 * s^1.5))

so Cu: n=2 -> 10, n=3 -> 28, n=4 -> 52, n=5 -> 80, n>=6 -> 80; compounds use
the same row in formula units (Al2O3: n=5 -> 10, 10 -> 28, 15 -> 52, 20 -> 80).
A size is closed when `count(n) >= q(s)`; it never reopens, and the floor never
falls below the first open size.

The 50/25/25 choice among the first open sizes (floor, +1, +2) is master
policy, not consensus.

## 2D and 3D

`dim` is part of the template and the header and is a sampling mode, not a
separate structure space: for n=2 and n=3 a 2D draw is the same set of
distances as a 3D one, and for larger n planar structures are a subset. Quotas
and novelty are therefore **global by n**; the sampler (default policy:
alternate 3D/2D as v30 `DIM_CYCLE`) only decides which subspace to draw from.

## Duplicates

The fingerprint is the consensus definition of "the same structure":
composition, charge, multiplicity, n and the sorted interatomic distances per
element pair, with `NOVELTY_DELTA_ANG = 0.1`. Every result must be new against
the chain prefix. Duplicates are rejected at acceptance (before CP2K where
possible), at block assembly, and when a peer validates a block. Duplicates
plus quotas are what make a block cost real, unique work.

## Chain reset

The draw rules, header and floor change: this is a new chain. `BLOCK_VERSION`,
`GENESIS_VERSION` and `GEOM_VERSION` are bumped; a v30 chain is not continued by
v30.1. Nothing is pushed automatically; the v31 receipts branch stays separate.
