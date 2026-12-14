"""Wire the v30.1 template path into a running master (one call from main).

Everything that decides lives in dftnet.master.templates / template_service /
template_routes; this module only joins them to the node's objects: the chain,
the quota, the verification slots, blobs, the mempool and the route context.

The path stays OFF unless config.json sets `enable_templates`: a v30 chain is
built by the task path, and a second acceptance path nobody asked for is only
attack surface.
"""

from ..chain import novelty as chain_novelty
from . import acceptance, verification
from . import templates as templates_mod
from .http import template_routes
from .template_service import TemplateService, make_queue, template_task


def install(cfg: dict, chain, state, quota, slots, blobs, drain_mempool,
            mempool_commit, tr, trf, auth_worker, rate_limit, limits: tuple,
            block_assembly) -> TemplateService:
    """Join the template path to this master; returns the service."""
    inline_max_bytes, tol_energy_ev = limits
    def rules() -> dict:
        """The fresh v30.1 rules: sizes, base window and known structures."""
        out_dir = cfg["output_dir"]
        height = chain.next_seq(out_dir) - 1
        composition = cfg.get("composition") or {}
        formula = sum(int(v) for v in composition.values()
                      if isinstance(v, int) and v > 0) or 1
        blocks = chain.list_blocks(out_dir)
        window = chain.consensus.TEMPLATE_WINDOW_BLOCKS
        return {
            # Template blocks only: the genesis is not a computed result, and
            # the peers' novelty index (the consensus side of the quota) does
            # not count it either.
            "counts": chain_novelty.prefix_state(out_dir)["counts"],
            "floor_n": chain.floor_n_at(out_dir, height, formula),
            "formula_size": formula,
            "allowed_bases": {b["block_id"] for b in blocks[-window:]},
            "head_id": str(blocks[-1]["block_id"]) if blocks else "",
            "composition": dict(cfg.get("composition") or {}),
            "dim": 3,
            "known": (templates_mod.prefix_fingerprints(out_dir)
                      + _service.queue.fingerprints()),
        }

    verify_ctx = verification.VerificationContext(
        tr=tr, trf=trf, inline_max_bytes=inline_max_bytes,
        tol_energy_ev=tol_energy_ev, quota_ok=quota.ok,
        quota_reason=quota.reason_text)

    def verify(result: dict) -> dict:
        """CP2K check of a submitted template result (the master's own run)."""
        payload = dict(result)
        task = template_task(result["template"])
        try:
            with slots.take():
                return verify_ctx(cfg, task, payload, None, "ready",
                                  template=True)
        except verification.Busy as busy:
            return {"valid": False, "busy": True, "reason": str(busy)}

    def assemble(item: dict):
        """Turn one queued template result into a block (None on refusal)."""
        template = item["template"]
        return block_assembly.write_template_block(
            cfg=cfg, chain_mod=chain, wallet=cfg.get("wallet"),
            template=template, payload=item.get("result") or {},
            verdict=item.get("verdict") or {}, tr=tr,
            inline_max_bytes=inline_max_bytes,
            drain_mempool=drain_mempool, mempool_commit=mempool_commit,
            blob_mark_used=blobs.mark_used,
            master_reward=cfg.get("reward_address"),
            multiplicity=acceptance.effective_multiplicity(
                int(template["n_atoms"]), cfg))

    _service = TemplateService(
        cfg=cfg, queue=make_queue(cfg), rules=rules, verifier=verify,
        assemble=assemble, charge=int(cfg.get("charge") or 0),
        multiplicity_fn=lambda n: acceptance.effective_multiplicity(n, cfg))

    template_routes.use(template_routes.TemplateContext(
        service=_service, enabled=bool(cfg.get("enable_templates")),
        auth_worker=auth_worker, rate_limit=rate_limit, rate_sec=1.0,
        http_error=_http_error, tr=tr))
    return _service


def _http_error(code: int, detail):
    """The route's 4xx/5xx: the HTTPException the app already knows."""
    from fastapi import HTTPException
    return HTTPException(status_code=code, detail=detail)
