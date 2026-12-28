"""v30.1 acceptance service: the HTTP route's brain, without FastAPI.

The route only authenticates, parses JSON and maps a status to an HTTP answer.
Everything that decides is here: the body shape, the rules from the fresh
chain, the master's verifier (CP2K from the submitted state), the queue and
the assembly of queued results.

Security boundaries kept here:
- the worker id comes from the verified session, never from the body;
- the payout address comes from the template hash, never from the body;
- the verdict is the master's own run, and the queue stores it;
- every queued item is re-checked against the fresh chain before its block.
"""

import os
import secrets
import threading
import time

from ..core import log, metrics
from ..core import reasons as rc
from ..protocol import consensus, crypto, fingerprint
from ..protocol import template as job
from . import templates as templates_mod


class TemplateService:
    """One master's v30.1 path: accept a result, queue it, assemble blocks.

    rules() -> {"counts", "floor_n", "formula_size", "allowed_bases", "known"}
    is read fresh on every call: a snapshot taken at start-up would issue work
    for a size that is already closed. verifier(result) -> verdict is the
    master's own CP2K check; assemble(item) writes the block and returns its
    path (or None).
    """

    # Longer than the worker's deadline (DEADLINE_SEC = 5400, v32): a run that is
    # allowed to finish must not outlive the reservation it is accepted
    # against. The slot frees at expiry, not before. 6000 s leaves a margin
    # over the 5400 s worker deadline (audit 2026-12-20, A-1).
    TTL_SEC = 6000
    # A verification runs minutes WITHOUT the lock: a request only waits this
    # long for a short commit, then gets "busy" instead of hanging.
    LOCK_WAIT_SEC = 0.5
    # A pending acceptance older than this is dropped (its CP2K run died): it
    # must not hold its size slot for ever.
    PENDING_TTL_SEC = 3600
    # One worker may hold only a few live offers; a new offer evicts its own
    # oldest one, so a single worker cannot reserve every open size for an hour.
    MAX_OFFERS_PER_WORKER = 4
    # A key without accepted history has a much smaller pool. Without these
    # limits a few free workers from one IP reserved every open size for an
    # hour and honest workers got "every open size is at its quota" (audit
    # 2026-12-18, A-2). Live offers of untrusted keys are evicted oldest-first
    # when a limit is reached, so an attacker cannot accumulate them.
    NEW_MAX_OFFERS_PER_WORKER = 1
    NEW_MAX_OFFERS_PER_ADDRESS = 2
    NEW_MAX_OFFERS_PER_IP = 4
    NEW_MAX_OFFERS_TOTAL = 16
    # After a local (loopback) block is written the master wakes the chain
    # verifier and holds the next local offer until one verification attempt
    # has finished: the worker's CP2K has just exited, so the node has RAM for
    # the chain check before the worker starts another multi-GB run. The hold
    # is bounded: a stuck verifier must not starve the local worker for ever.
    LOCAL_VERIFY_HOLD_SEC = 600
    # Lazy verification of light-accepted results: how long the background
    # thread waits before retrying a busy slot / RAM guard.
    VERIFY_RETRY_SEC = 30.0
    # Light acceptance: how many results without a CP2K verdict may wait in
    # the queue at once. A busy verifier slot must not let a flood of
    # structurally valid results grow the queue file and its state files
    # without bound. A full pending set answers busy, so an honest worker
    # retries later instead of losing its quota token.
    LAZY_PENDING_MAX = 64
    # Final outcomes of light-accepted results (bounded memory): a worker that
    # kept its outbox asks /template-result-status by template_hash instead of
    # resubmitting and guessing.
    RESULT_OUTCOME_MAX = 2048
    RESULT_OUTCOME_TTL_SEC = 24 * 3600

    def __init__(self, *, cfg: dict, queue: "templates_mod.ResultQueue",
                 rules, verifier, assemble, charge: int = 0,
                 multiplicity_fn=None, wake_verify=None,
                 verify_done=None, lazy_accept: bool = False,
                 accept_quota=None, accept_quota_reason=None,
                 accept_quota_refund=None, lazy_verifier=None) -> None:
        """Wire the service: one queue, one rule view, one verifier, one writer."""
        self.cfg = cfg
        self.queue = queue
        self.rules = rules
        self.verifier = verifier
        self.assemble = assemble
        self.charge = int(charge)
        self.multiplicity_fn = multiplicity_fn
        # Chain verification hooks: wake the lazy verifier after a local block
        # and count its finished attempts (the hold releases on the first one).
        from . import lazy_verify
        self._wake_verify = wake_verify or lazy_verify.wake_if_pending
        self._verify_done = verify_done or lazy_verify.done_count
        # Reservations: a template costs nothing, so the offer must hold its
        # slot until the result arrives or the offer expires.
        self._issued: dict[str, dict] = {}
        self._reserved: dict[int, int] = {}
        # One lock for the offers, the reservations and the queue: the routes
        # run issue/accept in a thread pool (the master's CP2K must not block
        # the event loop), so two requests can now arrive at the same time.
        self._lock = threading.RLock()
        # Acceptances whose CP2K is running right now: the size holds its slot
        # and the structure stays out of a concurrent draw until the verdict.
        self._pending: dict[str, dict] = {}
        # Templates whose cheap checks passed and whose O(n^2) geometry draw is
        # being computed OUTSIDE the service lock (audit 2026-12-18, B-4).
        self._preparing: set[str] = set()
        # Local-worker verification hold (see LOCAL_VERIFY_HOLD_SEC).
        self._verify_hold_until = 0.0
        self._verify_hold_mark = 0
        # Lazy acceptance: structural checks now, CP2K verdict in the
        # background (a busy slot/RAM never refuses the worker's result).
        self.lazy_accept = bool(lazy_accept)
        # The acceptance quota of a light-accepted result is charged HERE, at
        # queueing (the CP2K verdict later runs without a second charge in
        # `lazy_verifier`): without it a flood of structurally valid results
        # bypassed the hourly/Sybil limits while waiting for the verifier.
        self.accept_quota = accept_quota
        self.accept_quota_reason = accept_quota_reason
        self.accept_quota_refund = accept_quota_refund
        self.lazy_verifier = lazy_verifier
        self._outcomes: dict[str, dict] = {}
        self._verify_wake = threading.Event()
        self._verify_thread: threading.Thread | None = None

    def start_verify_worker(self) -> None:
        """Start the background lazy verifier of light-accepted results."""
        if not self.lazy_accept or self._verify_thread is not None:
            return
        self._verify_wake.set()
        self._verify_thread = threading.Thread(
            target=self._verify_loop, name="result-verify", daemon=True)
        self._verify_thread.start()

    def _verify_loop(self) -> None:
        """Background loop: verify pending queued results one at a time."""
        while True:
            try:
                done = self._verify_pending_once()
            except Exception as e:  # noqa: BLE001 - one bad item is not fatal
                log.event(f"[Templates] ! lazy result verifier: "
                          f"{type(e).__name__}: {e}",
                          event="template.lazy_verify_error", level="error")
                done = False
            if done:
                continue
            self._verify_wake.wait(self.VERIFY_RETRY_SEC)
            self._verify_wake.clear()

    def _next_pending(self) -> dict | None:
        """First queued result without a CP2K verdict (None when none).

        This computer's own worker goes first: its result still requires the
        master's CP2K verdict, it just waits less for it.
        """
        with self._lock:
            pending = [item for item in self.queue.items()
                       if isinstance(item, dict) and item.get("verdict") is None]
            for item in pending:
                if item.get("local"):
                    return item
            return pending[0] if pending else None

    def _verify_pending_once(self) -> bool:
        """Run CP2K for one light-accepted result; True when handled.

        Runs WITHOUT the lock (CP2K is minutes). A busy verifier (no RAM or
        slot) leaves the item queued for a later retry; a proven refusal drops
        it; PASS stores the verdict and pumps the block assembly.
        """
        item = self._next_pending()
        if item is None:
            return False
        template = item.get("template") or {}
        key = str(template.get("template_hash") or "")
        result = item.get("result") or {}
        verifier = self.lazy_verifier or self.verifier
        try:
            verdict = verifier(result)
        except Exception as e:  # noqa: BLE001 - transport-like probe failure
            log.event(f"[Templates] ! lazy verification of {key[:12]}... "
                      f"failed: {type(e).__name__}: {e}",
                      event="template.lazy_verify_failed", level="warn")
            return False
        verdict = verdict if isinstance(verdict, dict) else {}
        if verdict.get("busy"):
            return False
        with self._lock:
            current = None
            for one in self.queue.items():
                tpl = (one.get("template") or {}) if isinstance(one, dict) else {}
                if str(tpl.get("template_hash") or "") == key:
                    current = one
                    break
            if current is None or current.get("verdict") is not None:
                return True
            if not verdict.get("valid"):
                self.queue.pop(key)
                reason = str(verdict.get("reason") or "invalid")
                code = verdict.get("code") or rc.INVALID_PAYLOAD
                self._remember_outcome(key, "rejected", code=code,
                                       reason=reason, final=True)
                log.event(f"[Templates] queued result {key[:12]}... refused "
                          f"by CP2K: "
                          f"{reason}",
                          event="template.queued_verify_failed", level="warn",
                          code=code)
                return True
            self.queue.set_verdict(key, verdict)
            pumped: list = []
            try:
                pumped = self.pump() or []
            except Exception as e:  # noqa: BLE001 - the result stays queued
                log.event(f"[Templates] the verified result is not assembled "
                          f"yet: {type(e).__name__}: {e}",
                          event="template.assembly_failed", level="error")
            if item.get("local") and any(
                    isinstance(a, dict) and a.get("template_hash") == key
                    and a.get("status") == "written" for a in pumped):
                self._start_local_verify_hold(key)
            return True

    def geometry_version(self) -> int:
        """Template generator this master issues: 8 (default) or 7."""
        try:
            gv = int(self.cfg.get("template_geometry_version")
                     or consensus.GEOM_VERSION_V8)
        except (TypeError, ValueError):
            gv = consensus.GEOM_VERSION_V8
        if gv not in consensus.TEMPLATE_GEOMETRY_VERSIONS:
            gv = consensus.GEOM_VERSION_V8
        return gv

    def cp2k_profile(self) -> dict:
        """The CP2K profile this master puts into its v3 templates.

        `cfg["cp2k_profile"]` is a node policy (the network validates it via
        consensus.profile_valid in every block/template). Without it the
        legacy fixed profile is used.
        """
        raw = self.cfg.get("cp2k_profile")
        if isinstance(raw, dict) and set(raw) <= {"value", "help"} \
                and isinstance(raw.get("value"), dict):
            raw = raw["value"]
        if isinstance(raw, dict) and raw:
            return consensus.normalize_profile(raw)
        return dict(consensus.CP2K_PROFILE)

    def _multiplicity(self, n_atoms: int) -> int:
        """The consensus multiplicity of this size (the caller's rule)."""
        if self.multiplicity_fn is None:
            return 1
        return int(self.multiplicity_fn(int(n_atoms)))

    def reservations(self) -> dict:
        """Live reservations {n_atoms: held slots}, expired offers dropped."""
        with self._lock:
            self._prune()
            return dict(self._reserved)

    def stats(self) -> dict:
        """Counts the panel shows: queued results, live offers, verifications."""
        with self._lock:
            self._prune()
            return {"pending": len(self.queue),
                    "active": sum(int(v) for v in self._reserved.values()),
                    "verifying": len(self._pending)}

    def template_relevance(self, template_hash: str, base_id: str,
                           n_atoms: int, *, local: bool = False) -> dict:
        """Is a template still worth computing on the fresh chain view?

        Mirrors the cheap acceptance gates of `/submit-template-result`: the
        base window (TEMPLATE_WINDOW_BLOCKS blocks of head), the size floor,
        the offered size window and the size quota over chain + queue +
        verifying results. The O(n^2) geometry draw and fingerprint are NOT
        run here; the duplicate check uses the fingerprint stored when this
        master issued the template (when it knows the offer).
        Returns {"status": "ok", "relevant": bool, "code", "reason", "head",
        "height"} or {"status": "busy"} while the node is syncing/verifying.

        The base window is checked BEFORE the tail-verification gate: after a
        reorg a template built on the abandoned branch is already unusable
        even while the new tail is still being checked with CP2K. Answering
        busy there hid the stale verdict from the worker for the whole tail
        check and let it burn a full CP2K run (live 2026-12-22). Only an
        actively syncing node stays busy: its head is still moving.
        """
        n = int(n_atoms)
        template_hash = str(template_hash or "")
        base_id = str(base_id or "")
        snapshot = self.rules() or {}
        if snapshot.get("syncing") and not local:
            return {"status": "busy",
                    "reason": "master is syncing with peers"}
        head_id = str(snapshot.get("head_id") or "")
        if not head_id:
            return {"status": "busy", "reason": "the chain has no head"}
        height = max(0, int(snapshot.get("block_seq") or 1) - 1)

        def _answer(relevant: bool, code: int = rc.OK,
                    reason: str = "") -> dict:
            return {"status": "ok", "relevant": relevant, "code": int(code),
                    "reason": reason, "head": head_id, "height": height}

        allowed = set(snapshot.get("allowed_bases") or ())
        if base_id not in allowed:
            return _answer(
                False, rc.TEMPLATE_BASE,
                f"template: base {base_id[:12]}... is not an ancestor within "
                f"{consensus.TEMPLATE_WINDOW_BLOCKS} blocks of head "
                f"{head_id[:12]}...")
        if not snapshot.get("tail_verified", True) and not local:
            return {"status": "busy",
                    "reason": "master is verifying the tail of the chain"}
        floor_n = int(snapshot.get("floor_n") or 2)
        formula = max(1, int(snapshot.get("formula_size") or 1))
        max_open = floor_n + 2 * formula
        if n < floor_n:
            return _answer(False, rc.QUOTA,
                           f"template: n={n} is below the floor {floor_n}")
        if n > max_open:
            return _answer(False, rc.N_ATOMS_OUT_OF_RANGE,
                           f"template: n={n} is above the offered size "
                           f"window ({floor_n}..{max_open})")
        with self._lock:
            self._prune()
            counts = {int(k): int(v)
                      for k, v in (snapshot.get("counts") or {}).items()}
            for size, held in self._queue_counts().items():
                counts[size] = counts.get(size, 0) + held
            for size, held in self._pending_counts().items():
                counts[size] = counts.get(size, 0) + held
            item = self._issued.get(template_hash)
            mine = item.get("fingerprint") if isinstance(item, dict) else None
        if not templates_mod.size_quota_open(n, counts, formula):
            return _answer(False, rc.QUOTA,
                           f"template: size n={n} is closed (quota "
                           f"{consensus.size_slots(n, formula)})")
        if mine is not None:
            hit = fingerprint.duplicate_of(
                mine, list(snapshot.get("known") or ()))
            if hit is not None:
                return _answer(False, rc.TEMPLATE_DUPLICATE,
                               f"template: n={n} draws a structure already "
                               f"known")
        return _answer(True, rc.OK, "")

    def _queue_counts(self) -> dict:
        """Size counts of results accepted but not yet in a block.

        A queued result holds its slot until its block is written; the chain
        does not show it yet, so without this the offer and the acceptance
        would hand out one quota slot twice.
        """
        out: dict[int, int] = {}
        for item in self.queue.items():
            n = int((item.get("template") or {}).get("n_atoms") or 0)
            if n > 0:
                out[n] = out.get(n, 0) + 1
        return out

    def _pending_counts(self) -> dict:
        """Size counts of results whose CP2K is running right now."""
        out: dict[int, int] = {}
        for item in self._pending.values():
            n = int(item.get("n") or 0)
            if n > 0:
                out[n] = out.get(n, 0) + 1
        return out

    def _queue_dim_counts(self) -> dict:
        """(n, dim) counts of results accepted but not yet in a block."""
        out: dict[tuple[int, int], int] = {}
        for item in self.queue.items():
            template = item.get("template") or {}
            n = int(template.get("n_atoms") or 0)
            dim = int(template.get("dim") or 0)
            if n > 0 and dim in (2, 3):
                pair = (n, dim)
                out[pair] = out.get(pair, 0) + 1
        return out

    def _pending_dim_counts(self) -> dict:
        """(n, dim) counts of results whose CP2K is running right now."""
        out: dict[tuple[int, int], int] = {}
        for item in self._pending.values():
            n = int(item.get("n") or 0)
            dim = int(item.get("dim") or 0)
            if n > 0 and dim in (2, 3):
                pair = (n, dim)
                out[pair] = out.get(pair, 0) + 1
        return out

    def task_cfg(self, n_atoms: int | None = None) -> dict:
        """Physics a worker needs to run the draw (NOT part of the hash).

        The template carries only the offer; element, potential, charge,
        multiplicity, the consensus grid profile and E_iso come from the chain.
        The master re-checks the block against its own config, so this is
        guidance for the worker, not a trust boundary. When n_atoms is given,
        `multiplicity` is the resolved consensus rule for that size, not the
        raw config value.
        """
        out = dict(self.cp2k_profile())
        # The v30 task cfg carries the unit conversions the output parser
        # needs; without them a converged run fails to parse ('hartree_to_ev').
        out["hartree_to_ev"] = consensus.HARTREE_TO_EV
        out["hartree_bohr_to_ev_ang"] = consensus.HARTREE_BOHR_TO_EV_ANG
        # `multiplicity` is NOT copied from cfg: config.json stores 0 (a
        # placeholder for "let the consensus rule decide"), and overwriting
        # the resolved value made the worker run another spin state than the
        # master verifies (audit 2026-12-19 round 4, F-1).
        for key in ("element", "potential", "charge", "composition",
                    "e_isolated_atom", "e_isolated_atom_by_element"):
            value = self.cfg.get(key)
            if value is not None:
                out[key] = value
        if n_atoms is not None:
            out["multiplicity"] = self._multiplicity(int(n_atoms))
        return out

    def _prune(self) -> None:
        """Drop offers that were not answered within the TTL."""
        cutoff = time.time() - self.TTL_SEC
        for key in [k for k, v in self._issued.items()
                    if float(v.get("at") or 0) < cutoff]:
            self._release(key)
        now = time.time()
        for key in [k for k, v in self._pending.items()
                    if now - float(v.get("at") or 0) > self.PENDING_TTL_SEC]:
            self._pending.pop(key, None)

    def _release(self, template_hash: str) -> None:
        """Free the slot held by an answered or expired template."""
        item = self._issued.pop(str(template_hash), None)
        if not item:
            return
        n = int(item["template"]["n_atoms"])
        left = int(self._reserved.get(n, 0)) - 1
        if left > 0:
            self._reserved[n] = left
        else:
            self._reserved.pop(n, None)

    def issue(self, worker_address: str, roll: int | None = None,
              worker_id: str | None = None, *, trusted: bool = False,
              ip: str | None = None, local: bool = False,
              only_element: str | None = None) -> dict:
        """Offer a template; only cheap checks hold the lock.

        The O(n^2) geometry draw and fingerprint run OUTSIDE `_lock` (audit
        2026-12-19 round 3, A-2): a large n must not make a concurrent
        `/submit-template-result` answer "busy". The final commit re-checks
        the fresh rules, size quota, duplicates and live-offer limits under
        the lock.
        """
        if not self._lock.acquire(timeout=self.LOCK_WAIT_SEC):
            return {"status": "busy",
                    "reason": "the master is verifying another result"}
        try:
            prep = self._issue_prepare(worker_address, roll, worker_id,
                                       trusted=trusted, ip=ip, local=local,
                                       only_element=only_element)
        finally:
            self._lock.release()
        if prep.get("result") is not None:
            return prep["result"]
        ctx = prep["ctx"]
        picked = None
        for size, dim in ctx["pairs"]:
            multip = self._multiplicity(size)
            for _ in range(8):
                nonce = secrets.randbits(64)
                template = job.make_template(
                    system=str(self.cfg.get("element") or ""),
                    composition=dict(ctx["snapshot"].get("composition")
                                     or self.cfg.get("composition") or {}),
                    dim=int(dim),
                    n_atoms=int(size), nonce=nonce, base_id=ctx["base"],
                    worker_address=ctx["address"],
                    geom_version=ctx["geom_version"],
                    profile=ctx["profile"])
                problems, mine = templates_mod.issue_check(
                    template, counts=ctx["counts"], floor_n=ctx["floor_n"],
                    reserved=ctx["reserved_view"], formula_size=ctx["formula"],
                    allowed_bases=ctx["allowed_bases"], known=ctx["known"],
                    charge=self.charge, multiplicity=multip)
                if not problems and mine is not None:
                    picked = (template, mine, int(size))
                    break
                if problems and not rc.has_code(problems, rc.TEMPLATE_DUPLICATE):
                    return {"status": "rejected",
                            "code": rc.codes_of(problems)[0],
                            "reason": str(problems[0]) if problems
                            else "template: the structure cannot be drawn"}
            if picked is not None:
                break
        if picked is None:
            return {"status": "rejected", "code": rc.TEMPLATE_DUPLICATE,
                    "reason": "no new structure of any open size was drawn"}
        if not self._lock.acquire(timeout=self.LOCK_WAIT_SEC):
            return {"status": "busy",
                    "reason": "the master is verifying another result"}
        try:
            return self._issue_commit(ctx, picked)
        finally:
            self._lock.release()

    def issue_for_request(self, worker_address: str,
                          worker_id: str | None = None, *,
                          trusted: bool = False,
                          ip: str | None = None,
                          local: bool = False,
                          only_element: str | None = None) -> dict:
        """Offer a template for an HTTP request (trusted flag + client IP)."""
        return self.issue(worker_address, None, worker_id,
                          trusted=trusted, ip=ip, local=local,
                          only_element=only_element)

    def _offer_eviction(self, address: str, owner: str, trusted: bool,
                        ip_key: str) -> tuple[set[str], dict[int, int]]:
        """(evict, reserved_view) for the live-offer limits; under the lock."""
        evict: set[str] = set()
        limits: list[tuple[str, str, int]] = []
        if trusted:
            limits.append(("owner", owner, self.MAX_OFFERS_PER_WORKER))
        else:
            limits.append(("owner", owner, self.NEW_MAX_OFFERS_PER_WORKER))
            limits.append(("address", address, self.NEW_MAX_OFFERS_PER_ADDRESS))
            if ip_key:
                limits.append(("ip", ip_key, self.NEW_MAX_OFFERS_PER_IP))
            limits.append(("new_total", "", self.NEW_MAX_OFFERS_TOTAL))

        def matching(field: str, value: str) -> list[tuple[float, str]]:
            """Live offers matching one scope, oldest first (for eviction)."""
            rows = []
            for key, item in self._issued.items():
                if not trusted and item.get("trusted"):
                    continue
                if field == "owner" and str(item.get("owner") or "") != value:
                    continue
                if field == "address" and \
                        str(item.get("address") or "") != value:
                    continue
                if field == "ip" and str(item.get("ip") or "") != value:
                    continue
                if field == "new_total" and item.get("trusted"):
                    continue
                rows.append((float(item.get("at") or 0.0), key))
            return sorted(rows)

        for field, value, limit in limits:
            rows = matching(field, value)
            if len(rows) >= int(limit):
                need = len(rows) - int(limit) + 1
                evict.update(key for _at, key in rows[:need])
        reserved_view = dict(self._reserved)
        for key in evict:
            item = self._issued.get(key) or {}
            n = int((item.get("template") or {}).get("n_atoms") or 0)
            left = int(reserved_view.get(n, 0)) - 1
            if left > 0:
                reserved_view[n] = left
            else:
                reserved_view.pop(n, None)
        return evict, reserved_view

    def _issue_prepare(self, worker_address: str, roll: int | None,
                       worker_id: str | None, *, trusted: bool,
                       ip: str | None, local: bool = False,
                       only_element: str | None = None) -> dict:
        """Cheap part of issue() under the lock; no geometry draw here."""
        address = str(worker_address or "")
        if not crypto.address_is_valid(address):
            return {"result": {"status": "rejected", "code": rc.TEMPLATE_PAYOUT,
                               "reason": "worker_address is not a payable address"}}
        self._prune()
        if local and self._local_result_pending():
            return {"result": {"status": "busy",
                               "reason": "the master is verifying the local "
                                         "result with CP2K - the next local "
                                         "task waits"}}
        if local and self._local_verify_hold():
            return {"result": {"status": "busy",
                               "reason": "the master is verifying the chain "
                                         "before the next local task"}}
        snapshot = self.rules() or {}
        if snapshot.get("syncing") and not local:
            return {"result": {"status": "busy",
                               "reason": "master is syncing with peers - "
                                         "no tasks are issued"}}
        if not snapshot.get("tail_verified", True) and not local:
            return {"result": {"status": "busy",
                               "reason": "master is verifying the last 30 "
                                         "blocks of the chain - no tasks are issued"}}
        # Optional worker element filter ("I work only on this element"):
        # a worker that asks for another system is answered busy, so its
        # client moves on to a master of that element instead of being sent
        # a template it cannot take. Old workers do not send the field.
        requested = str(only_element or "").strip()
        if requested:
            served = str(snapshot.get("element") or self.cfg.get("element")
                         or "").strip()
            if not served or served.lower() != requested.lower():
                return {"result": {
                    "status": "busy",
                    "reason": (f"master serves {served or 'another system'}, "
                               f"the worker asked only {requested}")}}
        trusted = bool(trusted)
        ip_key = str(ip or "").strip()
        owner = str(worker_id or address)
        evict, reserved_view = self._offer_eviction(address, owner, trusted,
                                                    ip_key)
        if len(self.queue):
            try:
                self.pump()
            except Exception as e:  # noqa: BLE001 - the offer still stands
                log.event(f"[Templates] the kept queue is not drained yet: "
                          f"{type(e).__name__}: {e}",
                          event="template.pump_failed", level="error")
        chain_counts = {int(k): int(v)
                        for k, v in (snapshot.get("counts") or {}).items()}
        for n, held in self._queue_counts().items():
            chain_counts[n] = chain_counts.get(n, 0) + held
        for n, held in self._pending_counts().items():
            chain_counts[n] = chain_counts.get(n, 0) + held
        counts = templates_mod.counts_with_reserved(chain_counts,
                                                    reserved_view)
        chain_dim_counts = {(int(k[0]), int(k[1])): int(v)
                            for k, v in (snapshot.get("dim_counts")
                                         or {}).items()}
        for key, held in self._queue_dim_counts().items():
            chain_dim_counts[key] = chain_dim_counts.get(key, 0) + held
        for key, held in self._pending_dim_counts().items():
            chain_dim_counts[key] = chain_dim_counts.get(key, 0) + held
        # Offers in flight hold their (n, dim) share until answered or
        # evicted; `_issued` is the source of truth (`_reserved` mirrors it).
        reserved_dim: dict[tuple[int, int], int] = {}
        for key, item in self._issued.items():
            if key in evict:
                continue
            tpl = item.get("template") or {}
            n_atoms = int(tpl.get("n_atoms") or 0)
            dim = int(tpl.get("dim") or 0)
            if n_atoms > 0 and dim in (2, 3):
                pair = (n_atoms, dim)
                reserved_dim[pair] = reserved_dim.get(pair, 0) + 1
        dim_counts = templates_mod.dim_counts_with_reserved(
            chain_dim_counts, reserved_dim)
        formula = int(snapshot.get("formula_size") or 1)
        sizes = templates_mod.open_sizes(
            int(snapshot.get("floor_n") or 2), counts, formula)
        if not sizes:
            return {"result": {"status": "rejected", "code": rc.QUOTA,
                               "reason": "every open size is at its quota"}}
        if snapshot.get("min_size_only"):
            # Operator switch: always the floor of the window, no roll.
            picked = int(sizes[0])
        else:
            picked = templates_mod.pick_size(
                sizes, secrets.randbelow(100) if roll is None else int(roll))
        if picked is None:
            return {"result": {"status": "rejected", "code": rc.QUOTA,
                               "reason": "every open size is at its quota"}}
        # Master policy: the 2D/3D split is applied inside the size quota.
        # The preferred dim follows the node policy (`choose_dim`); if its
        # share is full the other dim of the same size is offered, and a
        # size with both dims closed is skipped for the next open one.
        order = [int(picked)] + [int(s) for s in sizes
                                 if int(s) != int(picked)]
        pairs: list[tuple[int, int]] = []
        for size in order:
            allowed = self._template_dims(int(size), snapshot)
            for dim in templates_mod.open_dims(int(size), allowed,
                                               dim_counts, formula):
                pairs.append((int(size), int(dim)))
        if not pairs:
            return {"result": {"status": "rejected", "code": rc.QUOTA,
                               "reason": "every open size is at its quota"}}
        base = str(snapshot.get("head_id") or "")
        if not base:
            return {"result": {"status": "rejected", "code": rc.TEMPLATE_BASE,
                               "reason": "the chain has no head to order the "
                                         "work against"}}
        profile = self.cp2k_profile()
        bad_profile = consensus.profile_valid(profile)
        if bad_profile:
            return {"result": {"status": "rejected",
                               "code": rc.TEMPLATE_SHAPE,
                               "reason": "cp2k profile is not valid: "
                                         + "; ".join(bad_profile[:3])}}
        known = list(snapshot.get("known") or ())
        known.extend(item["fingerprint"] for key, item in self._issued.items()
                     if key not in evict)
        known.extend(item["fingerprint"] for item in self._pending.values()
                     if item.get("fingerprint"))
        return {"ctx": {
            "snapshot": dict(snapshot),
            "address": address, "owner": owner, "ip_key": ip_key,
            "trusted": trusted, "evict": evict,
            "reserved_view": reserved_view,
            "counts": snapshot.get("counts") or {},
            "floor_n": int(snapshot.get("floor_n") or 2),
            "formula": formula,
            "allowed_bases": set(snapshot.get("allowed_bases") or ()),
            "known": known, "pairs": pairs, "base": base, "profile": profile,
            "geom_version": self.geometry_version(),
            "local": bool(local),
        }}

    def _local_result_pending(self) -> bool:
        """Is this computer's own result waiting for its CP2K verdict?"""
        return any(isinstance(item, dict) and item.get("local")
                   and item.get("verdict") is None
                   for item in self.queue.items())

    def _local_verify_hold(self) -> bool:
        """Should a local offer wait for the chain verification? (under lock)

        Active after a local block was written until the verifier has finished
        at least one attempt since then, or until LOCAL_VERIFY_HOLD_SEC.
        """
        if self._verify_hold_until <= 0.0:
            return False
        try:
            done = int((self._verify_done or (lambda: 0))())
        except Exception:  # noqa: BLE001 - a broken probe must not hold work
            done = self._verify_hold_mark
        if done > self._verify_hold_mark:
            self._verify_hold_until = 0.0
            return False
        if time.time() >= self._verify_hold_until:
            self._verify_hold_until = 0.0
            return False
        return True

    def _start_local_verify_hold(self, template_hash: str) -> None:
        """Wake the chain verifier and hold the next local offer for it."""
        try:
            pending = bool(self._wake_verify())
        except Exception as e:  # noqa: BLE001 - a probe failure never holds work
            log.event(f"[Templates] ! chain verifier wake failed: "
                      f"{type(e).__name__}: {e}",
                      event="template.verify_wake_failed", level="warn")
            pending = False
        if not pending:
            return
        try:
            self._verify_hold_mark = int(self._verify_done())
        except Exception:  # noqa: BLE001
            self._verify_hold_mark = 0
        self._verify_hold_until = time.time() + self.LOCAL_VERIFY_HOLD_SEC
        log.event(f"[Templates] local block {template_hash[:12]}...: "
                  f"verifying the chain first, the local worker waits",
                  event="template.local_verify_hold", level="info",
                  template_hash=template_hash)

    def _issue_commit(self, ctx: dict, picked: tuple) -> dict:
        """Finalize an offer under the lock after the outside draw."""
        self._prune()
        snapshot = self.rules() or {}
        if snapshot.get("syncing") and not ctx.get("local"):
            return {"status": "busy",
                    "reason": "master is syncing with peers - no tasks are issued"}
        if not snapshot.get("tail_verified", True) and not ctx.get("local"):
            return {"status": "busy",
                    "reason": "master is verifying the last 30 blocks of the "
                              "chain - no tasks are issued"}
        address, owner = ctx["address"], ctx["owner"]
        trusted, ip_key = ctx["trusted"], ctx["ip_key"]
        evict, reserved_view = self._offer_eviction(address, owner, trusted,
                                                    ip_key)
        known = list(snapshot.get("known") or ())
        known.extend(item["fingerprint"] for key, item in self._issued.items()
                     if key not in evict)
        known.extend(item["fingerprint"] for item in self._pending.values()
                     if item.get("fingerprint"))
        template, mine, size = picked
        problems = templates_mod.issue_cheap_problems(
            template, counts=snapshot.get("counts") or {},
            floor_n=int(snapshot.get("floor_n") or 2),
            reserved=reserved_view,
            formula_size=int(snapshot.get("formula_size") or 1),
            allowed_bases=set(snapshot.get("allowed_bases") or ()),
            mine=mine, known=known, charge=self.charge,
            multiplicity=self._multiplicity(int(size)))
        if problems:
            return {"status": "rejected", "code": rc.codes_of(problems)[0],
                    "reason": str(problems[0])}
        for key in evict:
            self._release(key)
        self._issued[str(template["template_hash"])] = {
            "template": template, "fingerprint": mine,
            "owner": owner, "address": address, "ip": ip_key,
            "trusted": trusted, "at": time.time()}
        self._reserved[int(size)] = int(self._reserved.get(int(size), 0)) + 1
        return {"status": "ok", "template": template,
                "cfg": self.task_cfg(int(size))}

    def _template_dims(self, n_atoms: int, snapshot: dict) -> list[int]:
        """Subspaces the node policy allows for this size, preferred first.

        Explicit "3d" allows only 3D; a rules provider with a fixed `dim`
        (tests, callers pinning a subspace) allows only that dim; "auto" and
        "2d" add the other subspace when the policy's own feasibility check
        (cell fit and chemistry, the same one `choose_dim` uses) permits it.
        The share is the master-side split of the size quota, not consensus.
        """
        policy = snapshot.get("dim_policy")
        if not policy:
            dim = int(snapshot.get("dim") or 3)
            return [dim] if dim in (2, 3) else [3]
        if str(policy) == "3d":
            return [3]
        preferred = self._template_dim(int(n_atoms), snapshot)
        out = [preferred]
        if preferred == 2:
            out.append(3)
        else:
            alt = templates_mod.choose_dim(
                policy="2d", block_seq=int(snapshot.get("block_seq") or 0),
                n_atoms=int(n_atoms),
                atom_diameter=snapshot.get("atom_diameter"),
                formula_size=int(snapshot.get("formula_size") or 1),
                composition=snapshot.get("composition"),
                geom_version=self.geometry_version())
            if alt == 2:
                out.append(2)
        return out

    def _template_dim(self, n_atoms: int, snapshot: dict) -> int:
        """Which subspace this offer draws from.

        A rules provider that names `dim_policy` (the wired master) delegates
        to `templates.choose_dim`; one that names `dim` (tests and callers
        pinning a subspace) keeps it. Either way `dim` is inside the template
        and its hash, so the worker and the peers see the same geometry.
        """
        policy = snapshot.get("dim_policy")
        if not policy:
            return int(snapshot.get("dim") or 3)
        return templates_mod.choose_dim(
            policy=str(policy), block_seq=int(snapshot.get("block_seq") or 0),
            n_atoms=int(n_atoms),
            atom_diameter=snapshot.get("atom_diameter"),
            formula_size=int(snapshot.get("formula_size") or 1),
            composition=snapshot.get("composition"),
            geom_version=self.geometry_version())

    def accept(self, body, worker_id: str, *, local: bool = False) -> dict:
        """Accept one result and record its outcome for the paper metrics.

        The real work is `_accept_impl`; this wrapper only times the call and
        appends one "submit" line (status, code, size). It never changes the
        answer and a metrics failure never fails the request.
        `local` marks the request of this computer's own worker (loopback):
        such a result is prioritized in the queue, but it is verified with
        CP2K by this master exactly like a remote result - there is no trusted
        local verdict.
        """
        started = time.perf_counter()
        out = self._accept_impl(body, worker_id, local=local)
        template = body.get("template") if isinstance(body, dict) else None
        tpl = template if isinstance(template, dict) else {}
        tpl_hash = tpl.get("template_hash")
        # Metrics accept only validated values from an untrusted body: a huge
        # string in `template_hash` or a huge `n_atoms` must never reach the
        # on-disk metrics file, even for a rejected request (audit 2026-12-21,
        # A-1).
        if not (isinstance(tpl_hash, str) and len(tpl_hash) == 64
                and all(c in "0123456789abcdef" for c in tpl_hash)):
            tpl_hash = None
        raw_n = tpl.get("n_atoms")
        n_atoms = (raw_n if type(raw_n) is int
                   and 0 <= raw_n <= consensus.MAX_TASK_ATOMS else None)
        metrics.record(str(self.cfg.get("output_dir") or ""), "submit",
                       status=str((out or {}).get("status") or ""),
                       code=(out or {}).get("code"),
                       n_atoms=n_atoms,
                       template_hash=tpl_hash,
                       elapsed_sec=round(time.perf_counter() - started, 3))
        return out

    def _accept_impl(self, body, worker_id: str, *,
                     local: bool = False) -> dict:
        """Accept one result: cheap checks, geometry/CP2K outside the lock.

        Shape, base window and the offered-size window are checked under the
        lock; the O(n^2) geometry draw/fingerprint and the CP2K run happen
        OUTSIDE it, so a request with a large in-window n cannot make
        `/get-template` answer "busy" (audit 2026-12-18, B-4). Before the
        pending slot is taken the fresh rules, duplicate set and quota are
        checked again under the lock.
        """
        if local:
            # The own worker does not wait for a short remote hold: priority.
            self._lock.acquire()
        elif not self._lock.acquire(timeout=self.LOCK_WAIT_SEC):
            return {"status": "busy",
                    "reason": "the master is finishing another result"}
        try:
            try:
                out, prep = self._accept_begin(body, worker_id)
            finally:
                self._lock.release()
        except (OverflowError, TypeError, ValueError, KeyError,
                RuntimeError) as e:
            log.event(f"[Templates] ! the result was rejected by a cheap check: "
                      f"{type(e).__name__}: {e}",
                      event="template.accept_internal", level="error")
            return {"status": "rejected",
                    "problems": [rc.problem(
                        rc.TEMPLATE_SHAPE,
                        f"result: {type(e).__name__}: {e}")],
                    "code": rc.TEMPLATE_SHAPE}
        if out is not None:
            return out
        key = prep["key"]
        template = prep["template"]
        result = prep["result"]
        try:
            try:
                multiplicity = self._multiplicity(int(template["n_atoms"]))
                geom_problems, mine = templates_mod.result_geometry_problems(
                    template, result["geometry"], result["species"],
                    charge=self.charge, multiplicity=multiplicity)
            except (OverflowError, TypeError, ValueError, KeyError,
                    RuntimeError) as e:
                with self._lock:
                    self._preparing.discard(key)
                return {"status": "rejected",
                        "problems": [rc.problem(
                            rc.BLOCK_GEOMETRY,
                            f"result: geometry cannot be checked: "
                            f"{type(e).__name__}: {e}")],
                        "code": rc.BLOCK_GEOMETRY}
            if geom_problems:
                with self._lock:
                    self._preparing.discard(key)
                return {"status": "rejected", "problems": geom_problems,
                        "code": rc.codes_of(geom_problems)[0]}
            with self._lock:
                self._preparing.discard(key)
                if key in self._pending:
                    return {"status": "busy",
                            "reason": "this template is being verified"}
                snapshot = self.rules() or {}
                floor_n = int(snapshot.get("floor_n") or 2)
                formula = int(snapshot.get("formula_size") or 1)
                allowed = set(snapshot.get("allowed_bases") or ())
                cheap = templates_mod.result_cheap_problems(
                    result, floor_n=floor_n, formula_size=formula,
                    allowed_bases=allowed)
                if cheap:
                    return {"status": "rejected", "problems": cheap,
                            "code": rc.codes_of(cheap)[0]}
                counts = {int(k): int(v)
                          for k, v in (snapshot.get("counts") or {}).items()}
                for n, held in self._queue_counts().items():
                    counts[n] = counts.get(n, 0) + held
                for n, held in self._pending_counts().items():
                    counts[n] = counts.get(n, 0) + held
                known = list(snapshot.get("known") or ())
                known.extend(self.queue.fingerprints())
                known.extend(item["fingerprint"]
                             for item in self._pending.values()
                             if item.get("fingerprint"))
                problems = templates_mod.result_context_problems(
                    result, mine, counts=counts, floor_n=floor_n,
                    formula_size=formula, known=known, charge=self.charge,
                    multiplicity=multiplicity)
                if problems:
                    if rc.has_code(problems, rc.TEMPLATE_DUPLICATE):
                        return {"status": "duplicate",
                                "code": rc.TEMPLATE_DUPLICATE,
                                "template_hash": key}
                    return {"status": "rejected", "problems": problems,
                            "code": rc.codes_of(problems)[0]}
                if self.lazy_accept:
                    # Light acceptance: structural, floor/quota and novelty
                    # checks are done; the CP2K verdict is produced lazily in
                    # the background, so a busy slot/RAM never refuses a
                    # result. The pending cap and the acceptance quota are
                    # checked under the lock before the item enters the queue.
                    # Local results take the same path: no trusted verdict.
                    return self._accept_lazy(template, result, mine, key,
                                             worker_id, local=bool(local))
                self._pending[key] = {
                    "n": int(template["n_atoms"]),
                    "dim": int(template["dim"]), "fingerprint": mine,
                    "at": time.time()}
                plan = {"template": template, "result": result,
                        "fingerprint": mine, "template_hash": key,
                        "local": bool(local),
                        "verify": lambda: self.verifier(result)}
            # Every result, including this computer's own worker, is checked
            # by the master's CP2K verifier: there is no trusted-local path.
            verdict = plan["verify"]()
            return self._accept_commit(plan, verdict)
        finally:
            with self._lock:
                self._preparing.discard(key)

    def _remember_outcome(self, key: str, status: str, **fields) -> None:
        """Keep the final state of one accepted result by template_hash."""
        key = str(key or "")
        if not key:
            return
        with self._lock:
            rec = {"status": str(status), "template_hash": key, "at": time.time()}
            for k, v in fields.items():
                if v is not None:
                    rec[k] = v
            self._outcomes[key] = rec
            if len(self._outcomes) > self.RESULT_OUTCOME_MAX:
                cutoff = time.time() - self.RESULT_OUTCOME_TTL_SEC
                for k in [k for k, v in self._outcomes.items()
                          if float(v.get("at") or 0) < cutoff]:
                    self._outcomes.pop(k, None)
                while len(self._outcomes) > self.RESULT_OUTCOME_MAX:
                    oldest = min(self._outcomes,
                                 key=lambda k: float(self._outcomes[k].get("at") or 0))
                    self._outcomes.pop(oldest, None)

    def _queued_item(self, key: str) -> dict | None:
        for item in self.queue.items():
            if not isinstance(item, dict):
                continue
            tpl = item.get("template") or {}
            if str(tpl.get("template_hash") or "") == str(key):
                return item
        return None

    def _prior_result_answer(self, key: str) -> dict | None:
        """Already queued / finally rejected result of this template_hash."""
        item = self._queued_item(key)
        if item is not None:
            return {"status": "queued", "template_hash": key,
                    "pending_verify": item.get("verdict") is None}
        rec = self._outcomes.get(str(key))
        if rec and rec.get("status") in ("rejected", "dropped"):
            out = {k: v for k, v in rec.items() if k != "at"}
            out["final"] = True
            return out
        return None

    def result_status(self, template_hash: str) -> dict:
        """Where is a submitted result? queued / verifying / written / dropped."""
        key = str(template_hash or "").strip().lower()
        if not key or len(key) > 128:
            return {"status": "unknown", "template_hash": key}
        with self._lock:
            rec = self._outcomes.get(key)
            if rec:
                return {k: v for k, v in rec.items() if k != "at"}
            item = self._queued_item(key)
            if item is not None:
                verdict = item.get("verdict")
                return {"status": "queued", "template_hash": key,
                        "pending_verify": verdict is None}
            if key in self._pending or key in self._preparing:
                return {"status": "verifying", "template_hash": key}
        return {"status": "unknown", "template_hash": key}

    def _lazy_pending_count(self) -> int:
        """Queued results that still wait for a lazy CP2K verdict."""
        return sum(1 for item in self.queue.items()
                   if isinstance(item, dict) and item.get("verdict") is None)

    def _accept_lazy(self, template: dict, result: dict, mine: dict,
                     key: str, worker_id: str, *, local: bool = False) -> dict:
        """Queue one structurally valid result (called under the lock).

        The pending cap is checked before the quota so a busy verifier never
        burns a worker's hourly token. The quota is charged once here; a
        duplicate detected at insertion returns the token. The CP2K verdict
        runs later in `lazy_verifier` without charging again.
        """
        if self._lazy_pending_count() >= self.LAZY_PENDING_MAX:
            return {"status": "busy",
                    "reason": "too many results are waiting for verification"}
        charged_at = time.time()
        if self.accept_quota is not None and not self.accept_quota(
                str(worker_id)):
            reason = ("acceptance quota exhausted"
                      if self.accept_quota_reason is None
                      else str(self.accept_quota_reason() or "quota"))
            return {"status": "rejected",
                    "problems": [rc.problem(rc.QUOTA, reason)],
                    "code": rc.QUOTA}
        if not self.queue.add(template, result, mine, None, local=bool(local)):
            if self.accept_quota_refund is not None:
                try:
                    self.accept_quota_refund(str(worker_id), charged_at,
                                             time.time())
                except Exception as e:  # noqa: BLE001 - keep the refusal
                    log.event(f"[Templates] ! quota refund failed: "
                              f"{type(e).__name__}: {e}",
                              event="template.quota_refund_failed",
                              level="warn")
            self._release(key)
            item = self._queued_item(key)
            if item is not None:
                return {"status": "queued", "template_hash": key,
                        "pending_verify": item.get("verdict") is None}
            return {"status": "duplicate",
                    "code": rc.TEMPLATE_DUPLICATE,
                    "template_hash": key}
        self._release(key)
        self._verify_wake.set()
        return {"status": "queued", "template_hash": key,
                "pending_verify": True}

    def _accept_begin(self, body, worker_id: str):
        """Phase 1 (under the lock): shape, cheap gates, preparing marker.

        Returns (answer, None) when the result is refused at once, else
        (None, preparation). The geometry draw and CP2K are NOT run here.
        """
        if not isinstance(body, dict):
            return ({"status": "rejected",
                     "reason": "the body is not an object",
                     "code": rc.TEMPLATE_SHAPE}, None)
        template = body.get("template")
        if not isinstance(template, dict):
            return ({"status": "rejected",
                     "reason": "the result carries no template",
                     "code": rc.TEMPLATE_SHAPE}, None)
        result = {"template": template, "geometry": body.get("geometry"),
                  "species": body.get("species"),
                  "state_sha256": body.get("state_sha256"),
                  "worker_id": str(worker_id),
                  "energy_ev": body.get("energy_ev"),
                  "energy_hartree": body.get("energy_hartree"),
                  "forces_ev_ang": body.get("forces_ev_ang"),
                  "gap": body.get("gap"),
                  "mag": body.get("mag"),
                  "props": body.get("props"),
                  "scf": body.get("scf"),
                  "scf_steps": body.get("scf_steps"),
                  # The first computed block still carries the per-element map
                  # (v30 rule kept): the verifier must see it.
                  "e_isolated_atom": body.get("e_isolated_atom")}
        shape = templates_mod.result_shape_problems(result)
        if shape:
            return ({"status": "rejected", "problems": shape,
                     "code": rc.codes_of(shape)[0]}, None)
        key = str(template.get("template_hash") or "")
        prior = self._prior_result_answer(key)
        if prior is not None:
            return (prior, None)
        if key in self._pending or key in self._preparing:
            # The same result is being verified right now: keep this copy,
            # do not pay for a second CP2K run.
            return ({"status": "busy",
                     "reason": "this template is being verified"}, None)
        self._preparing.add(key)
        snapshot = self.rules() or {}
        cheap = templates_mod.result_cheap_problems(
            result, floor_n=int(snapshot.get("floor_n") or 2),
            formula_size=int(snapshot.get("formula_size") or 1),
            allowed_bases=set(snapshot.get("allowed_bases") or ()))
        if cheap:
            self._preparing.discard(key)
            return ({"status": "rejected", "problems": cheap,
                     "code": rc.codes_of(cheap)[0]}, None)
        return None, {"key": key, "template": template, "result": result}

    def _accept_commit(self, plan: dict, verdict) -> dict:
        """Phase 3 (under the lock): queue the verified result and assemble.

        The acquire blocks: the CP2K run is already paid, so the result must
        reach the queue. After phase 2 the lock holders are short (rules,
        queue, assembly), and the verify slot - not the lock - bounds the
        concurrency of the expensive work.
        """
        key = str(plan["template_hash"])
        with self._lock:
            self._pending.pop(key, None)
            verdict = verdict or {}
            if verdict.get("busy"):
                return {"status": "busy",
                        "reason": str(verdict.get("reason")
                                      or "master is busy")}
            if not verdict.get("valid"):
                # A proven refusal ends this offer: free its size slot.
                self._release(key)
                reason = str(verdict.get("reason") or "verification failed")
                code = verdict.get("code") or rc.INVALID_PAYLOAD
                return {"status": "rejected",
                        "problems": [rc.problem(code, reason)], "code": code}
            if not self.queue.add(plan["template"], plan["result"],
                                  plan["fingerprint"], verdict,
                                  local=bool(plan.get("local"))):
                self._release(key)
                return {"status": "duplicate", "code": rc.TEMPLATE_DUPLICATE,
                        "template_hash": key}
            self._release(key)
            out: dict = {"status": "queued", "template_hash": key}
            try:
                out["assembly"] = self.pump()
            except Exception as e:  # noqa: BLE001 - the result is already queued
                log.event(f"[Templates] the queued result is not assembled yet: "
                          f"{type(e).__name__}: {e}",
                          event="template.assembly_failed", level="error")
                out["assembly_error"] = str(e)
            if plan.get("local") and any(
                    isinstance(a, dict) and a.get("template_hash") == key
                    and a.get("status") == "written"
                    for a in (out.get("assembly") or ())):
                self._start_local_verify_hold(key)
            return out

    def pump(self) -> list:
        """Assemble what the queue holds, against the fresh chain."""

        def _snapshot() -> dict:
            return self.rules() or {}

        first = _snapshot()
        out = templates_mod.assemble_ready(
            self.queue,
            counts_fn=lambda: (self.rules() or {}).get("counts") or {},
            floor_n=int(first.get("floor_n") or 2),
            floor_fn=lambda: int((self.rules() or {}).get("floor_n") or 2),
            formula_size=int(first.get("formula_size") or 1),
            allowed_bases_fn=lambda: set(
                (self.rules() or {}).get("allowed_bases") or ()),
            known_fn=lambda: list((self.rules() or {}).get("known") or ()),
            charge=self.charge,
            multiplicity_fn=self._multiplicity,
            assemble=self.assemble)
        for row in out or []:
            if not isinstance(row, dict):
                continue
            key = str(row.get("template_hash") or "")
            st = str(row.get("status") or "")
            if st == "written":
                self._remember_outcome(key, "written", block=row.get("block"),
                                       final=True)
            elif st == "dropped":
                probs = row.get("problems") or []
                try:
                    code = int(rc.codes_of(probs)[0]) if probs else rc.INVALID_PAYLOAD
                except Exception:  # noqa: BLE001
                    code = rc.INVALID_PAYLOAD
                reason = str(probs[0]) if probs else "result was dropped"
                self._remember_outcome(key, "dropped", code=code,
                                       reason=reason, final=True)
        return out


def queue_path(cfg: dict) -> str:
    """Where the accepted results live: beside the chain, one file per system."""
    return os.path.join(str(cfg.get("output_dir") or "."), "templates",
                        "queue.json")


def make_queue(cfg: dict) -> "templates_mod.ResultQueue":
    """The persistent queue of this master (created lazily on the first write)."""
    return templates_mod.ResultQueue(queue_path(cfg))


def template_task(template: dict) -> dict:
    """The task-shaped view a template result is verified against."""
    return {"struct_id": f"t{str(template.get('template_hash'))[:12]}",
            "n_atoms": int(template["n_atoms"]),
            "dim": int(template["dim"]),
            "composition": dict(template.get("composition") or {})}
