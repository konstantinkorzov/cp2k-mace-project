#!/usr/bin/env python3
"""
CP2K execution for a v30.1 template draw.

The worker receives the geometry of a template (species and coordinates from
the template hash) and computes it in CP2K to convergence; the physical result
is the state file (-RESTART.wfn) and telemetry. The master does NOT trust the
worker numbers: it runs its own CP2K from the submitted state, takes
E/forces/gap/mag only from its own run and accepts the result only if the SCF
converges within RESTART_VERIFY_SCF steps.

The live loop (template fetch, outbox, submission) lives in
dftnet.worker.template_runner / template_client; this module is the compute
side only.
"""

import hashlib
import json
import logging
import os
import re
import sys
import threading
import time

import numpy as np

from ..core.paths import project_root
from . import cp2k as cp2k_runner
from . import cp2k_verify, scf_ladder

# Project root is found by a marker file (repo and sandbox layouts).
_HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = project_root(_HERE)


def _smear_prep_supported(cfg: dict) -> bool:
    """Can this CP2K read a WFN written by a SMEAR preparation into OT?

    CP2K 2026.2 aborts at the initial guess (`Wrong ncol value`,
    qs_mo_methods.F:105) when the restart WFN has more MO columns than OT
    allocated; 2024.3 truncates the extra columns and recalculates the
    occupations (live 2026-12-23: Fe4 mult 17 died in smear_finalize on both
    servers, CP2K 2026.2). An unknown version keeps the old behaviour.
    """
    try:
        ver = cp2k_runner.cp2k_version(cfg)
    except Exception:  # noqa: BLE001
        return True
    m = re.match(r"(\d+)\.(\d+)", str(ver or ""))
    if not m:
        return True
    return (int(m.group(1)), int(m.group(2))) < (2026, 2)


def worker_config_path(explicit: str | None = None) -> str | None:
    """Path of worker.json: --config, then <project>/src/, <project>/, here."""
    if explicit:
        return os.path.abspath(str(explicit))
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(PROJECT_ROOT, "src", WORKER_CONFIG_NAME),
                 os.path.join(PROJECT_ROOT, WORKER_CONFIG_NAME),
                 os.path.join(here, WORKER_CONFIG_NAME)):
        if os.path.isfile(path):
            return path
    return None


def load_worker_config(explicit: str | None = None) -> dict:
    """Worker-local settings from worker.json (never the master's config.json).

    The worker owns its CP2K binary, threads, SCF limit and timeout; the master
    owns the chain, the wallet and the node policy. A shared file let the two
    roles overwrite each other's settings, so they are separate files.

    Both a plain value and {"value": ..., "help": ...} are accepted, so the
    panel can keep help texts next to the values like it does in config.json.
    A missing file is not an error: the defaults below apply.
    """
    path = worker_config_path(explicit)
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as e:
        logging.getLogger("worker").warning(
            "%s is not readable (%s) - using defaults", path, e)
        return {}
    if not isinstance(raw, dict):
        logging.getLogger("worker").warning(
            "%s is not an object - using defaults", path)
        return {}
    from ..core import local_config as local_cfg_mod
    overlay = local_cfg_mod.read_json(local_cfg_mod.worker_overlay_path(
        local_cfg_mod.default_results_root(PROJECT_ROOT)))
    if isinstance(overlay, dict) and overlay:
        raw = local_cfg_mod.merge_values(raw, overlay)
    return {k: (v.get("value") if isinstance(v, dict) and "value" in v else v)
            for k, v in raw.items()}


def setup_logger(worker_id: str, log_dir: str):
    """Logging setup to console and file."""
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, f"{worker_id}.log")

    logger = logging.getLogger(worker_id)
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s')

    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(formatter)
    logger.addHandler(fh)

    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(formatter)
    logger.addHandler(ch)

    return logger


# What the master must NOT be able to set for the worker: the executable,
# timeouts and directories. Otherwise the master (or a spoofed master address)
# sends cp2k_cmd = "sh -c id" and gets command execution on the worker machine.
# Worker-local settings live in src/worker.json - a file of its own, not the
# master's config.json: the two roles are configured on their own machines and
# must not overwrite each other. Env still wins over the file.
WORKER_CONFIG_NAME = "worker.json"
# Defaults; the operator may raise them per worker (worker.json, env wins) for
# a slowly converging system (TODO section 8).
LOCAL_CP2K_TIMEOUT = 86400
# How often CP2K dumps -RESTART.wfn during SCF: a stopped worker resumes from
# the last dump instead of losing the whole template run. 0 keeps CP2K's own
# default (QS_SCF 20); this is local I/O, not consensus.
LOCAL_RESTART_EACH_SCF = 10
# The master accepts a state only if the SCF from it converges in 3 steps. Do
# the same check here before uploading; on failure continue the SCF from this
# state with eps_scf/10 (one retry by default). max_scf is not a worker limit:
# a production SCF is bounded by the template deadline/projection (and the
# stall/divergence guards), never by a step count.
SCF_PRECHECK_RETRIES = 1
SCF_PRECHECK_FACTOR = 0.1
_SYMBOL_RE = re.compile(r"^[A-Z][a-z]?$")


def _local_cfg(task_cfg: dict, project_root: str, results_root: str,
               verbose: bool | None = None,
               worker_cfg: dict | None = None) -> dict:
    """
    CP2K task config: physics from the master, execution local.

    Only what defines the calculation is taken from the master: element/system,
    pseudopotential (checked against the catalogue), composition, charge,
    multiplicity, grid profile and E_iso. Everything about launching processes
    and paths is set locally.
    """

    cfg = dict(task_cfg or {})
    element = str(cfg.get("element") or "")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]{0,63}", element):
        raise ValueError(f"invalid system name: {element!r}")

    # Pseudopotential: catalogue only. A single element carries the name
    # ("GTH-PBE-q11"); a composite system carries the master's display string
    # ("Al:GTH-PBE-q3, O:GTH-PBE-q6"), and each piece must be a catalogue
    # potential. The CP2K input is written per species from the catalogue
    # anyway, so this is a check, not a value that reaches the file.
    potential = str(cfg.get("potential") or "")
    known = set(cp2k_runner.PSEUDOPOTENTIALS.values())
    pieces = [p.strip() for p in potential.split(",") if p.strip()]
    if not pieces or not all(
            (p.split(":", 1)[1] if ":" in p else p).strip() in known
            for p in pieces):
        raise ValueError(f"unknown pseudopotential: {potential!r}")

    # atom species: only chemical symbols from the catalogue
    species = cfg.get("species")
    if isinstance(species, list):
        for sym in species:
            if not isinstance(sym, str) or not _SYMBOL_RE.match(sym) \
                    or sym not in cp2k_runner.PSEUDOPOTENTIALS:
                raise ValueError(f"invalid atom species in the task: {sym!r}")

    comp = cfg.get("composition")
    if isinstance(comp, dict):
        for sym, cnt in comp.items():
            if not isinstance(sym, str) or not _SYMBOL_RE.match(sym) \
                    or sym not in cp2k_runner.PSEUDOPOTENTIALS:
                raise ValueError(f"invalid composition element: {sym!r}")
            if type(cnt) is not int or cnt < 1:
                raise ValueError(f"invalid count of {sym}: {cnt!r}")

    # local execution: command, timeout, directories are ours. The worker
    # serves any element from any master: a new element's directory may not
    # exist yet (live 2026-12-23: Fe from another master failed on opening
    # results/Fe/Fe2_*.inp), so create it before the run.
    out_dir = os.path.join(results_root, element)
    os.makedirs(out_dir, exist_ok=True)
    local = worker_cfg if worker_cfg is not None else load_worker_config()
    cp2k = local.get("cp2k") if isinstance(local.get("cp2k"), dict) else {}
    cfg["cp2k_cmd"] = os.environ.get("CP2K_CMD") or str(
        cp2k.get("command") or "cp2k")

    # Execution, not physics: mpi_ranks/omp_threads/print_level define how to
    # compute on THIS node. They are not part of consensus (protocol v8), so they
    # come from the worker's own worker.json even if the master sent a profile:
    # env beats the file.
    for key, env_name in (("launcher", "WORKER_LAUNCHER"),
                          ("mpi_ranks", "WORKER_MPI_RANKS"),
                          ("omp_threads", "WORKER_OMP_THREADS"),
                          ("print_level", "WORKER_PRINT_LEVEL"),
                          # stopping rules of a slow run (TODO section 8)
                          ("cp2k_timeout_sec", "WORKER_CP2K_TIMEOUT"),
                          # whole template run (SCF + local check) deadline
                          ("template_deadline_sec", "WORKER_TEMPLATE_DEADLINE"),
                          # periodic -RESTART.wfn dump for a crash resume
                          ("restart_each_scf", "WORKER_RESTART_EACH_SCF")):
        raw = os.environ.get(env_name)
        value = raw if raw not in (None, "") else cp2k.get(key)
        if value is None:
            continue
        try:
            if key == "print_level":
                cfg[key] = str(value)
            elif key == "launcher":
                text = str(value).strip().lower()
                if text not in ("", "auto", "none", "mpirun", "mpiexec",
                                "srun", "aprun", "jsrun"):
                    raise ValueError(value)
                cfg[key] = text
            else:
                number = int(value)
                if key in ("cp2k_timeout_sec",
                           "template_deadline_sec") and number <= 0:
                    raise ValueError(value)
                cfg[key] = number
        except (TypeError, ValueError):
            print(f"[Worker] ! worker.json -> cp2k.{key}={value!r} - skipping")
    # Limits of a slow run (TODO section 8): a stopping rule, not physics.
    # Env wins, then worker.json -> cp2k, then the default. There is no SCF
    # step limit: the template deadline and its projection stop a slow run.
    cfg.setdefault("cp2k_timeout_sec", LOCAL_CP2K_TIMEOUT)
    cfg.setdefault("restart_each_scf", LOCAL_RESTART_EACH_SCF)
    cfg["output_dir"] = out_dir
    cfg["failed_ids_file"] = os.path.join(out_dir, f"{element}_failed_ids.txt")
    if verbose is not None:
        cfg["verbose_cp2k"] = bool(verbose)
    else:
        cfg.setdefault("verbose_cp2k", bool(local.get("verbose_cp2k", True)))
    return cfg


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()



def _failure_kind(res: dict) -> str:
    """
    Whose failure this is: "system" - the machine, "cp2k"/"scf" - the calculation.

    The master does not penalise a task for system failures: a worker with 2 GB
    of RAM failing on OOM would otherwise burn the shared attempt budget, and a
    correct task would be blacklisted for the whole network (audit 18, A18-H1).
    """
    if res.get("timeout"):
        # A timeout is a property of the machine and worker settings, not the geometry.
        return "system"
    rc = res.get("rc")
    try:
        rc = int(rc)
    except (TypeError, ValueError):
        return "cp2k"
    if rc < 0 and not res.get("is_cp2k_error"):
        return "system"
    return "cp2k"


def compute_isolated_atoms(spec: list | None, cfg: dict, logger
                           ) -> tuple[dict[str, float] | None,
                                    tuple[str, str] | None]:
    """One CP2K run per element of the composite block-1 task.

    Returns (map, problem): problem is None on success or (kind, text).
    The master compares the numbers with its own start-up runs, so a
    failed isolated atom is a refusal, not a silent gap in the dataset.
    """
    items = list(spec or [])
    if not items:
        return None, None
    out = {}
    for item in items:
        sym = str((item or {}).get("element") or "")
        if not _SYMBOL_RE.match(sym):
            return None, ("task", f"invalid isolated atom element: {sym!r}")
        piece = cp2k_runner.isolated_atom_config(cfg, sym)
        piece["species"] = [sym]
        piece["isolated_atom_energy_file"] = os.path.join(
            cfg["output_dir"], f"{sym}_isolated_atom_energy.txt")
        value = cp2k_runner.calculate_isolated_atom_energy(piece)
        if value is None:
            return None, ("system", f"isolated atom {sym} did not converge")
        out[sym] = float(value)
        logger.info(f"Isolated atom {sym}: {out[sym]:.6f} eV")
    return out, None


def _cancel_message(why: str) -> tuple[str, str]:
    """(message, reason_kind) of a worker-side cancel reason."""
    why = str(why or "")
    if why in ("scf_stall", "scf_plateau", "scf_rising"):
        msg = ("SCF convergence is rising for 5 steps in a row: the "
               "run was cancelled by the worker's SCF guard"
               if why == "scf_rising" else
               "SCF convergence stalled: the run was cancelled "
               "by the worker's SCF guard")
        return msg, "scf"
    if why == "estimate":
        return ("cancelled: the SCF is projected to miss the "
                "worker deadline"), "scf"
    if why == "deadline":
        return "cancelled: the run deadline expired", "system"
    if why == "template_stale":
        return ("cancelled: the template is no longer relevant on the "
                "masters (stale base or closed size)"), "system"
    if why == "user_reset":
        return "cancelled: reset requested from the panel", "system"
    return "cancelled: the master head moved", "system"


def run_task(task: dict, cfg: dict, logger, verbose: bool | None = None,
             cancel: threading.Event | None = None):
    """
    Computes the geometry ISSUED by the master and assembles the payload.

    The worker neither creates nor changes the structure: coordinates and atom
    species come in the task. The master compares the submitted geometry with the
    issued one (cheap, no CP2K) and only then runs its DFT steps from the submitted -RESTART.wfn.

    Returns (success, data). On error data contains "message".
    """
    struct_id = task.get("struct_id", "?")
    geometry = task.get("geometry")
    if not geometry:
        return False, {"error": True, "reason_kind": "task",
                       "message": "master did not pass a geometry in the task"}

    coords = np.asarray(geometry, dtype=np.float64)
    n_atoms = int(task.get("n_atoms") or len(coords))
    dim = int(task.get("dim", 3))
    used_seed = task.get("seed")

    raw_species = task.get("species")
    species = [str(s) for s in (raw_species or [])]
    if raw_species and len(species) != n_atoms:
        # Silently computing "one element for all" is impossible: that is already a
        # different system, and the master would reject the result anyway. A clear
        # reason is better - the task goes back to the queue.
        return False, {"error": True, "reason_kind": "task",
                       "message": f"atom species {len(species)}, but atoms {n_atoms}"}
    if not species:
        # No species at all - old compatibility: a single-element system.
        species = [cfg["element"]] * n_atoms

    cfg = dict(cfg)
    # The panel flag overrides verbose from the task (it is a setting of this
    # particular worker run, not of the master).
    if verbose is not None:
        cfg["verbose_cp2k"] = bool(verbose)
    cfg["progress"] = logger.info
    cfg["species"] = species

    # v17: block 1 is a composite task - one isolated atom per element.
    iso_map, iso_problem = compute_isolated_atoms(
        task.get("isolated_atoms"), cfg, logger)
    if iso_problem:
        kind, message = iso_problem
        return False, {"error": True, "reason_kind": kind,
                       "message": message}

    e_iso = cfg.get("e_isolated_atom")
    if e_iso is None and not iso_map:
        logger.warning("Master did not pass E_iso - E_binding/atom will be missing in the log")

    logger.info(f"Computing the structure issued by the master {struct_id}: n={n_atoms}, "
                f"dim={dim}, seed={used_seed}, element {cfg['element']}")

    base_eps = float(cfg.get("eps_scf") or 1e-6)
    base_cfg = dict(cfg)
    # A killed run may have left its periodic wavefunction dump. The project
    # name is derived from the template, so state files that exist here belong
    # to THIS job; without a complete cached result the SCF continues from it
    # instead of starting from atoms (a restart of the worker used to lose the
    # whole template run).
    resume_wfn: str | None = None
    try:
        project = cp2k_runner.project_name(coords, n_atoms, struct_id, base_cfg)
        out_dir = str(base_cfg.get("output_dir") or "")
        if out_dir:
            result_json = os.path.join(out_dir, f"{project}.json")
            state_file = os.path.join(out_dir, f"{project}-RESTART.wfn")
            if not cp2k_runner.wfn_usable(state_file):
                # A killed run can leave a 0-byte main file; the backup is
                # the last good state (live 2026-12-23, Fe4).
                backup = state_file + ".bak-1"
                if cp2k_runner.wfn_usable(backup):
                    state_file = backup
            cached, _why = (cp2k_runner.cached_result(result_json)
                            if os.path.exists(result_json) else (None, ""))
            if cached is None and cp2k_runner.wfn_usable(state_file):
                resume_wfn = state_file
                logger.info(f"Run {struct_id}: resuming from the saved state "
                            f"{os.path.basename(state_file)}")
    except (OSError, KeyError, ValueError) as e:
        logger.warning(f"Run {struct_id}: cannot check for a saved state: {e}")
    verify_cfg = scf_ladder.consensus_solver_cfg(base_cfg)
    verify_cfg["eps_scf"] = base_eps
    verify_steps = cp2k_verify.restart_verify_steps(verify_cfg)
    ctx = scf_ladder.task_context(task, base_cfg)
    ladder_on = os.environ.get("WORKER_SCF_LADDER", "1").strip().lower() not in (
        "0", "false", "off", "no")
    profile_solver = str(base_cfg.get("scf_solver") or "OT").upper()
    if profile_solver == "SMEAR":
        # The template profile itself is the SMEAR solver validated by
        # consensus; the OT fallback ladder would silently change the
        # Hamiltonian's occupation scheme and prove nothing about this
        # profile. The first rung is a LOCAL OT density guess (never
        # submitted, skipped with WORKER_SCF_LADDER=0); then the exact SMEAR
        # profile runs (with the runner's retry from its own WFN on
        # non-convergence) and is verified with the same profile.
        steps: tuple[dict, ...] = (
            scf_ladder.SMEAR_PROFILE_STEPS if ladder_on
            else scf_ladder.SMEAR_PROFILE_STEPS[1:])
    else:
        steps = (scf_ladder.LADDER_STEPS if ladder_on
                 else scf_ladder.LADDER_STEPS[:1])
        if ladder_on:
            # Worker-local history: a class that rarely converges on baseline
            # while FULL_ALL succeeds starts with FULL_ALL (no consensus change
            # - the submitted state is still checked with the consensus profile).
            steps, adaptive_note = scf_ladder.choose_ladder(
                steps, base_cfg, ctx)
            if adaptive_note:
                logger.info(adaptive_note)
    if (ladder_on and profile_solver != "SMEAR"
            and not _smear_prep_supported(base_cfg)):
        skipped = [str(s.get("name")) for s in steps
                   if s.get("preparation")
                   or str(s.get("name") or "").startswith("smear")]
        steps = tuple(s for s in steps if not s.get("preparation")
                      and not str(s.get("name") or "").startswith("smear"))
        if skipped and steps:
            logger.info(
                "SCF ladder: smearing rungs skipped on this CP2K (an OT "
                "restart with the extra smeared MOs aborts): "
                + ", ".join(skipped))

    def _run_once(run_cfg: dict, restart_wfn: str | None = None,
                  force: bool = False):
        started = time.time()
        try:
            cancel_kw = {"cancel": cancel} if cancel is not None else {}
            out = cp2k_runner.run_dft_for_single_structure(
                coords=coords, n_atoms=n_atoms, dim=dim,
                struct_id=struct_id, cfg=run_cfg, save_wfn=True,
                force_recompute=bool(force or restart_wfn is not None),
                restart_wfn=restart_wfn, **cancel_kw)
        except Exception as ex:  # noqa: BLE001
            logger.exception(f"Error while running {struct_id}")
            return None, time.time() - started, {
                "error": True, "reason_kind": "system",
                "message": f"{type(ex).__name__}: {ex}"}
        spent = time.time() - started
        state_path = (out or {}).get("wfn_path")
        if not cp2k_runner.wfn_usable(state_path):
            state_path = None
        if out.get("cancelled"):
            why = str(out.get("cancel_reason") or "")
            msg, kind = _cancel_message(why)
            logger.warning(f"Run {struct_id} cancelled: {msg}")
            return out, spent, {
                "error": True, "cancelled": True, "reason_kind": kind,
                "cancel_reason": why, "rc": out.get("rc"), "message": msg,
                "wfn_path": state_path}
        if out.get("error"):
            kind = _failure_kind(out)
            logger.error(f"Run {struct_id} failed: rc={out.get('rc')}, "
                         f"reason {kind}")
            return out, spent, {
                "error": True, "reason_kind": kind, "rc": out.get("rc"),
                "timeout": bool(out.get("timeout")),
                "diverged": bool(out.get("diverged")),
                "restart_read_failed": bool(out.get("restart_read_failed")),
                "message": f"CP2K error (rc={out.get('rc')})",
                "wfn_path": state_path}
        if not out.get("scf_converged", False):
            msg = (f"SCF did not converge ({out.get('scf_steps')} steps)"
                   if out.get("scf_steps") else "SCF did not converge")
            logger.warning(f"Run {struct_id}: {msg}")
            return out, spent, {
                "error": True, "reason_kind": "scf", "nonconverged": True,
                "scf_steps": out.get("scf_steps"), "message": msg,
                "wfn_path": state_path}
        path = out.get("wfn_path")
        if not cp2k_runner.wfn_usable(path):
            logger.error("CP2K did not create a state file (-RESTART.wfn)")
            return None, spent, {
                "error": True, "reason_kind": "system",
                "message": "CP2K did not create a state file (-RESTART.wfn)",
                "wfn_path": None}
        return out, spent, None

    res: dict | None = None
    wfn_path: str | None = None
    best_wfn: str | None = resume_wfn
    elapsed = 0.0
    converged = False
    final_strategy = ""
    tried = 0
    last_problem: dict | None = None

    for index, step in enumerate(steps):
        if index > 0:
            left = scf_ladder.remaining_seconds(cancel)
            if left is not None and left < scf_ladder.MIN_REMAINING_SEC:
                logger.warning(
                    f"SCF ladder: stopped before '{step.get('name')}': "
                    f"only {left:.0f} s left of the deadline")
                break
            if step.get("requires_wfn") and not best_wfn:
                logger.info(
                    f"SCF ladder: skipping '{step.get('name')}' (no state)")
                continue
            if not scf_ladder.clear_recoverable_cancel(cancel):
                break
            reset = getattr(logger, "reset", None)
            if callable(reset):
                reset()
            logger.warning(
                f"SCF ladder: step {index + 1}/{len(steps)} "
                f"'{step.get('name')}'")
        strategy = str(step.get("name") or f"step{index + 1}")
        set_patient = getattr(logger, "set_patient", None)
        if callable(set_patient):
            set_patient(bool(step.get("patient")),
                        step.get("patient_until"))
        set_phase = getattr(logger, "set_phase", None)
        if callable(set_phase):
            set_phase(step.get("phase"))
        overrides = dict(step.get("overrides") or {})
        step_base = dict(base_cfg)
        step_base.update(overrides)
        # Only the smearing preparation rung carries its own small max_scf
        # (it is a bounded density guess, not a result run).
        step_max_scf = step.get("max_scf")
        step_eps = float(step.get("eps_scf") or base_eps)
        attempt_eps = step_eps
        preparation = bool(step.get("preparation"))
        current_restart: str | None = best_wfn if index > 0 else resume_wfn
        force = bool(index > 0 or overrides or profile_solver == "SMEAR")
        step_res: dict | None = None
        step_problem: dict | None = None
        step_converged = False
        step_prepared = False
        step_started = time.time()
        tried += 1
        for attempt in range(1 if preparation else SCF_PRECHECK_RETRIES + 1):
            run_cfg = dict(step_base)
            run_cfg["eps_scf"] = attempt_eps
            if step_max_scf is not None:
                run_cfg["max_scf"] = int(step_max_scf)
            else:
                run_cfg.pop("max_scf", None)
            restart_for_attempt = current_restart if attempt == 0 else wfn_path
            set_eps = getattr(logger, "set_eps", None)
            if callable(set_eps):
                set_eps(attempt_eps)
            if restart_for_attempt:
                restart_projection = getattr(logger, "restart_projection",
                                             None)
                if callable(restart_projection):
                    restart_projection()
            attempt_res, spent, problem = _run_once(
                run_cfg, restart_wfn=restart_for_attempt,
                force=bool(force or attempt > 0))
            elapsed += spent
            step_res = attempt_res
            candidate = (attempt_res or {}).get("wfn_path")
            if candidate and cp2k_runner.wfn_usable(candidate):
                best_wfn = candidate
            if problem:
                if problem.get("restart_read_failed"):
                    # The state this rung read is unusable (empty / extra
                    # MOs from a smearing preparation). Continue the ladder
                    # from the restored backup or atoms, never from it.
                    best_wfn = (candidate
                                if cp2k_runner.wfn_usable(candidate)
                                else None)
                    if wfn_path == restart_for_attempt:
                        wfn_path = None
                step_problem = problem
                if preparation:
                    # A preparation rung does not need SCF convergence: any
                    # state it wrote is a density guess for the consensus OT
                    # finalize rung. A terminal (deadline/system) stop is not.
                    usable = bool(
                        candidate and os.path.exists(str(candidate))
                        and (problem.get("nonconverged")
                             or (problem.get("cancelled")
                                 and str(problem.get("cancel_reason") or "")
                                 in scf_ladder.RECOVERABLE_CANCEL)))
                    if usable:
                        wfn_path = candidate
                        best_wfn = candidate
                        step_prepared = True
                        step_problem = None
                        if str(problem.get("cancel_reason") or "") == "deadline":
                            step_problem = problem
                    break
                break
            if preparation:
                # Preparation-only WFN: never accepted, never prechecked with
                # the consensus solver; the next rung (smear_finalize) converts
                # it to integer occupations in the consensus OT profile.
                cand = (attempt_res or {}).get("wfn_path")
                if cp2k_runner.wfn_usable(cand):
                    wfn_path = cand
                    best_wfn = cand
                    step_prepared = True
                    step_problem = None
                else:
                    step_problem = {
                        "error": True, "reason_kind": "system",
                        "message": "the smearing preparation produced no state file"}
                break
            wfn_path = attempt_res["wfn_path"]
            best_wfn = wfn_path
            # The SCF has converged: the fixed local check (and its eps/10
            # retry) is the tail of a finished SCF. Let the guard move the
            # deadline out to the FINAL_STRETCH_CAP so the check is not killed
            # at the last moment (live 2026-12-30 Cu11: 57 steps converged,
            # the check ended 94 s before the deadline, the retry was killed).
            finish_tail = getattr(logger, "finish_tail", None)
            if callable(finish_tail):
                finish_tail()
            # The check is its own CP2K run: start its SCF stats fresh so the
            # main SCF's projection/step counters are not mixed with it.
            reset_projection = getattr(logger, "restart_projection", None)
            if callable(reset_projection):
                reset_projection()
            logger.info(
                f"Run {struct_id}: local {verify_steps}-step restart check "
                f"started (state {os.path.basename(str(wfn_path))})")
            try:
                check = cp2k_verify.verify_state_from_wfn(
                    coords, wfn_path, dict(verify_cfg),
                    project=f"precheck_{struct_id}",
                    max_scf=verify_steps, verbose=False, cancel=cancel)
            except Exception as ex:  # noqa: BLE001
                logger.exception(
                    f"Local restart check failed to run for {struct_id}")
                step_problem = {"error": True, "reason_kind": "system",
                                "message": f"{type(ex).__name__}: {ex}"}
                break
            if check.get("ok"):
                logger.info(
                    f"Run {struct_id}: local {verify_steps}-step check passed")
                step_problem = None
                step_converged = True
                break
            if check.get("cancelled"):
                # The check itself was stopped (deadline / stale template /
                # reset): the run is cancelled, not judged non-stationary.
                why = str(getattr(cancel, "reason", "") or "")
                msg, kind = _cancel_message(why)
                logger.warning(f"Run {struct_id} cancelled: {msg}")
                step_problem = {"error": True, "cancelled": True,
                                "cancel_reason": why, "reason_kind": kind,
                                "message": msg}
                break
            reason = str(check.get("reason") or "not stationary")
            if attempt >= SCF_PRECHECK_RETRIES:
                logger.error(
                    f"Run {struct_id}: local restart check failed after "
                    f"{attempt + 1} run(s): {reason}")
                step_problem = {"error": True, "reason_kind": "scf",
                                "precheck_failed": True,
                                "message": f"state is not stationary: {reason}"}
                break
            if cancel is not None and cancel.is_set():
                why = str(getattr(cancel, "reason", "") or "")
                msg, kind = _cancel_message(why)
                logger.warning(f"Run {struct_id} cancelled: {msg}")
                step_problem = {"error": True, "cancelled": True,
                                "cancel_reason": why, "reason_kind": kind,
                                "message": msg}
                break
            attempt_eps = step_eps * (SCF_PRECHECK_FACTOR ** (attempt + 1))
            logger.warning(
                f"Run {struct_id}: local restart check failed ({reason}); "
                f"continuing from the state with eps_scf={attempt_eps:.1e}")
        step_elapsed = time.time() - step_started
        if step_converged:
            outcome, record_reason, record_kind = "converged", "", ""
        elif step_prepared:
            outcome, record_reason, record_kind = "prepared", "", ""
        else:
            sp = step_problem or {}
            record_reason = str(sp.get("message") or sp.get("reason") or "")
            record_kind = str(sp.get("reason_kind") or "")
            if sp.get("precheck_failed"):
                outcome = "precheck_failed"
            elif sp.get("cancelled"):
                outcome = "cancelled"
            elif sp.get("nonconverged"):
                outcome = "not_converged"
            else:
                outcome = "failed"
        scf_ladder.record_attempt(
            base_cfg, ctx, strategy=strategy, step=index,
            ladder_size=len(steps), outcome=outcome,
            reason=record_reason, reason_kind=record_kind,
            scf_steps=(step_res or {}).get("scf_steps"),
            elapsed_sec=step_elapsed, max_scf=step_max_scf,
            eps_scf=attempt_eps)
        if step_converged:
            converged = True
            res = step_res
            final_strategy = strategy
            last_problem = None
            break
        if step_prepared:
            logger.info(
                f"SCF ladder: '{strategy}' prepared a density; the next "
                f"rung verifies a result")
            last_problem = step_problem
            if step_problem or scf_ladder.deadline_expired(cancel):
                if last_problem is None:
                    last_problem = {
                        "error": True, "reason_kind": "system",
                        "message": "cancelled: the run deadline expired"}
                break
            continue
        last_problem = step_problem or {
            "error": True, "reason_kind": "system", "message": "no result"}
        if last_problem.get("reason_kind") in ("system", "task"):
            break

    if not converged:
        scf_ladder.record_result(
            base_cfg, ctx, outcome="failed", strategy=final_strategy,
            attempts=tried, elapsed_sec=elapsed,
            reason=str((last_problem or {}).get("message")
                       or (last_problem or {}).get("reason") or ""),
            reason_kind=str((last_problem or {}).get("reason_kind") or ""))
        return False, last_problem
    scf_ladder.record_result(
        base_cfg, ctx, outcome="converged", strategy=final_strategy,
        attempts=tried, elapsed_sec=elapsed)
    assert res is not None and wfn_path is not None
    # The file is not read into memory: size and hash are streamed, and the
    # worker uploads the file to the master in a separate request (/submit-state).
    wfn_size = os.path.getsize(wfn_path)
    wfn_sha256 = _sha256_file(wfn_path)

    data = {
        "geometry": coords.tolist(),
        "species": species,
        "n_atoms": n_atoms,
        "dim": dim,
        "seed": used_seed,
        "cell_size": cp2k_runner.resolve_cell_size(coords, cfg),
        "element": cfg["element"],
        "potential": cfg.get("potential"),
        "scf_converged": True,
        "scf_steps": res.get("scf_steps"),
        "elapsed": res.get("elapsed", elapsed),
        "hash": res.get("hash"),
        "wfn_name": os.path.basename(wfn_path),
        "wfn_path": wfn_path,          # local path: goes as a stream, not in JSON
        "wfn_sha256": wfn_sha256,
        "wfn_size": wfn_size,
        # below is telemetry only for remote masters, the local master of
        # this computer trusts its own worker and builds the block from it
        "energy_ev": res["energy_ev"],
        "energy_hartree": res.get("energy_hartree"),
        "forces_ev_ang": res.get("forces_ev_ang"),
        "gap": res.get("gap"),
        "mag": res.get("mag"),
        "props": res.get("props") or {},
        "scf": {"converged": True, "steps": res.get("scf_steps")},
        "e_isolated_atom_ev": e_iso,
        "e_isolated_atom": iso_map,
        "e_binding_per_atom": (
            (e_iso * n_atoms - res["energy_ev"]) / n_atoms
            if e_iso is not None else None
        ),
    }

    e_bind = data["e_binding_per_atom"]
    parts = [f"E = {res['energy_ev']:.6f} eV"]
    if e_bind is not None:
        parts.append(f"E_binding/atom = {e_bind:.6f} eV")
    else:
        parts.append(f"E/atom = {res['energy_ev'] / n_atoms:.6f} eV")
    if res.get("gap") is not None:
        parts.append(f"Gap = {res['gap']:.4f} eV")
    if res.get("mag") is not None:
        parts.append(f"MagMom = {res['mag']:.4f} uB")
    if res.get("ip_koopmans_ev") is not None:
        parts.append(f"IP(Koopmans) = {res['ip_koopmans_ev']:.3f} eV")
    if res.get("dipole_total_debye") is not None:
        parts.append(f"|mu| = {res['dipole_total_debye']:.2e} D")
    logger.info(
        f"Run {struct_id} CONVERGED in {elapsed:.1f} s: " + ", ".join(parts)
        + f", state {wfn_size} bytes - sending to the master"
    )
    return True, data
