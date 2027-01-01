"""Background verification of blocks accepted by the structural fast sync.

A structurally valid block (headers, prev_id, dft hash, geometry from the seed,
transactions, UTXO) is not yet a DFT-verified block: its dft.json may be
invented. The head must be verified before the master issues tasks; the rest of
the history is upgraded lazily, head first and then random heights.

Verification is a pool of CP2K runs, not one at a time: the number of threads is
the node's own `cluster.limits.verify_max_concurrent` (0 means auto by CPU and
RAM - one run on a desktop, several on a cluster). The same setting gates worker
acceptance, so the pool never starts more CP2K processes than the node allows; a
slot taken by an acceptance run is not a verdict on a block - it is retried in
seconds, not in minutes.

This module never writes blocks. It calls the same `accept_peer_block` with
`write=False`, which runs the normal CP2K recomputation and only on success is
the status marked verified. A failure is recorded and retried with backoff;
a head failure leaves task issuing paused until the chain is repaired/reorged.
"""

import contextlib
import os
import random
import threading
import time

from .. import chain as chain_mod
from ..chain import checkpoints as chain_checkpoints
from ..core import log
from . import branch_backup, memory as memory_mod, verification
from .dft_status import RECENT_WINDOW

# Local CP2K system failures (SIGKILL/OOM, timeout) for one block after which
# this node stops trying to verify it: the block waits for a trusted master's
# CP2K claim (a small node cannot verify a 23-atom block at 600 Ry at all).
SYSTEM_FAILURE_LIMIT = 3


def _work_of_block(chain_impl, element_dir: str, block: dict) -> int:
    """n^3 of one block (header read when list_blocks had no n_atoms)."""
    n = block.get("n_atoms")
    if type(n) is int and n > 0:
        return int(n) ** 3
    raw = block.get("path") or block.get("orphan_path")
    if not raw:
        return 0
    path = str(raw)
    if not os.path.isabs(path):
        path = os.path.join(str(element_dir), path)
    try:
        header = chain_impl.read_block(path)[0]
    except Exception as e:  # noqa: BLE001 - a work estimate, not a verdict
        log.event(f"[Verify] ! cannot read block {block.get('seq')} for work: "
                  f"{e}", event="verify.work_read_failed", level="warn")
        return 0
    n = header.get("n_atoms") if isinstance(header, dict) else None
    return int(n) ** 3 if type(n) is int and n > 0 else 0


class LazyVerifier:
    # Same window as the task gate and the reorg pre-apply check.
    RECENT_WINDOW = RECENT_WINDOW
    # A proven unverifiable block at/above the first unverified height drops the
    # whole structural tail back to the last CP2K-verified block. At most once a
    # minute: a peer that keeps re-pushing the same lie must not turn the node
    # into a rollback loop.
    RECOVER_MIN_SEC = 60
    # A block that cannot even be TRIED (the peer never serves its state) is not
    # a proven lie, but it must not pause the node forever either: after this
    # many attempts (~1 h at the 300 s backoff) the unverified tail is dropped
    # as well, and a real chain can be fetched. Only a block that is really
    # unverified can be counted: once the whole chain is CP2K-verified here
    # the counters are dropped, and only a heavier fork from a common ancestor
    # may reset the chain.
    MAX_TRANSIENT_TRIES = 12
    # How many local system failures (OOM/SIGKILL, timeout) of the SAME block
    # mark it as "waiting for a trusted master's CP2K claim": after that the
    # lazy verifier does not start CP2K for it again (_claim skips it).
    SYSTEM_FAILURE_LIMIT = SYSTEM_FAILURE_LIMIT
    # wait-for-trust is a pause, not a disable. A fresh-window block
    # probes sooner (the tail blocks tasks); old history is probed rarely
    # and the delay doubles after every failed probe up to the cap. A
    # changed host/config fingerprint (RAM, timeout, CP2K command) retries
    # at once; the trusted-claim path stays active all along.
    WAIT_TRUST_PROBE_SEC = 1800
    WAIT_TRUST_PROBE_FRESH_SEC = 300
    WAIT_TRUST_PROBE_MAX_SEC = 6 * 3600
    # Every CP2K slot busy (an acceptance run, a reorg, another verifier) is
    # not a verdict: retry soon and do not count it toward the drop limit.
    # Otherwise a busy node would "reject" a perfectly good chain in an hour.
    BUSY_RETRY_SEC = 15
    # A local system failure (OOM/SIGKILL/timeout) on a block of the fresh
    # window is retried in seconds, not after the long history backoff: the
    # tail is what workers and task issuing wait for. Older history keeps
    # `backoff_sec` (300 s by default).
    FRESH_BACKOFF_SEC = 20
    # A hard cap for the pool: the limit is a node policy, this is a guard
    # against a typo in config.json (1000 threads is never a good idea).
    MAX_POOL = 32
    # The block list is shared by the pool threads for a few seconds: at 100k
    # blocks reading every header on every 10 s tick of every thread is the
    # poll becoming the load.
    BLOCKS_TTL = 5.0

    def __init__(self, cfg: dict, chain, wiring, *, peers=None,
                 interval: int = 10, backoff_sec: int = 300,
                 parallel=None) -> None:
        self.cfg = cfg
        self.chain = chain
        self.wiring = wiring              # callable -> PeerBlockWiring
        self.status = cfg.get("dft_status")
        self.peers = peers or (lambda: list(cfg.get("peers") or []))
        self.interval = max(1, int(interval))
        self.backoff_sec = max(10, int(backoff_sec))
        # int or callable -> int: the master passes `lambda: VERIFY_SLOTS.limit`,
        # so an admin resize applies without a restart.
        self.parallel = parallel if callable(parallel) else (
            lambda: int(parallel or 1))
        # One condition for the pool: `wake` bumps the tick and notifies every
        # thread. A shared Event would be lost as soon as one thread cleared it
        # (the others then slept a full interval - the pool moved like a queue).
        self._cond = threading.Condition()
        self._tick = 0
        self._threads: list[threading.Thread] = []
        self._state_lock = threading.Lock()    # in-flight, retries, cache
        self._recover_lock = threading.Lock()  # one rollback at a time
        self._inflight: set[int] = set()
        self._next_try: dict[int, float] = {}
        self._random_tried: set[int] = set()
        self._transient_tries: dict[int, int] = {}
        self._blob_branch_tries: dict[str, int] = {}
        self._last_recover = 0.0
        self._logged_limit = 0
        self._blocks: list[dict] | None = None
        self._blocks_at = 0.0
        # Completed verification attempts (any outcome): the template service
        # uses this to hold its own local worker until the chain verifier has
        # actually finished one attempt after a local block.
        self._done = 0

    def limit(self) -> int:
        """How many CP2K runs this node allows at once (at least one)."""
        try:
            n = int(self.parallel())
        except (TypeError, ValueError):
            return 1            # a broken setting means one run, not a crash
        return max(1, min(n, self.MAX_POOL))

    def wake(self) -> None:
        """Start the pool (or wake it) without blocking the caller."""
        with self._cond:
            self._tick += 1
            self._ensure_threads()
            self._cond.notify_all()

    def _ensure_threads(self) -> None:
        """Keep one worker thread per verification slot (called with `_lock`)."""
        want = self.limit()
        self._threads = [t for t in self._threads if t.is_alive()]
        while len(self._threads) < want:
            name = f"lazy-verify-{len(self._threads) + 1}"
            thread = threading.Thread(target=self._worker, daemon=True,
                                      name=name)
            self._threads.append(thread)
            thread.start()
        if want != self._logged_limit:
            self._logged_limit = want
            log.event(f"[Verify] lazy verification: {want} CP2K run(s) at once "
                      f"(cluster.limits.verify_max_concurrent)",
                      event="verify.parallel", n=want)

    def _worker(self) -> None:
        seen = 0
        while True:
            with self._cond:
                if len(self._threads) > self.limit():
                    # The node lowered the slot limit: an extra thread retires.
                    self._threads = [t for t in self._threads
                                     if t is not threading.current_thread()]
                    return
                if seen == self._tick:
                    self._cond.wait(timeout=self.interval)
                seen = self._tick
            try:
                self._round()
            except Exception as e:  # noqa: BLE001
                log.event(f"[Verify] round: {e}", event="verify.error",
                          level="warn")

    def _blocks_now(self) -> list[dict]:
        """The chain list, shared by the pool for `BLOCKS_TTL` seconds."""
        now = time.time()
        with self._state_lock:
            if self._blocks is not None and now - self._blocks_at < self.BLOCKS_TTL:
                return self._blocks
        blocks = chain_mod.list_blocks(self.cfg["output_dir"])
        with self._state_lock:
            self._blocks = blocks
            self._blocks_at = time.time()
        return blocks

    def _round(self) -> None:
        status = self.status
        if status is None:
            return
        blocks = self._blocks_now()
        if not blocks:
            return
        # A prefix that matches a pinned checkpoint is trusted by its block
        # hashes: never spend CP2K on it.
        try:
            chain_checkpoints.apply_status(self.cfg["output_dir"], status,
                                           blocks=blocks)
        except Exception as e:  # noqa: BLE001 - checkpoint is an accelerator
            log.event(f"[Checkpoint] ! lazy verifier: {e}",
                      event="chain.checkpoint_error", level="warn")
        # Genesis has no DFT result; never spend CP2K on it.
        for b in blocks:
            if int(b["seq"]) == 1 and not status.is_verified(
                    1, b.get("block_id")):
                status.mark(1, b.get("block_id"), True, source=None)
        with self._cond:
            self._ensure_threads()   # an admin resize applies without a restart
        # The saved old branch is a rollback target only while the adopted
        # chain above the fork is unverified: drop it as soon as it is earned.
        self._drop_saved_branch(blocks)
        seq = self._claim(blocks)
        if seq is None:
            return
        try:
            self._verify(seq, blocks)
        finally:
            with self._state_lock:
                self._inflight.discard(seq)
                self._done += 1
        self._drop_saved_branch()

    def done_count(self) -> int:
        """How many verification attempts this pool has finished."""
        return self._done

    def wake_if_pending(self) -> bool:
        """Wake the pool when the chain has unverified blocks.

        Returns True when there is something to verify. Called after a local
        worker's block was written: its CP2K has just exited, so the node has
        RAM for the chain verification before the worker is given a new task.
        """
        status = self.status
        if status is None:
            return False
        try:
            blocks = self._blocks_now()
        except Exception:  # noqa: BLE001 - a chain read failure means no claim
            return False
        pending = any(
            int(b["seq"]) > 1
            and not status.is_verified(int(b["seq"]), b.get("block_id"))
            for b in blocks)
        if not pending:
            return False
        self.wake()
        return True

    def _clear_counters_locked(self) -> None:
        """Forget every failure/retry counter (called with `_state_lock`).

        Used when the chain is fully verified: nothing is left to fail, and a
        stale counter of a block that has since been verified must never turn
        into a reset (live 2026-12-21: a fully verified chain was rolled back
        to an old height-4 backup by such a counter).
        """
        self._transient_tries.clear()
        self._next_try.clear()
        self._random_tried.clear()
        tries_map = getattr(self, "_blob_branch_tries", None)
        if tries_map:
            tries_map.clear()

    def _capacity_env(self) -> dict:
        """Host/config facts that decide whether a paused retry can work.

        RAM is the main one: a node that got more RAM must retry the block
        at once instead of waiting for the next scheduled probe. Timeout
        and CP2K command changes are included for the same reason.
        """
        probe = (self.cfg or {}).get("capacity_probe")
        try:
            ram = int((probe() if callable(probe)
                       else memory_mod.ram_total_bytes()) or 0)
        except Exception:  # noqa: BLE001 - unknown is not a change
            ram = 0
        env: dict[str, object] = {"ram_bytes": ram}
        for key in ("cp2k_timeout_sec", "verify_timeout_sec",
                    "peer_verify_timeout_sec", "cp2k_cmd"):
            value = (self.cfg or {}).get(key)
            if value is not None:
                env[key] = str(value)
        return env

    def _wait_probe_due_locked(self, status, seq: int, block_id,
                               now: float, env: dict) -> bool:
        """May a wait-for-trust block run local CP2K now? (state locked)

        True when the host/config fingerprint changed (RAM added, longer
        timeout), or the scheduled local probe is due and its own backoff
        is over. A periodic probe keeps the failure count, so a failed
        probe doubles the next delay instead of restarting three fast
        attempts; an env change clears the count for a fresh start.
        """
        rec = status.get(seq) or {}
        if rec.get("fail_env") != env:
            clear = getattr(status, "clear_system_failures", None)
            if callable(clear):
                clear(seq, block_id)
            self._next_try.pop(seq, None)
            self._random_tried.discard(int(seq))
            log.event(f"[Verify] block {seq}: host capacity/config changed "
                      f"since the system failures - local CP2K retry "
                      f"allowed", event="verify.wait_probe_env",
                      level="info", seq=seq)
            return True
        due = float(rec.get("next_probe_at") or 0.0)
        if due <= now and self._next_try.get(seq, 0) <= now:
            self._random_tried.discard(int(seq))
            log.event(f"[Verify] block {seq}: local CP2K probe after "
                      f"waiting for a trusted claim",
                      event="verify.wait_probe_due", level="info",
                      seq=seq)
            return True
        return False

    def _claim(self, blocks: list[dict]) -> int | None:
        """Pick one unverified block for THIS thread; None when there is none.

        The seq is put in flight under the same lock, so two threads never
        spend two CP2K runs on one block.
        """
        status = self.status
        if status is None:
            return None
        now = time.time()
        env = self._capacity_env()
        with self._state_lock:
            waiting = getattr(status, "waiting_trust", None)
            pending = []
            for b in blocks:
                seq_b = int(b["seq"])
                bid = b.get("block_id")
                if status.is_verified(seq_b, bid):
                    continue
                if callable(waiting) and waiting(seq_b, bid):
                    if not self._wait_probe_due_locked(
                            status, seq_b, bid, now, env):
                        continue
                pending.append(b)
            if not pending:
                # Fully verified here: the error counter stops working, only
                # a heavier fork from a common ancestor can reset the chain.
                self._clear_counters_locked()
                return None
            pending_seqs = {int(b["seq"]) for b in pending}
            for key in [k for k in self._transient_tries
                        if k not in pending_seqs]:
                self._transient_tries.pop(key, None)

            def ready(seq: int) -> bool:
                """Is this block free right now (not in flight, backoff over)?"""
                return (seq not in self._inflight
                        and self._next_try.get(seq, 0) <= now)

            head = blocks[-1]
            head_seq = int(head["seq"])
            # The last RECENT_WINDOW blocks first, newest first: this is the
            # part a worker/transaction client is most likely to touch.
            floor = self._fresh_floor(head_seq)
            fresh = [int(b["seq"]) for b in pending
                     if int(b["seq"]) >= floor]
            seq: int | None = None
            if fresh:
                # The fresh tail has priority: while any block of the window
                # (or the head) is unverified - even if it is in flight or
                # temporarily in backoff - old history is NOT touched. The
                # pool waits for the fresh block to become free and retries it,
                # instead of spending CP2K on ancient blocks while the tail a
                # worker depends on stays unverified.
                ready_fresh = [s for s in fresh if ready(s)]
                if ready_fresh:
                    seq = max(ready_fresh)
            else:
                older = [int(b["seq"]) for b in pending
                         if int(b["seq"]) < floor
                         and int(b["seq"]) not in self._random_tried
                         and ready(int(b["seq"]))]
                if older:
                    seq = random.SystemRandom().choice(older)
                    self._random_tried.add(seq)
            if seq is not None:
                self._inflight.add(seq)
            return seq

    def _fresh_floor(self, head_seq: int) -> int:
        """Lowest height of the fresh window ending at `head_seq`."""
        return max(1, int(head_seq) - self.RECENT_WINDOW + 1)

    def _is_fresh(self, seq: int, blocks: list[dict]) -> bool:
        """Is this height inside the fresh tail window (head included)?"""
        if not blocks:
            return False
        return int(seq) >= self._fresh_floor(int(blocks[-1]["seq"]))

    def _system_backoff(self, seq: int, blocks: list[dict]) -> int:
        """Retry delay after a local system failure: seconds for fresh."""
        if not self._is_fresh(seq, blocks):
            return self.backoff_sec
        return max(10, min(self.backoff_sec, self.FRESH_BACKOFF_SEC))

    def _current_block_id(self, seq: int) -> str | None:
        """Block id at `seq` in the active chain right now (None - unknown)."""
        out_dir = self.cfg.get("output_dir")
        try:
            blocks = (self.chain.list_blocks(out_dir) if self.chain is not None
                      else chain_mod.list_blocks(out_dir))
        except Exception as e:  # noqa: BLE001 - unknown is not a verdict
            log.event(f"[Verify] cannot re-read block {seq} of the chain: {e}",
                      event="verify.chain_reread_failed", level="debug",
                      seq=seq)
            return None
        for b in blocks:
            if int(b["seq"]) == int(seq):
                return str(b.get("block_id") or "")
        return None

    def _verify(self, seq: int, blocks: list[dict]) -> None:
        block = next((b for b in blocks if int(b["seq"]) == seq), None)
        if block is None:
            return
        status = self.status
        if status is None:
            return
        peers = list(self.peers() or [])
        random.SystemRandom().shuffle(peers)
        candidates = peers or ["local"]
        blob_peers: list[str] = []
        try:
            with open(block["path"], "rb") as f:
                data = f.read()
            prev = (chain_mod.ZERO_HASH if seq <= 1 else
                    next(str(b.get("block_id")) for b in blocks
                         if int(b["seq"]) == seq - 1))
            wiring = self.wiring()
        except (FileNotFoundError, StopIteration):
            # The chain moved under us (rollback or reorg in another thread):
            # there is nothing to verify here - the next round sees the new one.
            with self._state_lock:
                self._random_tried.discard(int(seq))
            log.event(f"[Verify] block {seq}: the chain moved, skip",
                      event="verify.gone", level="debug", seq=seq)
            return
        except Exception as e:  # noqa: BLE001
            ok, why, source = False, [f"{type(e).__name__}: {e}"], None
        else:
            ok, why, source = False, ["no peer"], None
            for peer in candidates:
                try:
                    ok, why = wiring.accept(
                        peer, seq, prev, data,
                        verify_dft=True, charge=False, write=False)
                except Exception as e:  # noqa: BLE001
                    ok, why = False, [f"{type(e).__name__}: {e}"]
                if ok:
                    source = peer
                    break
                if any(w.startswith("peer did not give blob")
                       for w in why):
                    # Try another peer first; if nobody serves the blob it is
                    # a fault of the peers of this branch, not of the block.
                    if peer != "local":
                        blob_peers.append(peer)
                    continue
                break
        current_id = self._current_block_id(seq)
        if current_id is not None and current_id != str(
                block.get("block_id") or ""):
            # The chain moved while CP2K ran (reorg/rollback in another
            # thread): this result belongs to a block that is not here any
            # more - never mark the status of the current block with it.
            with self._state_lock:
                self._random_tried.discard(int(seq))
            log.event(f"[Verify] block {seq}: the chain moved, the result "
                      f"is dropped", event="verify.gone", level="debug",
                      seq=seq)
            return
        if ok:
            with self._state_lock:
                self._transient_tries.pop(seq, None)
                self._next_try.pop(seq, None)
            status.mark(seq, block.get("block_id"), True, source=source)
            if all(status.is_verified(int(b["seq"]), b.get("block_id"))
                   for b in blocks if int(b["seq"]) > 1):
                with self._state_lock:
                    self._clear_counters_locked()
            log.event(f"[Verify] block {seq}: DFT verified",
                      event="verify.block_ok", seq=seq)
            return
        text = "; ".join(str(w) for w in why)[:300]
        if status.is_verified(seq, block.get("block_id")):
            # Another path verified this exact block while CP2K ran (a local
            # block write, a branch apply, a trusted master's claim - which
            # also cancelled the CP2K child). A late or failed re-check must
            # not demote it and must not be counted toward a reset.
            with self._state_lock:
                self._transient_tries.pop(seq, None)
                self._next_try.pop(seq, None)
            return
        if any(str(w).startswith("cancelled") for w in why):
            # Cancelled without a verified block (a race with a rollback):
            # not a verdict, retry shortly instead of counting a failure.
            with self._state_lock:
                self._next_try[seq] = time.time() + self.BUSY_RETRY_SEC
                self._random_tried.discard(int(seq))
            log.event(f"[Verify] block {seq}: local CP2K stopped (cancelled), "
                      f"will retry", event="verify.cancelled", level="debug",
                      seq=seq)
            return
        if self._is_busy(why):
            with self._state_lock:
                self._next_try[seq] = time.time() + self.BUSY_RETRY_SEC
                # Not a verdict on the block: it must be selectable again
                # after the backoff (audit 2026-12-18, B-3).
                self._random_tried.discard(int(seq))
            log.event(f"[Verify] block {seq}: no free CP2K slot ({text}), "
                      f"retry in {self.BUSY_RETRY_SEC} s",
                      event="verify.busy", level="debug", seq=seq)
            return
        if self._is_blob_missing(why):
            tip = blocks[-1] if blocks else block
            branch_key = str(tip.get("block_id") or tip.get("seq") or "")
            self._branch_blob_fault(seq, block, why, blob_peers, branch_key)
            return
        if self._is_system(why):
            # The local CP2K run died (OOM/SIGKILL, timeout, no energy): this
            # is the machine's failure, not a verdict on the block. It is
            # retried with backoff and is NOT counted toward the drop limit:
            # repeated OOM on a small node must never turn into a chain reset.
            # After SYSTEM_FAILURE_LIMIT failures of the SAME block the node
            # stops trying: the block waits for a trusted master's CP2K claim
            # (refresh_trusted_claims or a push marks it verified without CP2K).
            block_id = str(block.get("block_id") or "")
            limit = max(1, int(getattr(self, "SYSTEM_FAILURE_LIMIT",
                                        SYSTEM_FAILURE_LIMIT)))
            wait = self._system_backoff(seq, blocks)
            probe_base = (self.WAIT_TRUST_PROBE_FRESH_SEC
                          if self._is_fresh(seq, blocks)
                          else self.WAIT_TRUST_PROBE_SEC)
            env = self._capacity_env()
            count = 0
            mark_fail = getattr(status, "mark_system_failure", None)
            wait_q = getattr(status, "waiting_trust", None)
            if not status.is_verified(seq, block_id):
                if callable(mark_fail):
                    count = mark_fail(
                        seq, block_id, text, source=source, limit=limit,
                        env=env, probe_base_sec=probe_base,
                        probe_max_sec=self.WAIT_TRUST_PROBE_MAX_SEC)
                else:
                    status.mark(seq, block_id, False, source=source,
                                reason=text)
            if count >= limit and callable(wait_q) and wait_q(seq, block_id):
                rec_after = status.get(seq) or {}
                next_at = float(rec_after.get("next_probe_at") or 0.0)
                with self._state_lock:
                    self._next_try[seq] = (next_at
                                           if next_at > time.time()
                                           else time.time() + 1.0)
                    self._random_tried.discard(int(seq))
                delay_s = max(0, int(next_at - time.time()))
                log.event(f"[Verify] block {seq}: {count} local system "
                          f"failure(s) ({text[:80]}) - CP2K paused for "
                          f"this block; waiting for a CP2K claim from a "
                          f"trusted master (next local probe in "
                          f"{delay_s} s, or at once if RAM/timeout "
                          f"changes)",
                          event="verify.wait_trust", level="warn", seq=seq,
                          failures=count, reason=text,
                          next_probe_at=next_at)
                return
            with self._state_lock:
                self._next_try[seq] = time.time() + wait
                self._random_tried.discard(int(seq))
            log.event(f"[Verify] block {seq}: local system failure ({text}) "
                      f"- not a verdict, retry {count}/{limit} in {wait} s",
                      event="verify.system_failure", level="warn", seq=seq,
                      reason=text, failures=count)
            return
        with self._state_lock:
            self._next_try[seq] = time.time() + self.backoff_sec
            tries = self._transient_tries.get(seq, 0) + 1
            self._transient_tries[seq] = tries
            # A transient refusal (OOM/timeout/blob not served) is not a
            # verdict: without this the older block stayed in `_random_tried`
            # for ever and `branch_backup.pending` blocked every long reorg.
            self._random_tried.discard(int(seq))
        status.mark(seq, block.get("block_id"), False, source=source,
                    reason=text)
        log.event(f"[Verify] block {seq}: not verified ({text})",
                  event="verify.block_failed", level="warn", seq=seq,
                  reason=text)
        # A PROVEN lie (not a missing blob or timeout) must not freeze the node:
        # the structural block used to stay the canonical head forever,
        # `head_verified` false, so /get-task answered "busy" until an operator
        # stepped in (audit 2026-12-09, H-03). Drop the unverified tail to the
        # last block this node actually recomputed; the sync layer then fetches
        # a real chain.
        if self._proven_lie(why):
            self._recover(seq, text)
            return
        if tries >= self.MAX_TRANSIENT_TRIES:
            self._recover(seq, f"{text} (no verdict after {tries} attempts)")

    @staticmethod
    def _is_busy(why) -> bool:
        """Was the block merely not tried because every CP2K slot was taken?"""
        text = " | ".join(str(w) for w in why or []).lower()
        return "busy" in text

    @staticmethod
    def _is_blob_missing(why) -> bool:
        """Did every peer refuse to serve the state blob of this block?"""
        text = " | ".join(str(w) for w in why or [])
        return "peer did not give blob" in text

    @staticmethod
    def _is_system(why) -> bool:
        """Did the local CP2K run fail (OOM/SIGKILL, timeout, no energy)?"""
        text = " | ".join(str(w) for w in why or []).lower()
        return any(word in text for word in (
            "system:", "exited with code", "killed by signal",
            "out of memory", "produced no energy", "timeout",
            "timed out"))

    def _branch_blob_fault(self, seq: int, block: dict, why,
                           blob_peers: list[str],
                           branch_key: str | None = None) -> None:
        """A state blob the peers will not serve: a PEER fault, counted by BRANCH.

        The unverified window of one branch can be huge, so per-seq counters
        never reach a verdict (an attacker withholds the blob of random old
        blocks and the walk never tries one seq 12 times). Here the refusal is
        charged to the branch (its tip id): the peers that withheld the blob
        are quarantined through the wiring's `bad_peer` (a deadline), the
        status records the failure, and after MAX_TRANSIENT_TRIES branch faults
        the unverified tail is rolled back / the saved old branch restored.
        """
        text = "; ".join(str(w) for w in why)[:300]
        try:
            wiring = self.wiring()
        except Exception:  # noqa: BLE001 - a broken wiring is not a verdict
            wiring = None
        bad = getattr(wiring, "bad_peer", None) if wiring is not None else None
        if callable(bad):
            for peer in blob_peers or []:
                try:
                    bad(peer, f"state blob not served for block {seq}")
                except Exception as e:  # noqa: BLE001
                    log.event(f"[Verify] ! bad_peer({peer}): {e}",
                              event="verify.quarantine_failed", level="warn")
        key = str(branch_key or block.get("block_id") or block.get("seq") or "")
        tries_map = getattr(self, "_blob_branch_tries", None)
        if tries_map is None:
            tries_map = {}
            self._blob_branch_tries = tries_map
        with self._state_lock:
            self._next_try[seq] = time.time() + self.backoff_sec
            tries = int(tries_map.get(key, 0)) + 1
            tries_map[key] = tries
            self._random_tried.discard(int(seq))
        if self.status is not None and not self.status.is_verified(
                seq, block.get("block_id")):
            self.status.mark(seq, block.get("block_id"), False, source=None,
                             reason=text)
        log.event(f"[Verify] block {seq}: state blob not served ({text}) - "
                  f"peer fault {tries}/{self.MAX_TRANSIENT_TRIES} for branch",
                  event="verify.blob_missing", level="warn", seq=seq,
                  branch_tries=tries, reason=text)
        if tries >= self.MAX_TRANSIENT_TRIES:
            self._recover(seq, f"{text} (branch blob faults {tries})")

    @staticmethod
    def _proven_lie(why) -> bool:
        """Is the refusal a verdict on the block, not a local/transient miss?"""
        text = " | ".join(str(w) for w in why or []).lower()
        transient = ("peer did not give blob", "busy", "budget", "timeout",
                     "timed out", "no peer", "system:",
                     "exited with code -", "killed by signal",
                     "out of memory")
        return not any(word in text for word in transient)

    def _unverified_seqs(self, blocks: list[dict]) -> list[int]:
        """Heights of the current chain whose CP2K result is not verified here."""
        status = self.status
        if status is None:
            return []
        out: list[int] = []
        for b in blocks:
            seq = int(b["seq"])
            if seq > 1 and not status.is_verified(seq, b.get("block_id")):
                out.append(seq)
        return out

    def _saved_branch_earned(self, blocks: list[dict]) -> bool:
        """Can the saved old branch never be restored any more?

        The saved branch (`branch_backup`) is a rollback target for an
        UNVERIFIED block of the adopted branch above the common ancestor.
        `_recover` decides by the same work rule: it keeps the CP2K-verified
        prefix above the ancestor when its work is at least the saved branch's
        verified work, otherwise it restores the old branch. So when the whole
        chain is verified here, or that prefix already carries the saved work
        and the lowest unverified height is above the ancestor, the restore
        can never happen: the active chain is the longest sequentially
        verified chain and the saved copy, its pinned state files and its
        panel row are dead weight (live 2026-12-30: a 1-block branch at height
        524 stayed on the panel of a 702-block chain).
        """
        status = self.status
        out_dir = self.cfg.get("output_dir")
        if status is None or not out_dir:
            return False
        backup = branch_backup.load(str(out_dir))
        if backup is None:
            return False
        ancestor = int(backup.get("ancestor") or 0)
        # Only heights ABOVE the common ancestor can be restored/marked: an
        # unverified block below the fork (live 2027-01-01: block 864 below
        # ancestor 873) does not belong to the adopted branch and must not keep
        # the old copy alive for ever (same rule as branch_backup.pending).
        unverified = [s for s in self._unverified_seqs(blocks) if s > ancestor]
        if not unverified:
            return True
        keep_at = min(unverified) - 1
        if keep_at <= ancestor:
            return False
        chain_impl = self.chain if self.chain is not None else chain_mod
        prefix_work = 0
        for b in blocks:
            seq = int(b.get("seq") or 0)
            if ancestor < seq <= keep_at:
                prefix_work += _work_of_block(chain_impl, str(out_dir), b)
        saved_work = 0
        records = backup.get("status") or {}
        for b in backup.get("blocks") or []:
            if not isinstance(b, dict):
                continue
            rec = records.get(str(b.get("seq"))) or {}
            if isinstance(rec, dict) and rec.get("verified"):
                saved_work += _work_of_block(chain_impl, str(out_dir), b)
        return prefix_work >= saved_work

    def _drop_saved_branch(self, blocks: list[dict] | None = None) -> bool:
        """Forget the saved old branch once the adopted chain has earned it."""
        with self._recover_lock:
            try:
                current = (list(blocks) if blocks is not None
                           else self._blocks_now())
            except Exception:  # noqa: BLE001 - a chain read failure is not a verdict
                return False
            if not current or not self._saved_branch_earned(current):
                return False
            out_dir = str(self.cfg.get("output_dir") or "")
            try:
                wiring = self.wiring()
            except Exception:  # noqa: BLE001
                wiring = None
            lock = getattr(wiring, "chain_lock", None)
            ctx = lock if lock is not None else contextlib.nullcontext()
            with ctx:
                branch_backup.clear(out_dir)
            log.event(f"[Backup] the adopted chain is verified above the fork "
                      f"({len(current)} block(s)) - the saved old branch is "
                      f"dropped", event="backup.dropped_verified",
                      blocks=len(current))
            return True

    def _recover(self, failed_seq: int, text: str) -> bool:
        """Roll the chain back to the last CP2K-verified block (bounded).

        Only the UNVERIFIED tail is dropped: a block below the first unverified
        height that now fails is local corruption of a block this node verified
        before, and truncating around it would discard good work. The removed
        blocks go to orphan/ (rebuilding the index is derived), so an honest
        chain can be re-fetched.

        A fully CP2K-verified chain is NEVER reset here whatever the caller
        says: a late lazy failure or a stale error counter is not a fork, and
        only a heavier branch from a common ancestor may replace the chain.

        Serialised: the pool may discover two bad blocks at once, and two
        truncations of the same chain would fight over the files.
        """
        with self._recover_lock:
            status = self.status
            if status is None:
                return False
            out_dir = self.cfg.get("output_dir")
            chain_impl = self.chain if self.chain is not None else chain_mod
            try:
                blocks_now = chain_impl.list_blocks(out_dir)
            except Exception as e:  # noqa: BLE001
                log.event(f"[Verify] recovery: cannot list the chain ({e})",
                          event="verify.rollback_failed", level="error")
                return False
            unverified = self._unverified_seqs(blocks_now)
            if not unverified:
                with self._state_lock:
                    self._clear_counters_locked()
                log.event(f"[Verify] block {failed_seq}: the chain is fully "
                          f"verified - recovery refused ({text})",
                          event="verify.recover_refused", level="warn",
                          seq=failed_seq)
                return False
            if int(failed_seq) not in set(unverified):
                with self._state_lock:
                    self._transient_tries.pop(int(failed_seq), None)
                log.event(f"[Verify] block {failed_seq}: verified here, not "
                          f"part of the unverified tail "
                          f"{min(unverified)}..{max(unverified)} - recovery "
                          f"refused ({text})",
                          event="verify.recover_refused", level="warn",
                          seq=failed_seq)
                return False
            backup = branch_backup.load(str(out_dir)) if out_dir else None
            clear_backup = False
            lowest_unverified = min(unverified)
            keep_prefix = False
            if backup is not None and int(failed_seq) > int(
                    backup.get("ancestor") or 0):
                chain_impl = self.chain if self.chain is not None else chain_mod
                ancestor = int(backup.get("ancestor") or 0)
                # The adopted branch may already have a fully CP2K-verified
                # prefix above the common ancestor. A bad block at the tail
                # must drop only the unverified suffix, not throw the verified
                # prefix away for the old (possibly much lighter) branch.
                # Only unverified heights ABOVE the ancestor count: a stale
                # unverified block below the fork is not the adopted branch's
                # tail and must not force a restore of the old branch.
                above = [s for s in unverified if s > ancestor]
                keep_at = (int(min(above)) - 1 if above
                           else int(lowest_unverified) - 1)
                prefix_work = 0
                for b in blocks_now:
                    seq = int(b["seq"])
                    if ancestor < seq <= keep_at:
                        prefix_work += _work_of_block(chain_impl, str(out_dir), b)
                saved_work = 0
                records = backup.get("status") or {}
                for b in backup.get("blocks") or []:
                    if not isinstance(b, dict):
                        continue
                    rec = records.get(str(b.get("seq"))) or {}
                    if isinstance(rec, dict) and rec.get("verified"):
                        saved_work += _work_of_block(chain_impl, str(out_dir), b)
                keep_prefix = bool(keep_at > ancestor
                                   and prefix_work >= saved_work)
                if keep_prefix:
                    clear_backup = True
                    log.event(f"[Verify] block {failed_seq}: keeping the "
                              f"verified prefix to {keep_at} "
                              f"(work {prefix_work} >= saved {saved_work}) - "
                              f"only the unverified tail is dropped",
                              event="verify.keep_prefix", level="warn",
                              seq=failed_seq, kept=keep_at,
                              prefix_work=prefix_work,
                              saved_work=saved_work)
                else:
                    try:
                        wiring = self.wiring()
                    except Exception:  # noqa: BLE001
                        wiring = None
                    lock = getattr(wiring, "chain_lock", None)
                    ctx = lock if lock is not None else contextlib.nullcontext()
                    try:
                        with ctx:
                            restored = branch_backup.restore(
                                self.cfg, chain_impl, status=status)
                    except Exception as e:  # noqa: BLE001
                        restored = {"ok": False,
                                    "reason": f"{type(e).__name__}: {e}"}
                    if restored.get("ok"):
                        with self._state_lock:
                            self._last_recover = time.time()
                            self._transient_tries.clear()
                            self._next_try.clear()
                            self._random_tried.clear()
                            if hasattr(self, "_blob_branch_tries"):
                                self._blob_branch_tries.clear()
                            self._blocks = None
                        log.event(f"[Verify] block {failed_seq} is not "
                                  f"reproducible ({text}): the new branch is "
                                  f"discarded, the previous verified chain is "
                                  f"restored (height {restored.get('height')})",
                                  event="verify.restored", level="error",
                                  seq=failed_seq, kept=restored.get("height"),
                                  discarded=restored.get("discarded"))
                        return True
                    log.event(f"[Verify] could not restore the saved verified "
                              f"branch: {restored.get('reason')}",
                              event="verify.restore_failed", level="error",
                              seq=failed_seq)
            now = time.time()
            with self._state_lock:
                if now - self._last_recover < self.RECOVER_MIN_SEC:
                    return False
            try:
                blocks = chain_impl.list_blocks(self.cfg["output_dir"])
            except Exception as e:  # noqa: BLE001 - a verdict, not a crash
                log.event(f"[Verify] ! recovery: cannot list the chain ({e})",
                          event="verify.rollback_failed", level="error")
                return False
            lowest = None
            for b in blocks:
                if not status.is_verified(int(b["seq"]), b.get("block_id")):
                    lowest = int(b["seq"])
                    break
            if lowest is None or int(failed_seq) < lowest or lowest <= 1:
                return False
            keep = lowest - 1
            try:
                wiring = self.wiring()
            except Exception:  # noqa: BLE001
                wiring = None
            lock = getattr(wiring, "chain_lock", None)
            ctx = lock if lock is not None else contextlib.nullcontext()
            try:
                with ctx:
                    removed, _txs = chain_impl.truncate_chain(
                        self.cfg["output_dir"], keep)
                    if not removed:
                        return False
                    # Release the state files / frames of the dropped tail
                    # under the same chain lock as every other chain mutation
                    # (audit 2026-12-19 round 4, F-7).
                    try:
                        from . import blobs as blobs_mod
                        blob_book = blobs_mod.app_blobs()
                        for b in removed:
                            try:
                                header, _d, _t, _n = chain_impl.read_block(
                                    b.get("orphan_path") or b.get("path") or "")
                                blob_book.mark_unused(header.get("state_path"))
                            except Exception as e:  # noqa: BLE001
                                log.event(f"[Verify] discarded block "
                                          f"{b.get('seq')} blob unmark "
                                          f"failed: {e}",
                                          event="verify.blob_unmark",
                                          level="warn")
                    except Exception as e:  # noqa: BLE001
                        log.event(f"[Verify] discarded-tail blob cleanup "
                                  f"failed: {e}", event="verify.blob_unmark",
                                  level="warn")
                    try:
                        from . import frames
                        frames.drop_orphan(removed, self.cfg, chain_mod)
                    except Exception as e:  # noqa: BLE001
                        log.event(f"[Verify] discarded-tail frames cleanup "
                                  f"failed: {e}", event="verify.frames_failed",
                                  level="warn")
                    # The removed blocks are gone; their "verified" records
                    # must go too, or a state file the GC deletes later would
                    # make the chain look damaged at the next start.
                    if status is not None:
                        status.drop_above(keep)
                    if clear_backup and backup is not None:
                        branch_backup.clear(str(out_dir))
            except Exception as e:  # noqa: BLE001
                log.event(f"[Verify] ! rollback to {keep} failed: {e}",
                          event="verify.rollback_failed", level="error",
                          kept=keep)
                return False
            with self._state_lock:
                self._last_recover = now
                self._transient_tries.pop(int(failed_seq), None)
                if hasattr(self, "_blob_branch_tries"):
                    self._blob_branch_tries.clear()
                self._blocks = None          # the list just changed
            log.event(f"[Verify] block {failed_seq} is not reproducible ({text}): "
                      f"dropped {len(removed)} unverified block(s), head back to "
                      f"{keep} (last verified); tasks resume",
                      event="verify.rollback", level="error", seq=failed_seq,
                      kept=keep, dropped=len(removed))
            return True


_APP: "LazyVerifier | None" = None


def app_verifier(cfg: dict, chain, wiring, *, peers=None,
                 parallel=None) -> LazyVerifier:
    """One lazy verifier per master process (the entry point calls wake()).

    The pool size defaults to the node's verification slots - the same limit
    that gates worker acceptance (`cluster.limits.verify_max_concurrent`, an
    admin resize applies without a restart), so the entry point passes nothing.
    """
    global _APP
    if _APP is None:
        if parallel is None:
            parallel = lambda: verification.app_slots().limit
        _APP = LazyVerifier(cfg, chain, wiring, peers=peers,
                            parallel=parallel)
    return _APP


def wake_if_pending() -> bool:
    """Wake the master's lazy verifier if it has unverified blocks."""
    app = _APP
    return app.wake_if_pending() if app is not None else False


def done_count() -> int:
    """Completed verification attempts of the master's lazy verifier."""
    app = _APP
    return app.done_count() if app is not None else 0
