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
        if not status.is_verified(int(head["seq"]), head.get("block_id")):
            seq = int(head["seq"])
        else:
            ready = [int(b["seq"]) for b in pending
                     if self._next_try.get(int(b["seq"]), 0) <= now]
            if not ready:
                return
            seq = random.SystemRandom().choice(ready)
        if self._next_try.get(seq, 0) > now:
            return
        self._verify(seq, blocks)

    def _verify(self, seq: int, blocks: list[dict]) -> None:
        block = next((b for b in blocks if int(b["seq"]) == seq), None)
        if block is None:
            return
        status = self.status
        if status is None:
            return
        source = status.source(seq)
        if not source:
            peers = list(self.peers() or [])
            source = peers[0] if peers else None
        try:
            with open(block["path"], "rb") as f:
                data = f.read()
            prev = (chain_mod.ZERO_HASH if seq <= 1 else
                    next(str(b.get("block_id")) for b in blocks
                         if int(b["seq"]) == seq - 1))
            wiring = self.wiring()
            ok, why = wiring.accept(
                source or "local", seq, prev, data,
                verify_dft=True, charge=False)
        except Exception as e:  # noqa: BLE001
            ok, why = False, [f"{type(e).__name__}: {e}"]
        if ok:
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


_APP: "LazyVerifier | None" = None


def app_verifier(cfg: dict, chain, wiring, *, peers=None) -> LazyVerifier:
    """One lazy verifier per master process (the entry point calls wake())."""
    global _APP
    if _APP is None:
        _APP = LazyVerifier(cfg, chain, wiring, peers=peers)
    return _APP
