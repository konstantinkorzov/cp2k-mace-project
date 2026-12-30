"""CP2K compute for a template: reuse the worker's own task runner.

`runner.run_task(task, cfg, logger)` already computes a geometry ISSUED by the
master: coordinates and species come in the task, CP2K runs once to convergence,
the local 3-step check runs, and the result carries `wfn_path` and the energy.
A template draw is exactly such a task, so this module only shapes it and maps
the answer; the live v30 worker path is untouched.

The result carries the full CP2K output of the run (energy, forces, gap,
magnetic moment and physical observables). A remote master still re-runs CP2K
and treats these numbers as telemetry only; the master of the same computer
trusts its own worker and writes the block from them without a second run.
"""

import math
import re
import threading
import time
from typing import cast

from ..protocol import consensus

DEFAULT_EPS_SCF = cast(float, consensus.CP2K_PROFILE["eps_scf"])

# SCF progress lines: step, conv, energy and, when CP2K prints it, the time
# spent on the step (the trailing column after the energy change).
_STEP_RE = re.compile(
    r"\|\s*(\d+)\s+([0-9.eE+-]+)\s+(-?[0-9.eE+-]+)"
    r"(?:\s+-?[0-9.eE+-]+\s+([0-9.]+))?")
# CP2K prints this when the SCF converged. The step lines stop there, but the
# template run is not over: forces, the local check and a possible retry remain.
_CONVERGED_RE = re.compile(r"SCF run converged in\s+\d+\s+steps")
STALL_STEPS = 25          # SCF steps at one energy with the threshold unmet
CONV_STALL_STEPS = 15     # steps without a 2% improvement of conv
# A convergence measure that grows for this many steps IN A ROW is a
# divergence, whatever the energy does: the residual moves away from the
# solution and the rung will not finish (live 2026-12-24: ot_diis_full rose
# ~2% per step for 19 steps while the energy still fell, and the run would
# have sat until the 5400 s deadline).
CONV_RISING_STEPS = 5
ENERGY_PROGRESS_TOL = 1.0e-4  # Ha: steady descent over the window is progress
ESTIMATE_AFTER_STEPS = 5  # extrapolate the convergence speed from this many steps
# The projection rate is taken from the last RECENT_WINDOW_STEPS steps, not
# from the first step of the rung: the average over the whole rung is
# optimistic on the tail (live 2026-12-25 Cu6 2D: steps 1-30 decayed fast,
# the last 5 steps only 0.94x each, yet the average predicted 7-8 steps left
# instead of ~24 and let baseline run to 4340 s of 5400 s).
RECENT_WINDOW_STEPS = 10
SCF_POST_CHECK_STEPS = 3  # the local 3-step check runs after the SCF: same cost
# v32 (2026-12-20): 5400 s, not 2700. The CUTOFF 600 Ry / pad 5 A profile
# costs ~2.8x the grid points of v31; the known heavy 3D closures (Fe3
# ~1500 s, Fe2O3 n=10 ~1650 s at 400 Ry) scale to ~4200-4700 s. The
# deadline only bounds the ceiling: the projection below cancels a run
# that cannot finish early.
DEADLINE_SEC = 5400       # a template run that outlives this is abandoned
# After a WFN restart the residual jumps, so the projection stats are reset
# and extrapolated from the post-restart steps only (restart_projection()).
# No grace window: the projection is logged and applied from the first
# ESTIMATE_AFTER_STEPS (5-step) window after the restart, so the panel shows
# its live progress line even on short resumed runs (2026-12-24).
# The projection is an extrapolation and can be wrong near convergence. When
# at least FINAL_STRETCH of the SCF itself is behind us, the last part is
# finished even if it crosses the deadline; the progress is measured over the
# SCF part only (elapsed / (elapsed + SCF time left)), because the local
# 3-step check is fixed overhead and must not disqualify an almost-converged
# SCF (live 2026-12-25: 5227 s spent, ~3 SCF steps left, projected 6238 s ->
# SCF progress 91%, but 84% with the check counted). A run that is clearly
# hung is still stopped: after the deadline a projection that wants another
# full deadline (or twice the deadline already spent) is cancelled regardless.
FINAL_STRETCH = 0.90
FINAL_STRETCH_CAP = 1.5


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
                 eps_scf: float = DEFAULT_EPS_SCF,
                 deadline_sec: float = DEADLINE_SEC,
                 estimate_steps: int = ESTIMATE_AFTER_STEPS,
                 on_step=None) -> None:
        self._logger = logger
        self._cancel = cancel
        self._on_step = on_step
        self._stall = max(3, int(stall_steps))
        self._conv_stall = max(5, int(conv_steps))
        self._last_energy = None
        self._same = 0
        self._last_conv = None
        self._no_progress = 0
        self._conv_rising = 0
        self._energies: list[float] = []
        self._eps = max(float(eps_scf), 1e-12)
        self._deadline = float(deadline_sec)
        self._budget = self._deadline   # effective budget from the start (s)
        self._tail = False              # SCF converged: local check tail only
        self._phase_deadline = self._deadline
        self._estimate_after = max(2, int(estimate_steps))
        self._first_conv: float | None = None
        self._convs: list[float] = []       # recent conv values (rate window)
        self._steps_seen = 0
        self._total_step_time = 0.0
        self._last_line_at = time.monotonic()
        self._run_started = time.monotonic()
        self._phase_deadline = self._deadline
        self._patient = False
        self._patient_until: float | None = None

    def __getattr__(self, name):
        return getattr(self._logger, name)

    def set_phase(self, fraction: float | None) -> None:
        """Cap the current rung at a cumulative share of the full deadline."""
        if fraction is None:
            self._phase_deadline = self._deadline
            return
        try:
            frac = max(0.01, min(1.0, float(fraction)))
        except (TypeError, ValueError):
            frac = 1.0
        self._phase_deadline = self._deadline * frac

    def set_patient(self, patient: bool,
                    patient_until: float | None = None) -> None:
        """Let this rung run as long as it can still finish by the deadline.

        A phase share is meant to reserve time for the fallback rungs. A
        productive rung whose projected finish is before the FULL deadline
        should not be killed at its phase while the remaining time is too
        short to start a fallback usefully: the Fe2O3 FULL_ALL rung was
        cancelled 43 s before its estimated finish. Patient rungs compare
        the projection with the full deadline (or `patient_until` of it,
        v32: a capped patient rung leaves time for the smear/CG rungs);
        the phase cap still stops every other rung.
        """
        self._patient = bool(patient)
        self._patient_until = (None if patient_until is None
                               else float(patient_until))

    def reset(self) -> None:
        """Start a new SCF ladder rung: same run deadline, fresh step stats."""
        self._last_energy = None
        self._same = 0
        self._last_conv = None
        self._no_progress = 0
        self._conv_rising = 0
        self._energies = []
        self._first_conv = None
        self._convs = []
        self._steps_seen = 0
        self._total_step_time = 0.0
        self._last_line_at = time.monotonic()

    def set_eps(self, eps_scf: float) -> None:
        """Use the eps_scf of the current attempt (retry 1e-6, not 1e-5)."""
        try:
            value = float(eps_scf)
        except (TypeError, ValueError):
            value = self._eps
        self._eps = max(value, 1e-12)

    def restart_projection(self) -> None:
        """Fresh projection stats after a WFN restart.

        The first SCF steps after SCF_GUESS RESTART show a residual jump, so
        the extrapolation starts from the post-restart steps only. There is
        no grace window: the projection is logged and applied from the first
        ESTIMATE_AFTER_STEPS window. The deadline itself is not extended
        (`_run_started` stays at the template start).
        """
        self.reset()

    def finish_tail(self) -> bool:
        """The SCF has converged: finish the local check past the deadline.

        Once the SCF has converged, the remaining work is the fixed local
        3/6-step restart check (its own CP2K: startup + steps) and, when the
        check says the state is not stationary, an eps/10 retry and a second
        check. That tail belongs to a finished SCF and must not be killed by
        the template deadline: live 2026-12-30 Cu11 converged in 57 steps at
        4831 s, the check ended 94 s before the 5400 s deadline, and the
        retry was killed by the timer - 80 minutes of SCF thrown away (the
        same for Cu12 on 2026-12-29). Move the hard deadline out to the
        FINAL_STRETCH_CAP (1.5x the deadline from the template start) and
        compare the projection with that budget; the stall/rising guards and
        the relevance monitor stay active.

        Idempotent; returns True when the tail budget is active.
        """
        if self._tail:
            return True
        if self._cancel.is_set():
            return False
        self._tail = True
        self._budget = self._deadline * FINAL_STRETCH_CAP
        target = self._run_started + self._budget
        current = float(getattr(self._cancel, "deadline_at", 0.0) or 0.0)
        grace = max(0.0, target - current)
        if grace > 0:
            setattr(self._cancel, "deadline_at", target)
        self._logger.info(
            f"SCF converged: finishing the local check past the "
            f"{self._deadline:.0f} s deadline (tail budget {self._budget:.0f} s"
            + (f", +{grace:.0f} s grace" if grace > 0 else "") + ")")
        return True

    def info(self, message, *args, **kwargs):
        self._logger.info(message, *args, **kwargs)
        text = str(message)
        if not self._tail and _CONVERGED_RE.search(text):
            self.finish_tail()
            return
        match = _STEP_RE.search(text)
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
        step_time = None
        if match.group(4) is not None:
            try:
                step_time = float(match.group(4))
            except ValueError:
                step_time = None
        now = time.monotonic()
        if step_time is None:
            # No time column (tests, another CP2K format): wall-clock delta.
            step_time = max(0.0, now - self._last_line_at)
        if conv is not None:
            self._last_line_at = now
            self._steps_seen += 1
            self._total_step_time += max(0.0, step_time)
            self._convs.append(conv)
            if len(self._convs) > RECENT_WINDOW_STEPS + 2:
                del self._convs[:len(self._convs) - (RECENT_WINDOW_STEPS + 2)]
            if self._on_step is not None:
                try:
                    self._on_step()
                except Exception as e:  # noqa: BLE001 - keep counting steps
                    self._logger.info(f"SCF step hook failed: {e}")
            if self._first_conv is None and conv > 0:
                self._first_conv = conv
            # The convergence measure grew from step to step for
            # CONV_RISING_STEPS in a row: the SCF is moving away from the
            # solution (not a DIIS wobble, which returns). Cancel the rung and
            # let the ladder try the next algorithm instead of waiting for the
            # deadline.
            if self._last_conv is not None and conv > self._last_conv:
                self._conv_rising += 1
            else:
                self._conv_rising = 0
            if (self._conv_rising >= CONV_RISING_STEPS
                    and not self._cancel.is_set()):
                self._logger.warning(
                    f"SCF convergence is rising for {self._conv_rising} steps "
                    f"in a row (conv {self._last_conv:.2e} -> {conv:.2e}) - "
                    f"cancelling the run")
                self._cancel.reason = "scf_rising"
                self._cancel.set()
                return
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
            self._check_projection(conv)
            if self._cancel.is_set():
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

    def _check_projection(self, conv: float) -> None:
        """Cancel a run that cannot converge before the worker's deadline.

        Every ESTIMATE_AFTER_STEPS SCF steps (5, 10, 15, ...) the log-decay
        of the convergence measure over the last RECENT_WINDOW_STEPS steps is
        extrapolated to eps_scf. The recent window notices a slowing tail that
        the average over the whole rung hides. The projected finish includes
        the local 3-step check, which costs about three SCF steps. A run that
        is projected to miss the deadline is stopped early: the remaining time
        cannot produce a result. A non-falling rate is left to the
        stall/plateau guard (OT SD can wobble before DIIS resumes).
        """
        n = self._steps_seen
        if n < self._estimate_after or n % self._estimate_after != 0:
            return
        if self._first_conv is None or conv <= self._eps or conv <= 0 \
                or self._first_conv <= 0:
            return
        if self._total_step_time <= 0 or self._deadline <= 0:
            return
        window_steps = min(RECENT_WINDOW_STEPS, n - 1)
        if window_steps <= 0:
            return
        if len(self._convs) >= window_steps + 1:
            anchor = self._convs[-1 - window_steps]
        else:
            anchor = self._first_conv
        if anchor <= 0:
            return
        rate = (math.log(conv) - math.log(anchor)) / window_steps
        avg_step = self._total_step_time / n
        if rate >= 0:
            self._logger.info(
                f"SCF projection after {n} steps: conv {conv:.2e}, "
                f"average rate is not negative - no ETA yet")
            return
        remaining = math.log(self._eps / conv) / rate
        if remaining < 0:
            remaining = 0.0
        left_steps = (remaining + SCF_POST_CHECK_STEPS) * avg_step
        elapsed = max(max(0.0, time.monotonic() - self._run_started),
                      self._total_step_time)
        projected = elapsed + left_steps
        # Phase shares (and a patient rung's cap) only say when a fallback
        # should ideally start. They must NEVER kill a run whose projected
        # finish still fits the FULL deadline: live 2026-12-21 a Cu4 baseline
        # with 7 steps left was cancelled at its 45% phase share (2430 s of
        # 5400 s, projected 2567 s), throwing away 30 minutes of CP2K.
        budget = self._budget
        phase_cap = budget
        if self._patient:
            if self._patient_until is not None:
                cap = max(0.0, min(1.0, float(self._patient_until)))
                phase_cap = min(budget, self._deadline * cap)
        else:
            phase_cap = min(budget, self._phase_deadline)
        eta = int(time.time() + left_steps)
        deadline_txt = (
            f"{budget:.0f} s tail budget ({self._deadline:.0f} s deadline)"
            if self._tail else f"{self._deadline:.0f} s deadline")
        self._logger.info(
            f"SCF projection after {n} steps: conv {anchor:.2e} -> "
            f"{conv:.2e} (last {window_steps} step(s)), "
            f"~{remaining:.0f} more steps, "
            f"elapsed {elapsed:.0f} s, left {left_steps:.0f} s, "
            f"eta {eta}, estimated {projected:.0f} s of the "
            f"{deadline_txt} (phase {phase_cap:.0f} s)")
        # Progress of the SCF itself: the 3-step check after it is fixed
        # overhead. A nearly converged SCF (progress >= FINAL_STRETCH) gets
        # the last part even past the deadline; the check must not push an
        # SCF that is 91% done below the grace threshold.
        scf_left = remaining * avg_step
        progress = elapsed / (elapsed + scf_left) if elapsed + scf_left > 0 else 0.0
        window_passed = elapsed >= budget
        if window_passed and (left_steps >= budget
                              or elapsed >= 2.0 * budget):
            # The gate above is already past and the extrapolation wants as
            # much time again: oscillation near convergence or a divergence,
            # not a finish. Cancel regardless of the progress.
            self._logger.warning(
                f"SCF looks hung: {elapsed:.0f} s spent (deadline "
                f"{self._deadline:.0f} s) and the projection still wants "
                f"{left_steps:.0f} s (~{remaining:.0f} more steps) - "
                f"cancelling regardless")
            setattr(self._cancel, "reason", "estimate")
            self._cancel.set()
            return
        if phase_cap < projected <= budget:
            self._logger.info(
                f"SCF projection is past its phase share ({phase_cap:.0f} s) "
                f"but still fits the {deadline_txt} - "
                f"continuing")
        if projected > budget:
            if self._tail:
                # A converged SCF: the retry continues the state to a tighter
                # eps so the local check passes. Never cancel by projection;
                # the stall guards and the hard tail deadline still apply.
                self._logger.info(
                    f"SCF projection is {progress:.0%} done: the local check "
                    f"tail continues (budget {budget:.0f} s) - not cancelling")
                return
            if progress >= FINAL_STRETCH:
                # Almost done by the projection itself: do not throw the work
                # away because the estimate crosses the deadline. Move the
                # hard deadline just enough for the remaining part (capped).
                now = time.monotonic()
                cap = self._run_started + self._deadline * FINAL_STRETCH_CAP
                target = min(now + max(left_steps * 1.25 + 60.0, 60.0), cap)
                current = float(getattr(self._cancel, "deadline_at", 0.0)
                                or 0.0)
                if target > current:
                    setattr(self._cancel, "deadline_at", target)
                grace = max(0.0, target - now)
                self._logger.info(
                    f"SCF projection is {progress:.0%} done: finishing the "
                    f"last part past the deadline (up to {grace:.0f} s grace)")
                return
            self._logger.warning(
                f"SCF is projected to miss the deadline ({projected:.0f} s > "
                f"{self._deadline:.0f} s: conv {conv:.2e} -> "
                f"{self._eps:.1e}, {remaining:.0f} more steps at "
                f"{avg_step:.1f} s/step, {elapsed:.0f} s already spent) - "
                f"cancelling the run")
            setattr(self._cancel, "reason", "estimate")
            self._cancel.set()


def compute_with_runner(run_task, cfg, logger,
                        deadline_sec: float | None = None,
                        stall_steps: int = STALL_STEPS,
                        estimate_steps: int = ESTIMATE_AFTER_STEPS,
                        relevance=None, should_cancel=None):
    """Build `compute(template, species, points)` over a worker's run_task.

    cfg is the physics of the offer: a dict, or a callable returning it (the
    runner remembers the cfg that came with the template it took).
    deadline_sec=None reads the worker's local template_deadline_sec (from
    worker.json) and falls back to DEADLINE_SEC.
    """

    def compute(template: dict, species, points) -> dict:
        run_cfg = cfg() if callable(cfg) else cfg
        profile = template.get("cp2k_params") if isinstance(template, dict) else None
        if isinstance(profile, dict) and isinstance(run_cfg, dict):
            # v3: the profile inside the template hash is the physics; the
            # master's task_cfg is guidance and cannot override it.
            merged = dict(run_cfg)
            merged.update(profile)
            # max_scf is a legacy consensus/profile field (kept in the block
            # header for format compatibility): it is NOT a worker stopping
            # rule any more. Drop it from the local run; CP2K gets the
            # non-binding SCF_STEP_CEILING in cp2k_input unless a preparation
            # rung explicitly sets its own small cap.
            merged.pop("max_scf", None)
            merged["_cp2k_profile"] = dict(profile)
            run_cfg = merged
        deadline = deadline_sec
        if deadline is None:
            try:
                deadline = float(run_cfg.get("template_deadline_sec")
                                 or DEADLINE_SEC)
            except (TypeError, ValueError):
                deadline = float(DEADLINE_SEC)
        if float(deadline) <= 0:
            deadline = float(DEADLINE_SEC)
        deadline = float(deadline)
        template_hash = str(template.get("template_hash") or "")
        task = {"struct_id": f"t{template_hash[:12]}",
                "n_atoms": int(template["n_atoms"]),
                "dim": int(template.get("dim") or 3),
                "geometry": points, "species": list(species),
                "seed": None}
        cancel = threading.Event()
        setattr(cancel, "deadline_at", time.monotonic() + deadline)
        setattr(cancel, "deadline_expired", False)
        timer_box: dict = {}

        def _expire():
            # The deadline can be moved further out by the final-stretch rule
            # below: wait for the new moment instead of killing the run.
            remaining = float(getattr(cancel, "deadline_at", 0.0) or 0.0) \
                - time.monotonic()
            if remaining > 0.05:
                t = threading.Timer(remaining, _expire)
                t.daemon = True
                timer_box["timer"] = t
                t.start()
                return
            setattr(cancel, "deadline_expired", True)
            setattr(cancel, "reason", "deadline")
            cancel.set()

        timer = threading.Timer(deadline, _expire)
        timer.daemon = True
        timer_box["timer"] = timer
        timer.start()
        try:
            eps_scf = float(run_cfg.get("eps_scf") or DEFAULT_EPS_SCF)
        except (TypeError, ValueError):
            eps_scf = DEFAULT_EPS_SCF
        monitor = None
        if relevance is not None:
            from .relevance import RelevanceMonitor
            monitor = RelevanceMonitor(template, relevance, logger, cancel)
        watch = _StallWatch(logger, cancel, stall_steps, eps_scf=eps_scf,
                            deadline_sec=deadline,
                            estimate_steps=estimate_steps,
                            on_step=(monitor.step if monitor else None))
        guarded = dict(run_cfg) if isinstance(run_cfg, dict) else run_cfg
        if isinstance(guarded, dict):
            guarded["scf_guard_progress"] = True
        stop_reset = threading.Event()
        reset_thread = None
        if should_cancel is not None:
            def _watch_reset() -> None:
                while not stop_reset.wait(1.0):
                    if cancel.is_set():
                        return
                    try:
                        why = should_cancel()
                    except Exception as e:  # noqa: BLE001 - a hook is not fatal
                        logger.info(f"Reset hook failed: {type(e).__name__}: {e}")
                        why = None
                    if why:
                        setattr(cancel, "reason", "user_reset")
                        cancel.set()
                        return
            reset_thread = threading.Thread(target=_watch_reset, daemon=True)
            reset_thread.start()
        try:
            ok, data = run_task(task, guarded, watch, cancel=cancel)
        finally:
            stop_reset.set()
            if reset_thread is not None:
                reset_thread.join(timeout=1.0)
            timer_box["timer"].cancel()
            if monitor is not None:
                monitor.stop()
        data = data or {}
        if not ok or data.get("error"):
            kind = data.get("reason_kind")
            reason = str(getattr(cancel, "reason", "") or "")
            if reason in ("scf_stall", "scf_plateau", "scf_rising"):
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
                "energy_hartree": data.get("energy_hartree"),
                "forces_ev_ang": data.get("forces_ev_ang"),
                "gap": data.get("gap"),
                "mag": data.get("mag"),
                "props": data.get("props") or {},
                "e_isolated_atom": e_iso,
                "scf": data.get("scf"),
                "scf_steps": data.get("scf_steps")}

    return compute
