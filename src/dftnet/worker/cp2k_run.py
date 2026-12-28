#!/usr/bin/env python3
"""Starting CP2K: argv/env, version and build fingerprint, the run loop.

The run loop is the worker's only place that starts a process. It streams the
CP2K output into the log, detects a diverging SCF, turns a timeout or OOM into
the right failure kind, and retries once with SCALAPACK when this build's ELPA
kernel crashes. The diagonalisation library is execution, not consensus: the
converged numbers do not depend on it.
"""

import os
import re
import signal
import subprocess
import threading
import time

from .cp2k_input import _num

# Divergence detector. The residual must have GROWN and STAYED GROWN for
# SCF_CONFIRM_STEPS consecutive steps. A lone spike after a flat plateau is OT
# switching its step while the energy keeps improving, not divergence: killing
# there threw away ten minutes of a Cu3 run (t00010, 2026-12-07, residual
# 8.41e-06 -> 1.24e-04 in one step, E still going down).
SCF_STALL_WINDOW = 10
SCF_GROWTH_FACTOR = 2.0
SCF_CONFIRM_STEPS = 3
# A creep that doubles over 40 steps never doubles in 10, so the short window
# misses a slow runaway. It is still divergence when the energy gets worse.
SCF_LONG_WINDOW = 40
# The energy of a healthy OT tail keeps going down; "worse" must be visible
# above the numerical noise (~1e-6 Ha per step).
SCF_ENERGY_RISE_TOL = 1.0e-5


def _energy_worse(energies, window) -> bool:
    """The current energy is above the best of the last `window` entries."""
    if not energies or len(energies) < window:
        return False
    best = min(energies[-window:])
    return energies[-1] > best + SCF_ENERGY_RISE_TOL


def scf_diverged(history, energies=None) -> bool:
    """Residual moved away from its level instead of oscillating around it.

    base is the residual SCF_STALL_WINDOW steps back; the short rule fires when
    the last SCF_CONFIRM_STEPS values are all above base * SCF_GROWTH_FACTOR.
    A single spike (or a spike followed by a return) does not count, and a flat
    tail with a falling energy does not count either - max_scf/timeout bound
    those runs.

    With `energies` (the driver always passes them) the growth must be confirmed
    by a worse energy: a residual spike while the energy still improves is OT
    taking a step, not divergence. The long rule catches a residual that doubles
    over SCF_LONG_WINDOW steps with the energy degrading - a slow runaway the
    short window cannot see.
    """
    if len(history) <= SCF_STALL_WINDOW:
        return False
    base = history[-SCF_STALL_WINDOW - 1]
    if base <= 0:
        return False
    tail = history[-SCF_CONFIRM_STEPS:]
    if all(v > base * SCF_GROWTH_FACTOR for v in tail):
        if energies is None or _energy_worse(energies, SCF_STALL_WINDOW):
            return True
    if len(history) > SCF_LONG_WINDOW:
        base_long = history[-SCF_LONG_WINDOW - 1]
        if (base_long > 0
                and history[-1] > base_long * SCF_GROWTH_FACTOR
                and min(history[-SCF_CONFIRM_STEPS:]) > base_long):
            if energies is None or _energy_worse(energies, SCF_LONG_WINDOW):
                return True
    return False


def _cpu_count() -> int:
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:
        return os.cpu_count() or 1


def cp2k_threads(cfg: dict) -> int:
    """OMP threads per rank: explicit, or all available cores / ranks."""
    ranks = int(_num(cfg, "mpi_ranks") or 0)
    if ranks <= 0:
        ranks = 1
    threads = int(_num(cfg, "omp_threads") or 0)
    if threads <= 0:
        threads = max(1, _cpu_count() // max(1, ranks))
    return max(1, threads)


def cp2k_argv(cfg: dict) -> list:
    """
    CP2K launch command taking mpi_ranks and the launcher into account.

    cp2k.psmp is an MPI binary: 1 rank x N threads scales poorly on FFT,
    but mpirun in the container sometimes does not exit after CP2K, so 1 by default.

    launcher (worker.json -> cp2k.launcher):
      auto / empty - direct cp2k, or mpirun -np N when mpi_ranks > 1;
      srun         - srun -n N --cpus-per-task T cp2k (SLURM allocation);
      mpirun / mpiexec - mpirun -np N cp2k;
      aprun / jsrun - aprun -n N -d T / jsrun -n N -c T cp2k.
    A command that already names a launcher is used as is (never doubled).
    """
    cmd = str(cfg.get("cp2k_cmd") or "cp2k").split()
    if not cmd:
        cmd = ["cp2k"]
    ranks = int(_num(cfg, "mpi_ranks") or 0)
    if ranks <= 0:
        ranks = 1
    exe = os.path.basename(cmd[0])
    # On a cluster the launch goes through SLURM/an MPI launcher: no prefix needed.
    launchers = ("mpirun", "mpiexec", "srun", "aprun", "jsrun")
    launcher = str(cfg.get("launcher") or "").strip().lower()
    if launcher in ("", "auto", "none"):
        launcher = ""
    if launcher not in ("", "mpirun", "mpiexec", "srun", "aprun", "jsrun"):
        raise ValueError(f"launcher: unsupported value {launcher!r}")
    if launcher and not exe.startswith(launchers):
        threads = cp2k_threads(cfg)
        if launcher == "srun":
            return ["srun", "-n", str(ranks),
                    "--cpus-per-task", str(threads)] + cmd
        if launcher in ("mpirun", "mpiexec"):
            return [launcher, "-np", str(ranks)] + cmd
        if launcher == "aprun":
            return ["aprun", "-n", str(ranks), "-d", str(threads)] + cmd
        return ["jsrun", "-n", str(ranks), "-c", str(threads)] + cmd
    if ranks > 1 and not exe.startswith(launchers):
        cmd = ["mpirun", "-np", str(ranks)] + cmd
    return cmd


def cp2k_env(cfg: dict) -> dict:
    env = os.environ.copy()
    env["OMP_NUM_THREADS"] = str(cp2k_threads(cfg))
    return env


SHM_DIR = "/dev/shm"
_MPICH_SHM_RE = re.compile(r"^mpich_shm_([0-9a-fA-F]+)_\d+$")


def _cp2k_pid_alive(pid: int) -> bool:
    """True when `pid` is a live CP2K (or MPI launcher) process."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmd = f.read().lower()
    except OSError:
        return False
    return b"cp2k" in cmd or b"mpi" in cmd


def cleanup_stale_mpich_shm(shm_dir: str = SHM_DIR) -> int:
    """Remove MPICH shared-memory segments whose owner process is gone.

    CP2K is built against MPICH and creates about 1.1 MB in
    /dev/shm/mpich_shm_<pid_hex>_<rank> per run. A killed process (cancel,
    timeout, OOM, an update restart) leaves the segment behind; Docker's
    default 64 MB /dev/shm fills after ~58 leaks, and then CP2K dies with
    SIGBUS in MPI_Init (signal 7, logged as "likely OOM") before reading its
    input. The name carries the PID: a segment whose process is gone (or whose
    PID now belongs to something that is not CP2K/MPI) is stale. Live CP2K
    segments are never touched, so several workers may share one node.
    Returns the number of removed files.
    """
    removed = 0
    try:
        names = os.listdir(shm_dir)
    except OSError:
        return 0
    for name in names:
        m = _MPICH_SHM_RE.match(name)
        if not m:
            continue
        pid = int(m.group(1), 16)
        if _cp2k_pid_alive(pid):
            continue
        try:
            os.unlink(os.path.join(shm_dir, name))
            removed += 1
        except OSError:
            removed += 0  # raced with its process or another cleanup
    return removed


_CP2K_VERSION_CACHE: dict[str, str] = {}


def cp2k_version(cfg: dict) -> str:
    """CP2K version (for the block header). Started once at startup."""
    base = str(cfg.get("cp2k_cmd") or "cp2k").split()
    if not base:
        return "unknown"
    key = " ".join(base)
    cache = globals().setdefault("_CP2K_VERSION_CACHE", {})
    if key in cache:
        return cache[key]
    cleanup_stale_mpich_shm()
    for flag in ("--version", "-v"):
        try:
            out = subprocess.run(base + [flag], capture_output=True, text=True,
                                 timeout=60, env=cp2k_env(cfg)).stdout or ""
        except Exception:  # noqa: BLE001
            continue
        m = re.search(r"CP2K version\s+(\S+)", out)
        if m:
            cache[key] = m.group(1)
            return m.group(1)
    return "unknown"


# ---------- CP2K build fingerprint ----------
# A string like "cp2k/cp2k:<tag>@sha256:<digest>" - the build the node computes
# with. Another build (MPI/flags/cores) means different arithmetic and a
# different log format, so the fingerprint is written to header.json and checked
# at startup. Blocks are verified by recomputation, not by this string: the list
# below is "builds this node accepts". Adding a build does not fork the chain;
# removing the build the network runs on does.
CP2K_BUILD_CPU = ("cp2k/cp2k:2026.2_mpich_generic_psmp"
                  "@sha256:28e35f63a5253b95cc0f50e786370669185ad9f58eacacf33170cb1257216f36")
# There is no CUDA P100 image for 2026.x (the newest is 2025.1); the GPU node
# runs it, and blocks of either build verify by recomputation.
CP2K_BUILD_GPU = ("cp2k/cp2k:2025.1_mpich_generic_cuda_P100_psmp"
                  "@sha256:e2912cc9500a42a08b3e057e383182b96f395b7477c8eb55e93db6e29cb1c2ae")
# The previous pair stays accepted: on Cu2 the 2024.3 and 2026.2 runs agree to
# 1e-6 eV in E, E_iso and the observables (only the log format moved).
CP2K_BUILD_PREV_CPU = ("cp2k/cp2k:2024.3_mpich_generic_psmp"
                       "@sha256:979e011c2ea15a2a56eae16b5f3a2d214142bb74fe644bfb302d366dddc2a443")
CP2K_BUILD_PREV_GPU = ("cp2k/cp2k:2024.3_mpich_generic_cuda_P100_psmp"
                       "@sha256:e18b06ef11df6593b88f4cc35e52678b80e9edebfc56de70e7bc5e3215625d3d")
CP2K_BUILD_EXPECTED = (CP2K_BUILD_CPU, CP2K_BUILD_GPU,
                       CP2K_BUILD_PREV_CPU, CP2K_BUILD_PREV_GPU)


def cp2k_build(cfg: dict | None = None) -> str:
    """CP2K build fingerprint: CP2K_BUILD from the image (see Dockerfile).

    If the variable is missing (run outside the image or an old image) we return
    the version with a marker: the block writes it as is, and the master warns.
    """
    env = os.environ.get("CP2K_BUILD", "").strip()
    if env:
        return env
    return f"{cp2k_version(cfg or {})} (build not specified)"


def cp2k_build_identified(build: str) -> bool:
    """The build is identified: CP2K_BUILD with a digest was set in the image."""
    return "@sha256:" in str(build or "")


# Builds the node accepts as "its own" network. The standard list is the two
# project images (CPU/GPU), but a private cluster is usually built from its own
# Dockerfile: its digest is unknown to anyone until it is listed here.
# CP2K_ALLOW_BUILD=a@sha256:...,b@sha256:...   (comma/semicolon separated)
# CP2K_ALLOW_BUILD=*                          (any identified build)
BUILD_ALLOW_ENV = ("CP2K_ALLOW_BUILD", "MASTER_ALLOW_BUILD", "WORKER_ALLOW_BUILD")


def allowed_builds_extra() -> tuple:
    """Additional builds from the environment (CP2K_ALLOW_BUILD and synonyms)."""
    extra = []
    for name in BUILD_ALLOW_ENV:
        raw = os.environ.get(name, "")
        extra += [x.strip() for x in re.split(r"[,;\s]+", raw) if x.strip()]
    return tuple(extra)


def cp2k_build_allowed(build: str) -> bool:
    """The node considers the build its own: standard, from CP2K_ALLOW_BUILD or "any".

    This is the NODE's decision, not consensus: blocks of one chain must still be
    computed by one build (chain.verify_chain), and comparing different chains is
    pointless - each has its own dataset.
    """
    text = str(build or "")
    if text in CP2K_BUILD_EXPECTED:
        return True
    extra = allowed_builds_extra()
    if "*" in extra or "any" in extra:
        return bool(text) and (cp2k_build_identified(text)
                               or "build not specified" in text)
    return text in extra




# ---------- CP2K launch (worker) ----------
def _emit(cfg: dict, text: str):
    """CP2K progress: to a callback (worker log) or stdout."""
    cb = cfg.get("progress")
    if callable(cb):
        cb(text)
    else:
        print(text, flush=True)


def _kill_and_reap(proc) -> None:
    """Kill the CP2K child and wait for it: an unwaited child stays a zombie."""
    try:
        proc.kill()
    except Exception:  # noqa: BLE001 - already gone
        pass
    try:
        proc.wait(timeout=30)
    except Exception:  # noqa: BLE001 - the init process will reap it
        pass


def _run_cp2k_once(inp_file, out_file, timeout, workdir, cfg: dict,
                   kill_info: dict | None = None,
                   cancel: threading.Event | None = None):
    """
    Returns (is_cp2k_error, returncode).
    - returncode > 0: CP2K internal error (mark the structure as failed).
    - returncode < 0: system error (SIGKILL/OOM), the structure must NOT be marked.
    - Timeout/SCF divergence: return (True, -1).
    - Success: (False, 0).

    An optional kill_info dict is filled with the kill reason: "timeout" or
    "diverged". Timeout is a property of the machine and worker settings,
    divergence is a property of the run; the worker passes this to the master (audit 18, A18-H1).
    """
    interesting = re.compile(
        r"(SCF run converged|ENERGY\||ABORT|WARNING|error|Error|"
        r"GEO_OPT|step number|Informations at step)"
    )

    scf_step_re = re.compile(
        r"^\s*(\d+)\s+OT\s+(\S+)\s+([\d.Ee+-]+)\s+([\d.]+)\s+"
        r"([\d.Ee+-]+)\s+(-?\d+\.\d+)\s+(-?[\d.Ee+-]+)"
    )
    # Diagonalisation + smearing SCF table (Broy./Diag., Kerker/Diag.,
    # P_Mix/Diag., NoMix/Diag.): step, method, alpha, time, conv, E, change.
    # Some CP2K builds glue the alpha to the method without a space
    # ("Kerker/Diag.0.50E-01"), hence \s* after the method.
    scf_diag_re = re.compile(
        r"^\s*(\d+)\s+\S+/Diag\.\s*([\d.Ee+-]+)\s+([\d.]+)\s+"
        r"([\d.Ee+-]+)\s+(-?\d+\.\d+)\s+(-?[\d.Ee+-]+)"
    )

    with open(out_file, "w", encoding="utf-8", errors="replace") as fout:
        removed = cleanup_stale_mpich_shm()
        if removed:
            _emit(cfg, f"    | freed /dev/shm: removed {removed} stale "
                       f"MPICH segment(s)")
        try:
            proc = subprocess.Popen(
                cp2k_argv(cfg) + ["-i", os.path.basename(inp_file)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, cwd=workdir, env=cp2k_env(cfg),
                encoding="utf-8", errors="replace",
            )
        except FileNotFoundError:
            _emit(cfg, f"    ! ERROR: command '{cfg['cp2k_cmd']}' not found in PATH.")
            return (False, -2)

        # A long CP2K run is bound to the head of the chain. The worker sets
        # `cancel` when the master's head moves; kill the child instead of
        # burning minutes on a state the master will reject as stale.
        if cancel is not None:
            def _watch_cancel():
                while proc.poll() is None:
                    if cancel.wait(1.0):
                        if kill_info is not None:
                            kill_info["cancelled"] = True
                            kill_info["cancel_reason"] = str(
                                getattr(cancel, "reason", "") or "cancel")
                        _kill_and_reap(proc)
                        return
            threading.Thread(target=_watch_cancel, daemon=True,
                             name="cp2k-cancel").start()

        # Pause: the MACE pipeline (and only it, cfg["pause_file"]) can stop
        # and resume the child with SIGSTOP/SIGCONT while its flag file exists.
        # The paused time is not counted against the timeout: a pause of any
        # length must not turn into a TIMEOUT kill after resume.
        paused = {"total": 0.0}
        pause_file = cfg.get("pause_file")
        if pause_file:
            def _watch_pause():
                paused_at = None
                while proc.poll() is None:
                    want = os.path.exists(str(pause_file))
                    if want and paused_at is None:
                        try:
                            os.kill(proc.pid, signal.SIGSTOP)
                        except OSError as e:
                            _emit(cfg, f"    ! WARN: could not pause CP2K: {e}")
                            return
                        paused_at = time.time()
                        _emit(cfg, "    | paused: CP2K is stopped by the panel")
                    elif not want and paused_at is not None:
                        paused["total"] += time.time() - paused_at
                        try:
                            os.kill(proc.pid, signal.SIGCONT)
                        except OSError as e:
                            _emit(cfg, f"    ! WARN: could not resume CP2K: {e}")
                        paused_at = None
                        _emit(cfg, "    | resumed: CP2K continues from the "
                                   f"same state ({int(paused['total'])} s paused)")
                    time.sleep(0.5)
                if paused_at is not None:
                    paused["total"] += time.time() - paused_at
            threading.Thread(target=_watch_pause, daemon=True,
                             name="cp2k-pause").start()

        def _active_elapsed() -> float:
            """Wall time since the start minus the time CP2K was paused."""
            return time.time() - start_time - paused["total"]

        start_time = time.time()
        last_print = start_time
        scf_header_shown = False
        # The stall/projection guard reads these progress lines through the
        # worker logger. verbose_cp2k=false must not blind it.
        show_progress = bool(cfg.get("verbose_cp2k")
                             or cfg.get("scf_guard_progress"))

        scf_convergence_history = []
        scf_energy_history: list[float] = []
        last_lines = []

        try:
            for line in proc.stdout:
                fout.write(line)
                fout.flush()

                last_lines.append(line.rstrip())
                if len(last_lines) > 15:
                    last_lines.pop(0)

                # do not print the raw CP2K table header - ours is printed below
                noisy = "Update method" in line or line.strip().startswith("-----")
                if cfg.get("verbose_cp2k") and interesting.search(line) and not noisy:
                    _emit(cfg, f"    | {line.rstrip()}")
                    last_print = time.time()

                m_scf = scf_step_re.match(line)
                m_diag = None if m_scf else scf_diag_re.match(line)
                if m_scf or m_diag:
                    if m_scf:
                        step = int(m_scf.group(1))
                        time_s = float(m_scf.group(4))
                        conv = float(m_scf.group(5))
                        energy = float(m_scf.group(6))
                        change = float(m_scf.group(7))
                        label = "OT"
                    else:
                        step = int(m_diag.group(1))
                        time_s = float(m_diag.group(3))
                        conv = float(m_diag.group(4))
                        energy = float(m_diag.group(5))
                        change = float(m_diag.group(6))
                        label = "Diag"
                    scf_convergence_history.append(conv)
                    scf_energy_history.append(energy)
                    if show_progress:
                        if not scf_header_shown:
                            _emit(cfg, f"    | SCF ({label}): step / convergence / energy")
                            _emit(cfg, f"    | {'step':>4} {'conv':>10} {'E, Ha':>16} "
                                       f"{'dE, Ha':>10} {'t, s':>6}")
                            _emit(cfg, "    | " + "-" * 52)
                            scf_header_shown = True
                        _emit(cfg, f"    | {step:4d} {conv:10.2e} {energy:16.8f} "
                                   f"{change:+10.2e} {time_s:6.1f}")
                        last_print = time.time()

                    # A flat tail (OT/DIIS oscillating around the target) is
                    # NOT divergence: the energy is stable and max_scf/timeout
                    # must stop it. Kill only when the residual grew and stayed
                    # grown - see scf_diverged().
                    if scf_diverged(scf_convergence_history, scf_energy_history):
                        base = scf_convergence_history[-SCF_STALL_WINDOW - 1]
                        recent = scf_convergence_history[-SCF_STALL_WINDOW:]
                        window_e = scf_energy_history[-SCF_LONG_WINDOW:]
                        rise = scf_energy_history[-1] - min(window_e)
                        _emit(cfg, f"    ! SCF DIVERGENCE DETECTED at step {step} "
                                   f"(residual stayed above "
                                   f"{SCF_GROWTH_FACTOR:g}x for {SCF_CONFIRM_STEPS} "
                                   f"steps: {base:.2e} -> {max(recent):.2e}; energy "
                                   f"+{rise:.2e} Ha above its best). Killing CP2K.")
                        if kill_info is not None:
                            kill_info["diverged"] = True
                        _kill_and_reap(proc)
                        return (True, -1)

                active_now = time.time() - paused["total"]
                if active_now - last_print > 60:
                    elapsed = int(active_now - start_time)
                    _emit(cfg, f"    | ... (silent for {elapsed} s, CP2K is running)")
                    last_print = active_now

                if timeout is not None and _active_elapsed() > timeout:
                    _emit(cfg, f"    ! TIMEOUT ({timeout} s) - killing CP2K")
                    if kill_info is not None:
                        kill_info["timeout"] = True
                    _kill_and_reap(proc)
                    return (True, -1)

            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            if kill_info is not None:
                kill_info["timeout"] = True
            _kill_and_reap(proc)
            return (True, -1)

        rc = proc.returncode

        if rc > 0:
            _emit(cfg, f"    ! CP2K exited with code {rc} (internal error).")
            _emit(cfg, "    ! Last output lines:")
            for l in last_lines:
                _emit(cfg, f"      > {l}")
            _emit(cfg, f"    ! Full log saved to: {out_file}")
            return (True, rc)

        if rc < 0:
            if kill_info and kill_info.get("cancelled"):
                why = kill_info.get("cancel_reason") or "cancel"
                _emit(cfg, f"    ! CP2K was stopped by the worker ({why}), "
                           f"not a system error.")
                _emit(cfg, f"    ! Full log saved to: {out_file}")
                return (False, rc)
            sig = -rc
            if sig == signal.SIGBUS:
                why = ("SIGBUS: /dev/shm is full or damaged (MPICH shared "
                       "memory; stale segments are cleaned before the next run)")
            elif sig == signal.SIGKILL:
                why = "SIGKILL: system error, likely OOM"
            else:
                why = f"system error (signal {sig})"
            _emit(cfg, f"    ! CP2K was killed by signal {sig} ({why}).")
            _emit(cfg, "    ! The structure will NOT be marked as failed.")
            for l in last_lines:
                _emit(cfg, f"      > {l}")
            _emit(cfg, f"    ! Full log saved to: {out_file}")
            return (False, rc)

        return (False, 0)




# ---------- High-level API ----------
_ELPA_CRASH = "Setting real_kernel for ELPA failed"


def _elpa_failed(out_file: str) -> bool:
    """True when this build's ELPA kernel broke and CP2K died in the setup."""
    try:
        with open(out_file, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if _ELPA_CRASH in line:
                    return True
    except OSError:
        return False
    return False


def _with_diag_library(inp_file: str, library: str) -> str | None:
    """A copy of the input that pins the diagonalisation library, or None."""
    try:
        text = open(inp_file, "r", encoding="utf-8").read()
    except OSError:
        return None
    if "PREFERRED_DIAG_LIBRARY" in text or "&GLOBAL\n" not in text:
        return None
    alt = inp_file + ".alt"
    with open(alt, "w", encoding="utf-8") as f:
        f.write(text.replace("&GLOBAL\n",
                             f"&GLOBAL\n  PREFERRED_DIAG_LIBRARY {library}\n", 1))
    return alt


def run_cp2k_with_live_log(inp_file, out_file, timeout, workdir, cfg: dict,
                           kill_info: dict | None = None,
                           cancel: threading.Event | None = None):
    """One CP2K run, with a SCALAPACK retry when this build's ELPA crashes.

    The library is an execution setting: it changes the path, not the
    converged numbers. A build whose ELPA kernel fails on some matrix sizes
    (both shipped images do) must not turn that into a task failure.
    """
    cancel_kw = {"cancel": cancel} if cancel is not None else {}
    is_error, rc = _run_cp2k_once(inp_file, out_file, timeout, workdir, cfg,
                                  kill_info, **cancel_kw)
    stopped = bool((kill_info or {}).get("cancelled")
                   or (kill_info or {}).get("diverged"))
    if rc != 0 and not stopped and _elpa_failed(out_file):
        alt = _with_diag_library(inp_file, "SCALAPACK")
        if alt:
            _emit(cfg, "    ! ELPA failed in this build; retrying with SCALAPACK")
            return _run_cp2k_once(alt, out_file, timeout, workdir, cfg,
                                  kill_info, **cancel_kw)
    return is_error, rc


