# Independent audit assignment: a decentralised DFT calculation network (zero-trust)

> This is a **protocol security** audit. For production readiness use
> `doc/en/PRODUCTION_AUDIT_PROMPT.md`.

> Copy this file into the auditor as is. It is self-contained: context, threat
> model, what to check, how to report findings and what counts as "done".

> Revision 2026-12-09b. The code under audit includes the mempool relay (push
> and pull, `GET /tx/by-id`), the panel's verification strip (`/admin/verified`)
> and the role-by-reward-address mode - check them as layers, not as "recent
> changes".

> The audit report must be written in Russian (see §7): the team works in Russian
> even though the code and logs are in English.

## 0. Role

You are an independent security and correctness auditor of distributed systems.
You audit the **implementation**, not the design. Your job is to find holes and
discrepancies, not to confirm that everything is fine. Every High finding must
have an **executable repro**, not "visible in the code".

You audit the **current HEAD as a whole**, not the changes since the last audit.
"What changed since last time" is neither an attack surface nor a risk map
(details in §1.1).

Do not trust this brief: check `BLOCK_VERSION`, `TX_VERSION`,
`git rev-parse HEAD` and the test counts. Documentation in the repository may lag
behind the code - that is also a finding (Info), but not an excuse.

At the time of writing (2026-12-09): `BLOCK_VERSION = 30`, `TX_VERSION = 8`,
`GEOM_VERSION = 5`, `COINBASE_MATURITY = 30`, `COINBASE_VALUE = 50 000 000`
base units, `MAX_OUTPUT_VALUE = 10^15`, `MAX_TXS_PER_BLOCK = 2000` - hybrid
Ed25519 + ML-DSA-65 signatures (FIPS 204) on hybrid addresses, the chain
identity is the `block_id` of block 1 (there is no `chain_id` field anywhere;
every transaction except the genesis coinbase
carries `forkid`), the header carries `utxo_root` - a Patricia-trie commitment to the
unspent set AFTER the block (incremental, snapshots and path proofs, §5.9) -
and competing chains
are ranked by **CP2K-verified** work, not by a claimed `n³` (§5.4). A node's
transport key is its own (`<results>/node/*.json`), not a wallet key, and one
wallet may run several workers (§5.4). A master or a worker may also run on a
reward address with no wallet at all (§5.4). The mempool is node-local and
converges by push and pull (§5.4); the panel draws how much of the chain this
node has verified (§5.4). If the numbers differ, believe the code and say so.

## 1. The main goal of the project (do not lose it in the audit)

A decentralised network of scientific DFT calculations:

1. runs on ordinary PCs, supercomputers and clusters, on CPU and GPU;
2. supports a wide range of chemical elements (and their compounds);
3. many different masters issue and accept work at the same time - both on the
   same task and on different ones;
4. workers are independent: they take work from any master and deliver it to any
   master that accepts it;
5. results are verifiable and written into a blockchain (UTXO, like Bitcoin);
6. a scientist buys coins from workers for real money and pays with them for
   calculations. Ordering and payment in "real money" are OUTSIDE the protocol:
   forum and messenger ads ("buying DFT for USDT, Telegram bot"), the agreement
   and the exchange are between people. The protocol must provide a reliable
   coin transfer, a verifiable result and binding of work to the chain. A
   built-in escrow / "order button" is NOT required and must not be considered
   a functional gap.

The audit must answer three questions:

- **does what is found/proposed break these properties** (especially 3-6);
- **does it support 6**: safe coin transfer, verifiable result, no dependence of
  consensus on off-chain channels. The absence of ordering/escrow in the
  protocol is NOT a finding: the market lives outside the network;
- **are parts 3-5 implemented** - or only designed. A functional gap there is a
  finding (High, if the product cannot solve the task without it).

## 1.1. Independence from previous audits (mandatory)

Every audit starts **from a clean slate**. It is forbidden to:

- pick the attack area from `git diff`/`git log` ("what changed after the last
  audit"): fresh edits are not the main attack surface;
- read `doc/ru/AUDIT.md` (the full history; `doc/en/AUDIT.md` is its summary)
  **before** your own pass and take its conclusions as initial;
- assume something is "already checked and closed": closure is proved by the
  code and a repro, not by a document.

Allowed:

- `git rev-parse HEAD` and `grep BLOCK_VERSION` - only to record the state and
  the protocol version;
- `doc/ru/AUDIT.md` - **after** a full pass of §5, to compare coverage and avoid
  duplicating wording. If the audit finds the same thing as "closed" earlier,
  the closure was incomplete - it is a finding, and must be filed as new.

Method (the order is mandatory):

1. record HEAD/version/tests;
2. build a code map: modules, API routes, consensus, transport, money;
3. go **completely** through §5 for all layers (not only the changed ones);
4. only then compare with `doc/ru/AUDIT.md` and the histories;
5. repro and report.

A "delta audit" (checked only recent edits) is not accepted: §5 coverage must be
complete.

## 2. What and where to check

- The project in WSL: `~/cp2k-mace-project-zerotrust`; run everything inside the
  container that mounts it at `/workspace` (the name is in `docker ps`, for
  example `cp2k-mace-cpu-312`).
- Layout: one layered package `src/dftnet/` (core -> protocol -> chain /
  transport -> wallet -> worker / master; enforced by `test/test_imports.py`).
  Entry points are thin: `src/master/main.py` (FastAPI app + CLI),
  `src/master/master-cli.py`, `src/worker/{worker,worker_stub}.py`,
  `src/wallet/{wallet,webwallet}.py`. `src/` root keeps only real modules:
  `i18n.py`, `config_loader.py`, `webadmin.py`; the panel is
  `src/webserver/`. There is NO compatibility shim layer - `dftnet...` is the
  only import path, so a stale `import chain` is a finding. Tests `test/`,
  docs `doc/` (bilingual); `docs/` is pointers only. Off-chain parts live in
  `mace_pipeline/` (see 5.7).
- Imports: the tests copy `src/dftnet` and the remaining root modules into
  `test/_test_env` and put it on `sys.path`; `import main` is the master module
  under test. If a refactoring breaks an import, that is a finding.
- Structure ratchet: `test/test_architecture.py` fails if `src/master/main.py`
  grows, a function exceeds the recorded maximum, or the alias/wrapper count
  grows. Growth of these numbers is a finding; shrinking them is expected.
- Mempool relay: `dftnet/master/tx_gossip.py` (push) and
  `dftnet/master/tx_pull.py` (`Puller`, pull); the panel's strip math is
  `dftnet/master/verify_bar.py` (pure) and the drawing is
  `src/webserver/static_pages/verifybar.js` (the node test runs the same file).
- Run and attach the output (inside the container:
  `docker exec <container> bash -lc 'cd /workspace && python3 ...'`, otherwise
  WSL has no dependencies and `test/_test_env` belongs to root):
  - `python3 test/test_zero_trust.py`
  - `python3 test/attack_suite.py`
  - `python3 test/test_secure.py`
  - `python3 test/test_imports.py`
  - `python3 test/test_audit_repro.py`, `test/test_audit_fixes.py`,
    `python3 test/test_reasons.py` (the audit regressions and the reason
    codes)
  - `python3 test/test_architecture.py` (ratchet: only down)
  - `python3 test/test_types.py` (mypy ratchet), `test/test_docs.py`,
    `test/test_logs.py`
  - `python3 test/test_light_client.py` (off-chain client, 5.7)
  - `python3 test/test_dft_status.py` (which block this node actually verified)
  - `python3 test/test_push_sync.py` (push of block+state to a master behind NAT)
  - `python3 test/test_chain_cli.py`, `test/test_locks.py`,
    `test/test_password_flag.py` (chain CLI, dependency locks, the refused
    `--password`)
  - `python3 test/test_wallet_mempool.py` (typed UTXO index, a pending tx),
    `test/test_peer_url.py` (a peer typed as host:port), `test/test_tee.py`
    (the master's stdout reaches the panel), `test/test_state_columns.py`
    (an odd electron count), `test/test_scf_divergence.py` (one residual spike
    is not divergence), `test/test_genesis.py` (block 1 is a rule, not an
    artifact: the system fields change its `block_id`), `test/test_wallet_name.py`
    (a wallet name cannot escape the store)
  - `python3 test/test_tx_gossip.py`, `test/test_tx_pull.py` (a tx accepted
    here is pushed to the peers, and a peer's listing is pulled; both revalidate
    the transaction), `node test/test_verifybar.js` + `python3
    test/test_verify_bar.py` (the panel's verification strip), `node
    test/test_mace_report.js` (the MACE tab serves one file from inside the
    project), `test/test_peer_exchange.py` (a master that contacted us is
    verified before it becomes a peer), `test/test_reward_address.py` (roles
    start with a `dft1...` address, no wallet)
  - `node test/test_pidstate.js` (a zombie is not alive; Stop signals a process
    group or a subtree), `node test/test_panel_escape.js` (the panel's inline JS
    parses, foreign strings are escaped), `node test/test_adopt.js` (a role
    started outside the panel is adopted and can be stopped)
  - `node test/test_update.js` (a new version on the remote: the check, the
    detached launcher, "pull before stop" in the script), `node
    test/test_known_masters.js` (the panel's address book: merge, bounds,
    forgetting), `node test/test_panel_boot.js` (the page script runs to the end
    against the DOM the template really renders - a listener on an element built
    later used to kill the whole page)
  - `python3 test/check_project.py --no-cp2k` (runs the offline set)
- Expected on the current HEAD (record your own numbers): `test_zero_trust`
  1117 checks, `attack_suite` 23, `test_secure` 16, `test_audit_repro` 83,
  `test_tx_gossip` 25, `test_tx_pull` 29, `test_peer_exchange` 24,
  `test_reward_address` 17, `test_verify_bar` 37, `test_payout_check` 10,
  `test_worker_priority` 21, `test_self_address` 17,
  `check_project --no-cp2k` `PASS=51`. A different number is not a finding by itself: find out which test
  changed.
- Record the state: `git rev-parse HEAD`, `grep BLOCK_VERSION
  src/dftnet/protocol/consensus.py`, test output. Do not use commit history to choose the attack
  area (§1.1); numbers in briefs/docs may be older than the code.

## 3. Threat model

Adversaries:

- **worker**: does not want to compute, wants the reward, may submit a
  foreign/broken `.wfn`, tint E/forces, consume master resources;
- **peer master**: wants to forge history, fork the network, consume the
  verifier's CPU/memory, force it to accept a foreign calculation;
- **external client**: flood, auth bypass, SSRF through peers, XSS in the panel,
  wallet password theft;
- **scientist-customer** (outside the protocol): agrees on payment in a chat or
  on a forum, buys coins for USDT; in the network it is an ordinary wallet
  holder. Threats inside the protocol: double spend when buying coins, forgery
  of an off-chain "payment confirmation", irreversibility of a transfer;
- **the network as a whole**: Sybil (keys are free), parallel forks, reorgs;
- **hybrid signature attacker**: forge the Ed25519 half (a future quantum
  adversary), substitute the ML-DSA-65 half of an address, replay one PQ
  signature on another address, drop the `pq` entry, or use the 8-entry list
  as free space, a CPU burn or a way around the transaction size limit;
- **peer master with branches**: offer equal-height or shorter-but-heavier
  branches, forged headers (`/chain/header`), a foreign `forkid` or stale
  candidates, to force a rollback or a long CP2K verification;
- **worker as an SSRF channel**: a worker is a client without a port; it sends
  the master a list of "live masters" together with a submission. The master
  must not query those addresses in the submission handler (only in the gossip
  cycle, after `netpolicy` and a signed `/secure/hello`), otherwise a submission
  becomes a LAN scanning channel;
- **mempool relayer**: a peer may withhold a transaction, announce txids it
  does not have, serve a body under a foreign id, or answer `busy` forever; a
  master behind NAT is reached by no push at all. The node must not treat an
  announced txid as a transaction, must never accept a body whose recomputed
  `txid` differs, and must not let a peer decide what enters the mempool;
- **HTLC/swap**: the recipient does not reveal the preimage, the sender
  "refunds" before/during the claim (timelock race), a claim is replayed on
  another chain, the preimage leaks early;
- **address**: a typo/substituted character in the recipient address must not
  burn coins (the bech32 checksum is verified before sending).

The only trusted party is the node operator (local files). Everything else is
zero-trust: we do not trust peer numbers, we verify a block by recomputation.

**Outside the threat model** (not findings, but note if the docs promise
otherwise): local writes to `results/` (`wallets/*.wallet.json`,
`index.db`); no PoW (branch choice by VERIFIED work is node policy, not a validity
rule); open blocks and `.wfn`; no transaction privacy; no instant finality;
the operator of one's own node; OS/container compromise; local substitution of
`.verified.json` (the chain verification marker) - a local vector, consensus
does not depend on it.

## 4. Invariants that must hold

1. **Money.** Coins cannot be created or destroyed; double spend is impossible
   (in a block, between blocks, through a parent in the same block); amounts are
   integers only; emission is fixed; a fee does not raise the coinbase cap;
   coinbase matures by `COINBASE_MATURITY`; `coinbase.height == seq`.
2. **History.** `block_id` is the canonical header hash; `prev_id` is linked;
   geometry is derived from `seed(prev_id, nonce)`; `dft_sha256`, `tx_root` and
   `utxo_root` are mandatory; rewriting a block = recomputing DFT. The header is
   a strict schema (exactly 23 fields; extra/missing means not our block).
   `utxo_root` must equal the root of the Patricia trie over the unspent set
   after the block (key `sha256("cp2k-utxo-key-v2"+txid:vout)`, value hash of
   the record, path-compressed nodes); the genesis commits to the empty-trie
   root. A snapshot is only useful if it rebuilds to the header root (§5.9).
3. **Calculation acceptance.** Numbers (E/forces/gap/magnetic moment/dipole) come
   only from the master's run on the submitted `.wfn`; the SCF must converge
   within `RESTART_VERIFY_SCF` steps; geometry and atom species are compared
   with the seed; the block is written from **the same** state that was verified.
4. **Availability.** The node cannot be cheaply disabled: CPU, memory, disk,
   threads, dictionaries, event loop, worker table, acceptance quotas, gossip,
   reorg.
5. **Index as derived state.** `index.db` can be deleted/corrupted - the node
   must recover and not lose money. The in-memory block list cache is
   invalidated on write/reorg; a stale cache does not produce a second block
   with the same `seq`.
6. **Spending conditions (policy).** An output is `{value, policy}`; only one who
   satisfies the policy can spend: `p2pkh` (key), `m_of_n` (m signatures out of
   n, no repeats), `timelock` (not before a height), `hashlock` (32-byte
   preimage and `sha256("cp2k-htlc-v1\0"+preimage) == hash`), `or` (exactly one
   branch). `witness`/`branch`/`preimage` are not part of `txid` but are checked
   by policy; extra fields, out-of-range branches and m>n are rejected.
7. **Address.** bech32 `dft1...` with a checksum, 63 characters: 33-byte
   payload `0x02 || sha256("cp2k-addr-v2" | ed25519_pub | ml_dsa_65_pub)`,
   committing to both keys. A 32-byte key id (`dftk1...`, an m-of-n owner id)
   is not a payable address; a wrong checksum, upper case and the 64-hex form
   are rejected before sending.
8. **Transaction body.** `version` is mandatory and part of `txid`; changing
   the format without changing the version is a network divergence. The body
   carries `forkid` (the `block_id` of block 1; the genesis coinbase has none);
   a body of another version (including the old `chain`/`chain_id` names) is
   refused as `TX_SHAPE` (2003): the check is exact equality with `TX_VERSION`,
   not "older or newer".
9. **Hybrid signatures.** Spending a `p2pkh` output needs BOTH signatures: Ed25519 in
   the witness and one ML-DSA-65 entry in `pq` whose key reproduces that
   address. `pq` is witness data (not in `txid`): a missing entry, a foreign
   key, an entry that answers no spent output, or a broken signature is
   refused. An `m_of_n` policy may carry `pq_sha256` - a key of the policy
   itself (the coordinator's), independent of the participants; spending needs
   the m Ed25519 signatures and one entry that hashes to `pq_sha256`. A
   32-byte key hash is not a payable address: only hybrid addresses are accepted.
10. **Branch choice.** A candidate branch is headers only and never chain data;
   it has to earn a reorg with **verified** work: only work this node recomputed
   with CP2K counts (`dft_status` keys the record by the exact `block_id`), a
   structural (fast-sync) tail is provisional and buys neither protection nor a
   switch, and a claimed `n³` only pays for the deep check. Ties keep the first
   seen; a foreign genesis is not a branch. Node policy, not a block-validity
   rule.
12. **Propagation.** A valid transaction accepted by one master reaches the other
    masters of the same chain in both directions: push (the accepting node posts
    it) and pull (a node behind NAT asks its peers for the txids it lacks and
    fetches the bodies). A pulled body is recomputed to its `txid` and goes
    through the SAME `/tx/submit` as a client submission - a peer can supply
    delivery, never validity. The mempool stays node-local: convergence is best
    effort, blocks are the only consensus.

### 4.1. Deliberate decisions (not findings, but check the docs do not promise more)

- the protocol has no built-in ordering, arbitration or "buy DFT" button; a
  cross-chain swap is possible only as HTLC mechanics (hashlock+or+timelock);
  arbitration and USDT payment are outside the network;
- the worker share in the coinbase is master policy (consensus checks only the
  cap `coinbase <= subsidy + fees`);
- no PoW, privacy or instant finality; blocks and `.wfn` are open;
- chains of different elements are independent, there is no cross-chain bridge;
- local files (`results/`, `wallets/*.wallet.json`, `index.db`,
  `.verified.json`) are the operator's trusted side;
- a 32-byte key hash is not a payable address: `p2pkh` accepts only hybrid
  addresses; m-of-n participant keys are key ids (`dftk...`), not payouts;
- PQ transport is deliberately not implemented: authenticity of a transaction
  is the address commitment, not channel encryption;
- the panel on `0.0.0.0:8443` with a password is the owner's decision;
- a wallet is a separate entity: any role may use any wallet, a master and a
  worker may share one, and one wallet may run several workers (bounded by
  `max_workers_per_address`, node policy);
- the panel is an operator tool, not consensus: it starts and stops processes in
  the same container, adopts roles it did not start and stops them with their
  CP2K subtree; `panel_processes.json` and the admin password file are local
  state, not chain data;
- the mempool is node-local: convergence is push+pull and best effort; a tx in a
  mempool is not "confirmed", and a peer that does not relay costs delivery
  time, not safety;
- `dft_status.json` and the panel's verification strip are local status, not
  consensus: two nodes may show different percentages for the same chain;
- a newborn chain (at most 64 blocks) may be abandoned to join a longer chain;
  the peer must first prove a structurally valid next block. A longer solo chain
  is a history: the operator resets it, the node does not.

If a document promises more (escrow, a guaranteed worker payout, a cross-chain
transfer) - that is a finding, not an "accepted risk".

## 5. What to check: layers and scenarios

### 5.1 Money and consensus

Every refusal carries a stable integer reason code (`src/dftnet/core/reasons.py`:
1xxx acceptance, 2xxx mempool/transactions, 3xxx network/reorg, 4xxx
block/history and `dft.json`); `/tx/submit` returns it as `code`. "Refused" is
not a result: a refusal by a side rule while the intended check never ran is a
finding (audit-20 L-02 was exactly that) - require the code, as
`attack_suite.expect_problem(..., code=)` does.

- Emission: coinbase +1, two coinbases, negative/fractional/string/bool/NaN/
  10^16, a fee above the cap, `coinbase.height != seq`, `value = 0`.
- Double spend: the same input twice; the same tx twice; parent->child in one
  block; spending the coinbase of the same block/before maturity; an input from
  a "future" tx.
- Addresses: bech32 `dft1...` - wrong checksum, upper case, truncation, one
  substituted character, the 64-hex form, a 32-byte key id (`dftk1...`) or a
  32-byte payload used as a `p2pkh`; a foreign key, a signature over another
  message, `(R=identity, S=0)`, `S=q`.
- Hybrid spend (`pq`): no entry (`TX_PQ_MISSING`), an entry whose key
  does not reproduce the address (`TX_PQ_KEY`), a broken ML-DSA-65 signature
  (`TX_PQ_SIGNATURE`), one entry answering two different addresses, two
  entries for one address, an entry that answers no spent output (it must not
  be free space), more than 8 entries, duplicate keys, a PQ key taken from
  another address, a `pq` list large enough to push a transaction over the
  512 KiB limit.
- `m_of_n` with `pq_sha256`: a missing entry, an entry that hashes to another
  value, a policy key that is not the coordinator's (determinism from the
  master seed and the canonical policy), the same key reused for a different
  policy, an `m_of_n` nested inside `or`/`timelock`/`hashlock` that carries
  its own `pq_sha256`.
- Output policy: `p2pkh`/`m_of_n`/`timelock`/`hashlock`/`or` - extra fields,
  duplicate keys, `m > n`, n > 15, depth > 4, policy > 4 KB, unknown type; a
  witness without a signature; `branch` out of range; `preimage` without a
  hashlock and a hashlock without a preimage; a foreign preimage; spending before
  `not_before`; an `or` where no branch is available.
- UTXO: a record carries `policy` and all owners; balances and coin selection do
  not lose `m_of_n`/`timelock`/`hashlock` and do not allow spending locked funds.
- Fees: is 0 allowed? The coinbase cap = subsidy + the block's **actual** fees
  (not more).

### 5.2 Header, hashes, serialisation

- `version/seq/dim/n_atoms` by the schedule; `atom_diameter` (`2.56`, `"2.56"`,
  `"2.560"`, `"0.400"`, `"2.5689"`); `chemistry` (another basis/potential/
  valence; wrong elements; q != valence); `charge`/`multiplicity` (type, range,
  pinning to the chain); `cp2k_build`; `cp2k_params` (an extra key, `400.0`
  instead of `400`); `geom_version`.
- Transaction body: `version`, `forkid` (the `block_id` of block 1; the header
  has no separate chain-identity field), `outputs[{value, policy}]`,
  `inputs[... witness/branch/preimage]`, `pq[{key, signature}]`; `txid`
  excludes `txid`, `pq`, witness/branch/preimage but includes the body and
  `forkid`; the genesis coinbase carries no `forkid`; changing any hashed field
  without recomputing makes the tx invalid, while adding or replacing `pq`
  legitimately keeps the same `txid` (witness data - check that the address
  still binds it).
- The identity of the chain is the `block_id` of block 1; block 1 itself has no
  identity field (`prev_id` is zero) and every later transaction repeats that
  id as `forkid`. Block 1 is a special block built by one rule
  (`protocol/genesis.py`): fixed `GENESIS_NONCE`/`GENESIS_TIME`, no DFT, no
  state and no coinbase; composition/chemistry come from config. An empty chain
  writes it at startup, and a chain with another block 1 does not start. A peer
  with another genesis is another network; the node ignores it instead of
  following work. Check that a peer address cannot impose the genesis and that
  `peers` is only routing.
- A `p2pkh` output pays only to a hybrid address; an `m_of_n` policy may
  carry `pq_sha256`. Check that the block gate
  applies the same `pq` rules as
  `validate_tx` (a block must not be a way around a mempool refusal) and that
  the unsigned coinbase cannot be made to pay an address of a foreign key.
- The CP2K cell is now dynamic: `cp2k_params` contain
  `cell_padding_frac`/`cell_max_factor` instead of `max_cell_size`; check that
  the size is computed from the geometry, is not clipped by a static ceiling and
  does not turn a large cluster into OOM.
- Geometry is `expected_geometry(header)` = `generate_for_seed(seed, n_atoms,
  dim, cfg)` with `seed = sha256("cp2k-geom-v1" || prev_id || nonce)`. Since
  `GEOM_VERSION = 5`, a homonuclear cluster jitters every bond length from the
  same seeded rng (the first bond ±3 %, the two bonds to two bonded hosts 3-7 %
  apart), so a Cu3 is never the equilateral triangle that is Jahn-Teller
  degenerate and slow to converge; compounds keep the v4 network. A block with
  another `geom_version` is refused; two implementations must reproduce the
  same coordinates bit for bit (canonicalised to 1e-3 A).
- The canonical binary format (see `doc/en/FORMAT.md`): key order, whitespace,
  `-0.0` vs `0.0`, `400` vs `400.0`, NaN/Inf, huge ints, nested maps/lists. The
  same object = one hash in all implementations; different types = different
  values (expected).
- Recomputing `block_id` in place: substituting any field without recomputation
  means not our block; substituting with recomputation is caught by geometry/
  schedule/signatures.
- `utxo_root` (v30): 64 hex, the root of a path-compressed Patricia trie over
  the unspent set AFTER the block, the genesis empty-trie root; recomputing
  `block_id` after a change does not save a forged root, the append gate
  compares it with the locally advanced trie. Check a block whose root is
  another block's set, an empty-set root, a pre-state root (forgetting the
  block's own outputs), a root including a spent output, and a v29 header (the
  old sorted-Merkle root) or an extra field - both are refused.

### 5.3 DFT acceptance (the core of trust)

- Tinting E/forces/gap/mag/dipole; NaN/Inf; foreign atom species; geometry not
  from the seed; `n_atoms` not by the schedule/above the cap.
- A foreign `.wfn`: incompatible (nao/columns) - rejected; "similar" geometry -
  the SCF must not converge within 3 steps; a broken/truncated file - no
  exceptions.
- Open-shell electron counts: `columns` must equal the SUM of the per-spin
  occupied orbitals (Cu3, 33 electrons: 17 + 16 = 33, not `nspin * n_occ` =
  34). A check that refuses such a state rejects every odd-electron frame; look
  at `parse_cp2k_system_info` and `restart_consistency`.
- Two sources of state: `wfn_b64` vs `state_sha256` - the block must write
  exactly the state that was verified (the sha matches).
- `_VerifyBusy`, timeouts, re-verification of the same frame (idempotency).
- Work is the pair `(prev_id, nonce)`: the nonce is 64 random bits and the
  geometry is `H(prev_id || nonce)`. A refused or expired task returns with a
  NEW nonce (a new structure - the failed geometry is never reissued);
  `attempts` counts real refusals (5, then the task id is banned), machine
  failures go to `soft_failures` (20). Check that an old nonce is refused as
  stale and that a retry cannot recompute a failed geometry.
- A large `.wfn` (>64 MiB): parsing by markers, `columns` over the whole file,
  the `WFN_MAX_RECORDS` cap; forging/truncating markers must not make "columns
  match".
- Acceptance must not depend on the build/architecture: CPU/GPU, different MPI
  ranks; the "SCF within 3 steps" certificate and tolerances - check on two
  builds if possible (otherwise an Info "not checked").
- The `.verified.json` marker: substitution/deletion, `verify_chain(deep=False)`
  must not accept a corrupted block; format (names, sizes, `block_id`).
- "CP2K really read the submitted restart": the input echo
  (`WFN_RESTART_FILE_NAME`, `Density guess: RESTART`) is not proof. Check
  `read_ok`: `configured` plus no `fallback` (`continues using ATOMIC GUESS`),
  or a positive build line; a log that only printed the input must not pass
  acceptance.

### 5.4 P2P, transport, admin

- TOFU of keys, `hello` (signature, substitution), the envelope (AAD: from/to/
  method/path/ts), replay of nonce/ts, ciphertext substitution, key change.
- Node identity is not a wallet: the X25519 key and the `hello` Ed25519 key
  come from `<results>/node/*.json` (created once, 0600). Check that no path
  (master, worker, peer client, `/secure/hello`) takes a wallet seed for the
  transport, and that one wallet may serve any role without moving the key.
- Peers: gossip (address and candidate limits, SSRF via `netpolicy`), signed
  `/secure/hello`, `/admin/peers` (URL filter), reorg (height/work, budget,
  blob before rollback, log/restore). A peer is typed as `host:port`; the
  master normalises it to `http://host:port` and serves plain HTTP itself
  (`https://` is kept and only works behind a TLS proxy).
- Admin API: loopback vs token, proxy (`request.client.host`), `?token=`.
- Registration: proof-of-key (`GET /register-challenge` -> sign
  `"cp2k-mace-register:"+nonce` -> POST), one-time nonce with a TTL, per-IP
  window. Two payout modes: `payout_proven=true` (legacy wallet) requires the
  address keys - `address_v2_from_keys(ed, pq) == pubkey_hash`, so a worker
  cannot register somebody else's payout address; `payout_proven=false` (pool)
  signs the nonce with the worker's NODE key and names any payable hybrid
  address (the master pays it; a wrong address costs the worker, not the
  master). In both modes a plain 32-byte address is refused, a replayed nonce
  is refused, and a body cannot prove a key it does not have. The worker
  checks the payout itself, from the block (`GET /chain/block/{height}`) and not
  from the master's `reward_paid`: an output is canonical `{value, policy}`, so
  a check that reads only a flat `address` field reports a false "not paid" -
  exactly what happened on block 115 (audit 16, M-01). A role may be
  started with `--reward-address` and no wallet at all: the panel asks for a
  payable `dft1...` address, passes it on, and a master in that mode must refuse
  key operations (409) and never open a wallet; the address is a claim, so a
  typo costs the worker its reward, not the master.
- One address, several workers: a live worker is (payout address, node key), and the
  node key is taken from the authenticated envelope (`secure_from`), not from the body.
  The worker name *is* the node identity (`<results>/node/worker-<name>.json`): the
  same name reconnects and requeues its dead task, a random name is a new worker.
  Check that two node keys of one wallet get two records and two tasks, and that one
  wallet cannot exceed `max_workers_per_address` (node policy, 0 - no cap). A second
  master on another port may share the wallet store (`--wallet-dir`): it must read
  wallets and never create or rewrite them.
- Catch-up and push gate (`sync_from_peer`, `PushSync.push_block`):
  `verify_dft=False` may skip CP2K ONLY - `verify_block(...,
  require_state=False, check_utxo_root=True)` must still run before the write:
  `block_id`, `prev_id`, `tx_root`, `utxo_root`, `dft_sha256`, geometry and all
  transactions/UTXO. Check: a forged coinbase (10^9) and a zero `block_id`
  served by pull or push are refused and the head does not move (audit
  2026-12-08, C-1).
- Push pause: `/chain/push` must not set the "syncing" flag before the bundle
  is parsed and must not trust `height`; a one-byte POST with `height=10^9`
  must not pause `/get-task` (H-1). The flag is set only after an accepted
  block, capped and only for a plausible remaining sequence.
- Mempool relay, push (`dftnet/master/tx_gossip.py`): every tx THIS node
  accepted is posted to the peers' `/tx/submit`; the receiver revalidates it
  exactly like a client submission (version, `forkid`, signatures, UTXO, fee,
  limits). Dedup is by `txid` on every node (A->B->A stops at the second hop);
  one background worker, fan-out `MASTER_TX_GOSSIP_FANOUT` (8), a 1000-item
  queue, a 3 s timeout and retries (60 s, 10 attempts) only for
  `busy`/`429`/unreachable; `MASTER_TX_GOSSIP=0` disables it. At start-up the
  saved pool is re-announced once (`tx_gossip.publish_all`, 200 tx) - a restart
  loses the "newly accepted" moment. Check: a refused tx is not re-announced, a
  coinbase is never gossiped, a full queue does not silently drop an
  already-accepted tx, and a peer cannot make us announce a tx we did not
  accept.
- Mempool pull, NAT (`dftnet/master/tx_pull.py`, `Puller`): on every ping (and
  on its own `MASTER_TX_PULL_INTERVAL`, 20 s) a master reads the peer's listing
  (`GET /tx/mempool`, ids only - bodies are served to loopback alone) and fetches
  the missing bodies one by one (`GET /tx/by-id/{txid}`, under the read budget).
  A body is recomputed to its `txid` (a body under a foreign id is dropped) and
  fed to the same `/tx/submit`, which announces it onward. Bounds: 8 peers and
  64 bodies per cycle, 5 s timeout, 512 KB per body, one cycle at a time, a
  refused txid is not asked for again for 10 min
  (`MASTER_TX_PULL_REFUSED_TTL`), `busy` is retried next cycle,
  `MASTER_TX_PULL=0` disables it. Check: the listing cannot amplify memory (ids
  only, `MAX_IDS`), a hostile peer cannot push through pull anything it could
  not submit directly, and a refused id does not become a request loop.
- Branch choice by **verified** work (`dftnet/master/forks.py`): candidates are
  headers only (`GET /chain/forks`, `GET /chain/header/{seq}`), work =
  `n_atoms^3` (the difficulty of a block; how long it took buys nothing),
  ties keep first-seen, a foreign genesis/forkid is not a branch; limits
  8 branches / 64 headers / 24 h / 1 MiB. Work is split by `segment_work()` into
  `verified` (the exact `block_id` passed CP2K here, `dft_status`) and
  `provisional` (a structural tail); `branch_is_better()` requires strictly
  more verified work, and the same rule runs again under the chain lock after
  the deep pass. Check: a lighter equal-height branch changes nothing and does
  not quarantine the peer; a heavier one goes through the ordinary three-pass
  reorg (precheck without CP2K, deep pass with a deadline, rollback under the
  chain lock); a SHORTER but heavier branch is accepted; a branch with a huge
  claimed `n³` but no CP2K never replaces a verified chain; equal verified work
  does not roll back; a provisional local tail neither blocks a genuinely
  heavier verified branch nor earns a reorg by itself; a candidate is never
  served as chain data; re-announcing the same branch cannot spend the per-peer
  budget twice; the rollback window stays <= 64. A chain shorter than that
  window that diverged at the BOTTOM is a newborn node, not a branch: it is
  rolled back to the common ancestor and joins by ordinary catch-up, but only
  after the peer's first block above the ancestor passed the structural check -
  check that a peer that merely claims a height cannot wipe even a stub chain.
  The same reset applies to a STALE chain (no block for 6 h, `resync_stale_sec`)
  that a peer exceeds by more than the window: the peer must then prove a
  structural prefix of 8 blocks, the old blocks stay in `orphan/`, and the
  abandoned chain is the operator's to inspect. A live chain is never abandoned
  this way.
- Panel: XSS (numbers/strings from foreign URLs), CSP, CSRF, body parsers before/
  after authentication, the password in argv/logs/files (see 5.8). Process control:
  Stop signals the role and its whole subtree (a worker's CP2K goes with it), an
  adopted role (started outside the panel) is stopped the same way, and Start always
  needs the wallet name and password - they are not stored. The Master tab
  draws a verification strip (`/admin/verified`: the chain cut into cells in
  block order, the share of blocks this node's CP2K checked; a record of a
  replaced `block_id` after a reorg is not counted, a chain without
  `dft_status.json` reads as 100%). It is local status, not evidence, and the
  panel must escape the master names it prints. The MACE tab serves exactly one
  file - `mace_pipeline/config.json::html_name` inside the project - behind the
  panel's auth; a path from the browser must not be read (SSRF/LFI). The
  panel's address book (`results/panel_masters.json`) is operator state: an
  address once seen is remembered, so a stopped master cannot erase the worker's
  list - check the bounds and that a remembered address is only a name, not a
  claim of being alive. The
  "New version" button is a destructive action behind the same session: it must
  require an explicit confirmation, and its script must pull the code BEFORE it
  stops the roles (a failed update has to leave the node running) and restart the
  panel detached.
- Gossip layer: liveness ping `/chain/height`, "live first" ordering and
  `peers.json`; `/get_masters` (element/limit, rate limit, live only); when too
  few are alive - a broadcast request; candidates from `peers_candidates.json`
  are thinned out; unconfirmed addresses are not polled again; a worker client
  passes `masters` in a submission - the master must not fetch them in the
  handler (only gossip + hello). A master that contacted US leaves a pair (IP,
  port hint `X-Master-Port`) in the contact book; the hint is verified in the
  gossip cycle (`netpolicy` + a signed `/secure/hello`) and only then becomes a
  peer - never inside the request handler. A peer may hand our OWN address back
  in any form (public, LAN, loopback, trailing slash): it must be refused by the
  transport key of the hello, not by the URL, and a one-time sweep must remove it
  from `peers.json` and from the worker's master list.

### 5.5 Availability and limits

- JSON bombs of a block (10^6 `{}` in outputs) and of a request body; limits per
  JSON and per element count; a block is not parsed twice.
- `/tx/submit`: input count, early exit on signatures, CPU budget per IP, body
  limit **before** parsing, rate limit before reading.
- Mempool: count **and** bytes, `mempool.json` without inflation; eviction.
- `/submit-state`: quotas (worker/IP/node) charged once; incoming.
- Registration: 200 free keys -> 503 to honest ones; keyed-idle eviction;
  the proof-of-key nonce book is bounded (`max_nonces`), nonces are one-time
  and short-lived.
- Hybrid cost: one ML-DSA-65 entry is ~5.2 KB of wire and 8 of them are
  allowed per transaction; a verifier runs 8 ML-DSA verifications for one
  transaction and a body of 8x5.26 KB must stay inside `MAX_TX_BYTES`
  (512 KiB). Check the per-IP CPU budget and early exits, and that a block
  with hybrid outputs keeps acceptance cost bounded.
- `/state-ticket`, `/secure/hello`, `/tx/mempool`, `/tx/by-id/{txid}`, `/queue-status` - no public
  amplifiers.
- Pull is a read amplifier too: for a foreign IP `/tx/mempool` must stay
  ids-only (bodies to loopback), `/tx/by-id` returns one body per request, and
  one cycle is capped (8 peers x 64 bodies); a pool of thousands of tx must not
  turn one ping into a full copy of it.
- Reorg: a peer with a greater height must not hold BUSY for hours or run a
  rollback without verifying the branch.
- A broken `index.db` must not make the node "alive but useless".
- `list_blocks`/head cache: invalidation on write/reorg; a stale cache does not
  produce a second block with the same `seq`.
- Dynamic cell: n=2000 and heavy elements (K etc.) must not cause OOM/hours of
  recomputation; check `cell_max_factor`, padding and the 2D threshold.
- State quotas vs `max_state_bytes(n)` (n=1000 ~3.8 GiB, n=2000 ~15 GiB): an
  honest `.wfn` must not hit the 2 GiB limit.
- Sybil and the acceptance budget: keys with history (accepted work) must have a
  reserve, new keys - a small separate pool (worker/IP/node); registration is
  free, so by itself it gives no quota. Check `workers_history.json` and
  `new_key_*` (config/env).
- `PEER_VERIFY_PER_HOUR`/`PER_PEER`, `REORG_DEADLINE_SEC`: must not disable
  catch-up and reorg forever and must not let one peer burn the node.

### 5.6 Economics and the off-chain market (mandatory section)

Ordering and payment in "real money" are OUTSIDE the protocol: forum and
messenger ads ("buying DFT for USDT, Telegram bot"), a deal between people. In
the network a scientist is an ordinary wallet holder. Check that the protocol
supports this market and creates no holes in it:

- **Coin transfer**: signature, address, fee, confirmations, coinbase maturity,
  atomicity (inputs >= outputs), double spend - in a block, between blocks, on
  reorg.
- **Buying coins for USDT**: the protocol does not see USDT and must not try.
  Check that the docs do not promise a built-in order/arbitration, and that a
  transfer is irreversible and verifiable (block_id, height, balance).
- **Proof of completion**: can a customer (or an off-chain arbiter) verify that
  the work was done and recorded - via block_id/dft.json/signatures; is the
  metadata sufficient to match "payment <-> frame".
- **Worker reward** (the second coinbase output) must not let a master pay more
  than emission or appropriate another's reward; buying coins creates or
  destroys none.
- **Reorg**: what happens to transfers/rewards of a discarded branch; dataset
  frames must not contain work nobody paid for.
- **Economic resilience**: Sybil workers (free keys) must not burn the node
  budget with refusals; quotas are node policy, not consensus. One wallet may now
  run several workers, so the old "one address = one worker" bound is gone: the
  budget must still hold per worker, per IP and per node, and
  `max_workers_per_address` must bound the slots one wallet can take.
- **Scale**: n=2...2000 atoms, 10^5 blocks, many masters; limits must not turn
  normal work into a refusal.
- **Atomic swap (HTLC)**: is it possible with policy (hashlock+or+timelock); is
  the preimage revealed only in the claim; refund only after the timelock; the
  claim/refund race; replay of a claim on another chain (`forkid` in
  `txid`);
  which boundaries (confirmations, height margin) remain off-chain.
- **Address checksum**: an off-chain deal must not break on a typo; the wallet/
  panel must reject a broken address before sending.

The absence of ordering/escrow in the protocol is not a finding. A finding is:
the protocol hinders an off-chain deal (a transfer/result cannot be verified) or
the docs promise what does not exist.

### 5.7 Off-chain parts (not consensus, but must not leak into it)

Two things live outside the network and must stay that way:

- `mace_pipeline/` (training + BFGS search) and `mace_pipeline/light/` (a
  hash-level chain client). Check: no master/worker/chain code imports them;
  no reward-block schema change was made for them - a `dft.json` of a reward
  block must contain exactly the fields the schema in `protocol/tx.py` knows
  (extra labels would be a finding); the client verifies `prev_id`,
  `block_id`, `dft_sha256`, `tx_root` and geometry/species from
  `seed(prev_id, nonce)`, and at the hash level marks frames
  `physics_verified=false`.
- `--verify-sample N` (with `--cp2k`/`--cp2k-timeout`) is implemented: it
  downloads blobs for N frames and recomputes E/F locally. Check that a
  mismatch never sets `physics_verified=true` and never silently discards the
  block from the chain view (it stays `status: "ok"` with a `physics_problems`
  note).
- Dataset filters in `run_mace.py`: one multiplicity per run, E_form from the
  peer-verified `e_binding_per_atom_ev`, split grouped by seed. A filter that
  silently mixes spin states, splits near-duplicates, or falls back to absolute
  energy without saying so is a data-quality finding.

### 5.8 Wallet files and key storage (the operator's side, a leak is High)

The wallet is a **file store**: `wallets/<name>.wallet.json`, one file per
wallet, no database (`keys.db` and its migration are gone). Check:

- encryption: Argon2id (m = 64 MiB, t = 3, p = 4, a per-file salt) -> KEK ->
  ChaCha20-Poly1305; the master key (32 B) wraps the HD seed and every
  imported key, and the AAD of a seed is its **address**, so a ciphertext
  moved to another address does not decrypt;
- a wrong password is refused by the AEAD tag, not by a string compare; the
  password policy (`MIN_PASSWORD = 12`) applies when a password is set, and
  an existing wallet still opens with its old password;
- the file is written atomically (tmp + `os.replace`) with mode 0600 and a
  `.bak` of the previous version; a truncated or edited file gives a clean
  error, not a crash and not a half wallet;
- the HD seed is one per wallet (Ed25519, the ML-DSA-65 seed is derived from
  it): a corrupted index or a wrong password must not make the wallet sign
  for a foreign address; a backup opens only with its password;
- `--password` on the command line is refused by the master and the worker
  (`wallet/core.py::_refuse_password_flag`, exit 2) and hidden in the wallet CLI
  (`--password-stdin` is the way); the password must not appear in logs, the
  panel, `ps` or the file; `MASTER_PASSWORD`/`WORKER_PASSWORD` is the path;
- the store root is a directory, not a DB path: a wallet name with `/`, `..`
  or an absolute path must not escape `wallets/`, and `--list` works without
  a password (names only);
- the transport node key (`<results>/node/master.json`,
  `node/worker-<name>.json`) is the node's secret (0600, created once, atomically):
  with it one can impersonate the node in the transport. A corrupted file must be
  a refusal, not a silent regeneration (that would drop every TOFU record); it is
  not derived from a wallet and needs no wallet password;
- the panel administrator's password is the one deliberate file: on the first
  start it is generated and written to `results/webui_admin_password.txt` (0600)
  so the operator can sign in. It is not a wallet password, opens no coins and is
  removed when the password is changed; wallet passwords are never stored.

### 5.9 UTXO commitment and snapshots (v30)

The header commits to the unspent set after the block (`utxo_root`); a node can
serve that set with inclusion proofs, and a receiver checks it without
replaying the history.

- Key and value: `key = sha256("cp2k-utxo-key-v2\0" + "txid:vout")`,
  `value = sha256("cp2k-utxo-value-v2\0" + Wire({value, address, owners,
  policy, height, coinbase}))`; owners are sorted. The tree is a canonical
  binary Patricia trie: leaf `H(0x00||nbits||bits||value)`, extension
  `H(0x01||nbits||bits||child)`, branch `H(0x02||left||right)`, empty
  `sha256("cp2k-trie-empty-v1")`. Paths are compressed, so one update copies
  O(log N) nodes; a full rebuild is ~2N hashes. Immature coinbase outputs are
  IN the set (maturity uses `height`/`coinbase`), and the policy is committed
  in full.
- A proof is the list of steps from the root: extension bits, branch siblings
  and the leaf suffix; the verifier replays the key bits, rebuilds the hashes
  bottom-up and compares the root. The API serves INCLUSION proofs only: a key
  that is absent (a spent output, a typo) is answered 404, so "no proof" is not
  a proof of absence and a client must not read it as one. A wrong bit, sibling
  or suffix must fail.
- `GET /utxo/snapshot?seq=N` -> `{seq, block_id, utxo_root, count, entries[]}`;
  `GET /utxo/proof?seq=N&key=txid:vout` -> `{entry, count, path[]}`.
  Both are public (rate-limited); any master may serve them.
- The receiver takes `utxo_root` from the header of block N
  (`GET /chain/header/N` or a block it verified), rebuilds the root from the
  entries (or verifies one leaf with its path) and compares. A server whose
  local set does not match its own header must refuse (409), not serve a wrong
  snapshot. The server may use its index only after the rebuilt root matches
  the header (files are the fallback); a repeated request must be served from
  the cache, not by replaying the chain (H-2), and the response carries a byte
  budget.
- Attack the boundary: a changed leaf value/height/coinbase/policy, a removed
  leaf, a duplicated key, a non-canonical address/owners, a foreign expected
  root, `seq` above the head, a v29 block or proof (wrong root/proof format), a
  proof with a wrong bit/sibling/suffix or for a spent output, a huge snapshot
  as an amplification, and a block whose `utxo_root` is validly hashed but
  wrong for its own transactions.
- Incrementality: the root after an insert/delete must equal a fresh rebuild;
  a stale cached root after a reorg is a finding. The full chain check advances
  the trie block by block - it must not rebuild it per block.
- Installing a snapshot (`-m dftnet.chain <dir> --install-snapshot FILE`) is a
  deliberate action: it must verify the set against the header and, without
  `--trust`, require the block to be DFT-verified here. Automatic adoption is
  intentionally absent: a snapshot proves the set matches a header, not that
  the history is real. Treat any automatic trust of a peer snapshot as High.
- Where the commitment is checked: when a block is written, on the append path
  of a foreign block, and in a FULL chain check. The marker-based startup check
  verifies the head only - deliberate (history was checked on acceptance).

## 6. Repro requirements

1. Every High/Critical finding is an **executable** script that reproduces the
   problem on a temporary chain/directory.
2. `tempfile.mkdtemp()` only; do not touch the production `results/`.
3. Do not attack a live master without the owner's permission (quotas/tasks).
4. A real CP2K - no more than 2 runs for the whole audit, agreed in advance.
5. Attach the scripts as an archive and the launch commands (in the container).
6. If something was not checked - say so directly, do not present code reading
   as an experiment.
7. `node` (v22+) runs the panel tests inside the container; there is no `docker`
   inside the container, so start it from the host.

### 6.1. Minimal repro stand for policy (audit)

The stand below is verified on the current HEAD: it creates a temporary chain,
puts an HTLC output (`or(hashlock, timelock)`) into the coinbase and performs a
claim by secret and a refund by height at `COINBASE_MATURITY + 1` (the coinbase
of block 1 must be mature; maturity 30 is consensus since v28). The wallet is
hybrid, so the claim carries a `pq` entry; the last line removes it and shows
the refusal. It also prints the UTXO snapshot of the height and verifies it
against the header root (v30). Change policy/witness/height/amounts and see what
is rejected.

Run it **in the container** (copy the file there first):

```
docker cp repro.py <container>:/tmp/repro.py
docker exec <container> bash -lc 'cd /workspace && python3 /tmp/repro.py'
```

The wallet store is a directory of files: `open_at(root)` opens it, and
`open_db(path)` remains only as the old handle (its `path` just says which
directory holds `wallets/`). There is no `keys.db`.

```python
import copy, os, sys, tempfile
sys.path[:0] = ["src"]
from dftnet import chain
from dftnet.protocol import consensus
from dftnet.wallet import store as wallet_store

tmp = tempfile.mkdtemp(prefix="audit_policy_")   # do not touch the production results/
element = "Cu"                 # IMPORTANT: system == the chain directory name
d = os.path.join(tmp, element)
os.makedirs(d, exist_ok=True)

conn = wallet_store.open_at(tmp)  # the store is <root>/wallets/, no keys.db
w = wallet_store.create_wallet(conn, "audit", "AuditOnly-2026")  # 12+ chars
addr = w.latest_key()["address"]  # 63 chars, commits to both keys

pre = "11" * 32
digest = chain.htlc_hash(bytes.fromhex(pre))
policy = {"type": "or", "branches": [
    {"type": "hashlock", "hash": digest,
     "inner": {"type": "p2pkh", "address": addr}},
    {"type": "timelock", "not_before": 10,
     "inner": {"type": "p2pkh", "address": addr}},
]}

wfn = os.path.join(tmp, "s.wfn")
with open(wfn, "wb") as f:
    f.write(b"x" * 1200)
sha, rel = chain.store_blob(d, wfn)
hdr = {"prev_id": chain.ZERO_HASH, "nonce": 1, "n_atoms": 2,
       "dim": consensus.dim_for_height(0), "atom_diameter": 2.56,
       "system": element, "composition": {element: 1}}
chain.write_block(
    d, element, 2, sha, rel,
    [chain.make_coinbase_outputs(1, [{"value": chain.COINBASE_VALUE,
                                      "policy": policy}])],
    cp2k_version="audit", cp2k_build="",
    cp2k_params=dict(consensus.CP2K_PROFILE),
    dft={"energy_ev": -1.0,
         "forces_ev_ang": [[0.0, 0.0, 0.0]] * 2,
         "geometry": chain.expected_geometry(hdr).tolist(),
         "species": [element, element]},
    nonce=1, atom_diameter=2.56, composition={element: 1})

cb = chain.read_block_txs(chain.list_blocks(d)[0]["path"])[0]
key = (chain.txid_of(cb), 0)          # that HTLC output
h = chain.COINBASE_MATURITY + 1       # block 1's coinbase is mature here

claim = chain.build_wallet_transfer(
    w, d, "", 1000, height=h, confirmations=0,
    to_policy={"type": "p2pkh", "address": addr},
    secrets={digest: pre}, include=[key])
print("claim:", chain.validate_tx(claim, d, height=h, confirmations=0))

refund = chain.build_wallet_transfer(
    w, d, "", 1000, height=h, confirmations=0,
    to_policy={"type": "p2pkh", "address": addr}, include=[key])
print("refund:", chain.validate_tx(refund, d, height=h, confirmations=0))

# the claim pays to a hybrid address, so it carries one `pq` entry; without it the
# same transaction is refused (TX_PQ_MISSING = 2026)
no_pq = copy.deepcopy(claim)
no_pq["pq"] = []
print("claim without pq:",
      chain.validate_tx(no_pq, d, height=h, confirmations=0))

# v29/v30: the header commits to the unspent set after the block (v30: the
# Patricia-trie root); a snapshot must rebuild to that root (the server refuses
# its own wrong set).
head = chain.list_blocks(d)[-1]
snap = chain.snapshot(d, head["seq"])
print("snapshot:", snap.get("ok"), snap.get("count"),
      chain.verify_snapshot(snap,
                             expect_root=snap.get("utxo_root"))["ok"])
```

What is convenient to break next: `policy` (schema, branches, depth),
`witness`/`branch`/`preimage` in `claim["inputs"][0]`, the `pq` list and the
address form (a payable `dft1...` vs a `dftk...` key id), the height in
`validate_tx`, amounts, `include` (spend
another UTXO), `chain.make_transfer` + `sign_transaction` instead of
`build_wallet_transfer`.

Useful helpers: `chain.policy_problems`, `chain.policy_addresses`,
`chain.policy_spendable`, `chain.htlc_hash`, `chain.build_transfer`,
`chain.sign_transaction`, `chain.available_utxos`, `chain.utxo_set`.

If the stand does not run on HEAD - that is a finding (docs/API diverged), not
"the auditor was wrong".

## 7. Report format (in Russian)

**The whole report is written in Russian.** Identifiers, file names, commands and
code fragments stay as is, but headings, scenarios, conclusions and the top-5
are Russian text. English is allowed only inside code/log quotes.

```
0. Repository state: HEAD, BLOCK_VERSION, test output (fact, not the brief).
0.1. Coverage map: which layers of §5 were checked and how (money/policy,
   address, header, acceptance, P2P/gossip, mempool push/pull, the panel,
   DoS, economics/swaps); "delta" does not count.
1. Verdict on the §4 invariants (holds / broken / caveats).
2. Findings table:
   ID | Sev | file:line | scenario | consequence | how to fix | cost
   Sev: Critical (money/history/acceptance), High (DoS/node isolation/key
   leak), Medium, Low, Info.
3. Repro: command -> result (brief), scripts in the archive.
4. "Do not touch": what looks odd but is deliberate and safe.
5. Documentation stronger/weaker than the code: exact lines.
6. What was not checked and why.
7. Top-5 actions in order of importance.
8. Compliance with the main goal §1: what is implemented, what is not, what
   blocks scale (CPU/GPU/cluster, many masters, independent workers); separately,
   whether the protocol supports the off-chain market (transfers, result
   verification) and which risks remain outside the protocol.
```

## 8. The "no worse than Bitcoin/Ethereum" criterion (what to judge)

- deterministic consensus: canonical serialisation, strict types,
  reproducibility across architectures (amd64/arm64);
- no trust in a peer: numbers only from one's own run, foreign blocks fully
  verified;
- double spend: UTXO along the block, coinbase maturity, repeated inputs;
- replay/signature: nonce, ts, AAD, TOFU;
- limits: body, block, mempool, quotas, threads, dictionaries, reorg;
- mempool propagation: both push and pull exist, a pulled body is revalidated
  by the same route, a foreign body id is refused, the directions converge, and
  a node behind NAT still learns transactions;
- fork/reorg handling: branch check before rollback, recovery, atomicity;
  branch choice by **verified** work (a claim buys only a deep check), first-seen
  on ties, a foreign genesis is not a branch; a provisional fast-sync tail is
  neither protection nor a right to reorg;
- UTXO commitment: `utxo_root` equals the incremental trie over the set after
  the block, a snapshot rebuilds to it, a tampered leaf/root/path is refused,
  a snapshot install is gated by a verified head or an explicit trust flag, and
  replay stays the fallback;
- economics: emission, fees, rewards, no "free" resources;
- spending conditions: p2pkh/m_of_n/timelock/hashlock/or, witness and `txid`;
- hybrid signatures: Ed25519 + ML-DSA-65, `pq` as witness data, the m-of-n
  policy key; only hybrid payouts, while m-of-n keys are `dftk...` key ids;
- address with a checksum (bech32), 63 characters; a 32-byte key id is not a
  payable address;
- peer exchange: liveness, `get_masters`, the worker as an address source;
- atomic swaps: HTLC semantics and its boundaries;
- engineering maturity: tests (unit/attack/secure), format documentation, no
  "documentation stronger than the code".

Do not require PoW, privacy or instant finality - they are out of scope.

## 9. What counts as "done"

- **all** layers of §5 are covered, not only what changed since the last audit;
- 0 Critical, 0 High without a repro and without an explicit "accepted
  deliberately" decision;
- separately verified that policy cannot create/destroy coins, bypass coinbase
  maturity or the fee cap;
- both halves of a hybrid spend are checked: a payout spend without `pq` and
  with a broken ML-DSA-65 signature is refused, and the block gate applies the same
  rules as the mempool;
- the UTXO commitment is checked independently: a block with a wrong
  `utxo_root` is refused, a snapshot/proof verifies against the header root, a
  tampered leaf, root or path does not, the incremental root equals a rebuild,
  and an unverified head cannot be replaced by a snapshot without the explicit
  trust flag;
- node identity is checked: `/secure/hello` carries no wallet key, a wallet
  change does not move the node key, and two node keys of one wallet are two
  workers with two tasks under `max_workers_per_address`;
- the relay is checked in both directions: a tx accepted here is pushed once
  (dedup, no loop), a peer's id listing with a foreign body does not enter the
  mempool, a refused id is not re-requested within the TTL, and a restart
  re-announces the saved pool;
- the verification strip is checked: the percentage equals verified/total, the
  cells follow block order (a verified tip fills the last cell), a reorged
  record does not count, and master names are escaped;
- all High findings reproduced by scripts;
- a report in the §7 form, written in Russian;
- a separate "compliance with the main goal" section: what is implemented, what
  is not; ordering/payment are outside the protocol, only off-chain market
  support is checked.

## 10. Tone

Write like an engineer: short, with files and lines, no compliments.
**The report language is Russian** (see §7): do not switch to English even if
the code, logs and documentation are in English.
You were wrong - say so. You found nothing - say so. You found something - show
the repro.
Do not write "this changed since the last audit" as a justification for a
finding: a finding must follow from the current code and a repro, not from
history.
