"""Mempool: pending transactions, their persistence and block selection.

The object owns the storage and the write debounce. Policy limits (count, bytes,
block budget) are passed on every call, so the master's config/env overrides
keep working without hidden globals here. Chain rules come from the chain layer.

Compatibility: `main.MEMPOOL` / `main.MEMPOOL_LOCK` / `main.MEMPOOL_SIZES` are
aliases of `txs` / `lock` / `sizes` - the very same objects.
"""

import json
import os
import threading
import time
from typing import Callable

from .. import chain
from ..core import durable, log
from ..protocol import block as pblock
from ..protocol import hashing
from ..protocol import tx as ptx

SAVE_INTERVAL = 2.0          # write debounce, seconds

# Selection budget of one block: the packed zip must stay readable by the block
# guard, so header, dft.json and coinbase headroom are subtracted. Without it
# 2000 tx of 46 KB gave a zip above the limit and the node stopped producing
# blocks (audit 11, F-02).
BLOCK_BYTES_BUDGET = (chain.MAX_BLOCK_UNPACKED - chain.MAX_DFT_BYTES
                      - chain.MAX_HEADER_BYTES - 1024 * 1024)


def block_max_txs() -> int:
    """How many transactions one block may carry (read at call time)."""
    return min(chain.MAX_TXS_PER_BLOCK, chain.MAX_BLOCK_ENTRIES - 3)


class Mempool:
    """txid -> transaction, with wire sizes for the byte cap."""

    def __init__(self) -> None:
        self.txs: dict = {}
        self.sizes: dict = {}
        # Reentrant: callers hold the lock while calling helpers that take it.
        self.lock = threading.RLock()
        self._dirty = False
        self._saved_at = 0.0

    # ---------------- storage ----------------

    def __len__(self) -> int:
        with self.lock:
            return len(self.txs)

    def total_bytes(self) -> int:
        """Sum of wire sizes of the transactions in the pool."""
        with self.lock:
            return sum(self.sizes.values())

    def items(self) -> list:
        """Transactions in the pool (a copy: callers must not hold the dict)."""
        with self.lock:
            return list(self.txs.items())

    def get(self, tid: str):
        """Transaction by txid, or None."""
        with self.lock:
            return self.txs.get(tid)

    def put(self, tid: str, tx: dict) -> None:
        """Add a transaction, keeping the size and byte limits."""
        with self.lock:
            self.txs[tid] = tx
            self.sizes[tid] = pblock.tx_wire_size(tx)

    def drop(self, tid: str) -> None:
        """Remove a transaction (it went into a block or became invalid)."""
        with self.lock:
            self.txs.pop(tid, None)
            self.sizes.pop(tid, None)

    # ---------------- conflicts ----------------

    @staticmethod
    def input_keys(tx: dict) -> set:
        """Outpoints this transaction spends (for conflict replacement)."""
        return {(i.get("txid"), int(i.get("vout", -1)))
                for i in tx.get("inputs", []) if not i.get("coinbase")}

    def conflicts(self, tx: dict, exclude=None) -> list:
        """Mempool txids spending the same inputs (mutually exclusive)."""
        keys = self.input_keys(tx)
        if not keys:
            return []
        with self.lock:
            return [tid for tid, other in self.txs.items()
                    if (exclude is None or other is not exclude)
                    and (self.input_keys(other) & keys)]

    def drop_conflicts(self, tx: dict) -> list:
        """Removes conflicts without comparing fees (load/reorg)."""
        clash = self.conflicts(tx, exclude=tx)
        if clash:
            with self.lock:
                for tid in clash:
                    self.drop(tid)
        return clash

    # ---------------- persistence ----------------

    def requeue_orphan(self, txs: list, cfg: dict, *, max_tx: int,
                       max_bytes: int, log: Callable = print) -> int:
        """Return the transfers of a rolled-back branch to the pool.

        Same rules as /tx/submit: validity against the current UTXO, count and
        byte limits. A reorg used to put them in directly - 3 blocks x 1000 tx
        gave 3000 tx against a limit of 2000, and the next prune verified 3000
        signatures (audit 19, M-01).
        """
        if not txs:
            return 0
        utxo = chain.utxo_set(cfg["output_dir"])
        # Outputs of the returned transactions are applied to this snapshot as
        # they are admitted: a child of a parent in the same list used to be
        # "unknown input" and the transfer was lost (audit 2026-12-05, F-03).
        # The height is the current head: a mempool tx is one confirmation away.
        head = max(0, int(chain.next_seq(cfg["output_dir"])) - 1)
        added = skipped = dropped = 0
        with self.lock:
            for tx in txs:
                tid = tx.get("txid") or chain.txid_of(tx)
                tx["txid"] = tid
                if tid in self.txs:
                    continue
                if len(self.txs) >= max_tx or self.total_bytes() >= max_bytes:
                    dropped += 1
                    continue
                # These transactions were MINED on the branch that is being
                # rolled back, so their inputs count as confirmed - this is not
                # wallet selection (audit 2026-12-05, F-03). Otherwise a child
                # of a parent re-admitted above would need
                # DEFAULT_CONFIRMATIONS blocks that do not exist yet.
                ok, _why = chain.validate_tx(tx, cfg["output_dir"],
                                             utxo=dict(utxo),
                                             confirmations=0)
                if not ok:
                    # The input is spent by the new branch or the tx is stale:
                    # it must not occupy the pool.
                    skipped += 1
                    continue
                self.put(tid, tx)
                added += 1
                for vout, out in enumerate(tx.get("outputs") or []):
                    if not isinstance(out, dict) or type(out.get("value")) is not int:
                        continue
                    policy = out.get("policy")
                    utxo[(tid, vout)] = {
                        "value": int(out["value"]),
                        "address": ptx.primary_address(policy),
                        "addresses": sorted(ptx.policy_addresses(policy)),
                        "policy": policy if isinstance(policy, dict) else {},
                        "height": head, "coinbase": False}
        if added or skipped or dropped:
            log(f"[Reorg] mempool: returned {added}, dropped invalid {skipped}, "
                f"did not fit the limit {dropped}")
        return added

    def save(self, path: str, force: bool = False,
             interval: float = SAVE_INTERVAL) -> None:
        """Write with debounce: no O(n^2) rewrites under a flood of submits."""
        now = time.time()
        with self.lock:
            if not force and now - self._saved_at < interval:
                self._dirty = True
                return
            data = list(self.txs.values())
            self._dirty = False
            self._saved_at = now
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            durable.atomic_replace(tmp, path)
        except Exception as e:  # noqa: BLE001
            log.event(f"[Mempool] ! could not save: {e}",
                      event="mempool.save_failed", level="warn")

    def flush_loop(self, path_fn, interval: float = SAVE_INTERVAL) -> None:
        """Background writer of deferred changes (path resolved on each write)."""
        while True:
            time.sleep(interval)
            if self._dirty:
                self.save(path_fn(), force=True, interval=interval)

    def load(self, path: str, max_tx: int, max_bytes: int,
             chain_dir: str) -> int:
        """Restore from disk; excess over the limits is cut by fee (cheapest first)."""
        if not os.path.exists(path):
            return 0
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:  # noqa: BLE001
            log.event(f"[Mempool] ! not read ({e}) - starting empty",
                      event="mempool.load_failed", level="warn")
            return 0
        loaded = 0
        skipped = 0
        for tx in data if isinstance(data, list) else []:
            # The file could be substituted/stale: the shape is checked the same
            # way as on input, otherwise such a tx enters a candidate block and
            # blocks it forever (audit 13, L-2).
            if pblock.tx_shape_problems(tx) or ptx.invalid_outputs(tx):
                skipped += 1
                continue
            if pblock.tx_wire_size(tx) > chain.MAX_TX_BYTES:
                skipped += 1
                continue
            tid = tx.get("txid") or hashing.txid_of(tx)
            tx["txid"] = tid
            self.drop_conflicts(tx)
            self.put(tid, tx)
            loaded += 1
        if skipped:
            log.event(f"[Mempool] skipped {skipped} broken/foreign tx",
                      event="mempool.skipped", level="warn", count=skipped)

        if len(self) > max_tx or self.total_bytes() > max_bytes:
            self.trim(max_tx, max_bytes, chain.utxo_set(chain_dir))
            log.event(f"[Mempool] trimmed to {max_tx} tx / "
                      f"{max_bytes // (1024 * 1024)} MB",
                      event="mempool.trimmed", limit=max_tx)
        if loaded:
            log.event(f"[Mempool] restored {loaded} tx",
                      event="mempool.restored", count=loaded)
        return loaded

    def trim(self, max_tx: int, max_bytes: int, utxo: dict) -> int:
        """Drop the cheapest tx until both limits hold; returns how many went."""
        if len(self) <= max_tx and self.total_bytes() <= max_bytes:
            return 0
        ranked = []
        for tid, tx in self.items():
            fee = ptx.tx_fee_safe(tx, utxo)
            ranked.append(((-1 if fee is None else fee), tid))
        ranked.sort()
        num = 0
        with self.lock:
            for _fee, tid in ranked:
                if len(self.txs) <= max_tx and sum(self.sizes.values()) <= max_bytes:
                    break
                self.drop(tid)
                num += 1
        return num

    # ---------------- block assembly ----------------

    def drain(self, utxo: dict, chain_dir: str, height: int, confirmations: int,
              block_bytes_budget: int, max_txs: int):
        """
        Selects transactions for a block: by descending fee (as in Bitcoin),
        not more than max_txs. The rest wait for the next block.
        Invalid/conflicting ones (input already spent) are dropped.
        """
        included, drop = [], []
        fee_total = 0
        items = self.items()

        def fee_of(item):
            """Fee paid by a transaction (inputs minus outputs)."""
            fee = ptx.tx_fee_safe(item[1], utxo)
            return -1 if fee is None else fee

        # Upper bound is the minimum of consensus and "what fits into the zip"
        # (header + dft + coinbase). Otherwise the assembled block is unreadable
        # by its own guard and the node stalls (audit 8, H1).
        block_tx_limit = int(max_txs)
        used_bytes = 0
        for tid, tx in sorted(items, key=fee_of, reverse=True):
            if len(included) >= block_tx_limit:
                break                     # the rest waits for the next block
            size = pblock.tx_wire_size(tx)
            if size > chain.MAX_TX_BYTES:
                drop.append(tid)          # will not fit any block - garbage
                continue
            if used_bytes + size > block_bytes_budget:
                continue                  # does not fit this block, waits for the next
            ok, _problems = chain.validate_tx(
                tx, chain_dir, height, confirmations, utxo=utxo)
            if not ok:
                drop.append(tid)          # garbage: it cannot be included anyway
                continue
            # One level per block is master policy, not a validity rule: the
            # chain itself accepts a parent -> child pair inside one block
            # (outputs are applied during its check). A child waits for the next
            # block here, so a block never depends on its own transactions.
            fresh = False
            for i in tx.get("inputs") or []:
                info = utxo.get((i["txid"], int(i["vout"])))
                if info is not None and int(info.get("height") or 0) >= height:
                    fresh = True
                    break
            if fresh:
                continue
            total_in = 0
            for i in tx["inputs"]:
                total_in += int(utxo.pop((i["txid"], int(i["vout"])))["value"])
            for vout, o in enumerate(tx["outputs"]):
                policy = o.get("policy") if isinstance(o, dict) else None
                utxo[(tid, vout)] = {
                    "value": int(o["value"]),
                    "address": ptx.primary_address(policy),
                    "addresses": sorted(ptx.policy_addresses(policy)),
                    "policy": policy if isinstance(policy, dict) else {},
                    "height": height, "coinbase": False}
            used_bytes += size
            fee_total += total_in - sum(int(o["value"]) for o in tx["outputs"])
            # Included ones are NOT deleted: the block may fail to be built (no
            # wfn, failed check, reorg) and the work would vanish from the mempool.
            # commit() deletes them - only after a successful block write.
            included.append(tx)
        if drop:
            for tid in drop:
                self.drop(tid)
        return included, int(fee_total)

    def commit(self, txs: list, path: str) -> None:
        """Removes transactions that made it into a WRITTEN block."""
        ids = [t.get("txid") for t in txs if isinstance(t, dict) and t.get("txid")]
        if not ids:
            return
        for tid in ids:
            self.drop(tid)
        self.save(path)

    def prune(self, chain_dir: str, height: int, confirmations: int, path: str,
              reason: str = "") -> int:
        """Drop transactions invalid against the current chain (included or conflicting)."""
        items = self.items()
        if not items:
            return 0
        utxo = chain.utxo_set(chain_dir)
        drop = []
        for tid, tx in items:
            ok, _problems = chain.validate_tx(
                tx, chain_dir, height, confirmations, utxo=utxo)
            if not ok:
                drop.append(tid)
        if not drop:
            return 0
        for tid in drop:
            self.drop(tid)
        self.save(path)
        suffix = f" ({reason})" if reason else ""
        log.event(f"[Mempool] updated{suffix}: removed {len(drop)} tx "
                  f"(included into a block or conflicting)",
                  event="mempool.updated", removed=len(drop))
        return len(drop)


# The process-wide instance: one master, one mempool. Tests and diagnostics
# reach it through app_mempool() instead of poking attributes of main.
_APP_MEMPOOL = Mempool()


def app_mempool() -> Mempool:
    """The single mempool object of this master."""
    return _APP_MEMPOOL


def path(cfg: dict) -> str:
    """Where the mempool json of this node lives (paths are the node's)."""
    return os.path.join(cfg["output_dir"], "mempool.json")


def for_block(mempool: Mempool, cfg: dict):
    """The block builder's view: (utxo, height, confirmations) -> (txs, fee).

    The selection rule is `Mempool.drain`, the budget is the module's constant;
    `cfg` stays live, so --results-dir applied after import is respected.
    """

    def _drain(utxo, height, confirmations):
        return mempool.drain(utxo, cfg["output_dir"], height, confirmations,
                             BLOCK_BYTES_BUDGET, block_max_txs())

    return _drain
