# Challenge and slashing (design draft, 2026-12-14)

> [Whitepaper](WHITEPAPER.md) · [Consensus](CONSENSUS.md) · [Threat model](THREAT_MODEL.md)

Status: **deferred design, not in the roadmap.** The owner removed
challenge/slashing from the plan on 2026-12-14; this note preserves the analysis
for possible future work and proposes a concrete form of consensus change.
Nothing here modifies a block, a hash or a chain until it is reviewed, versioned
and tested on a test bench.

## 1. Motivation

At present a master verifies the physics of a block with its own CP2K before
writing it, and every peer re-verifies the blocks that matter to it (the lazy
verifier examines the last 30 blocks and random older heights). This is
probabilistic safety: a dishonest master pays for one invalid block and risks a
peer re-execution, but there is no economic penalty and no deterministic repair.
An optimistic scheme adds two properties: any node can *force* a replay of a
suspicious block, and a participant proven to have submitted false results loses
real funds.

## 2. Non-goals

- No zk proofs: the arbiter's evidence is still CP2K. A checkpoint only pins
  a prefix of block hashes for new masters (local policy); it is not proof of a
  DFT result.
- No change to how a block is *computed*: the geometry, tolerances and
  `E_iso` rules stay exactly as they are.
- No protection of non-DFT claims (UTXO, signatures): those are already checked
  by every peer.

## 3. Trust model

The challenger and the block's author are both untrusted. Every claim is
checked by the same deterministic CP2K input that produced the block
(`state_sha256` + header parameters), so a verdict is reproducible by any node.
The only new trusted input is "time": a challenge must be included on chain
before the target reward becomes spendable (`COINBASE_MATURITY = 30`).

## 4. Terminology

- **result block**: a block carrying a computed result (a template block).
  Non-result blocks (genesis) cannot be challenged.
- **target**: `(block_id, seq)` of the challenged block.
- **bond**: coins the challenger locks with the challenge; the loser's bond pays
  the winner (and the node that resolves it).
- **window**: `CHALLENGE_WINDOW` blocks after the target in which a challenge
  may be included on chain. Proposed: `CHALLENGE_WINDOW = COINBASE_MATURITY`
  (30), so the reward is still locked when the period ends.
- **resolve**: the transaction that carries the replay evidence and ends the
  challenge; its inclusion is the verdict.
- **guilty**: the replayed `dft.json` disagrees with the block beyond the
  existing tolerances (`tol_energy_ev`, force tolerance, binding energy).

## 5. Who may challenge, and who pays for the replay

Any node may challenge; the challenger pays for its own replay off chain and
locks a bond on chain. The bond must cover the arbiter's replay plus a margin,
so a false challenge is never free. Proposed `CHALLENGE_BOND = 5 DFT`
(a fraction of `REWARD_VALUE = 25 DFT`), configurable only by a protocol bump.

The challenger does not have to publish its CP2K run to open a challenge: the
bond is the commitment. The proof appears in the resolve.

## 6. Transaction format (proposal)

Two new transaction types, `TX_VERSION` bumped by one; no new header field, so
`block_id` rules do not change:

```
{"type": "challenge",
 "target_block_id": "<64 hex>",
 "target_seq": <int>,
 "bond": {"address": "<dft1...>", "value": <int>},   // must equal CHALLENGE_BOND
 "expires_at": <int>,                                 // <= target_seq + window
 "inputs": [...],                                     // the bond coins
 "outputs": [...]}                                    // change only
```

```
{"type": "resolve",
 "challenge_id": "<txid of the challenge>",
 "verdict": "guilty" | "honest",
 "evidence": {"state_sha256": "<64 hex>", "dft_sha256": "<64 hex>"},
 "inputs": [...], "outputs": [...]}
```

Why two types and not a header field: a header field would fork the block
format, while a transaction rides the existing mempool, gossip, fee and
maturity machinery, and the "resolve" is a normal block transaction whose
evidence every peer can re-check lazily - the same path the lazy verifier
already uses.

## 7. State machine

1. **open.** A `challenge` tx is accepted into a block within the window. From
   then on, the target's coinbase outputs are **frozen** by consensus: no
   spend, no transfer, no fee. They are still visible in the UTXO set (the
   commitment does not change), but a transaction spending them is invalid.
2. **resolve.** Anyone may submit a `resolve` tx for an open challenge:
   - `honest`: the evidence matches the block's committed `dft_sha256` / the
     replay reproduces it. The challenge is closed, the target's outputs are
     unfrozen, the challenger's bond goes to the target's worker address
     (griefing cost), and the resolver receives a small fee from it.
   - `guilty`: the evidence shows the replay disagrees. The target's coinbase
     is burned, the challenger's bond is returned plus the target's master
     share (capped), the resolver receives a small fee, and the target block
     plus all its descendants are **rolled back** (see below).
3. **expiry.** A challenge not resolved before `expires_at` is decided by the
   chain: the target is treated as honest, the bond is released to the target's
   worker, and the challenger pays for the wasted arbitration. A challenge that
   misses its window is invalid and its bond is burned.

Every step is a transaction in a block, so the outcome is part of the chain and
peers converge on it without a side channel.

## 8. Slashing and rollback

A guilty verdict invalidates the target block. Peers must drop it and every
descendant: the standard reorg path (`orphan/`, index rebuild, mempool
re-admission of the non-coinbase transactions) already exists and is exercised
by live tests. The difference is that the trigger is a deterministic proof in a
block, not a heavier competing branch.

Consequences to spell out in the implementation:

- The target's coinbase is void; its transactions
  return to the mempool unconfirmed.
- Results from other masters are not affected: only the guilty block is rolled
  back, its siblings are re-assembled from their own queues.
- `CHALLENGE_MAX_DEPTH` caps how far back a rollback may reach. Proposed: the
  window itself (30), so a challenge can never rewrite a settled part of the
  chain.

## 9. Griefing protection

- A false challenge costs the bond (see the `honest` resolution).
- One open challenge per `(target, challenger)`; a second is invalid. Different
  challengers may open on one target, but only the first resolve decides. The
  rest are closed with their bonds returned (their replay was legitimate work).
- The bond is above the cost of one replay (CP2K wall-clock + electricity), so
  repeated false challenges are economically pointless.
- A challenge does not stop the chain: issuance continues, only the target's
  reward is frozen.
- A broken or missing state blob is not a challenge: the block becomes
  "unproven" (it already is, in `dft_status`), its reward stays locked until the
  lazy verifier restores the state; if the state never appears, the reward is
  burned at maturity. That rule can ship before challenge/slashing.

## 10. Interaction with `COINBASE_MATURITY`

Today a coinbase output is spendable 30 blocks after its block. The window uses
that: a challenge must be on chain before the target's reward can move, and a
resolve must be on chain before the window closes, otherwise the expiry rule
applies. No change to maturity is needed.

## 11. Consensus changes (checklist)

- `TX_VERSION` +1; two new transaction types with strict shapes and reason
  codes (e.g. `CHALLENGE_TARGET`, `CHALLENGE_WINDOW`, `CHALLENGE_BOND`,
  `RESOLVE_EVIDENCE`, `RESOLVE_STATE`).
- A frozen-output rule in the UTXO application and in `verify_block`:
  a coinbase output of a challenged block is unspendable until resolved.
- Expiry is a deterministic function of the block height, not of wall time.
- No `BLOCK_VERSION` bump if the challenge state lives only in transactions;
  bump only if a header commitment to open challenges turns out to be needed
  (it should not: the transactions are in the chain).

## 12. Test bench (before any chain is modified)

1. A fake block with a wrong `dft.json`; an honest challenger resolves it
   `guilty`: the block and descendants are rolled back, the bond moves, the
   coinbase is burned.
2. The same fake block with an `honest` resolve: the bond goes to the worker,
   the chain is untouched.
3. A false challenger on an honest block loses the bond.
4. Two challengers on one target: the first resolve wins, the second bond is
   returned, no double payment.
5. A challenge outside the window and a second challenge by the same address
   are both invalid.
6. Expiry: an unresolved challenge at `expires_at` releases the target.
7. A reorg across a challenge: the challenge transaction and the resolve move
   with their blocks; a reorg that drops the target returns the bond.
8. Mempool replay: a rolled-back block's transfers are re-admitted once.

## 13. Open questions for the owner

1. Bond size and who receives the target's master share on a guilty verdict -
   the challenger, the burned supply, or the community pool?
2. Resolver fee: a fixed value or a fraction of the bond? Fixed is simpler and
   does not scale with the target reward.
3. Should `guilty` also slash the master that assembled the block, or only the
   block's coinbase (the worker may be innocent and simply got the wrong
   result)?
4. Do we need a minimal challenge depth (e.g. only the last `CHALLENGE_WINDOW`
   blocks), or is the maturity rule enough?
5. A per-result receipts design would need a per-result freeze instead of a
   per-block one - decide before adding it.

## 14. Suggested order

1. "Unproven reward is burned at maturity" - small, no new tx type, closes the
   cheapest attack (a block whose state never appears).
2. `challenge`/`resolve` as above on the template path, on a stand.

Until step 2 is live, the network keeps the current probabilistic safety: every
peer re-runs the physics it cares about, and the reward does not move for 30
blocks.
