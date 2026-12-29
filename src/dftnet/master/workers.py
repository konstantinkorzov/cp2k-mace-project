"""Worker registry: registration, sessions, capacity and forgetting.

A worker_id is a public number (it appears in /queue-status and in blocks), so
speaking for it requires a session issued at signed registration. Only session
hashes are kept in memory - a master memory dump must not let anyone act as a
worker.

Everything the registry limits (how many workers, how many sessions, how long
before a silent worker is forgotten) is passed on every call: the master keeps
the env/config overrides.

The object works on the containers of `AppState` and assumes the caller holds
`task_queue_lock` for mutating operations.
"""

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any

from ..core import durable, log
from ..protocol import crypto
from ..protocol import pq as pq_sig

REG_WINDOW_SEC = 60.0          # window of the per-IP registration limit


class AddressLimit(Exception):
    """Too many workers on one payout address."""

    def __init__(self, count: int, limit: int) -> None:
        super().__init__(f"address already runs {count} workers (limit {limit})")
        self.count = count
        self.limit = limit


def identity_of(pubkey_hash, node_id) -> str:
    """Which live worker a registration belongs to.

    The wallet address alone is no longer an identity: one wallet may run several
    workers. The node key comes from the authenticated envelope (`secure_from`),
    so two processes with different node keys are two workers, while a restart
    of one of them keeps its key and reconnects to its own record.
    """
    pubkey = str(pubkey_hash or "")
    if not pubkey:
        return ""
    return f"{pubkey}|{node_id or ''}"


class Overloaded(Exception):
    """No room for a new worker even after eviction."""

    def __init__(self, count: int, limit: int) -> None:
        super().__init__(f"{count} workers, limit {limit}")
        self.count = count
        self.limit = limit


class Workers:
    """Registrations, sessions and the capacity policy."""

    def __init__(self, state, limits=None) -> None:
        self.state = state
        self.limits = limits
        self.next_id = 1
        # Per-IP registration window: keys are free, IPs are not.
        self.reg_lock = threading.Lock()
        self.reg_hits: dict = {}
        self.reg_max_keys = 4096

    # ---------------- registration rate ----------------

    def reg_rate_ok(self, ip: str, limit: int | None = None,
                    window: float = REG_WINDOW_SEC) -> bool:
        """Sliding window: at most `limit` registration requests per `window` from one IP.

        `limit` defaults to the live per-IP cap of the node (`NodeLimits`), so a
        registration burst and the admin API cannot disagree.
        """
        if limit is None:
            limit = int(getattr(self.limits, "reg_limit_per_ip", 0) or 0)
        now = time.time()
        key = str(ip or "?")
        with self.reg_lock:
            if len(self.reg_hits) > self.reg_max_keys:
                for k, v in list(self.reg_hits.items()):
                    if not v or now - v[-1] > window:
                        self.reg_hits.pop(k, None)
                while len(self.reg_hits) > self.reg_max_keys:
                    self.reg_hits.pop(next(iter(self.reg_hits)), None)
            hits = [t for t in self.reg_hits.get(key, []) if now - t < window]
            if len(hits) >= limit:
                self.reg_hits[key] = hits
                return False
            hits.append(now)
            self.reg_hits[key] = hits
        return True

    def reset_reg_rate(self) -> None:
        """Forget the registration rate windows (tests)."""
        with self.reg_lock:
            self.reg_hits.clear()

    # ---------------- sessions ----------------

    def session(self, worker_id: str, keep: int) -> str:
        """
        New session token. Only its sha256 is kept: a worker talks to several
        masters at once, so old sessions live until new ones evict them.
        """
        token = secrets.token_urlsafe(32)
        rec = self.state.registered_workers[worker_id]
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        sessions = rec.setdefault("sessions", [])
        sessions.append(digest)
        del sessions[:-keep]
        return token

    def check(self, worker_id: str, session: str | None,
              now: float | None = None):
        """(record, "") or (None, why), where why is unknown/no_session/bad_session."""
        rec = self.state.registered_workers.get(worker_id)
        if not rec:
            return None, "unknown"
        given = (session or "").strip()
        if not given:
            return None, "no_session"
        digest = hashlib.sha256(given.encode("utf-8", "ignore")).hexdigest()
        if not any(hmac.compare_digest(digest, s) for s in rec.get("sessions") or []):
            # Brute-forcing a 256-bit token is pointless: the check compares two
            # hashes, and the refusal must be clear rather than throttled.
            return None, "bad_session"
        rec["last_seen"] = now if now is not None else time.time()
        return rec, ""

    # ---------------- capacity ----------------

    def evict(self, now: float, max_workers: int, forget_sec: float,
              busy: set, drop, reasons) -> int:
        """
        Free room for new workers: first those silent longer than forget_sec,
        then the oldest keyless ones, then the longest idle without a task
        (a heartbeat keeps last_seen fresh, so signed idle workers used to fill
        the table forever - audit 12, M-01). `drop(worker_id, reason)` unregisters
        a worker and returns its tasks to the queue.
        """
        reason_silent, reason_keyless, reason_idle = reasons
        reg = self.state.registered_workers
        dropped = 0
        for wid, rec in list(reg.items()):
            if len(reg) < max_workers:
                break
            if now - float(rec.get("last_seen") or 0.0) > forget_sec:
                drop(wid, reason_silent)
                dropped += 1
        if len(reg) >= max_workers:
            for wid, rec in sorted(reg.items(),
                                   key=lambda kv: float(kv[1].get("registered_at") or 0.0)):
                if len(reg) < max_workers:
                    break
                if not rec.get("pubkey_hash"):
                    drop(wid, reason_keyless)
                    dropped += 1
        if len(reg) >= max_workers:
            for wid, _rec in sorted(reg.items(),
                                    key=lambda kv: float(kv[1].get("last_seen") or 0.0)):
                if len(reg) < max_workers:
                    break
                if wid in busy:
                    continue
                drop(wid, reason_idle)
                dropped += 1
        return dropped

    def forget(self, worker_id: str):
        """Unregister a worker and unlink its public key; returns the record."""
        state = self.state
        rec = state.registered_workers.pop(worker_id, None)
        if not rec:
            return None
        key = identity_of(rec.get("pubkey_hash"), rec.get("node_id"))
        if key and state.worker_by_identity.get(key) == worker_id:
            state.worker_by_identity.pop(key, None)
        return rec

    def forget_dead(self, now: float, forget_sec: float) -> list:
        """[(worker_id, silent_seconds)] for workers silent longer than forget_sec."""
        reg = self.state.registered_workers
        forgotten = []
        for wid, rec in list(reg.items()):
            last_seen = float(rec.get("last_seen") or 0.0)
            if now - last_seen <= forget_sec:
                continue
            self.forget(wid)
            forgotten.append((wid, int(now - last_seen)))
        return forgotten

    # ---------------- registration ----------------

    def register(self, name, pubkey_hash, public_key, *, verified: bool,
                 ip, now: float, max_workers: int, session_max: int,
                 forget_sec: float, requeue, drop, reasons, node_id=None,
                 max_per_address: int = 0, payout_proven: bool = True,
                 protocol: str | None = None, version: str | None = None):
        """
        Register or reconnect a worker; returns the response body.

        verified=True - the worker signed a one-time nonce. The HTTP layer accepts
        only such registrations: without a signature worker_id would be free,
        and with it - the right to DFT runs paid by the master.
        """
        reg = self.state.registered_workers
        identity = identity_of(pubkey_hash, node_id)
        if verified and identity and identity in self.state.worker_by_identity:
            worker_id = self.state.worker_by_identity[identity]
            rec = reg[worker_id]
            was_proven = rec.get("payout_proven") is True
            seen_version = str(version)[:64] if version else rec.get("version")
            seen_protocol = str(protocol)[:32] if protocol else rec.get("protocol")
            rec.update({"last_seen": now,
                        "name": name or rec.get("name"),
                        "public_key": public_key or rec.get("public_key"),
                        "payout_proven": bool(was_proven or payout_proven),
                        "protocol": seen_protocol,
                        "version": seen_version})
            if ip:
                rec["ip"] = str(ip)
            session = self.session(worker_id, session_max)
            log.event(f"[Master] Worker {worker_id} reconnected "
                      f"(pubkey {pubkey_hash[:12]}...)",
                      event="worker.reconnected", worker=worker_id,
                      pubkey=pubkey_hash[:12])
            # The worker restarted: the task it held will never be computed.
            moved = requeue(worker_id, reasons["restarted"]) if requeue else []
            return {"status": "ok", "worker_id": worker_id, "known": True,
                    "requeued": moved, "session": session}

        # One wallet may run several workers, but not an unlimited number: the
        # registry has a fixed size, and without this a single wallet could take
        # every slot (the Sybil guard used to be the address itself).
        if pubkey_hash and max_per_address > 0:
            same = sum(1 for rec in reg.values()
                       if rec.get("pubkey_hash") == pubkey_hash)
            if same >= max_per_address:
                raise AddressLimit(same, max_per_address)

        if len(reg) >= max_workers:
            # v30.1 has no task leases: a worker is idle when it has no live
            # template offer, so the registry evicts by silence and key first.
            busy: set = set()
            self.evict(now, max_workers, forget_sec, busy, drop,
                       (reasons["silent"], reasons["keyless"], reasons["idle"]))
            if len(reg) >= max_workers:
                raise Overloaded(len(reg), max_workers)

        worker_id = f"worker_{self.next_id}"
        self.next_id += 1
        reg[worker_id] = {
            "name": name,
            "pubkey_hash": pubkey_hash,
            "node_id": node_id,
            "public_key": public_key,
            "registered_at": now,
            "last_seen": now,
            # Was the payout address proved by its keys (wallet mode), or is
            # it only a claimed pool address signed by the node key?
            "payout_proven": bool(payout_proven),
            "sessions": [],
            # IP is needed by the acceptance quota: re-creating a key (new
            # worker_id) must not bypass the limit from one machine.
            "ip": str(ip or ""),
            # Software build reported at registration (panel card).
            "protocol": str(protocol or "")[:32],
            "version": str(version or "")[:64],
        }
        if verified and identity:
            self.state.worker_by_identity[identity] = worker_id
        session = self.session(worker_id, session_max)
        log.event(f"[Master] Worker {worker_id} registered"
                  + (f" (name={name}, pubkey={pubkey_hash[:12]}...)"
                     if pubkey_hash else " (no key)"),
                  event="worker.registered", worker=worker_id, name=name,
                  pubkey=(pubkey_hash or "")[:12])
        return {"status": "ok", "worker_id": worker_id, "known": False,
                "session": session}


_APP_WORKERS: "Workers | None" = None


def app_workers(state=None, limits=None) -> "Workers":
    """The single worker registry of this master (created on first use)."""
    global _APP_WORKERS
    if _APP_WORKERS is None:
        if state is None:
            from .state import app_state
            state = app_state()
        _APP_WORKERS = Workers(state, limits)
    return _APP_WORKERS


@dataclass(frozen=True)
class RegistrationContext:
    """What one registration needs from the master: the wiring, not the rules.

    Attributes:
        lock: the master's queue lock; registration mutates the registry.
        max_workers: live cap (`NodeLimits.max_registered_workers`).
        max_per_address: how many workers one wallet may run here (0 - no cap).
        session_max: how many live sessions a worker keeps.
        forget_sec: silence after which a worker is forgotten.
        requeue: optional `(worker_id, reason)` callback (v30.1 passes None).
        drop: `(worker_id, reason)` - forget the worker from the registry.
        reasons: translated texts for requeue/eviction (restarted, silent, keyless, idle).
    """

    lock: Any
    max_workers: int
    max_per_address: int
    session_max: int
    forget_sec: float
    requeue: Any
    drop: Any
    reasons: dict


def register(registry: "Workers", name, pubkey_hash, public_key, *,
             verified: bool = False, ip: str | None = None,
             node_id: str | None = None, payout_proven: bool = True,
             protocol: str | None = None, version: str | None = None,
             ctx: RegistrationContext, now: float | None = None) -> dict:
    """Register or reconnect a worker under the master's queue lock.

    Args:
        registry: the live registry (`app_workers()`).
        name: the worker's chosen name (may be None).
        pubkey_hash: sha256 of the worker key, when the registration was signed.
        public_key: the key itself, when the worker sent it.
        verified: the worker signed a one-time nonce (the HTTP path requires it).
        ip: client address, stored for the acceptance quota.
        node_id: the node key the envelope proved; two workers of one wallet
            differ by it, a restart keeps it and reconnects.
        ctx: lock, live limits, requeue/drop callbacks and translated reasons.
        now: clock override for tests.
    """
    with ctx.lock:
        return registry.register(
            name, pubkey_hash, public_key, verified=verified, ip=ip,
            node_id=node_id, payout_proven=payout_proven,
            protocol=protocol, version=version,
            max_per_address=ctx.max_per_address,
            now=time.time() if now is None else now,
            max_workers=ctx.max_workers, session_max=ctx.session_max,
            forget_sec=ctx.forget_sec, requeue=ctx.requeue, drop=ctx.drop,
            reasons=ctx.reasons)


def history_path(cfg: dict) -> str:
    """Where the accepted-work history of this node lives."""
    return os.path.join(cfg["results_root"], "workers_history.json")


def bindings_path(cfg: dict) -> str:
    """Durable pool-node -> payout bindings beside the history book (A-10)."""
    return os.path.join(cfg["results_root"], "workers_bindings.json")


class RegistrationProof:
    """One-time nonces for the proof-of-key on worker registration.

    Without it a foreign address can be occupied: the master returns the same
    worker_id and takes the victim's task (DoS), and can also fail its tasks.
    The nonce is one-time and short-lived; the book is bounded by insertion
    order, because a full dict must not lower the limit (audit 10, M5).

    `ttl` and `max_nonces` are node policy; `tr` is the translator, so the
    refusal text follows the configured language.
    """

    SIGN_PREFIX = b"cp2k-mace-register:"

    def __init__(self, *, ttl: float = 120.0, max_nonces: int = 5000,
                 tr=None) -> None:
        self.ttl = float(ttl)
        self.max_nonces = int(max_nonces)
        self.tr = tr if tr is not None else (lambda text, **kw: text)
        self._lock = threading.Lock()
        self._nonces: dict[str, float] = {}

    @property
    def nonces(self) -> dict[str, float]:
        """The live book (diagnostics and tests)."""
        return self._nonces

    def reset(self) -> None:
        """Forget every issued nonce (tests, diagnostics)."""
        with self._lock:
            self._nonces.clear()

    def issue(self) -> str:
        """A fresh 32-byte nonce; expired ones go first, then the oldest."""
        nonce = os.urandom(32).hex()
        now = time.time()
        with self._lock:
            while self._nonces:
                key = next(iter(self._nonces))
                if now - self._nonces[key] > self.ttl:
                    del self._nonces[key]
                else:
                    break
            while len(self._nonces) >= self.max_nonces:
                del self._nonces[next(iter(self._nonces))]
            self._nonces[nonce] = now
        return nonce

    def verify(self, nonce, public_key, pubkey_hash, signature,
               pq_public_key=None, proven: bool = True) -> str | None:
        """None when the registration is proven; otherwise the refusal reason.

        Two modes:

        * `proven=True` (a worker that holds the keys): the payout address is a
          hybrid address, `public_key` is its Ed25519 half and `pq_public_key`
          the ML-DSA-65 half; the address must rebuild from both keys.
        * `proven=False` (a pool-style payout claim): `public_key` is the
          worker's NODE key, the signature proves possession of it, and the
          payout address is only checked to be a payable hybrid address. A
          worker may name any address - the master pays it, so a wrong choice
          costs the worker, not the master (a pool behaves the same way).
        """
        tr = self.tr
        if not nonce or not public_key or not signature:
            return tr("no nonce/signature")
        now = time.time()
        with self._lock:
            issued = self._nonces.pop(str(nonce), None)   # one-time
        if issued is None:
            return tr("nonce is unknown or already used")
        if now - issued > self.ttl:
            return tr("nonce has expired")
        try:
            pub = bytes.fromhex(public_key)
            sig = bytes.fromhex(signature)
            nonce_bytes = bytes.fromhex(str(nonce))
        except ValueError:
            return tr("key/signature/nonce is not hex")
        if len(pub) != 32 or len(sig) != 64 or len(nonce_bytes) != 32:
            return tr("wrong key/signature/nonce length")
        if crypto.address_payload(str(pubkey_hash)) is None:
            return tr("address must be hybrid (33 bytes)")
        if proven:
            try:
                pq_pub = bytes.fromhex(str(pq_public_key or ""))
            except ValueError:
                return tr("pq key is not hex")
            if len(pq_pub) != pq_sig.PUBLIC_BYTES:
                return tr("wrong pq key length")
            if crypto.address_v2_from_keys(pub, pq_pub) != str(pubkey_hash):
                return tr("key does not match the address")
        if not crypto.verify(pub, self.SIGN_PREFIX + nonce_bytes, sig):
            return tr("invalid nonce signature")
        return None


_APP_PROOF: "RegistrationProof | None" = None


def app_proof(**wiring) -> "RegistrationProof":
    """The single proof-of-key book of this master (wired once by the entry)."""
    global _APP_PROOF
    if _APP_PROOF is None:
        _APP_PROOF = RegistrationProof(**wiring)
    return _APP_PROOF


class History:
    """Accepted work per key: the Sybil currency (audit 20, M-01).

    Accepted work is the only thing a Sybil cannot stockpile for free, so a key
    with history spends the full quota while a new key lives in a small pool.
    The key is the public key hash (stable across restarts and re-registration),
    otherwise the worker_id; the file is `workers_history.json` under the node's
    results root, cached by (path, mtime, size). Callers hold no lock: the book
    has its own.
    """

    def __init__(self, *, cfg: dict, state: Any, min_accepted: int = 1,
                 max_entries: int = 5000) -> None:
        self.cfg = cfg
        self.state = state
        self.min_accepted = int(min_accepted)
        self.max_entries = int(max_entries)
        self._lock = threading.Lock()
        self._data: dict[str, dict] = {}
        self._stamp: tuple = ()

    def key(self, worker_id: str) -> str:
        """History key of a worker, with the proof of its payout kept honest.

        A wallet-mode registration proves the payout address keys, so history
        may be keyed by that address (and survives the chain backfill). A pool
        claim (`payout_proven=False`) only proves the node key: the claimed
        address is public and must not inherit another worker's history
        (audit 2026-12-18, A-3). Such workers are keyed by their node identity
        (the node key or envelope id), never by the claimed payout address.
        """
        rec = self.state.registered_workers.get(str(worker_id)) or {}
        if not rec:
            return str(worker_id or "")
        if rec.get("payout_proven") is True:
            return str(rec.get("pubkey_hash") or rec.get("public_key")
                       or worker_id or "")
        node = str(rec.get("node_id") or rec.get("public_key") or "").strip()
        if node:
            return "node:" + node
        return "worker:" + str(worker_id or "")

    def _ensure_backfill(self) -> None:
        """Self-heal a missing, empty or unreadable history book from the chain.

        Only an existing book with at least one valid record is left alone: an
        empty `{}` or a broken JSON file used to skip the chain backfill and
        silently turned every established worker into a new key (audit
        2026-12-18 A-2). A broken file is kept aside before the rebuild.
        """
        if getattr(self, "_backfill_tried", False):
            return
        self._backfill_tried = True
        path = self._path()
        reason = ""
        if not os.path.exists(path):
            reason = "missing"
        else:
            try:
                with open(path, encoding="utf-8") as f:
                    raw = json.load(f)
            except (OSError, ValueError):
                reason = "broken"
            else:
                valid = (isinstance(raw, dict) and any(
                    isinstance(v, dict) and type(v.get("accepted")) is int
                    for v in raw.values()))
                if not valid:
                    reason = "empty" if isinstance(raw, dict) else "broken"
        # The chain is the source of truth: reconcile even a valid, non-empty
        # book once per process (idempotent max(accepted) merge), so a stale
        # restored backup cannot keep an established worker in the new-key
        # pool (audit 2026-12-18, B-6). A broken file is kept aside first.
        if reason == "broken":
            keep = f"{path}.broken-{int(time.time())}"
            try:
                durable.atomic_replace(path, keep)
                log.event(f"[Master] broken worker history kept as "
                          f"{os.path.basename(keep)}",
                          event="history.quarantined", level="warn", path=keep)
            except OSError as e:
                log.event(f"[Master] ! cannot keep the broken worker history: "
                          f"{e}", event="history.quarantine_failed", level="warn")
        try:
            from .. import chain as chain_mod
            out_dir = str(self.cfg.get("output_dir")
                          or self.cfg.get("results_root") or "")
            self.backfill_from_chain(chain_mod, out_dir)
        except Exception as e:  # noqa: BLE001 - acceptance must still work
            self._backfill_error = str(e)

    def backfill_from_chain(self, chain_mod: Any, out_dir: str) -> int:
        """Rebuild accepted-work history from the chain's template blocks.

        The chain is the durable record: every template block names its
        worker_address in the header. If workers_history.json was lost, was
        never written by an older master (the template path bypassed
        note_accepted) or the node was restored from a backup, the book is
        reconciled from the blocks at startup instead of waiting for the next
        accepted block. Returns how many worker addresses were seen.
        """
        counts: dict[str, int] = {}
        try:
            blocks = chain_mod.list_blocks(out_dir)
        except Exception:  # noqa: BLE001
            return 0
        for b in blocks:
            try:
                header = chain_mod.read_header(b.get("path") or "")
            except Exception:  # noqa: BLE001
                continue
            addr = str(header.get("worker_address") or "")
            if addr and chain_mod.is_address(addr):
                counts[addr] = counts.get(addr, 0) + 1
        bindings = self._load_bindings()
        if not counts and not bindings:
            return 0
        with self._lock:
            data = self._load()
            changed = False
            now = time.time()
            for key, n in counts.items():
                rec = data.get(key) or {}
                if int(rec.get("accepted") or 0) < n:
                    data[key] = {"accepted": int(n),
                                 "last": rec.get("last") or now}
                    changed = True
            # A pool worker is keyed by node:<id>; the chain names only the
            # payout address, so its accepted count comes from the durable
            # sidecar (audit 2026-12-19, A-10).
            for key, rec in bindings.items():
                if not key.startswith("node:"):
                    continue
                want = int(rec.get("accepted") or 0)
                if want <= 0:
                    continue
                old = data.get(key) or {}
                if int(old.get("accepted") or 0) < want:
                    data[key] = {"accepted": want,
                                 "last": old.get("last") or rec.get("last")
                                 or now}
                    changed = True
            if changed:
                self._save(data)
        return len(counts)

    def has_history(self, worker_id: str) -> bool:
        """Did this key ever get a block accepted?"""
        self._ensure_backfill()
        key = self.key(worker_id)
        if not key:
            return False
        with self._lock:
            rec = self._load().get(key) or {}
            accepted = int(rec.get("accepted") or 0)
            # Migrate an existing pool record from before the sidecar existed:
            # the next lost history file is then recoverable (A-10).
            if accepted > 0 and key.startswith("node:"):
                if key not in self._load_bindings():
                    self._bind_node(key, worker_id, accepted, rec.get("last"))
        return accepted >= self.min_accepted

    def note_accepted(self, worker_id: str) -> None:
        """+1 accepted job: the key moves to the full quota."""
        key = self.key(worker_id)
        if not key:
            return
        with self._lock:
            data = self._load()
            rec = dict(data.get(key) or {"accepted": 0, "last": None})
            rec["accepted"] = int(rec.get("accepted") or 0) + 1
            rec["last"] = time.time()
            data[key] = rec
            if len(data) > self.max_entries:
                for k, _v in sorted(data.items(),
                                    key=lambda kv: kv[1].get("last") or 0)[
                        :len(data) - self.max_entries]:
                    if k != key:
                        data.pop(k, None)
            self._save(data)
            if key.startswith("node:"):
                self._bind_node(key, worker_id, rec["accepted"], rec["last"])

    def reset(self) -> None:
        """Forget the in-memory cache (tests; the file stays)."""
        with self._lock:
            self._data, self._stamp = {}, ()

    def _path(self) -> str:
        return history_path(self.cfg)

    def _bindings_path(self) -> str:
        return bindings_path(self.cfg)

    def _load_bindings(self) -> dict[str, dict]:
        """Pool-node payout bindings; a broken sidecar is simply ignored."""
        try:
            with open(self._bindings_path(), "r", encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {str(k): v for k, v in raw.items()
                if isinstance(v, dict)
                and str(v.get("address") or "")
                and type(v.get("accepted")) is int}

    def _save_bindings(self, data: dict[str, dict]) -> None:
        """Atomic write of the binding sidecar (same durability as history)."""
        path = self._bindings_path()
        tmp = path + ".tmp"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, sort_keys=True)
        durable.atomic_replace(tmp, path)

    def _bind_node(self, key: str, worker_id: str, accepted: int,
                   last: float | None) -> None:
        """Remember the payout address of an accepted pool node.

        A pool worker is keyed by `node:<id>`, while the chain only names
        `worker_address`. After a lost workers_history.json the chain backfill
        could not match it (audit 2026-12-19, A-10). The sidecar keeps the
        node -> address binding and its count, so an established worker does
        not fall back into the new-key pool. Call under `self._lock`.
        """
        reg = getattr(self.state, "registered_workers", None) or {}
        rec = reg.get(str(worker_id)) if isinstance(reg, dict) else None
        addr = str((rec or {}).get("pubkey_hash") or "")
        if not addr:
            return
        try:
            bindings = self._load_bindings()
            bindings[str(key)] = {"address": addr,
                                  "accepted": int(accepted or 0),
                                  "last": last}
            self._save_bindings(bindings)
        except (OSError, ValueError, TypeError) as e:
            log.event(f"[Master] ! worker binding is not saved: {e}",
                      event="history.binding_failed", level="warn")

    def _stamp_now(self) -> tuple:
        path = self._path()
        try:
            st = os.stat(path)
            return (path, st.st_mtime_ns, st.st_size)
        except OSError:
            return (path, None, None)

    def _load(self) -> dict[str, dict]:
        """Work history cached by (path, mtime, size). Call under the lock."""
        stamp = self._stamp_now()
        if stamp == self._stamp:
            return self._data
        data: dict[str, dict] = {}
        if stamp[1] is not None:
            try:
                with open(stamp[0], "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if isinstance(v, dict) and type(v.get("accepted")) is int:
                            data[str(k)] = {"accepted": int(v["accepted"]),
                                            "last": v.get("last")}
            except Exception:  # noqa: BLE001
                data = {}
        self._data, self._stamp = data, stamp
        return data

    def _save(self, data: dict[str, dict]) -> None:
        """Atomic write; a disk error must not break acceptance."""
        path = self._path()
        tmp = path + ".tmp"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, sort_keys=True)
            durable.atomic_replace(tmp, path)
        except OSError as e:
            log.event(f"[Master] ! worker history is not saved: {e}",
                      event="history.save_failed", level="warn")
            return
        self._stamp = self._stamp_now()


_APP_HISTORY: "History | None" = None


def app_history(**wiring) -> "History":
    """The single accepted-work history of this master (wired once by the entry)."""
    global _APP_HISTORY
    if _APP_HISTORY is None:
        _APP_HISTORY = History(**wiring)
    return _APP_HISTORY
