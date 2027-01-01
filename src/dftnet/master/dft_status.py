"""Which block has had its CP2K result verified on THIS node.

The chain can be synced structurally (headers, hash links, transactions, UTXO,
geometry from the seed) without downloading every .wfn and without running
CP2K per block. That makes a new master usable in minutes, but a structurally
valid block is not yet a DFT-verified block: its dft.json may be invented.

This file is local policy, not consensus: a status never enters a block or a
hash. The master uses it to gate task issuing (do not hand out work for an
unverified head) and a background verifier upgrades blocks lazily.
"""

import json
import os
import threading
import time

from ..core import durable

STATUS_NAME = "dft_status.json"

# The tail window that must be CP2K-verified before tasks are issued and the
# first part the lazy verifier checks after a structural sync. The rest of the
# history is verified at random (optimistic trust, as in v30).
RECENT_WINDOW = 30

# A wait-for-trust block is paused, not disabled: local CP2K probes it
# again after this base delay (doubling up to the cap), and immediately
# when the host/config fingerprint (RAM, timeout, CP2K command) changes.
WAIT_TRUST_PROBE_SEC = 1800
WAIT_TRUST_PROBE_MAX_SEC = 6 * 3600


def status_path(element_dir: str) -> str:
    """Where the local verification status of this chain lives."""
    return os.path.join(str(element_dir), STATUS_NAME)


class DftStatus:
    """Atomic, thread-safe map seq -> {block_id, verified, source, ...}."""

    def __init__(self, element_dir: str) -> None:
        self.path = status_path(element_dir)
        self.lock = threading.Lock()
        self.blocks: dict[str, dict] = {}
        self.exists = os.path.exists(self.path)
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            blocks = raw.get("blocks") if isinstance(raw, dict) else None
            if isinstance(blocks, dict):
                self.blocks = {str(k): dict(v) for k, v in blocks.items()
                               if isinstance(v, dict)}
        except (OSError, ValueError):
            self.blocks = {}

    def _save(self) -> None:
        parent = os.path.dirname(self.path) or "."
        os.makedirs(parent, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "blocks": self.blocks}, f,
                      ensure_ascii=False, sort_keys=True)
        durable.atomic_replace(tmp, self.path)
        self.exists = True

    @staticmethod
    def _is_trusted_source(source: str | None) -> bool:
        src = str(source or "")
        return src == "checkpoint" or src.startswith("trusted:")

    @classmethod
    def _protects_local(cls, rec: dict, block_id: str) -> bool:
        """A verified record of THIS block that a trust shortcut must not lose.

        Replacing a local CP2K (or ordinary-peer) record with a trusted claim
        turned `cp2k_verified` false and dropped this node's own CP2K claim for
        the block (audit 2026-12-29, A-1).
        """
        return bool(
            rec.get("verified")
            and str(rec.get("block_id") or "").strip().lower()
            == str(block_id or "").strip().lower()
            and not cls._is_trusted_source(rec.get("source")))

    def mark(self, seq: int, block_id: str, verified: bool, *,
             source: str | None = None, reason: str | None = None) -> None:
        """Record one block; a block_id change starts a fresh record."""
        with self.lock:
            key = str(int(seq))
            old = self.blocks.get(key, {})
            rec = {
                "block_id": str(block_id),
                "verified": bool(verified),
                "source": source or old.get("source"),
                "checked_at": time.time(),
            }
            if reason:
                rec["reason"] = str(reason)
            self.blocks[key] = rec
            self._save()

    def mark_trusted(self, seq: int, block_id: str, *,
                     source: str, reason: str | None = None) -> bool:
        """Record a trust shortcut (checkpoint / trusted master CP2K claim).

        Atomic and monotone in trust: a verified record of the SAME block that
        came from local CP2K or from an ordinary peer is never overwritten by
        a trusted claim, so `cp2k_verified` and the node's own claim survive a
        claim that arrives while the local run is finishing (audit 2026-12-29,
        A-1). Returns False when the existing record was kept.
        """
        if not self._is_trusted_source(source):
            raise ValueError(f"not a trusted source: {source!r}")
        with self.lock:
            key = str(int(seq))
            old = self.blocks.get(key, {})
            if self._protects_local(old, block_id):
                return False
            rec = {
                "block_id": str(block_id),
                "verified": True,
                "source": str(source),
                "checked_at": time.time(),
            }
            if reason:
                rec["reason"] = str(reason)
            self.blocks[key] = rec
            self._save()
            return True

    def mark_system_failure(self, seq: int, block_id: str, reason: str, *,
                            source: str | None = None,
                            limit: int = 0,
                            env: dict | None = None,
                            probe_base_sec: float = 0.0,
                            probe_max_sec: float = 0.0) -> int:
        """Record one local CP2K SYSTEM failure (OOM/timeout) for this block.

        Returns the number of consecutive system failures recorded for this
        exact block_id. `limit > 0` turns the record into a WAIT-FOR-TRUST
        record once the count reaches it: local CP2K is paused for this
        block and a trusted master's CP2K claim (or a checkpoint) can mark
        it verified at any time. The pause is NOT permanent: `next_probe_at`
        schedules a local retry (base, then doubling up to the cap), and
        `fail_env` records the host/config fingerprint (RAM, timeout, CP2K
        command) the failures happened on; a changed fingerprint clears the
        pause and retries at once. A different block_id starts a fresh
        count.
        """
        now = time.time()
        with self.lock:
            key = str(int(seq))
            old = self.blocks.get(key, {})
            same = (str(old.get("block_id") or "") == str(block_id)
                    and not old.get("verified"))
            count = (int(old.get("system_failures") or 0) + 1) if same else 1
            rec = {
                "block_id": str(block_id),
                "verified": False,
                "source": (source if source is not None
                           else old.get("source")),
                "checked_at": now,
                "reason": str(reason),
                "system_failures": count,
            }
            if env is not None:
                rec["fail_env"] = dict(env)
            elif same and isinstance(old.get("fail_env"), dict):
                rec["fail_env"] = dict(old["fail_env"])
            if same and old.get("wait_trust"):
                rec["wait_trust"] = True
                if old.get("next_probe_at") is not None:
                    rec["next_probe_at"] = old["next_probe_at"]
            if int(limit or 0) > 0 and count >= int(limit):
                rec["wait_trust"] = True
                base = float(probe_base_sec or WAIT_TRUST_PROBE_SEC)
                cap = float(probe_max_sec or WAIT_TRUST_PROBE_MAX_SEC)
                if cap < base:
                    cap = base
                extra = max(0, count - int(limit))
                delay = min(cap, base * (2 ** min(extra, 12)))
                rec["next_probe_at"] = now + delay
            self.blocks[key] = rec
            self._save()
            return count

    def clear_system_failures(self, seq: int,
                              block_id: str | None = None) -> bool:
        """Forget the local-failure count / wait-for-trust mark of a block.

        Used when the host/config fingerprint changed (more RAM, a longer
        timeout): local CP2K must be allowed to try the block again instead
        of staying paused for ever. Returns True when a record was changed.
        """
        fields = ("wait_trust", "system_failures", "next_probe_at",
                  "fail_env")
        with self.lock:
            key = str(int(seq))
            old = self.blocks.get(key)
            if not isinstance(old, dict) or old.get("verified"):
                return False
            if (block_id is not None
                    and str(old.get("block_id") or "") != str(block_id)):
                return False
            if (not any(old.get(k) for k in fields)
                    and not str(old.get("reason") or "").startswith(
                        "system:")):
                return False
            rec = {k: v for k, v in old.items()
                   if k not in fields + ("reason",)}
            self.blocks[key] = rec
            self._save()
            return True

    def is_system_failed(self, seq: int, block_id: str | None = None) -> bool:
        """Is this unverified block known to fail locally on the machine's side?

        A SYSTEM failure (OOM/SIGKILL, timeout, CP2K missing) is not a verdict
        on the block; the record carries its reason ("system: ...") or the
        wait-for-trusted-claim mark. Used by the reorg guard: waiting for such
        a block to be verified locally would wait forever.
        """
        rec = self.get(seq)
        if not rec or rec.get("verified"):
            return False
        if block_id is not None and str(rec.get("block_id")) != str(block_id):
            return False
        text = str(rec.get("reason") or "").strip().lower()
        return text.startswith("system:") or bool(rec.get("wait_trust"))

    def waiting_trust(self, seq: int, block_id: str | None = None) -> bool:
        """Does this unverified block wait for a trusted master's CP2K claim?"""
        rec = self.get(seq)
        if not rec or rec.get("verified") or not rec.get("wait_trust"):
            return False
        return block_id is None or str(rec.get("block_id")) == str(block_id)

    def waiting_trust_seqs(self, blocks: list[dict]) -> list[int]:
        """Heights of the current chain that gave up on local CP2K (panel)."""
        out: list[int] = []
        for b in blocks:
            seq = int(b["seq"])
            if self.waiting_trust(seq, b.get("block_id")):
                out.append(seq)
        return out

    def mark_many(self, items: list[tuple[int, str, bool, str]],
                  source: str | None = None) -> int:
        """Apply several (seq, block_id, verified, reason) records, ONE save.

        The startup chain check can demote thousands of blocks whose .wfn is
        gone (a structurally synced chain, a stale verified record); saving the
        whole map per block would be quadratic. `source` marks the origin of
        the whole batch (e.g. "checkpoint"); None keeps the old record shape.
        A verified batch from a trusted source skips a verified record of the
        same block that was NOT obtained by a trust shortcut (audit 2026-12-29,
        A-1): check and write happen under one lock. Returns the number of
        records actually written.
        """
        trusted = self._is_trusted_source(source)
        written = 0
        with self.lock:
            for seq, block_id, verified, reason in items:
                key = str(int(seq))
                old = self.blocks.get(key, {})
                if trusted and verified and self._protects_local(old, block_id):
                    continue
                rec = {"block_id": str(block_id or ""),
                       "verified": bool(verified),
                       "checked_at": time.time()}
                if source is not None:
                    rec["source"] = str(source)
                if reason:
                    rec["reason"] = str(reason)
                self.blocks[key] = rec
                written += 1
            if written:
                self._save()
        return written

    def drop_above(self, seq: int) -> int:
        """Forget the records above `seq` (blocks removed by a rollback).

        A record that outlives its block would claim "verified" for a state
        file the GC has already deleted - exactly the state that stopped a
        master from starting ("no state file").
        """
        with self.lock:
            keys = [k for k in self.blocks if int(k) > int(seq)]
            for key in keys:
                self.blocks.pop(key, None)
            if keys:
                self._save()
        return len(keys)

    def restore_above(self, seq: int, records: dict) -> int:
        """Replace the records above `seq` with a saved snapshot.

        Used when a branch is rolled back to the saved verified branch: every
        record of the discarded branch above the common ancestor disappears and
        the old verified/checked records come back in one save.
        """
        with self.lock:
            for key in [k for k in self.blocks if int(k) > int(seq)]:
                self.blocks.pop(key, None)
            count = 0
            for key, rec in (records or {}).items():
                text = str(key)
                if not text.isdigit() or not isinstance(rec, dict):
                    continue
                n = int(text)
                if n <= int(seq):
                    continue
                self.blocks[str(n)] = dict(rec)
                count += 1
            self._save()
            return count

    def get(self, seq: int) -> dict | None:
        """The record for one height (a copy; None when unknown)."""
        with self.lock:
            return dict(self.blocks.get(str(int(seq))) or {})

    def is_verified(self, seq: int, block_id: str | None = None) -> bool:
        """Was this exact block's CP2K result verified on this node?"""
        # No status file: an old chain, accepted by code that ran CP2K on every
        # block. Do not block task issuing on migration day.
        if not self.exists:
            return True
        rec = self.get(seq)
        if not rec or not rec.get("verified"):
            return False
        return block_id is None or str(rec.get("block_id")) == str(block_id)

    def is_trusted(self, seq: int, block_id: str | None = None) -> bool:
        """Was this block trusted without local CP2K (checkpoint or trusted master)?"""
        rec = self.get(seq)
        if not rec or not rec.get("verified"):
            return False
        src = str(rec.get("source") or "")
        if not (src == "checkpoint" or src.startswith("trusted:")):
            return False
        return block_id is None or str(rec.get("block_id")) == str(block_id)

    def cp2k_verified(self, seq: int, block_id: str | None = None) -> bool:
        """Was this exact block verified by CP2K here (not a checkpoint/trust)?"""
        # The genesis has no DFT result: it is verified by construction, even
        # if the checkpoint prefix marked it as a trusted-checkpoint record.
        if int(seq) == 1:
            return True
        # No status file: the legacy chain was accepted by code that ran CP2K
        # on every block - treat it as verified for the claim.
        if not self.exists:
            return True
        rec = self.get(seq)
        if not rec or not rec.get("verified"):
            return False
        if block_id is not None and str(rec.get("block_id")) != str(block_id):
            return False
        src = str(rec.get("source") or "")
        return not (src == "checkpoint" or src.startswith("trusted:"))

    def source(self, seq: int) -> str | None:
        """The peer that supplied this block, for the lazy state download."""
        rec = self.get(seq) or {}
        return str(rec.get("source") or "") or None

    def flags(self, blocks: list[dict]) -> list[bool]:
        """One flag per block: is THIS block_id verified? (panel strip)

        A single lock for the whole list: the panel asks for every block of the
        chain, and a record left by a replaced (reorged) block_id must not
        count as the current block's verification.
        """
        with self.lock:
            if not self.exists:
                return [True] * len(blocks)
            out: list[bool] = []
            for b in blocks:
                seq = int(b["seq"])
                if seq == 1:
                    # Genesis has no DFT result: the fixed rule is the proof,
                    # so a fully checked chain reads 100% before the lazy
                    # verifier gets its first round in.
                    out.append(True)
                    continue
                rec = self.blocks.get(str(seq)) or {}
                out.append(bool(rec.get("verified"))
                           and str(rec.get("block_id")) == str(b.get("block_id")))
            return out

    def unverified(self, blocks: list[dict]) -> list[int]:
        """Seqs whose current block_id is not verified (ascending)."""
        out = []
        for b in blocks:
            seq = int(b["seq"])
            if not self.is_verified(seq, b.get("block_id")):
                out.append(seq)
        return out

    def head_verified(self, blocks: list[dict]) -> bool:
        """The tip is the only block whose DFT result must be trusted now."""
        if not blocks:
            return True
        b = blocks[-1]
        return self.is_verified(int(b["seq"]), b.get("block_id"))

    def window_verified(self, blocks: list[dict],
                        window: int = RECENT_WINDOW) -> bool:
        """Are the last `window` blocks of THIS chain CP2K-verified here?

        The task gate uses the tail window, not a single verified head: after a
        structural sync one lucky block at the tip must not open the master for
        work while the blocks a new template or transaction will build on are
        still unverified claims. Genesis is verified by the fixed rule and
        counts even before the lazy verifier records it.
        """
        if not blocks:
            return True
        try:
            span = max(1, int(window))
        except (TypeError, ValueError):
            span = RECENT_WINDOW
        head_seq = int(blocks[-1]["seq"])
        floor = max(1, head_seq - span + 1)
        for b in blocks:
            seq = int(b["seq"])
            if seq < floor or seq == 1:
                continue
            if not self.is_verified(seq, b.get("block_id")):
                return False
        return True

    def migrate(self, blocks: list[dict]) -> None:
        """First start on an old chain: it was accepted by the old code.

        Before this feature every accepted block had passed CP2K on its master.
        Without a status file we cannot re-check that cheaply, so mark the
        existing prefix verified; blocks accepted from now on get a status.
        """
        if os.path.exists(self.path):
            return
        with self.lock:
            for b in blocks:
                seq = str(int(b["seq"]))
                self.blocks[seq] = {
                    "block_id": str(b.get("block_id") or ""),
                    "verified": True,
                    "source": None,
                    "checked_at": time.time(),
                    "migrated": True,
                }
            self._save()
