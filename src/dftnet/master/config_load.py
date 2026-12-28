"""Normalising config.json into the master's working config.

The file describes the system (name, composition, diameter) and node settings;
this module fills in every derived value: the canonical diameter, chemistry
profile, valence electrons, and every path a frame, state file, wallet or log
lands in. One place answers "where does this live".

The file format itself ({value, help} per key) is read by the entry point
(config_loader.Config); this function takes the loaded mapping and returns it
filled in.
"""

import json
import os
import re

from .. import chain
from ..core import local_config
from ..core import log
from ..core.paths import project_root
from ..protocol import consensus
from ..worker import cp2k as cp2k_runner
from . import dft_status as dft_status_mod
from . import trusted_masters as trusted_mod


_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def normalize_client_keys(entries) -> list[str]:
    """Normalise secure_clients (list or comma/space text) to 64-hex keys."""
    if entries is None:
        return []
    if isinstance(entries, str):
        raw = entries.replace(",", " ").replace(";", " ").replace("\n", " ").split()
    elif isinstance(entries, (list, tuple, set)):
        raw = list(entries)
    else:
        raw = [entries]
    out: list[str] = []
    for item in raw:
        key = str(item or "").strip().lower()
        if _HEX64_RE.match(key) and key not in out:
            out.append(key)
    return out


def env_client_keys() -> list[str]:
    """Trusted client keys from MASTER_SECURE_CLIENTS (environment)."""
    return normalize_client_keys(os.environ.get("MASTER_SECURE_CLIENTS", ""))


def _require(cfg, keys):
    """Node settings without which the master must not start."""
    for key in keys:
        if key not in cfg:
            raise SystemExit(f"{key!r} is missing in config.json")


_APP_CONFIG: dict | None = None


def app_config() -> dict:
    """The master's working config (the live object, not a copy).

    Filled once by load() at startup and then mutated in place: paths from the
    CLI, peers from the network, limits from the admin API. Callers hold the same
    dict, so a change is visible everywhere.
    """
    if _APP_CONFIG is None:
        raise RuntimeError("config is not loaded yet")
    return _APP_CONFIG


def load(cfg, results_root: str, *, tr):
    """Fill cfg with every derived value for this system.

    results_root is where blocks, frames, the wallet db and the logs live; it is
    returned inside the config as an absolute path, so the caller keeps one
    source of truth.
    """
    root = os.path.abspath(results_root)

    # Generation is done by the worker; the master passes only the atom diameter (it
    # also defines min/max distance in the geometry check - a consensus parameter,
    # hence it lives in system, not in shared settings).
    cfg["cell_size"] = float(cp2k_runner.CP2K_PARAMS["min_cell_size"])

    cfg.setdefault("hartree_to_ev", consensus.HARTREE_TO_EV)
    cfg.setdefault("hartree_bohr_to_ev_ang", consensus.HARTREE_BOHR_TO_EV_ANG)
    cfg.setdefault("cp2k_cmd", "cp2k")
    cfg.setdefault("verbose_cp2k", True)
    # Acceptance is always one: by -RESTART.wfn. The SCF step count and the restart
    # read confirmation are constants in cp2k_runner.py (RESTART_VERIFY_SCF).

    # The master needs a system description
    _require(cfg, ["system"])

    system = cfg.get("system") or {}
    if not isinstance(system, dict):
        raise SystemExit("system: expected an object with name/composition/atom_diameter")
    # 3 digits, truncation - see consensus.DIAMETER_DECIMALS. The value is already
    # canonical: it goes to the generator, the header and the worker config.
    try:
        cfg["atom_diameter"] = consensus.canonical_diameter(
            system.get("atom_diameter") or cfg.get("atom_diameter") or 2.0)
    except (ValueError, ArithmeticError) as e:
        raise SystemExit(f"system.atom_diameter: {e}")
    name = str(system.get("name") or cfg.get("element") or "Cu")
    if not chain.SYSTEM_RE.match(name):
        raise SystemExit(
            f"system.name {name!r} - "
            + tr("slug: latin letters, digits, . _ - (e.g. cu3, al2o3).") + " "
            + tr("The formula is set in system.composition, not in the name"))
    comp = system.get("composition") or cfg.get("composition") or {}
    try:
        if not isinstance(comp, dict):
            raise TypeError("expected an object {element: count}")
        parsed = {}
        for sym, count in comp.items():
            if isinstance(count, bool):
                raise TypeError(f"count for {sym!r} must be an integer")
            n = int(count)
            if n < 1:
                raise ValueError(f"count for {sym!r} must be positive")
            parsed[str(sym)] = n
        comp = parsed
    except (TypeError, ValueError, AttributeError) as e:
        raise SystemExit(f"system.composition: {e}") from None
    if not comp:
        if not chain.SYMBOL_RE.match(name):
            raise SystemExit(
                f"system.composition is not set, and the name {name!r} is not a "
                "chemical symbol - "
                + tr("set the composition, e.g. {'Al': 2, 'O': 3}"))
        comp = {name: 1}
    cfg["element"] = name        # system slug: results/<slug> directory and header
    cfg["composition"] = comp
    cfg["formula_size"] = sum(comp.values())
    # Chemistry profile of the system: {element: basis, potential, valence}. It goes
    # into the block header (protocol v9) and block_id - two nodes with different
    # catalogues can no longer compute different chemistry under one block_id.
    try:
        cfg["chemistry"] = cp2k_runner.chemistry_for(comp)
    except (KeyError, ValueError) as e:
        raise SystemExit(f"{tr('system chemistry')} {comp}: {e}")
    cfg.setdefault("charge", 0)
    cfg.setdefault("multiplicity", 0)
    # Which subspace the v30.1 templates draw from (a node setting): "auto"
    # alternates 3D/2D by the block height and falls back to 3D when a flat
    # cluster does not fit the cell; "3d"/"2d" pin it. Peers accept both, so
    # this never splits the chain.
    dim_policy = str(cfg.get("dim_policy") or "auto").strip().lower()
    if dim_policy not in consensus.DIM_POLICIES:
        raise SystemExit(
            f"dim_policy {dim_policy!r} - "
            + tr("one of") + ": " + ", ".join(consensus.DIM_POLICIES))
    cfg["dim_policy"] = dim_policy
    # Which geometry generator this node issues in template blocks. A node
    # setting, not consensus: both 7 (v30.1 scatter) and 8 (compact) are
    # accepted by peers by the block's own geom_version; 8 is the v30.2 fork
    # default (owner decision 2026-12-17).
    try:
        template_gv = int(cfg.get("template_geometry_version")
                          or consensus.GEOM_VERSION_V8)
    except (TypeError, ValueError):
        template_gv = -1
    if template_gv not in consensus.TEMPLATE_GEOMETRY_VERSIONS:
        raise SystemExit(
            f"template_geometry_version {cfg.get('template_geometry_version')!r}"
            " - " + tr("one of") + ": "
            + ", ".join(str(v) for v in consensus.TEMPLATE_GEOMETRY_VERSIONS))
    cfg["template_geometry_version"] = template_gv
    # The master's own CP2K profile: JSON integer spellings of float fields
    # (4 instead of 4.0) are canonicalised before the startup validation. A
    # profile that is really outside the consensus envelope stops the start
    # with a clear error instead of every /get-template being refused later.
    profile = cfg.get("cp2k_profile")
    if isinstance(profile, dict) and profile:
        profile = consensus.normalize_profile(profile)
        problems = consensus.profile_valid(profile)
        if problems:
            raise SystemExit(
                "cp2k_profile is not valid: " + "; ".join(problems[:5]))
        cfg["cp2k_profile"] = profile
    cfg["potential"] = (cp2k_runner.get_potential(next(iter(comp)))
                        if len(comp) == 1 else
                        ", ".join(f"{sym}:{cp2k_runner.get_potential(sym)}"
                                  for sym in comp))
    cfg["n_valence"] = sum(
        cp2k_runner.valence_electrons(cp2k_runner.get_potential(sym)) * cnt
        for sym, cnt in comp.items())

    element_dir = os.path.join(root, cfg["element"])
    cfg["output_dir"] = element_dir
    cfg["dft_status"] = dft_status_mod.DftStatus(element_dir)
    cfg["output_xyz"] = os.path.join(
        element_dir, f"{cfg['element']}_generated_structures.xyz")
    cfg["output_all_xyz_name"] = f"{cfg['element']}_all_data.xyz"
    cfg["frames_dir"] = os.path.join(element_dir, "frames")
    # Wallet files live in <root>/wallets/; there is no database (file store).
    cfg["wallet_dir"] = os.path.join(root, "wallets")
    # Chain identity (audit 6e0b05f M-01) is NOT a setting: it is the
    # `block_id` of block 1, read from the data whenever it is needed. An
    # empty chain has no identity yet, and the first block defines it.
    cfg.setdefault("peers", [])
    if not isinstance(cfg["peers"], list):
        cfg["peers"] = [str(cfg["peers"])]
    # Peers added via the CLI live in their own results directory
    cfg["peers_file"] = os.path.join(root, "peers.json")
    if os.path.exists(cfg["peers_file"]):
        try:
            with open(cfg["peers_file"], "r", encoding="utf-8") as f:
                extra = json.load(f)
            if isinstance(extra, list):
                cfg["peers"] = list(cfg["peers"]) + [p for p in extra
                                                     if p not in cfg["peers"]]
        except Exception as e:  # noqa: BLE001
            log.event(f"[Master] WARN {tr('could not read')} {cfg['peers_file']}: {e}",
                      event="config.peers_unreadable", level="warn")
    # Operator trust list: master IPs whose CP2K claim is accepted locally.
    cfg["trusted_masters"] = trusted_mod.normalise(cfg.get("trusted_masters"))
    # Secure envelope clients (panel/exchanger X25519 keys) and the opt-in
    # flag that closes plaintext mempool reads to non-loopback clients
    # (blocks and headers stay public for wallets; false by default).
    cfg["secure_clients"] = normalize_client_keys(cfg.get("secure_clients"))
    raw_reads = cfg.get("require_secure_reads", False)
    if isinstance(raw_reads, str):
        raw_reads = raw_reads.strip().lower() not in ("0", "false", "no", "off", "")
    cfg["require_secure_reads"] = bool(raw_reads)
    cfg["failed_ids_file"] = os.path.join(
        element_dir, f"{cfg['element']}_failed_ids.txt")
    cfg["verified_ids_file"] = os.path.join(
        element_dir, f"{cfg['element']}_verified_ids.txt"
    )
    cfg["isolated_atom_energy_file"] = os.path.join(
        element_dir, f"{cfg['element']}_isolated_atom_energy.txt"
    )
    # Each element gets its own E_iso cache (for compounds such as Al2O3)
    cfg["isolated_atom_energy_files"] = {
        sym: os.path.join(element_dir, f"{sym}_isolated_atom_energy.txt")
        for sym in comp
    }
    cfg["lattice_str"] = (
        f"{cfg['cell_size']} 0.0 0.0 0.0 "
        f"{cfg['cell_size']} 0.0 0.0 0.0 "
        f"{cfg['cell_size']}"
    )

    cfg["results_root"] = root
    # Logs are central, outside the per-chain results directory: one place
    # for the panel, the master and the workers (see logs/).
    cfg["log_file"] = os.path.join(project_root(__file__), "logs", "master.log")
    cfg["pid_file"] = os.path.join(root, "main.pid")
    cfg["status_file"] = os.path.join(root, "main.status.json")

    global _APP_CONFIG
    _APP_CONFIG = cfg
    return cfg


def overlay_path(results_root: str) -> str:
    """Path of the runtime settings overlay (results/config.local.json)."""
    return local_config.config_overlay_path(results_root)


def persist_value(path: str, overlay_path: str, key: str, value: object,
                  tr) -> None:
    """Save one runtime setting into the overlay; the tracked file stays clean.

    `path` is the tracked config.json (its release value is the default): a
    value returned to the default is removed from the overlay, so a later
    release default change is picked up.
    """
    base = local_config.read_json(path) or {}
    local_config.set_overlay_value(overlay_path, key, value, base_doc=base)
