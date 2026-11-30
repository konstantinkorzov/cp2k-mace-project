"""Task scheduling policy: stages, task records and the worker-facing config.

A stage is a cluster size, computed in consensus so the master and block
verification use one and the same function. Task records carry the generation
seed: the master builds the geometry from it and the block records the same
value, so a frame is reproducible.

No state here: the caller keeps the queue and passes the run tag.
"""

import time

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
    [C(s-1), C(s)), where C is the sum of blocks of previous stages.
    """
    return consensus.stage_for_height(height, int(cfg.get("formula_size") or 1))


def task_seed(task_index: int) -> int:
    """Reference number of the structure generator: start time + task number.

    Not a constant: structures of one size must not repeat between master runs.
    The value goes to the worker in the task and is written into the block, so the
    frame is reproducible: the same seed gives the same geometry.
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
        # generation seed: the master builds the task geometry from it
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
