# Hash format (protocol v24, tx v6)

Everything that `block_id`, `txid` and `dft_sha256` depend on is serialised with
a **strict binary canon** (`src/dftnet/protocol/wire.py`), never as JSON text. JSON remains the
storage format only (human-readable, convenient for debugging); it is not
hashed.

Block time, the adaptive atom count and acceptance of a harder block (v17) are
specified at the end: [Protocol v17](#protocol-v17), and the chain identity
(v18) right after it: [Protocol v18](#protocol-v18-chain-identity).

Reference implementation: `src/dftnet/protocol/wire.py`. Russian version: `doc/ru/FORMAT.md`.

## Why

JSON is lenient: key order, whitespace, line breaks, `400` vs `400.0`,
`-0.0` vs `0.0`, Unicode normalisation. Hashing text gives different hashes for
the same data, and nodes diverge. The canon removes all of it: keys are sorted,
floats become integers in nano-units, `-0.0` becomes zero, NaN/±Inf have their
own tags.

## Types

| Tag | Type | Encoding |
|---|---|---|
| `0x00` | null | — |
| `0x01` | false | — |
| `0x02` | true | — |
| `0x03` | int | zigzag, then varint (LEB128). Integers are unbounded (garbage sums such as 10³⁰ still hash instead of raising) |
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
  rejected: otherwise `txid_of`/`dft_sha256` would raise on garbage input.
  Consensus rejects such numbers separately (`dft_number_problems`).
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
```

The transaction body carries `version` (=`TX_VERSION` = 6) and `chain_id` (the
forkid: the `block_id` of block 1, 64 hex), and a coinbase also carries
`height`. Both `version` and `chain_id` are part of `txid` and of the signature.
The genesis coinbase carries no `chain_id` (block 1 cannot know its own hash).

`chain_id` replaced the element name `chain` of tx v3. The name is not an
identity: every chain of Cu has it, so a transfer signed on one Cu chain was
valid on another Cu chain (same body, same `txid`, same signature, same UTXO).
Since v24 the value is not a random field but the hash of the block that
defines the chain: block 1 carries zeros in its header, its own `block_id` is
the identity, every later header repeats it and every body carries it (the
forkid, EIP-155-style). A signature therefore belongs to exactly one chain,
and two independently started chains differ because their block 1 differs
(nonce, time) - nothing is configured (audit 6e0b05f, M-01). An element name in
`chain_id` is refused, and so is a transaction with an older version.

Transaction outputs are `{value, policy}` (policy model, no VM): `p2pkh`,
`m_of_n` (n ≤ 15), `timelock`, `hashlock`, `or` (N ≤ 4). Any extra field makes
the block invalid (there are no "non-standard" outputs). An input is
`{txid, vout, witness, branch?, preimage?}`; witness data is not part of `txid`
(the signature covers the body, while `branch`/`preimage` are checked by the
policy).

`branch` is the index of the `or` branch this input takes. There is exactly one
`or` on a spendable path, at ANY depth: a second `or` - directly nested or under
a `timelock`/`hashlock` wrapper inside a branch - is refused (v20), because the
witness carries one index and both `or`s would read it.
`or[a, timelock{n, or[b, c]}]` used to send b's witness into c and lock b's
branch. The index is read at the `or` even when it sits under a wrapper, so
`timelock{or{..}}` is spendable; `branch` on a policy without an `or` is still
refused as garbage.

`state_sha256` is the sha256 of the **bytes** of the `.wfn` file (not JSON).

## Address

```
address = bech32( hrp="dft", data = sha256("cp2k-addr-v1|" + ed25519_public) )
```

32 hash bytes → 52 characters + 6 checksum characters, lower case only, total
length 62:
`dft1xjnvkynqtq49ycrch622llvkeyqz09nk5w308fru3gkcmm440y9q8v6wls`.
A typo in one or two characters breaks the checksum and is rejected before
sending; the old "64 hex" format is invalid (`keys.db` migrates
automatically).

Since v23 a `p2pkh` may also pay to a **v2 address** with a 33-byte payload,
committing to both keys:

```
address = bech32( hrp="dft", data = 0x02 + sha256("cp2k-addr-v2" + ed25519_public + ml_dsa_65_public) )
```

33 bytes -> 53 data characters + 6 checksum, 63 characters in total (a v1
address is 62); the same `dft1...` pattern of 58-59 data characters covers both.
Spending it needs both signatures (see below); v1 addresses (32-byte payload,
Ed25519 only) keep their rules.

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

An implementation by another team is compatible if these vectors match. The
`{"b":1,"a":2}` vector was wrong in the previous revision of this document
(`…016103020501620302`, i.e. 2 encoded as 1) — fixed; implementations that
checked against it must update.

## Why 10⁻⁹ and not 10⁻³

Milli-units are enough for coordinates (`GEOM_VERSION = 4` canonicalises them
to 1e-3 Å), but forces are of order `10⁻³` eV/Å and the gap is `10⁻²` eV: at a
10⁻³ scale the values `0.0004` and `0.0006` would both become `0`, while the
force tolerance is `0.02` eV/Å. Nano-units keep every significant digit (an
energy of 10³ eV → 10¹², far inside int64) and remove ULP noise at the same
time.

## Hybrid signatures: `pq` (tx v6)

A transaction may carry `"pq": [{"key": <hex>, "signature": <hex>}]`, at most 8
entries. `key` is an ML-DSA-65 (FIPS 204) public key (1952 bytes) and
`signature` is 3309 bytes over the **txid bytes** (the same message the
Ed25519 witness signs). The list is not part of `txid`: it is witness data, and
its authenticity comes from the address, which commits to both keys.

The rule, checked by `validate_tx` and by the block gate:

1. for every spent output whose policy is `p2pkh` with a v2 address, the
   satisfied path (the p2pkh itself, the inner of a timelock/hashlock, or the
   chosen branch of an `or`) must be answered by exactly one entry whose key
   makes that address together with the witness Ed25519 key
   (`address_v2_from_keys(ed, pq) == address`) and whose signature verifies;
2. an entry that answers no spent output is rejected - the list is not free
   space;
3. a v1 address needs no PQ part (old coins keep their rules).

An `m_of_n` policy may carry `"pq_sha256": <64 hex>`: one PQ key **of the
policy**, independent of the participants. The key is the coordinator's
(deterministic from the coordinator wallet's master seed and the canonical
policy without `pq_sha256`), and spending such an output needs the m Ed25519
signatures **and** one `pq` entry whose key hashes to `pq_sha256`. Without the
field the policy stays v1 (Ed25519 only).

Sizes: one hybrid address spent costs ~5.2 KB on the wire; a transaction may
carry at most 8 such addresses, which stays inside the 512 KiB limit of one
tx-*.json.

## Compatibility

What each bump of `BLOCK_VERSION`, `TX_VERSION` and `GEOM_VERSION` changed, and
what it breaks: [PROTOCOL_CHANGELOG.md](PROTOCOL_CHANGELOG.md).

- `BLOCK_VERSION = 24`, `TX_VERSION = 6` (identity from the data). The chain
  identity is the `block_id` of block 1: block 1 carries zeros in its header,
  every later header repeats that hash, and every transaction carries it as the
  forkid - except the genesis coinbase, which cannot know the hash. There is no
  random field and no setting: two independently started chains differ because
  their block 1 differs (nonce, time). A node follows the chain with the most
  work; `chain_id` in `config.json` is only an optional pin. Blocks of older
  versions are invalid (the version is in every hash); the chain was empty at
  the switch.
- `BLOCK_VERSION = 23`, `TX_VERSION = 5` (hybrid signatures). A `p2pkh` output
  may pay to a **v2 address** `dft1…` of 33 bytes of payload:
  `0x02 ‖ sha256("cp2k-addr-v2" ‖ ed25519_pub ‖ ml_dsa_65_pub)`, and spending it
  requires **both** signatures - the Ed25519 one (in the witness, as before) and
  one ML-DSA-65 entry in the transaction field `pq` (see below). v1 addresses
  (32-byte payload, Ed25519 only) keep their rules, so old coins do not change.
  The chain was empty (or test) at the switch: no migration.
- `BLOCK_VERSION = 22`, `TX_VERSION = 4`. Blocks and transactions of older
  versions are invalid under these rules. The chain was empty at the time of
  the switch, so no migration is required. Version 22 sizes the vacuum cell as
  max(diameter + 8 Å, 12 Å): a 20 Å floor cost 4.6× more per SCF step for a
  small cluster with the same numbers.
- `GEOM_VERSION = 4`: a cluster is grown from the seed with covalent radii and
  species-aware hosts (in a compound the bond is heteroatomic; a same-species
  atom with no partner yet is placed at a van der Waals distance). Coordinates
  are still canonicalised to 10⁻³ Å by truncation. Version 3 scattered atoms
  uniformly, which ignored chemistry: a random Al2O3 cluster had an Al-Al
  contact of 2.09 A and arbitrary coordination; version 2 collided on 2D
  geometries.
- `cp2k_build` is part of `block_id` (a reproducibility label), but
  `verify_chain` does not require a single build: physical tolerances decide.
- A new JSON field automatically enters the hash: `Wire` walks the whole
  object, so a field cannot be forgotten in the schema. That is why the header
  is checked for unknown fields.

## Protocol v17

The header field set is the v16 one; what changed is the meaning of
`created_at`, the atom-count rule after the bootstrap and the acceptance band.
`block_id` is computed exactly as above, so v16 and v17 blocks have different
ids even when every value but `version` matches.

### 1. Block time

The header carries `created_at` (ISO 8601 UTC, seconds) and it is part of
`block_id`; before v17 only its syntax was checked. Since v17 it is the time
source for consensus and is validated:

- strictly later than the median of the last (up to) 11 block times;
- within one day of the previous block: `prev - 86400 s <= created_at <= prev + 86400 s`;
- at most 2 hours ahead of the local clock (clock-skew allowance, never a
  schedule input).

The master writes its own clock when it assembles a block, clamped up when the
value is not strictly after the previous block. No new header field appears:
the v16 field set stays, only the rules (and `version`) change.

### 2. Adaptive atom count

The schedule stops being a pure function of height after a bootstrap:

- the bootstrap keeps the v16 schedule: heights 0-9 -> 2 atoms, 10-37 -> 3,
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

### 4. Isolated atom energy in block 1

Block 1 carries `e_isolated_atom: {element: eV}` in `dft.json` - one CP2K run
per element of the composition (Cu, Fe; Al and O for Al2O3). The first task is
composite: the master sends the element list with the geometry, the worker
runs each isolated atom and submits the map, the master compares it with its
own start-up runs within the energy tolerance before writing the block. Later
blocks take `E_binding` from block 1, so the value is no longer a node-local
cache. The map must match the composition, and `e_binding_per_atom_ev` must
follow from it and `energy_ev` - both are checked without CP2K.

The reference is the NEUTRAL atom in its ground state (v21): the
multiplicity is the tabulated 2S+1 (`elements.ATOM_GROUND_MULTIPLICITY`),
and the chain's charge does not leak into the isolated-atom run. A missing
entry is a startup error, not a parity guess.
### 5. Compatibility

`TX_VERSION` and `GEOM_VERSION` did not change in v17; the header field set did
not change either (time is the existing `created_at`); `BLOCK_VERSION = 17`. The
chain was empty at the switch, so no migration was needed.

## Protocol v18: chain identity

A chain of Cu and another chain of Cu are two different chains. Until v18 the
protocol had no field that said so: the only chain tag was `chain` - the
element name - and two independent chains of one element produced the same
`txid` for their genesis coinbases and accepted each other's signed transfers
(audit 6e0b05f, M-01).

### 1. `chain_id` in the header

The header carries `chain_id`: 64 hex characters. In block 1 the value is
zeros - the block cannot know its own hash - and that hash (its `block_id`) is
the identity of the chain. Every later block repeats the identity; a block with
another one is refused by the single-block gate and by `verify_chain`, even
when its `prev_id` matches: a chain cannot be rebranded mid-way.

Where the value comes from is not consensus and not a setting: it is the hash
of block 1, so two independently started chains differ whenever their block 1
differs (a fresh `nonce` and `created_at` make that the normal case), and a
chain whose block 1 is byte-identical IS the same chain. `chain_id` in
`config.json` is an optional pin (an expected identity) for a private network;
without it a node follows the most work, and a chain with another genesis is
just another branch from height 0 (v24 selection).

### 2. `chain_id` in the transaction

The body carries the same value (`TX_VERSION = 6`), so it is part of `txid` and
of the signature. Every transaction of a block must carry that block's id; a
missing or foreign id makes the block invalid. The genesis coinbase is the one
exception: it cannot know the hash, so it carries none; every other coinbase
is unsigned and `write_block` fills its id in.

### 3. Compatibility

`GEOM_VERSION` does not change. `BLOCK_VERSION = 18`, `TX_VERSION = 4`: the
header field set changed and the transaction body lost `chain`, so a v17 block
and a tx v3 transaction are invalid under these rules. The chain was empty at
the switch, so no migration was needed.

The `block_id` and `txid` domains are unchanged (`cp2k-block-v3\0`,
`cp2k-tx-v1\0`); the new field is hashed because `Wire` walks the whole object.
The route `/chain/height` reports `chain_id` besides `element`, so a wallet
merges only the mempools of its own chain.

## Protocol v19: policy paths

A policy may wrap an `or`: `timelock{or{a,b}}` (a shared vesting account) or
`hashlock{or{a,b}}` (a swap with two recipients). The witness carries ONE
branch index per input, and it belongs to the `or` of the path the spender
chose - wherever that `or` sits. Until v19 two things were wrong: the check
refused a `branch` on any policy whose top level was not `or` (so
`timelock{or{..}}` was unspendable), and the wallet dropped the branch while
descending through a `hashlock` (so `hashlock{or{..}}` was unspendable too).
Money sent to such an output was locked: the payer's block was valid and no key
could ever move the coins.

`or` directly inside `or` is now refused by the schema. Two nested branches
need two indices, and the witness has one: the output would be equally
unspendable. It is also redundant - `or{or{a,b},c}` spends exactly like
`or{a,b,c}`. The refusal happens at the block gate, so a block holding such an
output is invalid instead of holding locked money.
`TX_VERSION` and `GEOM_VERSION` do not change; `BLOCK_VERSION = 19`. The chain
was empty at the switch, so no migration was needed. Repro of the old
behaviour: `test/test_audit_repro.py` (`audit_policies2`, `audit_nested_or`).

### 1. Compatibility

No header field changed; only the rule set did, so `block_id` of a block that
contains no such output is unchanged for the same values - the version is in
the hash, so every id differs anyway (and a v18 node would accept the outputs a
v19 node refuses).

## Protocol v20: a second `or` anywhere

v19 refused `or` directly inside `or`, but the same hole stayed open one wrapper
deeper: `or[a, timelock{n, or[b, c]}]` (and the `hashlock` form) is a valid path
with two `or`s, and the single `branch` index of the input was read by both - the
outer `or` chose the timelock, the inner one read the same number and picked
another branch. On the stand the wallet of b built a transaction its own node
refused while c could spend b's branch (audit 2026-12-03, A-01).

The schema now tracks "an `or` was already seen on this path" through
`timelock`/`hashlock` wrappers as well, so a policy has at most one `or` at any
depth. Such a policy is a flat `or` written the long way (`or{a, timelock{n,
...}, c}`) or needs a witness that carries a path of indices - which the format
does not have. The refusal happens at the block gate: the output is invalid, not
locked.

`TX_VERSION` and `GEOM_VERSION` do not change; `BLOCK_VERSION = 20`. The chain
was empty at the switch. Repro: `audit_20261203_repro.py` (`repro_wrapped_or.py`),
regression: `test/test_audit_repro.py` (`A-01: ...`).


## Protocol v21: the isolated-atom reference state

Block 1's `e_isolated_atom` is the neutral atom in its ground state. The
multiplicity is the tabulated 2S+1 (`core/elements.py`), not the parity of
the valence electron count, and the run's charge is 0 whatever the chain's
charge is. With the parity guess an even electron count got a closed shell
(O: 6 valence electrons -> singlet), which is not the physical atom and did
not converge in the live Al2O3 probe. The isolated-atom run also stops at
`EPS_SCF 5e-4`: a single atom's OT gradient floors at ~2.6e-4 while the
energy is stable to ~1e-6 Ha, so the cluster criterion 1e-6 is unreachable
there. Cluster runs keep 1e-6.

`TX_VERSION` and `GEOM_VERSION` do not change; `BLOCK_VERSION = 21`. Al and
Cu keep their values (parity already matched the ground state); C, N, O,
Si, P, S, Ti, V, Cr, Mn, Fe, Co and Ni change theirs. The chain was empty at
the switch. Regression: `test/test_zero_trust.py` (v21 checks).
