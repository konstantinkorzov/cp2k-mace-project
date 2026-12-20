# Hash format and canonical serialisation

> [Whitepaper](WHITEPAPER.md) · [Consensus](CONSENSUS.md) · [Threat model](THREAT_MODEL.md)

Every value on which `block_id`, `txid` and `dft_sha256` depend is serialised
using a **strict binary canonical form** (`src/dftnet/protocol/wire.py`), never
as JSON text. JSON is retained only as a storage format (human-readable and
convenient for debugging); it is not hashed.

Block time, the adaptive atom count, chain identity and policy rules are
specified at the end of this document.

Reference implementation: `src/dftnet/protocol/wire.py`. Russian version:
`doc/ru/FORMAT.md`.

## Motivation

JSON is permissive: key order, whitespace, line breaks, `400` versus `400.0`,
`-0.0` versus `0.0` and Unicode normalisation all vary. Hashing text would yield
different hashes for the same data and cause nodes to diverge. The canonical form
removes these degrees of freedom: keys are sorted, floating-point values become
integers in nano-units, `-0.0` becomes zero, and NaN/±Inf receive dedicated
tags.

## Data types

| Tag | Type | Encoding |
|---|---|---|
| `0x00` | null | — |
| `0x01` | false | — |
| `0x02` | true | — |
| `0x03` | int | zigzag, then varint (LEB128). Integers are unbounded (large values such as 10³⁰ still hash instead of raising an error) |
| `0x04` | float | int64 little-endian = `trunc(x · 10⁹)`; a value outside int64 is a `WireError` |
| `0x05` | str | varint(length) + UTF-8 |
| `0x06` | bytes | varint(length) + data |
| `0x07` | list | varint(count) + items in order |
| `0x08` | map | varint(count) + (key, value); keys are str, sorted by UTF-8 bytes |
| `0x09` | NaN | canonical NaN (the value carries no information) |
| `0x0a` | +Inf | — |
| `0x0b` | −Inf | — |

Rules:

- **float** — fixed point `10⁻⁹` (nano-units), **truncated toward zero**
  (`2.5689 → 2568900000`), no rounding. Conversion uses the decimal
  representation (`Decimal(str(x))`), not double multiplication: `0.1 · 10⁹`
  as a double is `100000000.00000001`, and truncation would occasionally eat a
  unit.
- `-0.0` yields the same bytes as `0.0` (`int(-0.0 · 10⁹) = 0`).
- **NaN/±Infinity** are encoded with tags `0x09/0x0a/0x0b` instead of being
  rejected: otherwise `txid_of`/`dft_sha256` would raise on malformed input.
  Consensus rejects such values separately (`dft_number_problems`).
- **map** — keys must be strings and are sorted by UTF-8 bytes. Strings are not
  normalised (NFC/NFD are different values); protocol fields are ASCII.
- ints are not limited to 64 bits; the varint for 10³⁰ is 14 bytes, which is
  safe.

## Domains (hash-space separation)

Every hash is computed from its own prefix, so bytes of different entities can
never collide:

```
block_id   = sha256( "cp2k-block-v3\0" + Wire(header without block_id) )
txid       = sha256( "cp2k-tx-v1\0"    + Wire(tx without txid, pq, witness,
                                               branch, preimage, signatures and
                                               keys) )
dft_sha256 = sha256( "cp2k-dft-v2\0"   + Wire(dft.json) )
tx_root    = Merkle(txid)               # leaves H(0x00‖txid), nodes H(0x01‖L‖R)
utxo_root  = Trie(UTXO key/value)    # Patricia trie over the unspent set
template_hash = sha256( "cp2k-template-v1\0" + Wire(template body) )
template_seed = int( sha256( "cp2k-template-seed-v1\0" + template_hash bytes ) )
```

The template block (every block after the genesis) is described by its header:
besides the common fields it carries `template_hash`, `base` and
`worker_address`. `template_from_header(header)` rebuilds the canonical template
body (`version`, `system`, `composition`, `dim`, `n_atoms`, `nonce`, `base_id`,
`worker_address`, `geom_version`, `cp2k_params`) and its `template_hash` must
equal the header field. Since protocol v31 there is a single template format
(`version: 3`): `geom_version` (7, 8 or 9) and the complete `cp2k_params` profile
are inside the template body and hash. Old v1/v2 template formats and old
chains are not supported.

The consensus accepts any `cp2k_params` that passes `consensus.profile_valid`:
the functional (PBE-D3(BJ)), basis/potential, cell formula and D3 data are
fixed; cutoff >= 600 (<= 800), rel_cutoff >= 50 (<= 100), eps_default <= 1e-10,
eps_scf <= 1e-5 (the consensus floor since v30.2; was 1e-6), box_padding >= 5 (<= 12)
(v32 fork: cutoff 600 Ry and padding 5 A; the v31 floor was 400 / 4),
min_cell_size >= 12 (<= 24), OT minimizer/preconditioner/linesearch/energy_gap
are bounded/whitelisted. An optional final SMEAR solver is part of the same
profile: `scf_solver: "SMEAR"` requires `smear_temperature` (0..300 K),
`mix_method` (one of the CP2K enum values), `mix_alpha` (0..1), `added_mos`
(1..64), plus `mix_beta` for Kerker/Broyden/Pulay and `mix_nbroyden` for
Broyden/Pulay; no mixed OT/SMEAR key sets. The cell formula keeps at least
`box_padding` (5 A) and `min_cell_size` (12 A); CP2K's WAVELET warning that
the density is non-zero on the cell edge (wrong results) is rejected by the
worker and by master/peer verification (`wavelet_boundary_warning`).
Verification since protocol v31 retains OT for energy, forces, density and the
occupied subspace; the HOMO-LUMO gap and the orbital spectrum come from a separate
deterministic CP2K ENERGY-only diagonalization pass (`DIAGONALIZATION`,
`ADDED_MOS 8`, `MAX_SCF 1`, `&MO_CUBES WRITE_CUBE F NHOMO 1 NLUMO 1`) from
the same converged WFN. `homo_ev = max(occ_a, occ_b)`, `lumo_ev =
min(unocc_a, unocc_b)`, `homo_lumo_gap_ev = lumo_ev - homo_ev`; spin gaps
`gap_alpha_ev`/`gap_beta_ev` are stored too (`props_version: 2`). The OT
run itself never asks for unoccupied orbitals (`&MO_CUBES NLUMO` after OT
uses a random-start `ot_eigensolver`, which is not reproducible and can
land on a higher virtual state). SMEAR profiles already diagonalize; they
store no integer-occupation global gap.
The renderer keeps the integer
per-spin electron counts (`FIXED_MAGNETIC_MOMENT -1`, from MULTIPLICITY) and
the master/peers verify a SMEAR WFN with exactly the same profile (6 restart
steps for SMEAR; 3 for OT,
WFN columns `n_occ + added_mos` per spin). With SMEAR the CP2K total
energy includes the electronic entropic term (-T*S, `Electronic entropic
energy`), so the header energy is the free energy at `smear_temperature`
(verified on stretched H2 at 3000 K: entropic -0.02616 Ha). The master chooses
`cfg["cp2k_profile"]` (default `CP2K_PROFILE`) and issues the templates; a
worker may reject a profile locally
before CP2K (worker.json limits/env); the master verifies from the WFN with the
same profile and writes the exact header `cp2k_params`; peers validate
`profile_valid(header.cp2k_params)` and recompute with that header profile. The
draw is
`geometry = Generate(template_seed(template_hash), n_atoms, dim, cfg)` with
the species from the composition; coordinates are canonicalised to 1e-3 A. The
generator is selected by the header's `geom_version` (7 -> geometry_v301,
8 -> geometry_v8, 9 -> geometry_v9). A base is valid while it is one of the last
`TEMPLATE_WINDOW_BLOCKS` (10) blocks.

The transaction body carries `version` and `forkid` (the
`block_id` of block 1, 64 hex), and a coinbase also carries `height`. Both
`version` and `forkid` are part of `txid` and of the signature. The genesis
has no transactions; its `block_id` is the chain identity.

An element name is not an identity: every chain of Cu has it, so a transfer
signed on one Cu chain would be valid on another one (same body, same `txid`,
same signature, same UTXO). The `forkid` value is the hash of the block that
defines the chain - the `block_id` of block 1 (EIP-155-style binding). A
signature therefore belongs to exactly one chain. Block 1 is built by one rule
(`src/dftnet/protocol/genesis.py`): fixed `GENESIS_NONCE`/`GENESIS_TIME`, no
DFT, no state file and no coinbase; `state_sha256` is the sha256 of the fixed
sentence "What gives eggshells their remarkable biomechanical properties?";
composition/chemistry come from config. The
genesis is therefore not chosen by a peer and does not depend on a startup
nonce/time, while Cu and Al2O3 get different `block_id`s under the same rule.
An element name in `forkid` is refused, and so is a transaction whose `version`
is not the current one.

Transaction outputs are `{value, policy}` (policy model, no VM): `p2pkh`,
`m_of_n` (n ≤ 15), `timelock`, `hashlock`, `or` (N ≤ 4). Any extra field makes
the block invalid (there are no "non-standard" outputs). An input is
`{txid, vout, witness, branch?, preimage?}`; witness data is not part of `txid`
(the signature covers the body, while `branch`/`preimage` are checked by the
policy).

`branch` is the index of the `or` branch this input takes. There is exactly one
`or` on a spendable path, at ANY depth: a second `or` - directly nested or under
a `timelock`/`hashlock` wrapper inside a branch - is refused, because the
witness carries one index and both `or`s would read it. The index is read at
the `or` even when it sits under a wrapper, so `timelock{or{..}}` is spendable;
`branch` on a policy without an `or` is still refused as garbage.

`state_sha256` is the sha256 of the **bytes** of the `.wfn` file (not JSON).

## Address

A payable address commits to **both** keys:

```
address = bech32( hrp="dft", data = 0x02 + sha256("cp2k-addr-v2" + ed25519_public + ml_dsa_65_public) )
```

33 bytes -> 53 data characters + 6 checksum, 63 characters, lower case only:
`dft1qt8xz9d43j7w0u4e8nazmpl08v68cjy2vc4h9z6slz9rhc29qrgkxhav8x3`.
A typo in one or two characters breaks the checksum and is rejected before
sending; a 64-hex address is invalid. Spending it needs both signatures (see
below). An `m_of_n` policy does not use addresses: it carries raw Ed25519 keys,
and a wallet identifies its outputs by the key id.

## Examples (reference vectors)

```
null            00
false           01
true            02
0               0300
-1              0301
1               0302
2               0304
1.0             0400ca9a3b00000000      # 1e9 in LE
-0.0            040000000000000000
0.1             0400e1f50500000000      # 100000000
2.5689          04a04d1e9900000000      # 2568900000 (truncated)
NaN             09
"Cu"            05024375
["Cu",1]        0702050243750302
{"a":1}         08010501610302
{"b":1,"a":2}   080205016103040501620302   # keys a,b; 2 encodes as 0304
```

An implementation by another team is compatible if these vectors match.

## Why 10⁻⁹ and not 10⁻³

Milli-units are enough for coordinates (`GEOM_VERSION_V301 = 7` canonicalises them
to 1e-3 Å), but forces are of order `10⁻³` eV/Å and the gap is `10⁻²` eV: at a
10⁻³ scale the values `0.0004` and `0.0006` would both become `0`, while the
force tolerance is `0.02` eV/Å. Nano-units keep every significant digit (an
energy of 10³ eV → 10¹², far inside int64) and remove ULP noise at the same
time.

## Hybrid signatures: `pq`

A transaction may carry `"pq": [{"key": <hex>, "signature": <hex>}]`, at most 8
entries. `key` is an ML-DSA-65 (FIPS 204) public key (1952 bytes) and
`signature` is 3309 bytes over the **txid bytes** (the same message the
Ed25519 witness signs). The list is not part of `txid`: it is witness data, and
its authenticity comes from the address, which commits to both keys.

The rule, checked by `validate_tx` and by the block gate:

1. for every spent output whose policy is `p2pkh`, the
   satisfied path (the p2pkh itself, the inner of a timelock/hashlock, or the
   chosen branch of an `or`) must be answered by exactly one entry whose key
   makes that address together with the witness Ed25519 key
   (`address_v2_from_keys(ed, pq) == address`) and whose signature verifies;
2. an entry that answers no spent output is rejected - the list is not free
   space;
3. an m-of-n participant still signs with Ed25519; the policy PQ key is separate.

An `m_of_n` policy may carry `"pq_sha256": <64 hex>`: one PQ key **of the
policy**, independent of the participants. The key is the coordinator's
(deterministic from the coordinator wallet's master seed and the canonical
policy without `pq_sha256`), and spending such an output needs the m Ed25519
signatures **and** one `pq` entry whose key hashes to `pq_sha256`. Without the
field the policy stays Ed25519-only.

Sizes: one hybrid address spent costs ~5.2 KB on the wire; a transaction may
carry at most 8 such addresses, which stays inside the 512 KiB limit of one
tx-*.json.

## UTXO commitment and snapshots

The header carries `utxo_root`: the root of a binary Patricia trie over the
unspent set AFTER the block. A key and a value are

```
key    = sha256("cp2k-utxo-key-v2\0" + "txid:vout")
value  = sha256("cp2k-utxo-value-v2\0" +
                Wire({value, address, addresses, policy, height, coinbase}))
```

where `addresses` (the owners) are sorted, `height` is the block that created
the output and `coinbase` marks an emission (maturity uses it). The trie is
canonical and path-compressed:

```
leaf    H(0x00 ‖ varint(nbits) ‖ packed(bits) ‖ value)
ext     H(0x01 ‖ varint(nbits) ‖ packed(bits) ‖ child)
branch  H(0x02 ‖ left ‖ right)
empty   sha256("cp2k-trie-empty-v1")
```

An extension holds the bits every key under it shares; a leaf holds the rest of
its own key. No leaf order is needed: an update copies one root-to-leaf path
(O(log N) hashes) and shares the rest, so the commitment is incremental. A
proof is the list of steps from the root - extension bits, branch siblings and
the leaf suffix; the verifier replays the key bits, rebuilds the hashes
bottom-up and compares the root. Inclusion and non-inclusion are both
decidable.

`block_id` covers the field, so a peer cannot change the committed set behind a
block. The genesis has no transactions, so it carries the empty-trie root
`sha256("cp2k-trie-empty-v1")`.

A node serves the whole set of one height:

- `GET /utxo/snapshot?seq=N` -> `{seq, block_id, utxo_root, count, entries[]}`
- `GET /utxo/proof?seq=N&key=txid:vout` -> `{entry, count, path[]}`

The receiver rebuilds the root from the entries (or from one leaf and its path)
and compares it with `utxo_root` of block N, which it takes from
`GET /chain/header/N` or from a block it verified itself. A snapshot from an
untrusted master is therefore either provably right or refused; replay from
transactions stays the fallback.

The commitment is checked when a block is written, on the append path of a
foreign block (pre-state plus its transactions) and in a FULL chain check,
where the trie is advanced block by block (O(n log N), not O(n * N)). The
marker-based startup check verifies the head only - the history was checked
when it entered.

Installing a snapshot into the index is a deliberate operator action:

```
python3 -m dftnet.chain results/Cu --install-snapshot utxo-002500.json [--trust]
```

Without `--trust` the block must already be DFT-verified on this node. A
snapshot proves the SET matches the header, not that the history is real;
trusting a foreign history needs an anchor, and `--trust` states it explicitly.
Automatic adoption is deliberately not implemented.

## Current constants

Current wire constants: `PROTOCOL_VERSION` = `"v32"`, `BLOCK_VERSION` = 32,
`TX_VERSION` = 8,
`GEOM_VERSION` = 5 (genesis), `GEOM_VERSION_V301` = 7 (v30.1 scatter template
sampler), `GEOM_VERSION_V8` = 8 (compact bounded template sampler),
`TEMPLATE_VERSION` = 1 (v7 templates), `TEMPLATE_VERSION_V8` = 2 (v8 templates),
`TEMPLATE_VERSION_PROFILE` = 3 (v3 templates with a bound CP2K profile).
A version is part of every hash, so blocks written under another version do not
validate.

- Block 1 is the consensus genesis: plain header, fixed `GENESIS_NONCE`/
  `GENESIS_TIME`, no DFT, no state file and no coinbase; its `geom_version` is 5.
- Every block from seq 2 is a template block: the header adds `template_hash`,
  `base`, `worker_address`; `geom_version` is 7, 8 or 9 (a template block with
  any other value is refused). 7 is the v30.1 scatter sampler (`geometry_v301`):
  the cluster is grown from the template seed with covalent radii and
  species-aware hosts; bond lengths of homonuclear clusters are jittered (first
  bond ±3 %, two bonds to two bonded hosts 3-7 % from the host-host distance)
  so a homonuclear trimer is always scalene. 8 is the compact sampler
  (`geometry_v8`): the draw is confined to a bounded 3D ball or 2D ellipse;
  since v32 a homonuclear trimer drawn by v8 is rejected and redrawn unless
  its three sides differ by at least 3 % (the same symmetry-breaking rule as
  v7; an equilateral homonuclear trimer has a degenerate open-shell level and
  makes the OT SCF crawl).
  (radius ~0.6-0.7 × reference bond × n^(1/dim)), so the CP2K cell is ~12-15 Å
  for Cu n=2..5 with the same network cell padding (the padding formula is
  unchanged). The v8 draw is valence-aware for compounds: integer oxidation
  states come from the formula, only opposite-charge pairs may bond (no O-O in
  an oxide, no Na-Na in NaCl), each atom needs at least its valence partners
  (oxygen divalent whenever two cations exist) and non-bonded same-charge
  pairs keep a van der Waals separation; the master's dim policy falls back to
  3D when a composition has no valid 2D draw. Coordinates are canonicalised to
  10⁻³ Å by truncation; the header
  `atom_diameter` is derived from the draw (`draw_diameter`). A node issues the
  generator set by `template_geometry_version` in config.json (default 8 since
  the v30.2 fork decision, 2026-12-17; 7 remains accepted for v7 blocks;
  9 is opt-in). 9 is the fragment-mode compact sampler (`geometry_v9`): for a
  multi-unit molecular composition ((H2O)2, (CO2)2, ...) it builds independent
  v8 molecules and places them in the compact ellipsoid at a van der Waals
  separation (every inter-molecular pair >= 0.70 x vdW sum); a single formula
  unit, metals and ionic compounds draw exactly as v8. A node issues 9 only
  with `template_geometry_version = 9`, and every peer must accept 9.
- `cp2k_build` is part of `block_id` (a reproducibility label), but
  `verify_chain` does not require a single build: physical tolerances decide.
- The CP2K profile is **PBE-D3(BJ)**: `cp2k_params` carries `dftd3: true`,
  `dftd3_type: "DFTD3(BJ)"`, `dftd3_reference: "PBE"` and
  `dftd3_r_cutoff: 15.0`. The `dftd3.dat` parameter file must be in
  `CP2K_DATA_DIR`; a node that cannot run this profile is not a peer of the network.
- A new JSON field automatically enters the hash: `Wire` walks the whole
  object, so a field cannot be forgotten in the schema. That is why the header
  is checked for unknown fields.

## Block time and the adaptive atom count

`created_at` is consensus data; after the bootstrap the atom count follows the
measured block time, and a block up to one atom above the expected size is
accepted.

### 1. Block time

The header carries `created_at` (ISO 8601 UTC, seconds) and it is part of
`block_id`; it is the time source for consensus and is validated:

- strictly later than the median of the last (up to) 11 block times;
- within one day of the previous block: `prev - 86400 s <= created_at <= prev + 86400 s`;
- at most 2 hours ahead of the local clock (clock-skew allowance, never a
  schedule input).

The master writes its own clock when it assembles a block, clamped up when the
value is not strictly after the previous block. No extra header field is needed:
the rules apply to the existing fields.

### 2. Adaptive atom count

The schedule stops being a pure function of height after a bootstrap:

- the bootstrap schedule: heights 0-9 -> 2 atoms, 10-37 -> 3,
  38-89 -> 4, 90-169 -> 5;
- from height 170 the chain moves in epochs of 10 blocks. The expected `n` of an
  epoch comes from the previous epoch: `T` is the mean inter-block time over
  the blocks of that epoch whose `n` equals the expected value (intervals
  between median-time-past values, each capped at 1200 s). Fewer than 6 such
  blocks - the value is held;
- candidates are `m` in `{n-1, n, n+1}` within `[2, 2000]`, with
  `T(m) = T * (m/n)^3` (DFT cost grows about cubically) and
  `d(m) = |ln(T(m)/600)|`. The epoch adopts `m` only if `d(m) <= 0.85 * d(n)`,
  at most one step. A branch is checked by ITS OWN times and sizes: the local
  prefix is recorded into the schedule first, then every branch block as it
  passes, so the expected size at a branch height follows the branch history;
- a decrease (`m = n-1`) also requires the same verdict for the epoch before;
- the target is 600 s per block; at the floor (`n = 2`) the chain stays there.

### 3. Acceptance of a harder block

A block is accepted when `expected <= n <= expected+1`, never more: a verifier
must not be forced into an unbounded CP2K run. Every check that depends on the
size (state size, geometry, `nao`, forces) uses the block's own `n`; `dim` stays
a function of height, so a `+1` block at a 2D height may simply not fit its cell.
Blocks with `n != expected` do not enter the epoch measurement.

### 4. Isolated atom energy in the first computed block

The first computed block (seq 2) carries `e_isolated_atom: {element: eV}` in
`dft.json` - one reference value per element of the composition (Cu, Fe; Al
and O for Al2O3). The master computes the references at start-up and sends
the map with the template physics; the worker echoes it with its result and
the master compares it with its own references within the energy tolerance
before writing the block. Later blocks take `E_binding` from the first
computed block, so the value lives in the chain, not in a node-local cache. The map must match the composition, and
`e_binding_per_atom_ev` must follow from it and `energy_ev` - both are checked
without CP2K.

The reference is the NEUTRAL atom in its ground state: the
multiplicity is the tabulated 2S+1 (`elements.ATOM_GROUND_MULTIPLICITY`),
and the chain's charge does not leak into the isolated-atom run. A missing
entry is a startup error, not a parity guess.

## Chain identity

A chain of Cu and another chain of Cu are two different chains. The element name
is not an identity: two independent chains of one element would otherwise
accept each other's signed transfers.

### 1. The identity of a chain

The identity is the `block_id` of block 1 - the hash of the block that defines
the chain (diameter, chemistry, composition). A header does NOT repeat it:
blocks are already linked by `prev_id`, so the field was pure duplication. Block
1 is a special block built by one rule (`protocol/genesis.py`) with fixed
`GENESIS_NONCE`/`GENESIS_TIME` and no DFT/state file/coinbase; `state_sha256` is
the sha256 of the fixed sentence, and there is no state file. Composition and
chemistry come from config, so Cu and Al2O3 get different `block_id`s under the
same rule; a chain with another block 1 is refused at startup: two different
starting points cannot be one network.
There is no `chain_id` key in `config.json` and no pin; a node follows the chain
with the most VERIFIED work (a structural fast-sync tail is provisional: it
neither defends the chain nor earns a reorg), see ARCHITECTURE.md (fork choice).

### 2. `forkid` in the transaction

Every body carries the identity as `forkid` (64 hex), so it is part of `txid`
and of the signature. Every transaction of a block must carry that block's id;
a missing or foreign id makes the block invalid. The genesis has no transactions; every
coinbase is unsigned and `write_block` fills its `forkid` in.

### 3. Domains

The `block_id` and `txid` domains are `cp2k-block-v3\0` and `cp2k-tx-v1\0`;
`forkid` is hashed because `Wire` walks the whole object.

The route `/chain/height` reports `forkid` besides `element`, so a wallet
merges only the mempools of its own chain.

## Policy paths

A policy may wrap an `or`: `timelock{or{a,b}}` (a shared vesting account) or
`hashlock{or{a,b}}` (a swap with two recipients). The witness carries ONE
branch index per input, and it belongs to the `or` of the path the spender
chose - wherever that `or` sits, including under a `timelock`/`hashlock`
wrapper. With a single index, a policy that needs two branches would hold money
nobody could move, so such an output is invalid at the block gate.

`or` directly inside `or` is now refused by the schema. Two nested branches
need two indices, and the witness has one: the output would be equally
unspendable. It is also redundant - `or{or{a,b},c}` spends exactly like
`or{a,b,c}`. The refusal happens at the block gate, so a block holding such an
output is invalid instead of holding locked money.

## A second `or` anywhere

`or[a, timelock{n, or[b, c]}]` (and the `hashlock` form) is a path with two
`or`s, and the single `branch` index of the input would be read by both - the
outer `or` chooses the timelock, the inner one reads the same number and picks
another branch.

The schema tracks "an `or` was already seen on this path" through
`timelock`/`hashlock` wrappers as well, so a policy has at most one `or` at any
depth. Such a policy is a flat `or` written the long way (`or{a, timelock{n,
...}, c}`) or needs a witness that carries a path of indices - which the format
does not have. The refusal happens at the block gate: the output is invalid, not
locked.


## The isolated-atom reference state

The first computed block's `e_isolated_atom` is the neutral atom in its ground state. The
multiplicity is the tabulated 2S+1 (`core/elements.py`), not the parity of
the valence electron count, and the run's charge is 0 whatever the chain's
charge is. An electron-parity guess is wrong: an even count gets a closed shell
(O: 6 valence electrons -> singlet), which is not the physical atom. The isolated-atom run also stops at
`EPS_SCF 5e-4`: a single atom's OT gradient floors at ~2.6e-4 while the
energy is stable to ~1e-6 Ha, so the cluster criterion (the consensus
`eps_scf`, 1e-5 since v30.2) is unreachable there. Cluster runs keep the
consensus `eps_scf` (1e-5 in v30.2).

The tabulated values are covered by `test/test_zero_trust.py`.

## Cluster multiplicity (open-shell rule)

The multiplicity of a computed cluster is consensus data: it is in the block
header, in `block_id` and in the structure fingerprint, and every node derives
it by the same pure rule (`protocol/spin.py`) from the composition, the
chemistry profile (valence electrons per element), the charge and `n_atoms`:

1. oxidation states come from `protocol/chemistry.py` (0 for an elemental
   metal or an alloy); each element's valence shell configuration
   (`elements.VALENCE_SHELLS`, outer shell first) loses or gains
   electrons to reach that state;
2. unpaired electrons follow Hund's rule (high-spin 3d, low-spin 4d/5d, a
   p subshell with 1/2/3/2/1 unpaired for 1..5 electrons);
3. if any atom has a **partially filled d shell** (1..9 d electrons) the
   system is open-shell and the unpaired electrons couple ferromagnetically:
   `multiplicity = 1 + sum(unpaired)` (Fe n=3 -> 13, Fe2O3 n=5 -> 11,
   CuO n=2 -> 2, CuO n=4 -> 3, MnO2 -> 4, NiO -> 3, Cr2O3 -> 7);
4. otherwise the minimum spin is used: 1 for an even electron count, 2 for
   an odd one (Cu n=2/3/4 -> 1/2/1, Au n=3 -> 2, H2O/CO2/CH4/NaCl/MgO/Al2O3
   -> 1).

`2S` has the same parity as the electron count; if the model cannot describe
an unusual composition, the parity rule is used. The config `multiplicity`
field is not an override: a master cannot pick a convenient spin state. The
header check rejects a multiplicity that differs from the rule or is outside
`1..valence_electrons + 1` (the old `n_atoms + 1` bound was wrong for open
shells). Covered by `test/test_multiplicity_policy.py`.
