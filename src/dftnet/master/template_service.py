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

from ..core import log
from ..core import reasons as rc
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

    def _multiplicity(self, n_atoms: int) -> int:
        """The consensus multiplicity of this size (the caller's rule)."""
        if self.multiplicity_fn is None:
            return 1
        return int(self.multiplicity_fn(int(n_atoms)))

    def accept(self, body, worker_id: str) -> dict:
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
        result = {"template": template, "geometry": geometry, "species": species,
                  "state_sha256": state, "worker_id": str(worker_id),
                  "energy_ev": body.get("energy_ev"),
                  "forces_ev_ang": body.get("forces_ev_ang"),
                  # The first computed block still carries the per-element map
                  # (v30 rule kept): the verifier must see it.
                  "e_isolated_atom": body.get("e_isolated_atom")}
        out = templates_mod.accept_result(
            result, counts=snapshot.get("counts") or {},
            floor_n=int(snapshot.get("floor_n") or 2),
            formula_size=int(snapshot.get("formula_size") or 1),
            allowed_bases=set(snapshot.get("allowed_bases") or ()),
            known=snapshot.get("known") or (),
            charge=self.charge,
            multiplicity=self._multiplicity(int(template.get("n_atoms") or 0)),
            verify=lambda one: self.verifier(one),
            queue=self.queue)
        if out.get("status") == "queued":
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
