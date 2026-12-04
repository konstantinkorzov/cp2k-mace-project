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

from .. import chain
from ..core import log
from ..protocol import consensus
from ..worker import cp2k as cp2k_runner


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
    cfg.setdefault("restart_max_mb", 50)                  # accepted wfn size cap

    # The master needs a system description
    _require(cfg, ["system"])

    system = cfg.get("system") or {}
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
    comp = {str(k): int(v) for k, v in comp.items()}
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
    cfg["potential"] = (cp2k_runner.get_potential(next(iter(comp)))
                        if len(comp) == 1 else
                        ", ".join(f"{sym}:{cp2k_runner.get_potential(sym)}"
                                  for sym in comp))
    cfg["n_valence"] = sum(
        cp2k_runner.valence_electrons(cp2k_runner.get_potential(sym)) * cnt
        for sym, cnt in comp.items())

    element_dir = os.path.join(root, cfg["element"])
    cfg["output_dir"] = element_dir
    cfg["output_xyz"] = os.path.join(
        element_dir, f"{cfg['element']}_generated_structures.xyz")
    cfg["output_all_xyz_name"] = f"{cfg['element']}_all_data.xyz"
    cfg["frames_dir"] = os.path.join(element_dir, "frames")
    cfg["wallet_store_db"] = os.path.join(root, "keys.db")
    # Chain identity (protocol v18, audit 6e0b05f M-01): 32 bytes fixed by block 1.
    # An empty chain gets a fresh id (or the one pinned in config.json), a chain
    # with block 1 dictates it - a node pointed at another chain stops here
    # instead of publishing blocks with a foreign identity. A PINNED id is never
    # given up; an empty unpinned chain may adopt a peer's id on its first
    # catch-up (sync.may_adopt_chain_id), so `--peer` alone can bring a new
    # participant in.
    configured_id = cfg.get("chain_id")
    cfg["chain_id_pinned"] = bool(configured_id)
    cfg["chain_id"] = chain.resolve_chain_id(element_dir, configured_id)
    cfg.setdefault("peers", [])
    if not isinstance(cfg["peers"], list):
        cfg["peers"] = [str(cfg["peers"])]
    # The OPERATOR's own list, before peers.json is merged: only these addresses
    # may define the identity of an empty chain (sync.may_adopt_chain_id).
    # peers.json also holds addresses learned via gossip or suggested by workers -
    # a stranger must not be able to capture a new node by serving its block 1.
    cfg["bootstrap_peers"] = [str(p) for p in cfg["peers"]]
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
    cfg.setdefault("coinbase_confirmations", chain.DEFAULT_CONFIRMATIONS)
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
    cfg["log_file"] = os.path.join(root, "main.log")
    cfg["pid_file"] = os.path.join(root, "main.pid")
    cfg["status_file"] = os.path.join(root, "main.status.json")
    cfg["archive_file"] = os.path.join(root, "artifacts.zip")

    global _APP_CONFIG
    _APP_CONFIG = cfg
    return cfg


def persist_value(path: str, key: str, value: object, tr) -> None:
    """Save a value into config.json without breaking the {value, help} format."""
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    entry = raw.get(key)
    if isinstance(entry, dict) and "value" in entry:
        entry["value"] = value
    else:
        raw[key] = {"value": value, "help": tr("changed via master-cli")}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)
