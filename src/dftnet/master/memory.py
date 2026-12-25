"""Free RAM on this node and how much a verification CP2K run needs.

The master never starts a verification (worker acceptance or a peer block)
without enough free memory: on a small node the master and its local worker
share the same RAM, and a CP2K verification next to the worker's own run goes
over the limit. The kernel OOM-killer then picks one of the two `cp2k`
processes (live 2026-12-21 on the 8 GB nodes: both peers' verifications were
killed with code -9 and the workers' own runs died too). A node without
headroom answers "busy" instead of starting a run that would be killed; the
worker keeps the result and asks another master.

Swap is headroom too: the kernel kills only when RAM AND swap are exhausted,
so free SwapFree (capped by the cgroup swap limit, when there is one) is
added to the available bytes. On an idle 8 GB node with 8 GB swap the n=9
verification (needed ~7.4 GiB by the conservative estimate, measured peak
~5-6 GB) is admitted; next to a heavy local worker it is not (the worker has
already spent the swap).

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
_CGROUP_SWAP_FILES = (
    ("/sys/fs/cgroup/memory.swap.max", "/sys/fs/cgroup/memory.swap.current"),
    ("/sys/fs/cgroup/memory/memory.memsw.limit_in_bytes",
     "/sys/fs/cgroup/memory/memory.memsw.usage_in_bytes"),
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


def _meminfo_bytes(key: str) -> int | None:
    """One kB field of /proc/meminfo in bytes (None when unavailable)."""
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith(key + ":"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError) as e:
        log.event(f"[Master] /proc/meminfo is not readable: {e}",
                  event="memory.meminfo_failed", level="debug")
        return None
    return None


def meminfo_available_bytes() -> int | None:
    """MemAvailable from /proc/meminfo in bytes (None when unavailable)."""
    return _meminfo_bytes("MemAvailable")


def swap_free_bytes() -> int | None:
    """SwapFree from /proc/meminfo in bytes (None when unavailable)."""
    return _meminfo_bytes("SwapFree")


def cgroup_swap_left_bytes() -> int | None:
    """Bytes left under the cgroup swap limit (None when unlimited/absent)."""
    for max_path, used_path in _CGROUP_SWAP_FILES:
        try:
            with open(max_path, "r", encoding="utf-8") as f:
                raw = f.read().strip()
        except OSError as e:
            log.event(f"[Master] cgroup swap limit is not readable: {e}",
                      event="memory.cgroup_swap_failed", level="debug",
                      path=max_path)
            continue
        if raw in ("", "max"):
            continue
        try:
            limit = int(raw)
        except ValueError as e:
            log.event(f"[Master] cgroup swap limit is not a number: {e}",
                      event="memory.cgroup_swap_bad", level="debug",
                      path=max_path, value=raw)
            continue
        if not 0 < limit < (1 << 60):
            continue
        try:
            with open(used_path, "r", encoding="utf-8") as f:
                used = int(f.read().strip())
        except (OSError, ValueError) as e:
            log.event(f"[Master] cgroup swap usage is not readable: {e}",
                      event="memory.cgroup_swap_used_failed", level="warn",
                      path=used_path)
            return 0
        return max(0, limit - used)
    return None


def available_bytes() -> int | None:
    """What a new CP2K run may still allocate: RAM headroom plus free swap.

    /proc/meminfo inside a container may show the host RAM, so the cgroup
    memory limit is checked too (the same reason policy.auto_concurrency does
    it). SwapFree is added because the kernel OOM-kills only when RAM AND swap
    are exhausted; a cgroup swap limit, when present, caps that credit.
    None means the probe is unavailable and the caller must not refuse on it.
    """
    parts = [v for v in (meminfo_available_bytes(), cgroup_left_bytes())
             if v is not None]
    if not parts:
        return None
    ram = min(parts)
    swap = swap_free_bytes() or 0
    cg_swap = cgroup_swap_left_bytes()
    if cg_swap is not None:
        swap = min(swap, max(0, cg_swap))
    return ram + max(0, swap)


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
