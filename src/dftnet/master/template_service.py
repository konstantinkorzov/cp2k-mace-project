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

from ..core import log
from ..core import reasons as rc
from ..protocol import consensus, crypto
from ..protocol import template as job
from ..protocol.tx import SHA_RE
from . import templates as templates_mod


class TemplateService:
    """One master's v30.1 path: accept a result, queue it, assemble blocks.

    rules() -> {"counts", "floor_n", "formula_size", "allowed_bases", "known"}
    is read fresh on every call: a snapshot taken at start-up would issue work
    for a size that is already closed. verifier(result) -> verdict is the
    master's own CP2K check; assemble(item) writes the block and returns its
    path (or None).
    """

    # Longer than the worker's deadline (DEADLINE_SEC = 2700): a run that is
    # allowed to finish must not outlive the reservation it is accepted
    # against. The slot frees at expiry, not before.
    TTL_SEC = 3600
    # A verification runs minutes inside the lock: an offer or a second submit
    # waits this long, then gets "busy" instead of hanging for the whole run.
    LOCK_WAIT_SEC = 0.5

    def __init__(self, *, cfg: dict, queue: "templates_mod.ResultQueue",
                 rules, verifier, assemble, charge: int = 0,
                 multiplicity_fn=None) -> None:
        """Wire the service: one queue, one rule view, one verifier, one writer."""
        self.cfg = cfg
        self.queue = queue
        self.rules = rules
        self.verifier = verifier
        self.assemble = assemble
        self.charge = int(charge)
        self.multiplicity_fn = multiplicity_fn
        # Reservations: a template costs nothing, so the offer must hold its
        # slot until the result arrives or the offer expires.
        self._issued: dict[str, dict] = {}
        self._reserved: dict[int, int] = {}
        # One lock for the offers, the reservations and the queue: the routes
        # run issue/accept in a thread pool (the master's CP2K must not block
        # the event loop), so two requests can now arrive at the same time.
        self._lock = threading.RLock()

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

    def task_cfg(self) -> dict:
        """Physics a worker needs to run the draw (NOT part of the hash).

        The template carries only the offer; element, potential, charge,
        multiplicity, the consensus grid profile and E_iso come from the chain.
        The master re-checks the block against its own config, so this is
        guidance for the worker, not a trust boundary.
        """
        out = dict(consensus.CP2K_PROFILE)
        # The v30 task cfg carries the unit conversions the output parser
        # needs; without them a converged run fails to parse ('hartree_to_ev').
        out["hartree_to_ev"] = consensus.HARTREE_TO_EV
        out["hartree_bohr_to_ev_ang"] = consensus.HARTREE_BOHR_TO_EV_ANG
        for key in ("element", "potential", "charge", "multiplicity",
                    "composition", "e_isolated_atom",
                    "e_isolated_atom_by_element"):
            value = self.cfg.get(key)
            if value is not None:
                out[key] = value
        return out

    def _prune(self) -> None:
        """Drop offers that were not answered within the TTL."""
        cutoff = time.time() - self.TTL_SEC
        for key in [k for k, v in self._issued.items()
                    if float(v.get("at") or 0) < cutoff]:
            self._release(key)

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

    def issue(self, worker_address: str, roll: int | None = None) -> dict:
        """Offer a template; busy when a CP2K run holds the service."""
        if not self._lock.acquire(timeout=self.LOCK_WAIT_SEC):
            return {"status": "busy",
                    "reason": "the master is verifying another result"}
        try:
            return self._issue(worker_address, roll)
        finally:
            self._lock.release()

    def _issue(self, worker_address: str, roll: int | None = None) -> dict:
        """Offer a template for a worker address (50/25/25 over open sizes).

        The geometry is checked (draw + novelty against the chain, the queue
        and other live offers) BEFORE the slot is reserved: a master hands out
        only work that can still become a block. The payout is the address the
        worker named (validated here) and is inside the template hash.
        """
        address = str(worker_address or "")
        if not crypto.address_is_valid(address):
            return {"status": "rejected", "code": rc.TEMPLATE_PAYOUT,
                    "reason": "worker_address is not a payable address"}
        self._prune()
        # A result kept from an earlier cycle (restart, a failed assembly) is
        # written before new work is handed out: verified work must not wait
        # for another submission to become a block.
        if len(self.queue):
            try:
                self.pump()
            except Exception as e:  # noqa: BLE001 - the offer still stands
                log.event(f"[Templates] the kept queue is not drained yet: "
                          f"{type(e).__name__}: {e}",
                          event="template.pump_failed", level="error")
        snapshot = self.rules() or {}
        chain_counts = {int(k): int(v)
                        for k, v in (snapshot.get("counts") or {}).items()}
        for n, held in self._queue_counts().items():
            chain_counts[n] = chain_counts.get(n, 0) + held
        counts = templates_mod.counts_with_reserved(chain_counts,
                                                    self._reserved)
        formula = int(snapshot.get("formula_size") or 1)
        sizes = templates_mod.open_sizes(
            int(snapshot.get("floor_n") or 2), counts, formula)
        if not sizes:
            return {"status": "rejected", "code": rc.QUOTA,
                    "reason": "every open size is at its quota"}
        size = templates_mod.pick_size(
            sizes, secrets.randbelow(100) if roll is None else int(roll))
        if size is None:            # sizes is not empty; the type stays honest
            return {"status": "rejected", "code": rc.QUOTA,
                    "reason": "every open size is at its quota"}
        known = list(snapshot.get("known") or ())
        known.extend(item["fingerprint"] for item in self._issued.values())
        base = str(snapshot.get("head_id") or "")
        if not base:
            return {"status": "rejected", "code": rc.TEMPLATE_BASE,
                    "reason": "the chain has no head to order the work against"}
        multip = self._multiplicity(size)
        for _ in range(8):
            nonce = secrets.randbits(64)
            template = job.make_template(
                system=str(self.cfg.get("element") or ""),
                composition=dict(snapshot.get("composition")
                                 or self.cfg.get("composition") or {}),
                dim=int(snapshot.get("dim") or 3), n_atoms=int(size),
                nonce=nonce, base_id=base, worker_address=address)
            problems = templates_mod.issue_problems(
                template, counts=snapshot.get("counts") or {},
                floor_n=int(snapshot.get("floor_n") or 2),
                reserved=self._reserved, formula_size=formula,
                allowed_bases=set(snapshot.get("allowed_bases") or ()),
                known=known, charge=self.charge, multiplicity=multip)
            if problems:
                if rc.has_code(problems, rc.TEMPLATE_DUPLICATE):
                    continue
                return {"status": "rejected",
                        "code": rc.codes_of(problems)[0],
                        "reason": str(problems[0])}
            mine = templates_mod.template_fingerprint(
                template, self.charge, multip)
            self._issued[str(template["template_hash"])] = {
                "template": template, "fingerprint": mine,
                "at": time.time()}
            self._reserved[size] = int(self._reserved.get(size, 0)) + 1
            return {"status": "ok", "template": template,
                    "cfg": self.task_cfg()}
        return {"status": "rejected", "code": rc.TEMPLATE_DUPLICATE,
                "reason": "no new structure of this size was drawn"}

    def accept(self, body, worker_id: str) -> dict:
        """Accept one result; busy when a CP2K run holds the service."""
        if not self._lock.acquire(timeout=self.LOCK_WAIT_SEC):
            return {"status": "busy",
                    "reason": "the master is verifying another result"}
        try:
            return self._accept(body, worker_id)
        finally:
            self._lock.release()

    def _accept(self, body, worker_id: str) -> dict:
        """One submitted template result: shape, rules, CP2K, the queue.

        Returns {"status": "queued"|"rejected"|"duplicate", ...}; the body never
        names the worker or the payout - both come from the session and the
        template hash.
        """
        if not isinstance(body, dict):
            return {"status": "rejected",
                    "reason": "the body is not an object",
                    "code": rc.TEMPLATE_SHAPE}
        template = body.get("template")
        if not isinstance(template, dict):
            return {"status": "rejected",
                    "reason": "the result carries no template",
                    "code": rc.TEMPLATE_SHAPE}
        geometry = body.get("geometry")
        species = body.get("species")
        state = body.get("state_sha256")
        if not isinstance(state, str) or not SHA_RE.match(state):
            return {"status": "rejected",
                    "reason": "state_sha256 is not 64 hex",
                    "code": rc.TEMPLATE_SHAPE}
        if not isinstance(geometry, list) or not isinstance(species, list):
            return {"status": "rejected",
                    "reason": "geometry and species must be lists",
                    "code": rc.TEMPLATE_SHAPE}
        snapshot = self.rules() or {}
        counts = {int(k): int(v)
                  for k, v in (snapshot.get("counts") or {}).items()}
        for n, held in self._queue_counts().items():
            counts[n] = counts.get(n, 0) + held
        result = {"template": template, "geometry": geometry, "species": species,
                  "state_sha256": state, "worker_id": str(worker_id),
                  "energy_ev": body.get("energy_ev"),
                  "forces_ev_ang": body.get("forces_ev_ang"),
                  # The first computed block still carries the per-element map
                  # (v30 rule kept): the verifier must see it.
                  "e_isolated_atom": body.get("e_isolated_atom")}
        out = templates_mod.accept_result(
            result, counts=counts,
            floor_n=int(snapshot.get("floor_n") or 2),
            formula_size=int(snapshot.get("formula_size") or 1),
            allowed_bases=set(snapshot.get("allowed_bases") or ()),
            known=snapshot.get("known") or (),
            charge=self.charge,
            multiplicity=self._multiplicity(int(template.get("n_atoms") or 0)),
            verify=lambda one: self.verifier(one),
            queue=self.queue)
        if out.get("status") == "queued":
            self._release(str(template.get("template_hash") or ""))
            try:
                out["assembly"] = self.pump()
            except Exception as e:  # noqa: BLE001 - the result is already queued
                log.event(f"[Templates] the queued result is not assembled yet: "
                          f"{type(e).__name__}: {e}",
                          event="template.assembly_failed", level="error")
                out["assembly_error"] = str(e)
        return out

    def pump(self) -> list:
        """Assemble what the queue holds, against the fresh chain."""

        def _snapshot() -> dict:
            return self.rules() or {}

        first = _snapshot()
        return templates_mod.assemble_ready(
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
