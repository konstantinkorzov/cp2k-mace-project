"""Acceptance policy: what the master believes about a worker's result.

Work in this network is the pair (prev_id, nonce): it uniquely defines the
geometry via seed(prev_id, nonce). Ready frames are deduplicated by that pair
before any geometry is generated.

The master does not trust worker numbers: it re-runs CP2K from the submitted
state and takes E/forces/gap/mag only from its own run. The heavy part
(verify_state_payload) still lives in the master; pure helpers move here first.
"""

import math
import os
import re
import tempfile
from typing import Any, Callable

from ..core import log
from ..core import reasons as rc
from ..protocol import consensus

PREV_ID_RE = re.compile(r"[0-9a-f]{64}")


def effective_multiplicity(n_atoms: int, cfg: dict) -> int:
    """Multiplicity that actually goes to CP2K (one consensus rule).

    The deterministic rule of ``protocol/spin.py``: high-spin for a partially
    filled d shell (Fe clusters/oxides), minimum spin (electron parity)
    otherwise. A config value for ``multiplicity`` is not an override - the
    same rule must hold on every node, and the block header is checked
    against it. The genesis and the template path call the same function.
    """
    comp = cfg.get("composition") or {str(cfg.get("element")): 1}
    chemistry = cfg.get("chemistry")
    if not isinstance(chemistry, dict) or not chemistry:
        from ..worker import cp2k as cp2k_runner
        chemistry = cp2k_runner.chemistry_for(comp)
    return consensus.multiplicity_for(
        n_atoms, n_valence=cfg.get("n_valence"),
        formula_size=cfg.get("formula_size") or sum(comp.values()),
        charge=cfg.get("charge"), multiplicity=0,
        composition=comp, chemistry=chemistry)


def ready_key(prev_id: str, nonce: int) -> str:
    """Key of a ready frame: the pair (prev_id, nonce)."""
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
                    checked_sha256: str, e_iso, e_bind, elapsed: float,
                    e_iso_map: dict | None = None) -> dict:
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
        "e_isolated_atom_map": e_iso_map,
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
            return None, rc.problem(
                rc.STATE_TOO_LARGE,
                trf("state file {size} bytes > limit {max}",
                    size=len(raw), max=max_bytes))
        path = os.path.join(workdir, "submitted-RESTART.wfn")
        with open(path, "wb") as f:
            f.write(raw)
        return path, None
    if not incoming:
        return None, tr("no state file (state_sha256 or wfn_b64)")
    size = os.path.getsize(incoming)
    if size > max_bytes:
        return None, rc.problem(
            rc.STATE_TOO_LARGE,
            trf("state file {size} bytes > limit {max}",
                size=size, max=max_bytes))
    return incoming, None


def restart_consistency(head: dict, info: dict, nspin: int,
                        trf, *, added_mos: int = 0) -> str | None:
    """The file the master read is the system the master ran.

    catched another element/size that slipped past the nao hint: the restart
    header must agree with the CP2K system the master built itself. For a
    SMEAR profile CP2K stores n_occ + ADDED_MOS columns per spin channel;
    `added_mos` is the profile value (0 for OT, unchanged).
    """
    if info.get("nao") and head["nao"] != info["nao"]:
        return trf("file nao ({file}) != master system nao ({system})",
                   file=head["nao"], system=info["nao"])
    n_occ = info.get("n_occ")
    if n_occ:
        if added_mos:
            # SMEAR state: CP2K stores the occupied MOs plus ADDED_MOS per
            # spin channel; the exact count is part of the validated profile.
            base = (int(info["n_occ_sum"]) if info.get("n_occ_sum")
                    else int(n_occ) * int(nspin or 1))
            spins = len(info.get("n_occ_all") or [])
            channels = spins or int(nspin or 1)
            expected = {base + int(added_mos) * channels}
        else:
            expected = {n_occ}
            if info.get("n_occ_sum"):
                # UKS: one wfn column per spin orbital. 33 electrons -> 17 + 16 =
                # 33 columns; nspin * n_occ (= 34) is right only for an even count
                # and rejected every Cu3 state.
                expected.add(int(info["n_occ_sum"]))
            elif nspin:
                expected.add(n_occ * nspin)
        if head["columns"] not in expected:
            want = " or ".join(str(v) for v in sorted(expected))
            return trf("columns {columns}, expected {expected}",
                       columns=head["columns"], expected=want)
    return None


def report_run(head: dict, res: dict, info: dict, *, e_claim, e_bind,
               tol_energy_ev: float, scf_limit: int) -> None:
    """The master's own numbers, in the order the operator reads the log.

    The worker's claimed energy is telemetry only: it is compared and logged, but
    nothing goes into a block or a dataset from it.
    """
    first = res.get("first_step") or {}
    if e_claim is not None:
        claimed_e = _finite_float(e_claim)
        master_e = _finite_float(res.get("energy_ev"))
        if claimed_e is not None and master_e is not None:
            d = abs(claimed_e - master_e)
            log.event(f"  [Master] telemetry: E_worker - E_master = {d:.6f} eV",
                      event="accept.telemetry", delta_ev=round(d, 6))
            if d > tol_energy_ev:
                log.event("  [Master] ! the worker claimed another energy, "
                          "but data comes from the master",
                          event="accept.telemetry_mismatch", level="warn",
                          delta_ev=round(d, 6), tol_ev=tol_energy_ev)
    log.event(f"  [Master] 1. state read: nao={head['nao']}, "
              f"columns={head['columns']}, size={head['size']}",
              event="accept.state_read", nao=head["nao"], size=head["size"])
    log.event(f"  [Master] 2. SCF converged in {(res.get('scf') or {}).get('steps')} "
              f"steps (limit {scf_limit}), first row gradient={first.get('grad')}",
              event="accept.scf", steps=(res.get("scf") or {}).get("steps"),
              limit=scf_limit, first_gradient=first.get("grad"))
    log.event(f"  [Master] 3. E = {res['energy_ev']:.6f} eV (computed by the master), "
              f"n_elec={info.get('nelec')}",
              event="accept.energy", energy_ev=round(float(res["energy_ev"]), 6),
              n_elec=info.get("nelec"))
    gap, mag = res.get("gap"), res.get("mag")
    gap_s = f"{gap:.4f}" if gap is not None else "n/a"
    mag_s = f"{mag:.4f}" if mag is not None else "n/a"
    bind_s = f"{e_bind:.6f}" if e_bind is not None else "n/a"
    log.event(f"  [Master] 4. gap = {gap_s} eV | MagMom = {mag_s} μB | "
              f"E_binding/atom = {bind_s} eV",
              event="accept.observables", gap_ev=gap_s, mag_mub=mag_s,
              binding_ev=bind_s)
    log.event("  [Master] Verdict: PASS", event="accept.verdict", verdict="pass")


def _finite_float(value: Any) -> float | None:
    """Float of a JSON number, or None for bool/NaN/Inf/too-large integers."""
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def compare_numbers(claimed, mine, tol):
    """Recursive comparison of numbers/lists/dicts with a tolerance."""
    if isinstance(claimed, bool) or isinstance(mine, bool):
        return False, "bool instead of a number"
    if isinstance(claimed, (int, float)) and isinstance(mine, (int, float)):
        a, b = _finite_float(claimed), _finite_float(mine)
        if a is None or b is None:
            return False, "not a finite number"
        return abs(a - b) <= tol, f"{claimed} vs {mine}"
    if isinstance(claimed, list) and isinstance(mine, list):
        if len(claimed) != len(mine):
            return False, f"lengths {len(claimed)} != {len(mine)}"
        for i, (a, b) in enumerate(zip(claimed, mine)):
            ok, why = compare_numbers(a, b, tol)
            if not ok:
                return False, f"[{i}]: {why}"
        return True, ""
    if isinstance(claimed, dict) and isinstance(mine, dict):
        if set(claimed) != set(mine):
            return False, f"keys {sorted(set(claimed) ^ set(mine))}"
        for key in claimed:
            ok, why = compare_numbers(claimed[key], mine[key], tol)
            if not ok:
                return False, f"{key}: {why}"
        return True, ""
    return False, f"type {type(claimed).__name__} != {type(mine).__name__}"


def mean_iso(mapping: dict, composition: dict) -> float:
    """E_iso per atom: the composition-weighted mean of the per-element map.

    Every value and count is checked as a finite number/integer before the
    arithmetic: a huge JSON integer used to raise OverflowError instead of a
    coded problem (audit 2026-12-19, A-6).
    """
    total = sum(int(v) for v in composition.values()
                if type(v) is int and v > 0) or 1
    acc = 0.0
    for sym in composition:
        cnt = composition.get(sym)
        raw = mapping.get(sym) if isinstance(mapping, dict) else None
        value = _finite_float(raw)
        if value is None or type(cnt) is not int or cnt <= 0:
            raise ValueError(f"isolated atom energy of {sym} is not finite")
        acc += value * cnt
    return acc / total


def check_isolated_atoms(cfg: dict, claimed, *, tol: float):
    """A worker's per-element E_iso map against the master's own runs.

    Block 1 carries the map; the worker computes it as part of the composite
    task and the master compares it with the values it computed at start-up.
    Returns (map, why): why is None on success.
    """
    comp = cfg.get("composition") or {}
    mine = cfg.get("e_isolated_atom_by_element") or {}
    if not isinstance(claimed, dict) or set(claimed) != set(comp):
        return None, (f"isolated atom energies: the map does not cover the "
                      f"composition {sorted(comp)}")
    out = {}
    for sym in comp:
        ref = _finite_float(mine.get(sym))
        if ref is None:
            return None, (f"isolated atom energy of {sym}: the master did not "
                          f"compute its own reference")
        value = _finite_float(claimed.get(sym))
        if value is None:
            return None, (f"isolated atom energy of {sym} is not a finite "
                          f"number")
        tol_f = _finite_float(tol)
        if tol_f is None:
            tol_f = 0.0
        if abs(value - ref) > tol_f:
            return None, (f"isolated atom energy of {sym}: {value:.6f} "
                          f"!= master {ref:.6f} eV")
        out[str(sym)] = value
    return out, None


def e_iso_from_chain(chain_mod, cfg: dict) -> float | None:
    """Mean per-atom E_iso from the first computed block; local cache fallback.

    The genesis has no dft, so the map lives in block 2 of the new chain (and
    in block 1 of a legacy v27 chain). After that block exists, E_binding comes
    from the chain, not from each node's own start-up run.
    """
    try:
        blocks = chain_mod.list_blocks(cfg["output_dir"])
    except Exception as e:  # noqa: BLE001
        log.event(f"[Master] ! cannot read the chain for E_iso: {e}",
                  event="iso.chain_read_failed", level="warn")
        blocks = []
    for block in blocks[:2]:
        try:
            _h, dft, _t, _n = chain_mod.read_block(block["path"])
            mapping = dft.get("e_isolated_atom")
            comp = cfg.get("composition") or {}
            if isinstance(mapping, dict) and comp and set(mapping) == set(comp):
                return mean_iso(mapping, comp)
        except Exception as e:  # noqa: BLE001
            log.event(f"[Master] ! block {block.get('seq')} dft is unreadable "
                      f"for E_iso: {e}",
                      event="iso.block_unreadable", level="warn")
    return cfg.get("e_isolated_atom")


def recompute_mismatch(dft: dict, res: dict, *, e_iso, expected_n: int,
                       tol_energy_ev: float, tol_prop: dict,
                       tol_force_ev_ang: float,
                       e_iso_by_element: dict | None = None,
                       composition: dict | None = None) -> tuple[list[str], str | None]:
    """Where a block's numbers differ from the master's own recomputation.

    Returns (problems, bad_reason): the second one is what marks the peer as bad
    for a while, and it is None when the numbers are not even numbers (tinting is
    still a refusal, but a broken block is not always a hostile peer).

    Everything the master can recompute must match: the wfn may be genuine while
    dft.json is tinted, and the MACE dataset is built from dft.json (audit 14).
    """
    e_block = dft.get("energy_ev")
    mine_e = res.get("energy_ev")
    if not (isinstance(e_block, (int, float))
            and isinstance(mine_e, (int, float))):
        return ["block/recompute energy is not a number"], None
    e_b, e_m = _finite_float(e_block), _finite_float(mine_e)
    if e_b is None or e_m is None:
        return ["block/recompute energy is not finite"], None
    e_block, mine_e = e_b, e_m
    if not abs(mine_e - e_block) <= tol_energy_ev:
        return ([f"block energy {e_block:.6f} != recompute {mine_e:.6f} eV"],
                f"energy: block {e_block:.4f} != recompute {mine_e:.4f}")

    props = res.get("props") or {}
    mine_props = dict(props)
    mine_props.setdefault("homo_lumo_gap_ev", res.get("gap"))
    mine_props.setdefault("magnetic_moment", res.get("mag"))
    for key, (tol, unit) in tol_prop.items():
        claimed = dft.get(key)
        mine = mine_props.get(key)
        if claimed is None or mine is None:
            continue  # old blocks without these fields are no reason to reject
        same, why = compare_numbers(claimed, mine, tol)
        if not same:
            return ([f"{key}: block has {claimed!r}, recompute {mine!r} ({unit})"],
                    f"{key}: block does not match recompute ({why})")

    block_iso = e_iso
    claimed_map = dft.get("e_isolated_atom")
    if claimed_map is not None:
        ref = e_iso_by_element or {}
        comp = composition or {}
        if not isinstance(claimed_map, dict) or set(claimed_map) != set(comp):
            return (["e_isolated_atom: the map does not cover the composition"],
                    "isolated atom energy is not verifiable")
        for sym in comp:
            mine_iso = _finite_float(ref.get(sym))
            if mine_iso is None:
                return ([f"e_isolated_atom[{sym}]: the master has no reference"],
                        "isolated atom energy is not verifiable")
            value = claimed_map.get(sym)
            val = _finite_float(value)
            if val is None:
                return ([f"e_isolated_atom[{sym}] is not a finite number"],
                        "isolated atom energy does not match")
            if abs(val - mine_iso) > tol_energy_ev:
                return ([f"e_isolated_atom[{sym}]: block has {value}, "
                         f"master has {mine_iso:.6f} eV"],
                        "isolated atom energy does not match")
        try:
            block_iso = mean_iso(claimed_map, comp)
        except (TypeError, ValueError) as e:
            return ([f"e_isolated_atom: {e}"],
                    "isolated atom energy is not verifiable")

    claimed_iso = dft.get("e_isolated_atom_ev")
    block_iso_f = _finite_float(block_iso)
    if claimed_iso is not None and block_iso_f is not None:
        claimed_iso_f = _finite_float(claimed_iso)
        if claimed_iso_f is None:
            return ([f"e_isolated_atom_ev: block has {claimed_iso!r}, "
                     f"which is not a finite number"],
                    "e_isolated_atom_ev does not match")
        if abs(claimed_iso_f - block_iso_f) > tol_energy_ev:
            return ([f"e_isolated_atom_ev: block has {claimed_iso}, "
                     f"master has {block_iso_f:.6f} eV"],
                    "e_isolated_atom_ev does not match")
    # The binding energy is a DERIVED value, and the MACE pipeline uses it as
    # the main source of E_form. It used to be checked only when the optional
    # `e_isolated_atom_ev` was present, so a block without that field could
    # claim any binding (audit 2026-12-06, A-03).
    claimed_bind = dft.get("e_binding_per_atom_ev")
    if claimed_bind is not None and block_iso_f is not None:
        claimed_bind_f = _finite_float(claimed_bind)
        if claimed_bind_f is None or int(expected_n) <= 0:
            return ([f"e_binding_per_atom_ev: block has {claimed_bind!r}, "
                     f"which is not verifiable"],
                    "e_binding_per_atom_ev does not match")
        mine_bind = (block_iso_f * expected_n - mine_e) / expected_n
        if abs(claimed_bind_f - mine_bind) > tol_energy_ev:
            return ([f"e_binding_per_atom_ev: block has {claimed_bind}, "
                     f"recompute {mine_bind:.6f} eV"],
                    "e_binding_per_atom_ev does not match")

    claimed_f = dft.get("forces_ev_ang")
    mine_f = res.get("forces_ev_ang")
    if claimed_f is not None and mine_f:
        if not isinstance(claimed_f, list) or len(claimed_f) != len(mine_f):
            return (["forces: atom count does not match"],
                    "forces: atom count does not match")
        worst, where = 0.0, 0
        for idx, (a, b) in enumerate(zip(claimed_f, mine_f)):
            try:
                delta = max(abs(float(x) - float(y)) for x, y in zip(a, b))
            except (TypeError, ValueError, OverflowError):
                return ([f"forces: atom {idx} is not numbers"],
                        "forces: not numbers")
            if not math.isfinite(delta):
                # NaN in forces used to pass: nan > tol is False
                return ([f"forces: atom {idx} is not finite"],
                        f"forces: atom {idx} is not finite")
            if delta > worst:
                worst, where = delta, idx
        if not worst <= tol_force_ev_ang:
            return ([f"forces: deviation up to {worst:.4f} eV/Å "
                     f"(atom {where}, tolerance {tol_force_ev_ang})"],
                    f"forces: deviation {worst:.4f} eV/Å")
    return [], None


def peer_recompute(cfg: dict, chain: Any, dft: dict, header: dict, *,
                   element_dir: str, expected_n: int,
                   verify: Callable) -> dict:
    """Recompute a peer block from its own state file; returns the master's run.

    verify(coords, raw_wfn, run_cfg) is the master's CP2K call: it holds the
    verification slot and the peer budget, and its exceptions (busy, budget)
    belong to the caller - they are our limits, not the peer's fault.

    Raises chain.BlobTooBig when the state file is above the size budget: a peer
    must not make the master unpack a gigabyte.
    """
    coords = dft.get("geometry")
    with tempfile.TemporaryDirectory(prefix="peer_wfn_") as wd:
        raw_wfn = chain.materialize_blob(
            element_dir, header["state_path"], os.path.join(wd, "state.wfn"),
            max_bytes=consensus.max_state_bytes(expected_n))
        run_cfg = dict(cfg)
        # A peer recomputes the block with the profile stored in its header
        # (the same way the forging master had to verify it).
        profile = header.get("cp2k_params")
        if isinstance(profile, dict):
            run_cfg.update(profile)
        # The block's spin state, charge and chemistry are in its header: the
        # local config may carry multiplicity 0 or another system, so the
        # recomputation must use the header values (audit 2026-12-19 round 4,
        # F-2). validate_header has already checked their types/ranges.
        for key in ("multiplicity", "charge"):
            value = header.get(key)
            if type(value) is int:
                run_cfg[key] = value
        for key in ("composition", "chemistry"):
            value = header.get(key)
            if isinstance(value, dict) and value:
                run_cfg[key] = value
        species = dft.get("species")
        if isinstance(species, list) and len(species) == expected_n:
            run_cfg["species"] = [str(s) for s in species]
        return verify(coords, raw_wfn, run_cfg)
