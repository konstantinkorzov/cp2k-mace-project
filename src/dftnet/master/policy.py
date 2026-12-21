"""Node policy: cluster limits and the automatic concurrency.

Everything here is POLICY, not consensus: how many workers a node remembers, how
many CP2K checks it runs at once and per hour, how many requests per minute per
IP. A cluster raises the values through config.json -> "cluster"; env wins over
the file (convenient for docker -e). Nothing is cached: the caller passes the
live config on every call, so a restart or an admin change is picked up.
"""

import os
from dataclasses import dataclass, field, fields
from typing import Any

from ..core import log
from . import quotas

NEW_KEY_READY_PER_HOUR = 2         # new key: ready path (foreign frames)
NEW_KEY_VERIFY_PER_HOUR = 2        # new key: own tasks
NEW_KEY_TOTAL_PER_HOUR = 15        # all new keys together (~25% of the node budget)
NEW_KEY_IP_PER_HOUR = 4            # new keys from one IP

MAX_WORKERS_PER_ADDRESS = 8     # one wallet may run this many workers here; 0 - no cap

CLUSTER_LIMIT_DEFAULTS = {
    "max_registered_workers": 200,
    "max_workers_per_address": MAX_WORKERS_PER_ADDRESS,
    "reg_limit_per_ip": 60,
    "verify_max_concurrent": 0,       # 0 - auto by CPU/RAM
    "verify_quota_per_hour": 40,
    "ready_quota_per_hour": 12,
    "ready_quota_total_per_hour": 60,
    "ready_quota_per_ip_per_hour": 24,
    "new_key_ready_per_hour": NEW_KEY_READY_PER_HOUR,
    "new_key_verify_per_hour": NEW_KEY_VERIFY_PER_HOUR,
    "new_key_total_per_hour": NEW_KEY_TOTAL_PER_HOUR,
    "new_key_ip_per_hour": NEW_KEY_IP_PER_HOUR,
    "tx_submit_per_min": 60,
    # Signature checks per minute from one IP. A request limit alone is not a CPU
    # limit: 60 requests x 512 inputs = 30k Ed25519 verifications per minute with
    # VALID signatures - the early exit (MAX_BAD_SIGNATURES) only helps against bad
    # ones (audit 2026-12-03, section 7.5).
    "sig_per_min": 20000,
    "chain_read_per_min": 120,
    "peers_per_min": 30,
}


CLUSTER_ENV = {
    "max_registered_workers": "MASTER_MAX_WORKERS",
    "max_workers_per_address": "MASTER_MAX_WORKERS_PER_ADDRESS",
    "reg_limit_per_ip": "MASTER_REG_LIMIT_PER_IP",
    "verify_max_concurrent": "MASTER_VERIFY_CONCURRENCY",
    "verify_quota_per_hour": "MASTER_VERIFY_QUOTA_PER_HOUR",
    "ready_quota_per_hour": "MASTER_READY_QUOTA_PER_HOUR",
    "ready_quota_total_per_hour": "MASTER_READY_QUOTA_TOTAL_PER_HOUR",
    "ready_quota_per_ip_per_hour": "MASTER_READY_QUOTA_PER_IP",
    "new_key_ready_per_hour": "MASTER_NEW_KEY_READY_PER_HOUR",
    "new_key_verify_per_hour": "MASTER_NEW_KEY_VERIFY_PER_HOUR",
    "new_key_total_per_hour": "MASTER_NEW_KEY_TOTAL_PER_HOUR",
    "new_key_ip_per_hour": "MASTER_NEW_KEY_IP_PER_HOUR",
    "tx_submit_per_min": "MASTER_TX_PER_MIN",
    "sig_per_min": "MASTER_SIG_PER_MIN",
    "chain_read_per_min": "MASTER_CHAIN_PER_MIN",
    "peers_per_min": "MASTER_PEERS_PER_MIN",
}


CLUSTER_EXECUTION_ENV = {
    "mpi_ranks": "MASTER_MPI_RANKS",
    "omp_threads": "MASTER_OMP_THREADS",
    "print_level": "MASTER_PRINT_LEVEL",
}


def cluster_section(cfg: dict, name: str) -> dict:
    """One block of config.json -> "cluster" (empty when absent)."""
    raw = cfg.get("cluster")
    if not isinstance(raw, dict):
        return {}
    part = raw.get(name)
    return part if isinstance(part, dict) else {}


def cluster_int(cfg: dict, name: str) -> int:
    """Limit value: env -> config.json -> default."""
    env = CLUSTER_ENV.get(name)
    if env:
        raw = os.environ.get(env)
        if raw not in (None, ""):
            try:
                return int(raw)
            except ValueError:
                log.event(f"[Master] ! {env}={raw!r} is not a number, taking config.json",
                          event="policy.bad_env", level="warn", env=env)
    value = cluster_section(cfg, "limits").get(name)
    try:
        return int(value) if value is not None else int(CLUSTER_LIMIT_DEFAULTS[name])
    except (TypeError, ValueError):
        return int(CLUSTER_LIMIT_DEFAULTS[name])


def cgroup_memory_bytes() -> int | None:
    """Container memory limit (cgroup v2, then v1), if set.

    /proc/meminfo in a container shows HOST RAM, so auto-concurrency on a node
    with a 4 GB limit started N runs of several GB each and died on OOM
    (audit 19, L-07).
    """
    for path in ("/sys/fs/cgroup/memory.max",
                 "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = f.read().strip()
        except OSError:
            continue
        if raw in ("", "max"):
            continue
        try:
            value = int(raw)
        except ValueError:
            continue
        if 0 < value < (1 << 60):
            return value
    return None


def auto_concurrency() -> int:
    """How many CP2K checks to run at once when not set.

    A verification run takes 3-5 GB RSS at the v32 600 Ry grid (4-10 atoms,
    MEASUREMENTS section 20) and a noticeable share of cores, so "as many as
    fit into memory" is a bad heuristic: take the minimum of RAM headroom
    (7 GB per run) and CPU (8 cores per run). This only bounds the master's
    own runs; the live free-RAM admission in `master.memory` also accounts
    for the node's local worker CP2K before every run.
    """
    cores = os.cpu_count() or 1
    ram_gb = 0
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    ram_gb = int(line.split()[1]) // (1024 * 1024)
                    break
    except (OSError, ValueError):
        ram_gb = 0
    limit = cgroup_memory_bytes()
    if limit:
        limit_gb = max(1, limit // (1024 ** 3))
        ram_gb = min(ram_gb, limit_gb) if ram_gb else limit_gb
    by_cpu = max(1, cores // 8)
    by_ram = max(1, ram_gb // 7) if ram_gb else by_cpu
    return max(1, min(by_cpu, by_ram))

def resolve_limits(cfg: dict) -> dict:
    """Every node limit for this config: env -> config.json -> default.

    Concurrency 0 means "auto": the value is derived from CPU and memory, and
    the caller recreates its semaphore with the result.
    """
    limits = {name: cluster_int(cfg, name) for name in CLUSTER_LIMIT_DEFAULTS}
    conc = limits["verify_max_concurrent"]
    auto = conc <= 0
    if auto:
        conc = auto_concurrency()
    limits["verify_max_concurrent"] = max(1, int(conc))
    limits["auto"] = auto
    limits["execution"] = resolve_execution(cfg)
    return limits


@dataclass
class NodeLimits:
    """The live numeric limits of this node, as one object.

    These values used to be module globals of the entry point, so a test had to
    patch a name that the code might stop reading, and every new limit added
    another global. Here the admin API and the tests change a field of one
    object the code actually reads.

    `verify_max_concurrent` is the value AFTER "auto" resolution; the caller
    keeps its own semaphore and rebuilds it when this changes.
    """

    max_registered_workers: int
    max_workers_per_address: int
    reg_limit_per_ip: int
    verify_max_concurrent: int
    verify_quota_per_hour: int
    ready_quota_per_hour: int
    ready_quota_total_per_hour: int
    ready_quota_per_ip_per_hour: int
    new_key_ready_per_hour: int
    new_key_verify_per_hour: int
    new_key_total_per_hour: int
    new_key_ip_per_hour: int
    tx_submit_per_min: int
    sig_per_min: int
    chain_read_per_min: int
    peers_per_min: int

    # Floors for state-upload quotas. Unlike the cluster limits these come from
    # the environment only (the disk of this node, not a network decision), and
    # `resolve_limits` does not carry them, so they default from env at
    # construction and survive `update()`.
    state_quota_bytes_hour: int = field(
        default_factory=lambda: env_bytes("MASTER_STATE_QUOTA_BYTES_HOUR",
                                          2 * 1024 ** 3))
    state_quota_per_ip_hour: int = field(
        default_factory=lambda: env_bytes("MASTER_STATE_QUOTA_PER_IP_HOUR",
                                          4 * 1024 ** 3))
    state_quota_total_hour: int = field(
        default_factory=lambda: env_bytes("MASTER_STATE_QUOTA_TOTAL_HOUR",
                                          16 * 1024 ** 3))
    incoming_max_bytes: int = field(
        default_factory=lambda: env_bytes("MASTER_INCOMING_MAX_BYTES",
                                          4 * 1024 ** 3))

    @classmethod
    def from_mapping(cls, values: dict) -> "NodeLimits":
        """Build from `resolve_limits()`: extra keys (auto, execution) are ignored."""
        own = {f.name for f in fields(cls)}
        return cls(**{key: int(value) for key, value in values.items() if key in own})

    def update(self, values: dict) -> None:
        """Adopt a new `resolve_limits()` result in place."""
        for key, value in self.from_mapping(values).as_dict().items():
            setattr(self, key, value)

    def as_dict(self) -> dict:
        """Values by field name, for the status output and for tests."""
        return {f.name: getattr(self, f.name) for f in fields(self)}

    def quota_limits(self) -> quotas.Limits:
        """The hourly acceptance windows, in the shape `QuotaState.allow` wants."""
        return quotas.Limits(
            verify_hour=self.verify_quota_per_hour,
            ready_hour=self.ready_quota_per_hour,
            total_hour=self.ready_quota_total_per_hour,
            per_ip_hour=self.ready_quota_per_ip_per_hour,
            new_ready=self.new_key_ready_per_hour,
            new_verify=self.new_key_verify_per_hour,
            new_total=self.new_key_total_per_hour,
            new_ip=self.new_key_ip_per_hour,
        )

    def state_floors(self) -> tuple[int, int, int, int]:
        """(worker, IP, node, incoming) hourly floors for state uploads."""
        return (self.state_quota_bytes_hour, self.state_quota_per_ip_hour,
                self.state_quota_total_hour, self.incoming_max_bytes)


_LIMITS: "NodeLimits | None" = None


def app_limits(cfg: dict | None = None) -> NodeLimits:
    """The limits of this process: built once from env and config.json.

    The first call must carry the loaded config (the entry point calls it right
    after loading); later callers - the admin API, tests - get the live object.
    """
    global _LIMITS
    if _LIMITS is None:
        if cfg is None:
            raise RuntimeError("app_limits(): config is not loaded yet")
        _LIMITS = NodeLimits.from_mapping(resolve_limits(cfg))
    return _LIMITS


def reset_limits() -> None:
    """Forget the live limits (a test that re-imports the entry point)."""
    global _LIMITS
    _LIMITS = None


def resolve_execution(cfg: dict) -> dict:
    """master execution settings (mpi_ranks / omp_threads / print_level)."""
    section = cluster_section(cfg, "execution")
    out: dict[str, Any] = {}
    for key, env_name in CLUSTER_EXECUTION_ENV.items():
        raw = os.environ.get(env_name)
        value = raw if raw not in (None, "") else section.get(key)
        if value is None:
            continue
        try:
            out[key] = str(value) if key == "print_level" else int(value)
        except (TypeError, ValueError):
            log.event(f"[Master] ! cluster.execution.{key}={value!r} - skipping",
                      event="policy.bad_value", level="warn", key=key)
    return out

def env_bytes(name: str, default: int) -> int:
    """Bytes from env; garbage/zero means the default.

    Needed so the operator can raise the quota floor for their disk without
    editing code (audit 20, H-02).
    """
    raw = os.environ.get(name)
    if raw is None:
        return int(default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return int(default)
    return value if value > 0 else int(default)
