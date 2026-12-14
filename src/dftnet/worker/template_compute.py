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

import re
import threading

_STEP_RE = re.compile(r"\|\s*(\d+)\s+([0-9.eE+-]+)\s+(-?[0-9.eE+-]+)")
STALL_STEPS = 25          # SCF steps at one energy with the threshold unmet
CONV_STALL_STEPS = 15     # steps without a 2% improvement of conv
ENERGY_PROGRESS_TOL = 1.0e-4  # Ha: steady descent over the window is progress
DEADLINE_SEC = 2700       # a template run that outlives this is abandoned


class _StallWatch:
    """Logger proxy: forwards lines and cancels a run stuck on a plateau.

    The v30 runner only detects DIVERGENCE (energy getting worse). A Cu4 run
    sat at -191.9645902 with dE ~1e-9 and conv 1.9e-6 for a hundred steps -
    monotone, not diverging, so nothing stopped it. The proxy watches the
    progress lines and cancels when the energy stops moving while the SCF
    threshold is still unmet.
    """

    def __init__(self, logger, cancel: threading.Event,
                 stall_steps: int = STALL_STEPS,
                 conv_steps: int = CONV_STALL_STEPS,
                 eps_scf: float = 1e-6) -> None:
        self._logger = logger
        self._cancel = cancel
        self._stall = max(3, int(stall_steps))
        self._conv_stall = max(5, int(conv_steps))
        self._last_energy = None
        self._same = 0
        self._last_conv = None
        self._no_progress = 0
        self._energies: list[float] = []
        self._eps = max(float(eps_scf), 1e-12)

    def __getattr__(self, name):
        return getattr(self._logger, name)

    def info(self, message, *args, **kwargs):
        self._logger.info(message, *args, **kwargs)
        match = _STEP_RE.search(str(message))
        if not match:
            return
        try:
            energy = round(float(match.group(3)), 9)
        except ValueError:
            # A garbled line is not a plateau; forget the previous energy.
            self._last_energy = None
            self._same = 0
            energy = None
        if energy is not None:
            self._energies.append(energy)
            if len(self._energies) > self._conv_stall + 1:
                self._energies.pop(0)
        try:
            conv = float(match.group(2))
        except ValueError:
            conv = None
        if conv is not None:
            # A converged run is real progress; a conv that stops improving
            # (the live Cu4 sat at 9e-5 for 60+ steps while the energy crawled
            # down by 3e-6 per step) is a stuck run even when nothing worsens.
            if (self._last_conv is not None
                    and conv > self._last_conv * 0.98
                    and conv > 10.0 * self._eps):
                self._no_progress += 1
            else:
                self._no_progress = 0
            self._last_conv = conv
            # During the OT SD phase of a Cu3 run (2026-12-14) the reported
            # convergence measure grew for ~15 steps while the energy kept
            # falling by ~1e-4 Ha per step; that is slow progress, not a
            # stall. Only cancel when neither conv nor the energy moves.
            if (self._no_progress >= self._conv_stall
                    and len(self._energies) > self._conv_stall
                    and self._energies[-1]
                    <= self._energies[-self._conv_stall - 1]
                    - ENERGY_PROGRESS_TOL):
                self._no_progress = 0
            if self._no_progress >= self._conv_stall and not self._cancel.is_set():
                self._logger.warning(
                    f"SCF convergence is stuck ({self._no_progress} steps, "
                    f"conv {conv:g}) - cancelling the run")
                self._cancel.reason = "scf_stall"
                self._cancel.set()
                return
        if energy is None:
            return
        if self._last_energy is not None and energy == self._last_energy:
            self._same += 1
        else:
            self._same = 0
        self._last_energy = energy
        if self._same >= self._stall and not self._cancel.is_set():
            self._logger.warning(
                f"SCF is stuck on a plateau ({self._same} steps at "
                f"{energy} Ha) - cancelling the run")
            self._cancel.reason = "scf_plateau"
            self._cancel.set()


def compute_with_runner(run_task, cfg, logger, deadline_sec: float = DEADLINE_SEC,
                        stall_steps: int = STALL_STEPS):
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
        cancel = threading.Event()

        def _expire():
            cancel.reason = "deadline"
            cancel.set()

        timer = threading.Timer(float(deadline_sec), _expire)
        timer.daemon = True
        timer.start()
        try:
            eps_scf = float(run_cfg.get("eps_scf") or 1e-6)
        except (TypeError, ValueError):
            eps_scf = 1e-6
        watch = _StallWatch(logger, cancel, stall_steps, eps_scf=eps_scf)
        try:
            ok, data = run_task(task, run_cfg, watch, cancel=cancel)
        finally:
            timer.cancel()
        data = data or {}
        if not ok or data.get("error"):
            kind = data.get("reason_kind")
            reason = str(getattr(cancel, "reason", "") or "")
            if reason in ("scf_stall", "scf_plateau"):
                kind = "scf"
            return {"error": str(data.get("message") or "the run failed"),
                    "reason_kind": kind}
        path = data.get("wfn_path")
        if not path:
            return {"error": "the run produced no state file"}
        e_iso = data.get("e_isolated_atom")
        if e_iso is None:
            # The first computed block must carry the per-element map. The
            # master computes the reference at start-up and sends it with the
            # offer; the worker echoes it and the master still compares it to
            # its own reference values.
            e_iso = run_cfg.get("e_isolated_atom_by_element")
        return {"state_path": path,
                "energy_ev": data.get("energy_ev"),
                "e_isolated_atom": e_iso,
                "scf_steps": data.get("scf_steps")}

    return compute
