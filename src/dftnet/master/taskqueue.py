"""Task scheduling policy: stages, task records and the worker-facing config.

A stage is a cluster size, computed in consensus so the master and block
verification use one and the same function. Task records carry the generation
seed: the master builds the geometry from it and the block records the same
value, so a frame is reproducible.

No state here: the caller keeps the queue and passes the run tag.
"""

import time

from ..chain import schedule as chain_schedule
from ..core import log
from ..protocol import consensus

DIM_CYCLE = consensus.DIM_CYCLE

# How many tasks to add when the queue runs dry (the stage is not closed yet).
# A small surplus keeps workers from idling during a rebuild; keeping the whole
# stage (thousands of tasks) in memory is pointless - they are dropped on stage change.
TASK_REFILL_MIN = 8


def schedule_enabled(cfg=None) -> bool:
    """Schedule is the only mode, hence always True (kept for compatibility)."""
    return True


def stage_for_height(height: int, cfg) -> dict:
    """
    A stage is a cluster size. Computed in consensus.stage_for_height so that the
    master and block verification use one and the same function.

    Height - how many blocks are already accepted; stage s covers
    [C(s-1), C(s)), where C is the sum of blocks of previous stages. This is the
    v16 bootstrap staircase; after it `stage_at_height` reads the v17 schedule.
    """
    return consensus.stage_for_height(height, int(cfg.get("formula_size") or 1))


def stage_at_height(height: int, cfg) -> dict:
    """Stage of the NEXT block (height blocks already accepted).

    Before the v17 bootstrap this is the old staircase. After it the size is a
    function of the chain's block times, so it can only be read from the chain:
    issuing the height-only size would build a block every peer rejects.

    The ten-block epoch plays the role of a stage for the queue: a new epoch
    means a new size (possibly the same) and a rebuilt queue. `stage` gets a
    string id there, so it cannot collide with the staircase ids 1..4.
    """
    formula_size = int(cfg.get("formula_size") or 1)
    height = max(0, int(height))
    bootstrap = consensus.bootstrap_height(formula_size)
    if height < bootstrap:
        return stage_for_height(height, cfg)
    n_atoms = chain_schedule.expected_n_at(cfg["output_dir"], height, formula_size)
    epoch = (height - bootstrap) // consensus.V17_EPOCH_BLOCKS
    return {"stage": f"e{epoch}", "n_atoms": n_atoms,
            "blocks": consensus.V17_EPOCH_BLOCKS,
            "done": (height - bootstrap) % consensus.V17_EPOCH_BLOCKS,
            "height": height}


def task_seed(task_index: int) -> int:
    """Reference number for the DATASET split - it does not build the geometry.

    The MACE pipeline groups frames by this value (written to dft.json as
    `geometry_seed`) so that near-duplicates of one minimum cannot leak into the
    validation set. The structure is built at issue time from the chain head and
    a fresh nonce: seed = H(prev_id || nonce), see master/geometry.py. A task
    that comes back gets another nonce and another structure, while this number
    stays with the task record. Its old docstring claimed the opposite.
    """
    return int((time.time_ns() ^ (task_index * 0x9E3779B1)) % (2 ** 31))


def tasks_for_stage(stage: dict, run_tag: str, start_index: int = 0,
                    count: int | None = None, seed_fn=None) -> list[dict]:
    """Tasks of a stage. Dimension alternates: 3D, 2D, 3D, 2D...

    run_tag makes struct_id unique across master restarts: without it a restart
    issued n2_t00000 again and the chain could hold two different blocks with the
    same struct_id.
    """
    n_atoms = int(stage["n_atoms"])
    count = int(count or stage["blocks"])
    seed_fn = seed_fn or task_seed
    return [{
        "struct_id": f"n{n_atoms}_t{start_index + i:05d}_{run_tag}",
        "task_index": start_index + i,
        "n_atoms": n_atoms,
        "dim": int(DIM_CYCLE[(start_index + i) % len(DIM_CYCLE)]),
        # dataset split seed (dft.json: geometry_seed) - NOT the geometry:
        # issue_geometry() builds the structure from H(prev_id, nonce) with a
        # fresh 64-bit nonce on every issue
        "seed": seed_fn(start_index + i),
        "attempts": 0,
    } for i in range(count)]


def task_cfg_payload(cfg) -> dict:
    """The part of the config passed to the worker with the task."""
    return {
        "element": cfg["element"],
        "potential": cfg["potential"],
        # The launch command, timeouts and directories are NOT passed: the worker uses
        # its own (src/worker/worker.py::_local_cfg). Otherwise the master could force
        # the worker to run an arbitrary command and write into a foreign directory.
        "verbose_cp2k": cfg["verbose_cp2k"],
        "hartree_to_ev": cfg["hartree_to_ev"],
        "hartree_bohr_to_ev_ang": cfg["hartree_bohr_to_ev_ang"],
        # the only generation parameter: the atom diameter (min/max_dist are constants)
        # structure_generator: min_dist = diameter, max_dist = 2*diameter)
        "atom_diameter": cfg["atom_diameter"],
        # system composition: the worker spreads the formula over atoms itself
        "composition": cfg.get("composition") or {},
        "formula_size": cfg.get("formula_size") or 1,
        "charge": cfg.get("charge") or 0,
        "multiplicity": cfg.get("multiplicity") or 0,
        # the isolated atom energy is computed ONLY by the master (at start)
        # and passed to the worker for the E_binding/atom log line
        "e_isolated_atom": cfg.get("e_isolated_atom"),
        # network profile: grid, tolerances, solver, rank count. The worker must
        # compute with exactly these numbers - otherwise the submitted state will not
        # reproduce at the master (and the block will fail peer checks).
        **consensus.CP2K_PROFILE,
    }


class TaskQueue:
    """The pending queue: stage rebuild and refill.

    The queue list itself belongs to `AppState` (aliased by main.pending_tasks);
    the chain handle and the per-process run tag come from the master. Lease
    policy (expiry, attempts, bans) lives in master.tasks.
    """

    def __init__(self, state, chain_mod, run_tag: str) -> None:
        self.state = state
        self.chain = chain_mod
        self.run_tag = run_tag

    def tasks_for_stage(self, stage: dict, start_index: int = 0,
                        count: int | None = None, seed_fn=None) -> list[dict]:
        """Task records of a stage with this master's run tag."""
        return tasks_for_stage(stage, self.run_tag, start_index=start_index,
                               count=count, seed_fn=seed_fn)

    def stage_now(self, cfg) -> dict:
        """The stage of the next block on this master's chain."""
        height = self.chain.next_seq(cfg["output_dir"]) - 1
        return stage_at_height(height, cfg)

    def sync_stage(self, cfg, reason: str = "") -> dict | None:
        """Rebuild the queue when the height moved to a new stage (size)."""
        if not schedule_enabled(cfg):
            return None
        stage = self.stage_now(cfg)
        if cfg.get("_stage") == stage["stage"]:
            cfg["_stage_info"] = stage
            return stage
        cfg["_stage"] = stage["stage"]
        cfg["_stage_info"] = stage
        with self.state.task_queue_lock:
            cfg["_task_counter"] = 0
            self.state.replace_pending(self.tasks_for_stage(stage))
            cfg["_task_counter"] = stage["blocks"]
        suffix = f" ({reason})" if reason else ""
        log.event(f"[Master] stage {stage['stage']}{suffix}: cluster n={stage['n_atoms']}, "
                  f"blocks per stage {stage['blocks']}; old sizes are no longer accepted",
                  event="task.stage", stage=stage["stage"], n_atoms=stage["n_atoms"])
        return stage

    def refill(self, cfg, stage: dict, worker_count: int) -> int:
        """Top up the queue of the same stage (caller holds the queue lock).

        Task surplus is a buffer against worker loss, but not the whole stage:
        at stage n=55 that is 3968 tasks which are dropped anyway when the size
        changes.
        """
        start = int(cfg.get("_task_counter", 0) or 0)
        buffer = max(TASK_REFILL_MIN, 2 * int(worker_count))
        tasks = self.tasks_for_stage(stage, start_index=start, count=buffer)
        self.state.pending_tasks.extend(tasks)
        cfg["_task_counter"] = start + buffer
        return len(tasks)


_APP_QUEUE: "TaskQueue | None" = None


def app_queue(state=None, chain_mod=None, run_tag: str = "") -> "TaskQueue":
    """The single task queue of this master (created on first use)."""
    global _APP_QUEUE
    if _APP_QUEUE is None:
        if state is None:
            from .state import app_state
            state = app_state()
        if chain_mod is None:
            from .. import chain as chain_mod_imported
            chain_mod = chain_mod_imported
        _APP_QUEUE = TaskQueue(state, chain_mod, run_tag)
    return _APP_QUEUE
