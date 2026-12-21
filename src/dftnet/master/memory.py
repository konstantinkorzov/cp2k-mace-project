"""Free RAM on this node and how much a verification CP2K run needs.

The master never starts a verification (worker acceptance or a peer block)
without enough free memory: on a small node the master and its local worker
share the same RAM, and a CP2K verification next to the worker's own run goes
over the limit. The kernel OOM-killer then picks one of the two `cp2k`
processes (live 2026-12-21 on the 8 GB nodes: both peers' verifications were
killed with code -9 and the workers' own runs died too). A node without
headroom answers "busy" instead of starting a run that would be killed; the
worker keeps the result and asks another master.

This module reads the system only (no config, no environment). Callers pass
an `available`/`probe` callable when a test or an operator overrides the
probe, and a probe that cannot answer admits the run rather than blocking the
node.
"""

from ..core import log

GiB = 1024 ** 3

# Peak RSS of one CP2K run at the consensus 600 Ry grid: 3.4-4.4 GB on a
# 4-atom Cu cluster and 4.9-5.8 GB on a 10-atom oxide (MEASUREMENTS section
# 20); the grid term grows with cutoff^1.5. The atom term is a conservative
# linear fit with a 20% margin: a run is admitted only when the node can hold
# it next to everything that is already running (the local worker included).
NEED_BASE_BYTES = int(3.0 * GiB)
NEED_PER_ATOM_BYTES = int(0.35 * GiB)
NEED_SAFETY = 1.2
REFERENCE_CUTOFF_RY = 600.0

_CGROUP_FILES = (
    ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
    ("/sys/fs/cgroup/memory/memory.limit_in_bytes",
     "/sys/fs/cgroup/memory/memory.usage_in_bytes"),
)


def cgroup_left_bytes() -> int | None:
    """Bytes left under the container memory limit (None when unlimited)."""
    for max_path, used_path in _CGROUP_FILES:
        try:
            with open(max_path, "r", encoding="utf-8") as f:
                raw = f.read().strip()
        except OSError as e:
            log.event(f"[Master] cgroup memory limit is not readable: {e}",
                      event="memory.cgroup_failed", level="debug",
                      path=max_path)
            continue
        if raw in ("", "max"):
            continue
        try:
            limit = int(raw)
        except ValueError as e:
            log.event(f"[Master] cgroup memory limit is not a number: {e}",
                      event="memory.cgroup_bad", level="debug",
                      path=max_path, value=raw)
            continue
        if not 0 < limit < (1 << 60):
            continue
        try:
            with open(used_path, "r", encoding="utf-8") as f:
                used = int(f.read().strip())
        except (OSError, ValueError) as e:
            log.event(f"[Master] cgroup memory usage is not readable: {e}",
                      event="memory.cgroup_used_failed", level="warn",
                      path=used_path)
            return None
        return max(0, limit - used)
    return None


def meminfo_available_bytes() -> int | None:
    """MemAvailable from /proc/meminfo in bytes (None when unavailable)."""
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError) as e:
        log.event(f"[Master] /proc/meminfo is not readable: {e}",
                  event="memory.meminfo_failed", level="debug")
        return None
    return None


def available_bytes() -> int | None:
    """What a new CP2K run may still allocate: min(MemAvailable, cgroup left).

    /proc/meminfo inside a container may show the host RAM, so the cgroup
    limit is checked too (the same reason policy.auto_concurrency does it).
    None means the probe is unavailable and the caller must not refuse on it.
    """
    parts = [v for v in (meminfo_available_bytes(), cgroup_left_bytes())
             if v is not None]
    return min(parts) if parts else None


def needed_bytes(n_atoms: int, cutoff: float | None = 600) -> int:
    """Estimated peak memory of one verification run, with a safety margin."""
    atoms = max(1, int(n_atoms or 1))
    try:
        cut = float(cutoff if cutoff is not None else REFERENCE_CUTOFF_RY)
    except (TypeError, ValueError):
        cut = REFERENCE_CUTOFF_RY
    grid = (max(cut, 1.0) / REFERENCE_CUTOFF_RY) ** 1.5
    return int((NEED_BASE_BYTES + NEED_PER_ATOM_BYTES * atoms)
               * grid * NEED_SAFETY)


def fits(n_atoms: int, cutoff: float | None = 600,
         probe=None) -> tuple[bool, int, int | None]:
    """(ok, needed_bytes, available_bytes): may a verification start now?

    `probe` is a zero-argument callable returning free bytes or None; None
    means the system probe. A probe that cannot answer (non-Linux, no /proc)
    admits the run instead of blocking the whole node.
    """
    need = needed_bytes(n_atoms, cutoff)
    free = (available_bytes if probe is None else probe)()
    if free is None:
        return True, need, None
    return int(free) >= need, need, int(free)
