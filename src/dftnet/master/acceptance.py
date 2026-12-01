"""Acceptance policy: what the master believes about a worker's result.

Work in this network is the pair (prev_id, nonce): it uniquely defines the
geometry via seed(prev_id, nonce). Ready frames are deduplicated by that pair
before any geometry is generated.

The master does not trust worker numbers: it re-runs CP2K from the submitted
state and takes E/forces/gap/mag only from its own run. The heavy part
(verify_state_payload) still lives in the master; pure helpers move here first.
"""

import os
import re

PREV_ID_RE = re.compile(r"[0-9a-f]{64}")


def effective_multiplicity(n_atoms: int, cfg: dict) -> int:
    """Multiplicity that actually went to CP2K.

    If the config has 0, CP2K picks it from electron parity (1 or 2).
    The actual value is written to the block so the dataset shows which
    spin state was computed: for one element it depends on n.
    """
    mult = int(cfg.get("multiplicity") or 0)
    if mult > 0:
        return mult
    unit = max(1, int(cfg.get("formula_size") or 1))
    electrons = (int(cfg.get("n_valence") or 0) * int(n_atoms) // unit
                 - int(cfg.get("charge") or 0))
    return 1 if electrons % 2 == 0 else 2


def ready_key(prev_id: str, nonce: int) -> str:
    return f"{prev_id}:{int(nonce)}"


def ready_key_from(payload: dict, tr):
    """Key (prev_id, nonce) from a ready result WITHOUT generating geometry.

    Dedup must run before generation: otherwise three identical requests
    produce three full generations (n=250 - 8 s, n=2000 - up to a minute) from
    a free key (audit 19, H-05). Returns (key, why).
    """
    prev_id = str(payload.get("prev_id") or "").strip().lower()
    if not PREV_ID_RE.fullmatch(prev_id):
        return None, tr("no prev_id (64 hex) in the ready result")
    try:
        nonce = int(payload.get("nonce"))
    except (TypeError, ValueError):
        return None, tr("no nonce in the ready result")
    if not 0 <= nonce < (1 << 64):
        return None, tr("nonce is outside the uint64 range")
    return ready_key(prev_id, nonce), None


def accepted_response(verdict: dict, block_info: dict, kept, *,
                      reason_if_no_block=None) -> dict:
    """The answer to a worker whose result went into a block.

    Both paths (ready and normal) report the same fields: the worker reads the
    height and the reward from here, and the panel shows the block name.
    """
    block = block_info.get("block")
    resp = {
        "status": "accepted",
        "kept": kept,
        "energy_ev": verdict.get("energy_ev"),
        "scf": (verdict.get("state") or {}).get("scf"),
        "block": os.path.basename(block) if block else None,
        "height": block_info.get("seq"),
        "coinbase_txid": block_info.get("coinbase_txid"),
        "reward_paid": bool(block_info.get("reward_paid")),
        "worker_share": block_info.get("worker_share"),
    }
    if not block and reason_if_no_block is not None:
        resp["reason"] = block_info.get("reason") or reason_if_no_block
    return resp


def failure_reason(data: dict, soft_kinds, tr) -> tuple[str, str]:
    """Reason and kind of a worker-reported failure.

    The kind decides whether the attempt budget burns: a machine failure (OOM,
    SIGKILL, no CP2K) is not the task's fault, and one weak worker must not
    blacklist work for the whole network. The text is capped because it goes to
    logs and to the task record.
    """
    raw = (data.get("message") or data.get("error_reason")
           or tr("worker reported a calculation error"))
    if not isinstance(raw, str):
        raw = tr("worker reported a calculation error")
    kind = data.get("reason_kind")
    kind = (kind if isinstance(kind, str) and kind in soft_kinds else "task")
    return raw[:300], kind


def resolve_species(cfg: dict, n_atoms: int, payload: dict,
                    issued: dict | None, tr, trf) -> tuple[list | None, str | None]:
    """Atom species for the master's own run, or a refusal text.

    On a normal issue the reference is the species the master handed out; in the
    ready path (a frame brought to a master that did not issue the task) only the
    count and the composition can be checked. No state: the caller decides what
    to do with the refusal.
    """
    issued_species = (issued or {}).get("species")
    species = payload.get("species")
    if issued_species:
        if species is not None \
                and [str(s) for s in species] != [str(s) for s in issued_species]:
            return None, tr("composition/atom order does not match the issued task")
        return [str(s) for s in issued_species], None
    if species:
        if not isinstance(species, list) or len(species) != n_atoms:
            return None, tr("species does not match the atom count")
        mult = n_atoms // int(cfg.get("formula_size") or 1)
        expected = {sym: cnt * mult for sym, cnt in cfg["composition"].items()}
        got: dict[str, int] = {}
        for sym in species:
            got[str(sym)] = got.get(str(sym), 0) + 1
        if got != expected:
            return None, trf("composition {got} != expected {expected}",
                             got=got, expected=expected)
        return [str(s) for s in species], None
    return [cfg["element"]] * n_atoms, None


def verdict_payload(res: dict, head: dict, info: dict, issued: dict | None,
                    checked_sha256: str, e_iso, e_bind, elapsed: float) -> dict:
    """The positive verdict: E, forces, gap, mag come from the master's own run.

    The shape is read by submit_result (worker answer), by the block writer and by
    the tests, so it lives in one place instead of being spelled out in the route.
    """
    restart = res.get("restart") or {}
    canonical = res.get("canonical") or {}
    props = res.get("props") or {}
    return {
        "valid": True,
        "reason": "",
        "elapsed": elapsed,
        # true - geometry was checked against the master issue;
        # geometry_policy: seed (issued by the master) | worker (ready path)
        "geometry_verified": bool(issued),
        "geometry_policy": ("worker" if not issued else "seed"),
        "energy_ev": float(res["energy_ev"]),
        "energy_hartree": float(res.get("energy_hartree", float("nan"))),
        "forces_ev_ang": res.get("forces_ev_ang"),
        "gap": res.get("gap"),
        "mag": res.get("mag"),
        "props": props,
        "e_isolated_atom": e_iso,
        "e_binding_per_atom": e_bind,
        "state": {
            "submitted": head,
            "sysinfo": info,
            "scf": res.get("scf"),
            "props": props,
            "restart": {"mentioned": restart.get("mentioned"),
                        "read_ok": restart.get("read_ok"),
                        "fallback": restart.get("fallback"),
                        "configured": restart.get("configured"),
                        "warnings": restart.get("warnings", [])},
            "first_step": res.get("first_step") or {},
            "canonical": {k: v for k, v in canonical.items()
                          if k in ("ok", "size", "nao", "columns", "nspin")},
        },
        "s_master": None,
        "deep_checked": True,
        # sha of the file E/forces were computed from: the block record takes
        # only it (audit 12, H-01).
        "state_sha256": checked_sha256,
    }


def state_file(raw: bytes | None, incoming: str | None, *, max_bytes: int,
               workdir: str, tr, trf) -> tuple[str | None, str | None]:
    """Path of the state the master is about to check, or a refusal text.

    Inline base64 (legacy) is written to the master's temp dir; a streamed upload
    is already in incoming/ and is used in place: no base64, no copy in memory.
    The size limit comes from the system size and is passed on every call.
    """
    if raw is not None:
        if len(raw) > max_bytes:
            return None, trf("state file {size} bytes > limit {max}",
                             size=len(raw), max=max_bytes)
        path = os.path.join(workdir, "submitted-RESTART.wfn")
        with open(path, "wb") as f:
            f.write(raw)
        return path, None
    if not incoming:
        return None, tr("no state file (state_sha256 or wfn_b64)")
    size = os.path.getsize(incoming)
    if size > max_bytes:
        return None, trf("state file {size} bytes > limit {max}",
                         size=size, max=max_bytes)
    return incoming, None


def restart_consistency(head: dict, info: dict, nspin: int,
                        trf) -> str | None:
    """The file the master read is the system the master ran.

    catched another element/size that slipped past the nao hint: the restart
    header must agree with the CP2K system the master built itself.
    """
    if info.get("nao") and head["nao"] != info["nao"]:
        return trf("file nao ({file}) != master system nao ({system})",
                   file=head["nao"], system=info["nao"])
    n_occ = info.get("n_occ")
    if n_occ and head["columns"] not in (n_occ, n_occ * nspin):
        return trf("columns {columns}, expected {occ} or {occ_spin}",
                   columns=head["columns"], occ=n_occ, occ_spin=n_occ * nspin)
    return None


def report_run(head: dict, res: dict, info: dict, *, e_claim, e_bind,
               tol_energy_ev: float, scf_limit: int) -> None:
    """The master's own numbers, in the order the operator reads the log.

    The worker's claimed energy is telemetry only: it is compared and logged, but
    nothing goes into a block or a dataset from it.
    """
    first = res.get("first_step") or {}
    if e_claim is not None:
        try:
            d = abs(float(e_claim) - float(res["energy_ev"]))
            print(f"  [Master] telemetry: E_worker - E_master = {d:.6f} eV")
            if d > tol_energy_ev:
                print("  [Master] ! the worker claimed another energy, "
                      "but data comes from the master")
        except (TypeError, ValueError):
            pass
    print(f"  [Master] 1. state read: nao={head['nao']}, "
          f"columns={head['columns']}, size={head['size']}")
    print(f"  [Master] 2. SCF converged in {(res.get('scf') or {}).get('steps')} "
          f"steps (limit {scf_limit}), first row gradient={first.get('grad')}")
    print(f"  [Master] 3. E = {res['energy_ev']:.6f} eV (computed by the master), "
          f"n_elec={info.get('nelec')}")
    gap, mag = res.get("gap"), res.get("mag")
    gap_s = f"{gap:.4f}" if gap is not None else "n/a"
    mag_s = f"{mag:.4f}" if mag is not None else "n/a"
    bind_s = f"{e_bind:.6f}" if e_bind is not None else "n/a"
    print(f"  [Master] 4. gap = {gap_s} eV | MagMom = {mag_s} μB | "
          f"E_binding/atom = {bind_s} eV")
    print("  [Master] Verdict: PASS")
