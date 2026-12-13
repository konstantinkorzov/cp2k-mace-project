"""CP2K compute for a template: reuse the worker's own task runner.

`runner.run_task(task, cfg, logger)` already computes a geometry ISSUED by the
master: coordinates and species come in the task, CP2K runs once to convergence,
the local 3-step check runs, and the result carries `wfn_path` and the energy.
A template draw is exactly such a task, so this module only shapes it and maps
the answer; the live v30 worker path is untouched.

Forces are not claimed by the worker (the master computes them in its own
verification run), so the record sends only E and, on the first computed block,
the isolated-atom map.
"""


def compute_with_runner(run_task, cfg, logger):
    """Build `compute(template, species, points)` over a worker's run_task.

    cfg is the physics of the offer: a dict, or a callable returning it (the
    runner remembers the cfg that came with the template it took).
    """

    def compute(template: dict, species, points) -> dict:
        run_cfg = cfg() if callable(cfg) else cfg
        template_hash = str(template.get("template_hash") or "")
        task = {"struct_id": f"t{template_hash[:12]}",
                "n_atoms": int(template["n_atoms"]),
                "dim": int(template.get("dim") or 3),
                "geometry": points, "species": list(species),
                "seed": None}
        ok, data = run_task(task, run_cfg, logger)
        data = data or {}
        if not ok or data.get("error"):
            return {"error": str(data.get("message") or "the run failed"),
                    "reason_kind": data.get("reason_kind")}
        path = data.get("wfn_path")
        if not path:
            return {"error": "the run produced no state file"}
        return {"state_path": path,
                "energy_ev": data.get("energy_ev"),
                "e_isolated_atom": data.get("e_isolated_atom"),
                "scf_steps": data.get("scf_steps")}

    return compute
