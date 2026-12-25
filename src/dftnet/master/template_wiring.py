"""Wire the v30.1 template path into a running master (one call from main).

Everything that decides lives in dftnet.master.templates / template_service /
template_routes; this module only joins them to the node's objects: the chain,
the quota, the verification slots, blobs, the mempool and the route context.

The path stays OFF unless config.json sets `enable_templates`: a v30 chain is
built by the task path, and a second acceptance path nobody asked for is only
attack surface.
"""

import os
from typing import Any

from ..chain import novelty as chain_novelty
from ..core import local_token as local_token_mod
from ..core import log
from . import acceptance, verification
from . import templates as templates_mod
from .http import template_routes
from .template_service import TemplateService, make_queue, template_task

_CURRENT_SERVICE: TemplateService | None = None


def current_service() -> TemplateService | None:
    """The template service of this master (monitoring reads its queue)."""
    return _CURRENT_SERVICE


def install(cfg: dict, chain, state, quota, slots, blobs, drain_mempool,
            mempool_commit, tr, trf, auth_worker, rate_limit, limits: tuple,
            block_assembly, absorb_masters=None, syncing=None,
            note_accepted=None, is_trusted=None, client_ip=None,
            is_loopback=None) -> TemplateService:
    """Join the template path to this master; returns the service."""
    inline_max_bytes, tol_energy_ev = limits

    global _CURRENT_SERVICE

    def rules() -> dict:
        """The fresh v30.1 rules of this node (chain view + the queue)."""
        return rules_for(cfg, chain, _service, syncing=syncing)

    verify_ctx = verification.VerificationContext(
        tr=tr, trf=trf, inline_max_bytes=inline_max_bytes,
        tol_energy_ev=tol_energy_ev, quota_ok=quota.ok,
        quota_reason=quota.reason_text,
        quota_refund=getattr(quota, "refund", None))

    def verify(result: dict) -> dict:
        """CP2K check of a submitted template result (the master's own run)."""
        payload = dict(result)
        template = result["template"]
        task = template_task(template)
        verify_cfg = dict(cfg)
        profile = template.get("cp2k_params")
        if isinstance(profile, dict):
            verify_cfg.update(profile)
        # The spin state is consensus data, not a config value or a template
        # field: CP2K on the master and on the worker must use the rule.
        verify_cfg["multiplicity"] = acceptance.effective_multiplicity(
            int(task["n_atoms"]), cfg)
        try:
            with slots.take():
                return verify_ctx(verify_cfg, task, payload, None, "ready")
        except verification.Busy as busy:
            return {"valid": False, "busy": True, "reason": str(busy)}

    def assemble(item: dict):
        """Turn one queued template result into a block (None on refusal)."""
        template = item["template"]
        path = block_assembly.write_template_block(
            cfg=cfg, chain_mod=chain, wallet=cfg.get("wallet"),
            template=template, payload=item.get("result") or {},
            verdict=item.get("verdict") or {}, tr=tr,
            inline_max_bytes=inline_max_bytes,
            drain_mempool=drain_mempool, mempool_commit=mempool_commit,
            blob_mark_used=blobs.mark_used,
            master_reward=cfg.get("reward_address"),
            multiplicity=acceptance.effective_multiplicity(
                int(template["n_atoms"]), cfg))
        # Accepted template work is the Sybil currency too: without this call
        # the worker stays a "new key" (2/h) forever and every valid block
        # after the second one is refused by the acceptance quota.
        if path and note_accepted is not None:
            note_accepted(str((item.get("result") or {}).get("worker_id") or ""))
        return path

    results_root = str(cfg.get("results_root") or "")
    if not results_root:
        out_dir = str(cfg.get("output_dir") or "")
        results_root = os.path.dirname(out_dir) if out_dir else ""
    local_tok = ""
    if results_root:
        try:
            local_tok = local_token_mod.ensure_token(results_root)
        except Exception as e:  # noqa: BLE001 - no token means remote verification
            log.event(f"[Master] ! local worker token is not usable: "
                      f"{type(e).__name__}: {e}",
                      event="template.local_token_failed", level="warn")

    _service = TemplateService(
        cfg=cfg, queue=make_queue(cfg), rules=rules, verifier=verify,
        assemble=assemble, charge=int(cfg.get("charge") or 0),
        multiplicity_fn=lambda n: acceptance.effective_multiplicity(n, cfg))
    _CURRENT_SERVICE = _service

    template_routes.use(template_routes.TemplateContext(
        service=_service, enabled=bool(cfg.get("enable_templates")),
        auth_worker=auth_worker, rate_limit=rate_limit, rate_sec=1.0,
        http_error=_http_error, tr=tr, absorb_masters=absorb_masters,
        is_trusted=is_trusted, client_ip=client_ip,
        is_loopback=is_loopback, local_token=local_tok))
    return _service


def _min_size_only(out_dir: str) -> bool:
    """Temporary local operator switch: only the smallest open size.

    Off by default. Enabled per node by the untracked file
    `<results_root>/master.min_size` (or env MASTER_MIN_SIZE_ONLY=1). The
    rules are rebuilt on every offer, so removing the file returns the node
    to the normal schedule floor and 50/25/25 roll on the next /get-template
    without a restart. Consensus still sees an ordinary block: the size is
    the smallest one whose quota is open (first_open_size from 2), which is
    valid for peers (floor is master policy, quota and novelty are checked).
    """
    env = os.environ.get("MASTER_MIN_SIZE_ONLY", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    root = os.path.dirname(os.path.abspath(str(out_dir or "")))
    return bool(root) and os.path.exists(os.path.join(root, "master.min_size"))


def rules_for(cfg: dict, chain_mod: Any, service: Any, *,
              syncing=None) -> dict:
    """The fresh v30.1 rules: sizes, base window, known structures, dim.

    Built from the chain view on every call, so a new block or a reorg is
    picked up by the next offer. `dim_policy`/`block_seq`/`atom_diameter` are
    what the service turns into the template's `dim` AFTER the size is picked
    (the 2D cell fallback depends on n).
    """
    out_dir = cfg["output_dir"]
    height = chain_mod.next_seq(out_dir) - 1
    composition = cfg.get("composition") or {}
    formula = sum(int(v) for v in composition.values()
                  if isinstance(v, int) and v > 0) or 1
    blocks = chain_mod.list_blocks(out_dir)
    window = chain_mod.consensus.TEMPLATE_WINDOW_BLOCKS
    status = cfg.get("dft_status")
    counts = chain_novelty.prefix_state(out_dir)["counts"]
    min_only = _min_size_only(out_dir)
    if min_only:
        floor_n = chain_mod.consensus.first_open_size(
            counts, start=chain_mod.consensus.V17_MIN_ATOMS,
            step=max(1, formula))
    else:
        floor_n = chain_mod.floor_n_at(out_dir, height, formula)
    return {
        # Template blocks only: the genesis is not a computed result, and
        # the peers' novelty index (the consensus side of the quota) does
        # not count it either.
        "counts": counts,
        # (n, dim) counts steer the master-side 2D/3D split: policy, not
        # consensus. The chain counts above stay the only quota boundary.
        "dim_counts": chain_mod.dim_counts(out_dir),
        "floor_n": floor_n,
        # Operator switch: the offer picks sizes[0] instead of the roll.
        "min_size_only": min_only,
        "formula_size": formula,
        "allowed_bases": {b["block_id"] for b in blocks[-window:]},
        "head_id": str(blocks[-1]["block_id"]) if blocks else "",
        "composition": dict(cfg.get("composition") or {}),
        # The element this master serves: a worker that named an element
        # filter (`/get-template` field `only_element`) is not offered work
        # of another system.
        "element": str(cfg.get("element") or ""),
        # The subspace is decided AFTER the size is picked (the 2D cell
        # fallback depends on n): the service calls choose_dim with these.
        "dim_policy": str(cfg.get("dim_policy") or "auto"),
        "block_seq": height + 1,
        "atom_diameter": cfg.get("atom_diameter"),
        "known": (templates_mod.prefix_fingerprints(out_dir)
                  + service.queue.fingerprints()),
        # Local policy gates (the v30 task route had them; the template route
        # lost them with the old path):
        # - while syncing/catching up, do not hand out work on a moving head;
        # - after a structural sync the LAST 30 blocks must pass CP2K before
        #   new templates are based on them. The rest of the history is
        #   upgraded lazily at random (optimistic trust).
        "syncing": bool(syncing()) if syncing is not None else False,
        "tail_verified": (status is None or not blocks
                          or status.window_verified(blocks)),
    }


def _http_error(code: int, detail):
    """The route's 4xx/5xx: the HTTPException the app already knows."""
    from fastapi import HTTPException
    return HTTPException(status_code=code, detail=detail)
