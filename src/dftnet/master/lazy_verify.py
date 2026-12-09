"""Background verification of blocks accepted by the structural fast sync.

A structurally valid block (headers, prev_id, dft hash, geometry from the seed,
transactions, UTXO) is not yet a DFT-verified block: its dft.json may be
invented. The head must be verified before the master issues tasks; the rest of
the history is upgraded lazily, head first and then random heights.

This module never writes blocks. It calls the same `accept_peer_block` with
`write=False`, which runs the normal CP2K recomputation and only on success is
the status marked verified. A failure is recorded and retried with backoff;
a head failure leaves task issuing paused until the chain is repaired/reorged.
"""

import random
import threading
import time

from .. import chain as chain_mod
from ..core import log


class LazyVerifier:
    RECENT_WINDOW = 30
    # A proven unverifiable block at/above the first unverified height drops the
    # whole structural tail back to the last CP2K-verified block. At most once a
    # minute: a peer that keeps re-pushing the same lie must not turn the node
    # into a rollback loop.
    RECOVER_MIN_SEC = 60
    # A block that cannot even be TRIED (the peer never serves its state, all
    # attempts busy) is not a proven lie, but it must not pause the node
    # forever either: after this many attempts (~1 h at the 300 s backoff) the
    # unverified tail is dropped as well, and a real chain can be fetched.
    MAX_TRANSIENT_TRIES = 12

    def __init__(self, cfg: dict, chain, wiring, *, peers=None,
                 interval: int = 10, backoff_sec: int = 300) -> None:
        self.cfg = cfg
        self.chain = chain
        self.wiring = wiring              # callable -> PeerBlockWiring
        self.status = cfg.get("dft_status")
        self.peers = peers or (lambda: list(cfg.get("peers") or []))
        self.interval = max(1, int(interval))
        self.backoff_sec = max(10, int(backoff_sec))
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._next_try: dict[int, float] = {}
        self._random_tried: set[int] = set()
        self._transient_tries: dict[int, int] = {}
        self._last_recover = 0.0

    def wake(self) -> None:
        """Start the verifier thread (or wake it) without blocking the caller."""
        with self._lock:
            self._wake.set()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._worker,
                                                daemon=True,
                                                name="lazy-verify")
                self._thread.start()

    def _worker(self) -> None:
        while True:
            self._wake.wait(timeout=self.interval)
            self._wake.clear()
            try:
                self._round()
            except Exception as e:  # noqa: BLE001
                log.event(f"[Verify] round: {e}", event="verify.error",
                          level="warn")

    def _round(self) -> None:
        status = self.status
        if status is None:
            return
        blocks = chain_mod.list_blocks(self.cfg["output_dir"])
        if not blocks:
            return
        # Genesis has no DFT result; never spend CP2K on it.
        for b in blocks:
            if int(b["seq"]) == 1 and not status.is_verified(
                    1, b.get("block_id")):
                status.mark(1, b.get("block_id"), True, source=None)
        now = time.time()
        pending = [b for b in blocks
                   if not status.is_verified(int(b["seq"]),
                                            b.get("block_id"))]
        if not pending:
            return
        head = blocks[-1]
        head_seq = int(head["seq"])
        if (not status.is_verified(head_seq, head.get("block_id"))
                and self._next_try.get(head_seq, 0) <= now):
            seq = head_seq
        else:
            # The last RECENT_WINDOW blocks first, newest first: this is the
            # part a worker/transaction client is most likely to touch.
            floor = max(1, head_seq - self.RECENT_WINDOW + 1)
            recent = [int(b["seq"]) for b in pending
                      if floor <= int(b["seq"]) < head_seq
                      and self._next_try.get(int(b["seq"]), 0) <= now]
            if recent:
                seq = max(recent)
            else:
                older = [int(b["seq"]) for b in pending
                         if int(b["seq"]) < floor
                         and int(b["seq"]) not in self._random_tried
                         and self._next_try.get(int(b["seq"]), 0) <= now]
                if not older:
                    return
                seq = random.SystemRandom().choice(older)
                self._random_tried.add(seq)
        self._verify(seq, blocks)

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
        try:
            with open(block["path"], "rb") as f:
                data = f.read()
            prev = (chain_mod.ZERO_HASH if seq <= 1 else
                    next(str(b.get("block_id")) for b in blocks
                         if int(b["seq"]) == seq - 1))
            wiring = self.wiring()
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
                if not any(w.startswith("peer did not give blob")
                           for w in why):
                    break
        if ok:
            self._transient_tries.pop(seq, None)
            status.mark(seq, block.get("block_id"), True, source=source)
            log.event(f"[Verify] block {seq}: DFT verified",
                      event="verify.block_ok", seq=seq)
            return
        self._next_try[seq] = time.time() + self.backoff_sec
        text = "; ".join(str(w) for w in why)[:300]
        status.mark(seq, block.get("block_id"), False, source=source,
                    reason=text)
        log.event(f"[Verify] block {seq}: not verified ({text})",
                  event="verify.block_failed", level="warn", seq=seq,
                  reason=text)
        # A PROVEN lie (not a missing blob, busy slot or timeout) must not
        # freeze the node: the structural block used to stay the canonical head
        # forever, `head_verified` false, so /get-task answered "busy" until an
        # operator stepped in (audit 2026-12-09, H-03). Drop the unverified tail
        # to the last block this node actually recomputed; the sync layer then
        # fetches a real chain.
        if self._proven_lie(why):
            self._recover(seq, text)
            return
        tries = self._transient_tries.get(seq, 0) + 1
        self._transient_tries[seq] = tries
        if tries >= self.MAX_TRANSIENT_TRIES:
            self._recover(seq, f"{text} (no verdict after {tries} attempts)")

    @staticmethod
    def _proven_lie(why) -> bool:
        """Is the refusal a verdict on the block, not a local/transient miss?"""
        text = " | ".join(str(w) for w in why or []).lower()
        transient = ("peer did not give blob", "busy", "budget", "timeout",
                     "timed out", "no peer")
        return not any(word in text for word in transient)

    def _recover(self, failed_seq: int, text: str) -> bool:
        """Roll the chain back to the last CP2K-verified block (bounded).

        Only the UNVERIFIED tail is dropped: a block below the first unverified
        height that now fails is local corruption of a block this node verified
        before, and truncating around it would discard good work. The removed
        blocks go to orphan/ (rebuilding the index is derived), so an honest
        chain can be re-fetched.
        """
        now = time.time()
        if now - self._last_recover < self.RECOVER_MIN_SEC:
            return False
        status = self.status
        try:
            blocks = chain_mod.list_blocks(self.cfg["output_dir"])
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
            removed, _txs = chain_mod.truncate_chain(
                self.cfg["output_dir"], keep)
        except Exception as e:  # noqa: BLE001
            log.event(f"[Verify] ! rollback to {keep} failed: {e}",
                      event="verify.rollback_failed", level="error",
                      kept=keep)
            return False
        if not removed:
            return False
        self._last_recover = now
        self._transient_tries.pop(int(failed_seq), None)
        log.event(f"[Verify] block {failed_seq} is not reproducible ({text}): "
                  f"dropped {len(removed)} unverified block(s), head back to "
                  f"{keep} (last verified); tasks resume",
                  event="verify.rollback", level="error", seq=failed_seq,
                  kept=keep, dropped=len(removed))
        return True



_APP: "LazyVerifier | None" = None


def app_verifier(cfg: dict, chain, wiring, *, peers=None) -> LazyVerifier:
    """One lazy verifier per master process (the entry point calls wake())."""
    global _APP
    if _APP is None:
        _APP = LazyVerifier(cfg, chain, wiring, peers=peers)
    return _APP
