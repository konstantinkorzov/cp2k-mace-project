# Protocol changelog

What a bump of `BLOCK_VERSION`, `TX_VERSION` or `GEOM_VERSION` means, and what it
breaks. The numbers live in `dftnet/protocol/consensus.py`; the byte format and
the reference vectors are in [FORMAT.md](FORMAT.md).

Russian version: [ru/PROTOCOL_CHANGELOG.md](../ru/PROTOCOL_CHANGELOG.md).

## Rules

1. **A bump is a fork, not an upgrade.** A block whose header carries an older
   `version` fails the header check (`dftnet/protocol/block.py`), and so does a
   transaction with an older `TX_VERSION`. Nodes move together or they split -
   and a split is silent until somebody compares chains.
2. **What forces a bump**: anything that changes `block_id`, `txid` or
   `geom_sha256` for the same physical work (a header field, a hash domain, a
   serialisation rule, a canonicalisation rule), and anything that changes a
   consensus number (subsidy, schedule, tolerances, `dim_for_height`, the
   chemistry profile).
3. **What does not**: execution settings (MPI ranks, OMP threads, print level -
   v8), node limits and quotas in `policy.py`, log format, HTTP routes that
   carry no consensus data.
4. **A bump lands with three things**: the constant, a row here, and a test that
   rejects the old value. While the chain holds no value a bump may rebuild
   history; after that it needs a migration plan.
5. **This file is written from now on.** Rows below were reconstructed from the
   code comments; versions that left no trace are listed as such instead of
   invented. The chain has been empty for every switch so far, so no data was
   ever invalidated.

## Block versions

| Version | Change | What it breaks |
|---|---|---|
| 1 | Original: hashes over JSON text, coordinates as computed. | - |
| 6 | `dim` follows the height (`dim_for_height`), not the master's task counter. | Masters with different counters issued 2D and 3D at one height. |
| 8 | MPI ranks and OMP threads became execution settings, not consensus. | Nothing on chain; a cluster could finally compute the schedule. |
| 9 | Chemistry profile (basis, potential, valence) in the header and in `block_id`. | Two catalogues computed different chemistry under one `block_id`. |
| 11 | Strict binary canon (`dftnet/protocol/wire.py`): key order and float noise no longer change hashes, `-0.0` equals `0.0`, integer and float stay distinguishable. | Every hash computed from JSON text, and any vector in FORMAT.md before the fix. |
| 12 | `chain` in the transaction body (see `TX_VERSION` 3) and 3D fallback when a flat cluster does not fit the cell. | A transfer signed for one system became valid on another; generation of large 2D clusters failed or left atoms outside the cell (audit 19, H-04). |
| 16 | The schema in FORMAT.md and WHITEPAPER.md §5.1 - policy outputs under `TX_VERSION` 2/3 and the header checks of `protocol/block.py`. | Everything older: header version, hash domains, transaction version. |
| 17 | `created_at` is consensus data (within a day of the previous block, strictly after the median of the last 11, at most 2 h ahead), and after block 170 the atom count follows measured block times (epochs of 10, `expected <= n <= expected+1`). Block 1 also carries the per-element `e_isolated_atom` map in `dft.json` (the first task is composite). Header field set unchanged. | Every `block_id` (the version is in the hash), the old height-only schedule, and `dft_sha256` of the first block: a v16 node accepts blocks a v17 node rejects, and after height 170 the sizes diverge. |
| 18 | `chain_id` is a header field - 32 bytes fixed by block 1, repeated by every later block (see `TX_VERSION` 4). | Every `block_id` (the field set and the version are in the hash), any block of another chain appended to this one, and the meaning of the system name as a chain tag: two chains of one element are now different chains (audit 6e0b05f, M-01). |
| 19 | The policy schema refuses `or` directly inside `or` (a witness carries one branch index per input; `or{or{a,b},c}` is `or{a,b,c}` written the long way). The branch index is now read at the `or` of the path even under a `timelock`/`hashlock` wrapper. | Any block holding an `or`-inside-`or` output: its money had no valid witness, so it was locked - the output is refused instead (audit repro `audit_nested_or.py`). Blocks with `timelock{or{..}}`/`hashlock{or{..}}` outputs are unaffected and become spendable (they were refused before). |
| 20 | A second `or` on a path is refused at ANY depth, not only a directly nested one (`or[a, timelock{n, or[b,c]}]`, `or[a, hashlock{.., or[b,c]}]`); the schema tracks "an `or` was already seen on this path". | Blocks holding such outputs: the single `branch` was read by two `or`s, so one owner's witness was routed into another branch and its own branch was unreachable (audit 2026-12-03, A-01). `timelock{or{..}}`/`hashlock{or{..}}` without a second `or` stay valid. |
| 21 | E_iso of an isolated atom is the neutral atom in its ground state: multiplicity from `elements.ATOM_GROUND_MULTIPLICITY`, charge 0; isolated atoms stop at `EPS_SCF 5e-4` (single-atom gradient floor), clusters keep 1e-6. | Block 1's `e_isolated_atom` map: a node with the old parity rule disagrees and is rejected. Al and Cu keep their values; C, N, O, Si, P, S, Ti, V, Cr, Mn, Fe, Co and Ni change (live Al2O3 probe: the O singlet did not converge). |
| 22 | The vacuum cell is max(diameter + 8 A, 12 A), not a 20 A floor: small clusters get 12 A, larger ones grow with the diameter. | Every cell and therefore every number (a few meV); the 20 A box cost 4.6x more per SCF step for a 5-atom cluster (live probe). |
| 23 | Hybrid signatures: a `p2pkh` output may pay to a v2 address that commits to both the Ed25519 and the ML-DSA-65 key, and spending it needs both (`pq`, see `TX_VERSION` 5); an `m_of_n` policy may carry its own PQ key (`pq_sha256`), independent of the participants. | Blocks of older versions; wallets must handle 33-byte address payloads. v1 addresses and their spends are unchanged. |
| 24 | The chain identity is the `block_id` of block 1, not a random header field: block 1 carries zeros in `chain_id`, and every later block repeats that hash. A node follows the chain with the most work, so a chain with another genesis is just another branch from height 0; `chain_id` in `config.json` is only an optional pin. | Every hash (the version is in it): a v23 chain cannot be continued, rebuild it. Nothing is configured, and two independently started chains differ because their block 1 differs (nonce, time). |
| 25 | A `p2pkh` output pays only to a hybrid address (Ed25519 + ML-DSA-65, 33-byte payload); a 32-byte key hash is not a payable address. | Every hash (the version is in it); old chains with plain-address outputs are not continued. An `m_of_n` policy still carries raw Ed25519 keys, identified by key id. |
| 26 | The consensus CP2K profile is PBE-D3(BJ): Grimme D3 with Becke-Johnson damping (`dftd3.dat`, `R_CUTOFF 15.0`); the four `dftd3*` keys are in `cp2k_params` and `block_id`. | Every hash; a v25 chain cannot be continued. A node without `dftd3.dat`, or with D3(zero) instead of D3(BJ), computes different numbers and is rejected. |
| 27 | `chain_id` is gone: the header no longer carries the identity of block 1 (it is still the `block_id` of block 1, and blocks are linked by `prev_id`), and `config.json` has no pin. Transactions carry the binding as `forkid` (see `TX_VERSION` 8). | Every `block_id` (the field set and the version are in the hash); a v26 chain cannot be continued. Nothing is configured any more: a chain with another genesis is just another branch from height 0. |
| 28 | Coinbase maturity is 30 blocks: an output of block N is spendable no earlier than N+30. This is a consensus number, so the block version is bumped. | Every `block_id` (the version is in the hash); a v27 chain cannot be continued and must be rebuilt. Old nodes accept an earlier spend and diverge. |
| 29 | The header carries `utxo_root`: the Merkle root of the unspent-output set AFTER the block. A node serves the set of any height (`/utxo/snapshot`) and inclusion proofs (`/utxo/proof`); a receiver rebuilds the root and compares it with the header, so a snapshot from an untrusted master is provably right or refused. | Every `block_id` (the field is in the hash) and the genesis of every system: a v28 chain cannot be continued. The header field set is closed, so a v28 block is refused. |
| 30 | **Current.** The commitment became incremental: `utxo_root` is the root of a binary Patricia trie (key `sha256("cp2k-utxo-key-v2"+txid:vout)`, value hash of the record, path-compressed nodes, proofs as root-to-leaf steps). A block update copies one path instead of rebuilding a sorted-tree root, and `-m dftnet.chain --install-snapshot` can load a verified set into the index. | Every `block_id` (the root definition is in the hash) and the genesis of every system: a v29 chain cannot be continued, and a v29 proof is not valid under v30. |

**Genesis (2026-12-07).** Block 1 is a special block
every node builds by one rule (`protocol/genesis.py`): fixed
`GENESIS_NONCE`/`GENESIS_TIME`, no DFT, no state and no coinbase; composition and
chemistry come from config. Cu and Al2O3 therefore get different `block_id`s
under the same rule and protocol version - this is not "a new consensus per
element". An empty chain writes the genesis at startup, a chain with another
block 1 is refused, and a peer with another genesis cannot replace the chain
even with more work. The header format is unchanged (one special acceptance
case); the genesis rule is part of v28 together with maturity 30. A node without
the new rule still accepts a foreign genesis and must be upgraded.

Not described anywhere in the code: versions 2-5, 7, 10 and 13-15. They were
superseded before the chain carried value; the header check rejects them, and
nothing on disk was produced with them. The coordinate rule is versioned
separately, as `GEOM_VERSION` (below).

**v30.1 - template blocks, the same `version` 30.** A block that carries a job
template adds `template_hash`, `base` and `worker_address` to the header; the
geometry is the draw of that template (`geom_version` 7) and the size is set by
the template and the quotas, not by the height. The coinbase pays the template
address exactly `REWARD_VALUE` and puts the remainder into one assembler
output. Because the field set is different, the two forms are told apart
without a version bump: a v30 header (no template fields, `geom_version` 5)
remains valid and verifiable, and both may live in one chain directory. A base
older than `TEMPLATE_WINDOW_BLOCKS` (10) or outside the chain is refused.

## Transaction versions

| Version | Change |
|---|---|
| 1 | Outputs are `{value, address}`; on read they are converted to `p2pkh`. |
| 2 | Outputs are policies: `p2pkh`, `m_of_n`, `timelock`, `hashlock`, `or` - one verification rule each, no interpreter, no loops. |
| 3 | The body carries `chain` (the system name), part of `txid`, so a signature over a transfer on one system is invalid on another (added with block v12). |
| 4 | Current: the body carries `chain_id` (32 bytes of the chain's identity, see block v18) instead of the name `chain`, part of `txid` and of the signature. Breaks every `txid` and every signature; the name was not an identity, so a transfer signed on one Cu chain was replayable on another Cu chain (audit 6e0b05f, M-01). |
| 5 | The `pq` field (ML-DSA-65 signatures of hybrid v2 addresses, one entry per spent address). It is witness data: not part of `txid`. | Transactions of older versions; a v2 spend without `pq` is rejected, an entry that answers no output is rejected. |
| 6 | `chain_id` is the forkid - the `block_id` of block 1 - required in every body except the genesis coinbase (which cannot know the hash). | Every `txid` and signature; a transfer is valid only on the chain whose block 1 hashes to its `chain_id`. |
| 7 | A `p2pkh` policy must carry a hybrid address; every spend of such an output requires its ML-DSA-65 entry in `pq`. | Every `txid` and signature; a plain-address output and an Ed25519-only spend are rejected. |
| 8 | **Current.** The body field `chain_id` is renamed `forkid` (the `block_id` of block 1); still required in every body except the genesis coinbase. | Every `txid` and signature; transactions of v7 (and older) are refused. |

`version` is mandatory and part of `txid`: two formats of one payment cannot
produce one `txid`.

## Geometry versions

| Version | Change |
|---|---|
| 1 | Coordinates as computed; `geom_sha256` depended on intermediate arithmetic. |
| 2 | Truncation to 10⁻³ Å, but it collided on 2D geometries. |
| 3 | The canonicalisation of FORMAT.md, where a 2D cluster is not confused with its distorting 3D neighbour. |
| 4 | Clusters are grown from the seed with covalent radii and species-aware hosts, not scattered uniformly. Every geometry for a given seed changes, so a block with `geom_version` 3 is rejected; the scattered rule ignored chemistry (an Al-Al contact of 2.09 A in a random oxide cluster; live Al2O3 probe). |
| 5 | Current: bond lengths of homonuclear clusters are jittered from the seed (the first bond ±3 %, the two bonds to two bonded hosts 3-7 % apart). A homonuclear trimer is no longer an equilateral triangle: the exact D3h Cu3 was Jahn-Teller degenerate (alpha gap -0.034 eV, 100-200 OT steps, one run in six never converged). Blocks with `geom_version` 4 are rejected. |

## Compatibility practice

- The reference vectors in FORMAT.md are the contract for a second
  implementation; a bump updates them in the same commit.
- `cp2k_build` is in `block_id` but `verify_chain` does not demand one build:
  physical tolerances decide, not a string.
- New header fields cannot be forgotten in the schema (`Wire` walks the whole
  object), which is why unknown fields are rejected: an unhashed field would let
  two nodes disagree about consensus data.
