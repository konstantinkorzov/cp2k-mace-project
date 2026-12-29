#!/usr/bin/env python3
"""
Quick health check of the CP2K + MACE project (zero-trust).

Run this FIRST. The script changes nothing in the project but writes logs
to logs/check_project.log and mirrors them to the console.

What is checked:
  1. environment: python, packages, CP2K presence, version;
  2. project modules: config.json, config_loader, cp2k_runner, structure_generator;
  3. offline logic tests: test/test_zero_trust.py (CP2K not needed);
  4. for the element from config.json (Cu by default) - a REAL mini run:
     worker: Cu2 generation -> SCF to convergence -> state file (-RESTART.wfn);
     master: state acceptance (SCF_GUESS RESTART, one step) -> energy/forces from the master.
     Fe runs very long (slow OT convergence); enable it with --elements Cu,Fe.

Usage (run from the project root):
    python3 test/check_project.py                 # everything, including the Cu2 mini run
    python3 test/check_project.py --no-cp2k       # Python part only (no CP2K)
    python3 test/check_project.py --elements Cu   # copper only (fast)
    python3 test/check_project.py --elements Cu,Fe --keep-files   # + iron (slow)

At the end a "PASTE THIS INTO THE CHAT" block is printed - it (and the full log path) can
simply be copied for diagnostics.
"""

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
TEST = os.path.join(ROOT, "test")
RESULTS = os.path.join(ROOT, "results")
LOG_PATH = os.path.join(ROOT, "logs", "check_project.log")

STEPS = []       # (step, status, comment)
PROBLEMS = []    # problem lines for the final block
START_TS = time.time()


# ---------- logging: console + file ----------
class Tee:
    def __init__(self, path, stream):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.file = open(path, "w", encoding="utf-8", buffering=1)
        self.stream = stream

    def write(self, data):
        self.stream.write(data)
        self.file.write(data)
        self.file.flush()

    def flush(self):
        self.stream.flush()
        self.file.flush()

    def isatty(self):
        return getattr(self.stream, "isatty", lambda: False)()


_orig_out, _orig_err = sys.stdout, sys.stderr


def setup_logging():
    os.makedirs(RESULTS, exist_ok=True)
    sys.stdout = Tee(LOG_PATH, _orig_out)
    sys.stderr = Tee(LOG_PATH, _orig_err)


def hr(title=""):
    print("\n" + "=" * 72)
    if title:
        print(title)
        print("=" * 72)


def step(name, status, note=""):
    """status: PASS / WARN / FAIL / SKIP"""
    STEPS.append((name, status, note))
    mark = {"PASS": "+", "WARN": "!", "FAIL": "X", "SKIP": "-"}[status]
    print(f"[{mark} {status}] {name}" + (f" :: {note}" if note else ""))
    if status in ("FAIL", "WARN"):
        PROBLEMS.append(f"{status}: {name} :: {note}")


def run_cmd(cmd, timeout=1800, cwd=None, env=None):
    """Runs a command, returns (rc, combined_output)."""
    try:
        proc = subprocess.run(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=timeout,
                              encoding="utf-8", errors="replace")
        return proc.returncode, proc.stdout or ""
    except FileNotFoundError as e:
        return 127, f"command not found: {e}"
    except subprocess.TimeoutExpired:
        return 124, f"timeout {timeout} s"
    except Exception as e:
        return 1, f"start error: {e}"


# ---------- steps ----------
def step_env():
    hr("1. ENVIRONMENT")
    print(f"project root : {ROOT}")
    print(f"python       : {sys.version.split()[0]}  ({sys.executable})")
    print(f"platform     : {sys.platform}")
    print(f"cwd          : {os.getcwd()}")
    step("environment: python", "PASS", sys.version.split()[0])

    for mod, hint in (("numpy", "pip install numpy"),
                      ("requests", "pip install requests"),
                      ("fastapi", "pip install fastapi"),
                      ("uvicorn", "pip install uvicorn"),
                      ("pydantic", "pip install pydantic")):
        try:
            __import__(mod)
            step(f"package {mod}", "PASS")
        except Exception as e:
            step(f"package {mod}", "FAIL", f"missing: {e} -> {hint}")

    optional = []
    for mod in ("mace", "ase", "torch"):
        try:
            __import__(mod)
            optional.append(mod)
        except Exception:
            pass
    step("optional MACE/ASE/torch", "PASS" if len(optional) == 3 else "WARN",
         (", ".join(optional) if optional else "none - needed only for MACE stages, the queue server works without them"))


def find_cp2k(cfg_cmd=None):
    cands = [os.environ.get("CP2K_CMD"), cfg_cmd, "cp2k.psmp", "cp2k", "cp2k.ssmp"]
    for c in cands:
        if not c:
            continue
        exe = c.split()[0]
        if shutil.which(exe):
            return c
    return None


def step_cp2k(cp2k_cmd):
    hr("3. CP2K")
    if not cp2k_cmd:
        step("CP2K lookup", "SKIP", "not found in PATH (see instructions below)")
        print("""
CP2K was not found. Options:
  * Docker (as in README):  ./run.sh --cpu --name master --port 8443 --port2 8000 -d
                            (the image already has cp2k and everything else)
  * Ubuntu/WSL package:     sudo apt update && sudo apt install -y cp2k
  * conda-forge:            conda create -n dft -c conda-forge cp2k && conda activate dft
  * or set it manually:     export CP2K_CMD=/path/to/cp2k.psmp
Then rerun: python3 test/check_project.py
""")
        return False

    print(f"CP2K command : {cp2k_cmd}  ({shutil.which(cp2k_cmd.split()[0])})")
    rc, out = run_cmd(cp2k_cmd.split() + ["--version"], timeout=120)
    if rc != 0:
        rc, out = run_cmd(cp2k_cmd.split() + ["-v"], timeout=120)
    first = [ln for ln in out.splitlines() if ln.strip()][:4]
    for ln in first:
        print(f"  | {ln}")
    step("CP2K starts", "PASS" if rc == 0 else "WARN",
         "version read" if rc == 0 else f"code {rc} (version not read, but the binary exists)")
    return True


def step_project_modules():
    hr("2. PROJECT MODULES")
    sys.path.insert(0, SRC)
    # Modules are laid out by role: master/, worker/, wallet/ inside src.
    for _pkg in ("master", "worker", "wallet"):
        sys.path.insert(0, os.path.join(SRC, _pkg))
    try:
        import config_loader
        cfg = config_loader.Config.load(os.path.join(SRC, "config.json"))
        step("config.json is readable", "PASS", f"keys: {len(cfg)}")
    except Exception as e:
        step("config.json is readable", "FAIL", f"{e}")
        return None, None, None

    for mod in ("dftnet.worker.cp2k", "dftnet.protocol.geometry_v301"):
        try:
            __import__(mod)
            step(f"import {mod}", "PASS")
        except Exception as e:
            step(f"import {mod}", "FAIL", f"{e}")
            return cfg, None, None

    from dftnet.protocol import geometry_v301 as structure_generator
    from dftnet.worker import cp2k as cp2k_runner

    try:
        from dftnet.worker import runner as worker_mod
        step("import worker", "PASS")
    except Exception as e:
        worker_mod = None
        step("import worker", "WARN", f"{e} (needs the requests package)")

    # Transport: without cryptography the master does not start with MASTER_BIND=0.0.0.0,
    # a broadcast peer is not confirmed, acceptance does not work. Previously an
    # image without cryptography passed this check (audit-14, H-01).
    try:
        import cryptography  # noqa: F401

        from dftnet.transport import http as secure_http  # noqa: F401
        from dftnet.transport import secure  # noqa: F401
        step("import secure/secure_http (cryptography)", "PASS")
    except Exception as e:
        step("import secure/secure_http (cryptography)", "FAIL",
             f"{e} - no cryptography in the image: the network will not start")

    system = cfg.get("system") or {}
    comp = system.get("composition") or cfg.get("composition") or {}
    el = system.get("name") or cfg.get("element") or next(iter(comp), "Cu")
    probe = next(iter(comp), el)
    try:
        pot = cp2k_runner.get_potential(probe)
        q = cp2k_runner.valence_electrons(pot)
        note = f"{el}: {comp or {probe: 1}} -> {probe} {pot} (q={q})"
        step("system/pseudopotential from config.json", "PASS", note)
    except Exception as e:
        pot, q = None, None
        step("system/pseudopotential from config.json", "FAIL", f"{e}")

    for key in ("schedule", "atom_diameter", "structures_per_n", "dimensions_per_n"):
        if key in cfg and cfg[key] is not None:
            print(f"  {key} = {cfg[key]!r}")
        else:
            print(f"  {key} = <none>")

    print(f"  generation: BOX_MARGIN {structure_generator.BOX_MARGIN}, "
          f"SEED {structure_generator.RANDOM_SEED}, "
          f"min_dist = diameter, max_dist = 2*diameter (constants in structure_generator.py)")

    params = cp2k_runner.CP2K_PARAMS
    print(f"  CP2K: box >= {params['min_cell_size']} Å, padding {params['box_padding']} Å, "
          f"CUTOFF {params['cutoff']}, EPS_SCF {params['eps_scf']:g} "
          f"(CP2K_PARAMS constants in src/cp2k_runner.py)")

    print("  available elements:", list(cp2k_runner.PSEUDOPOTENTIALS))
    return cfg, pot, worker_mod


def step_offline_tests():
    hr("4. OFFLINE LOGIC TESTS (no CP2K)")
    for name, timeout in (("test_zero_trust.py", 600),
                          ("attack_suite.py", 240),
                          ("test_v301_protocol.py", 120),
                          ("test_v301_block.py", 120),
                          ("test_v301_audit.py", 120),
                          ("test_v301_dim.py", 120),
                          ("test_v301_templates.py", 120),
                          ("test_v301_service.py", 120),
                          ("test_v301_route.py", 120),
                          ("test_v301_client.py", 120),
                          ("test_v301_stand.py", 120),
                          ("test_v301_novelty.py", 120),
                          ("test_v301_http.py", 120),
                          ("test_v301_runner.py", 120),
                          ("test_v301_compute.py", 120),
                          ("test_v31_gap.py", 60),
                          ("test_block_time_catchup.py", 120),
                          ("test_v301_assembly.py", 120),
                          ("test_wallet_mempool.py", 60),
                          ("test_wallet_sync.py", 120),
                          ("test_wallet_sealed.py", 60),
                          ("test_wallet_mnemonic.py", 120),
                          ("test_blob_recovery.py", 60),
                          ("test_snapshot_sync.py", 120),
                          ("test_architecture.py", 60),
                          ("test_docs.py", 60),
                          ("test_logs.py", 60),
                          ("test_types.py", 600),
                          ("test_light_client.py", 120),
                          ("test_audit_fixes.py", 120),
                          ("test_reasons.py", 120),
                          ("test_state_columns.py", 60),
                          ("test_peer_url.py", 60),
                          ("test_peer_rekey.py", 60),
                          ("test_worker_rekey.py", 120),
                          ("test_push_sync.py", 60),
                          ("test_push_fork.py", 60),
                          ("test_peer_exchange.py", 120),
                          ("test_newborn_sync.py", 60),
                          ("test_reorg_window.py", 120),
                          ("test_work_gated_branch.py", 120),
                          ("test_local_finality.py", 60),
                          ("test_branch_rollback.py", 120),
                          ("test_reward_address.py", 120),
                          ("test_payout_check.py", 60),
                          ("test_worker_priority.py", 60),
                          ("test_worker_status.py", 60),
                          ("test_shm_cleanup.py", 60),
                          ("test_cp2k_grid.py", 60),
                          ("test_geometry_v8.py", 60),
                          ("test_geometry_v8_dispatch.py", 120),
                          ("test_geometry_v8_chemistry.py", 120),
                          ("test_geometry_v9.py", 120),
                          ("test_lazy_parallel.py", 120),
                          ("test_mace_selection.py", 60),
                          ("test_mace_validation.py", 60),
                          ("test_mace_search.py", 90),
                          ("test_mace_analysis.py", 60),
                          ("test_mace_checkpoint.py", 60),
                          ("test_mace_retry.py", 60),
                          ("test_self_address.py", 60),
                          ("test_tx_gossip.py", 120),
                          ("test_tx_pull.py", 120),
                          ("test_verify_bar.py", 60),
                          ("test_wallet_name.py", 60),
                          ("test_tee.py", 60),
                          ("test_scf_divergence.py", 60),
                          ("test_scf_ladder.py", 120),
                          ("test_profile_v3.py", 120),
                          ("test_multiplicity_policy.py", 120),
                          ("test_chain_cli.py", 120),
                          ("test_password_flag.py", 60),
                          ("test_locks.py", 60),
                          ("test_health_metrics.py", 60),
                          ("test_durable.py", 60),
                          ("test_backup.py", 60),
                          ("test_blob_ops.py", 60),
                          ("test_multi_element_serving.py", 60),
                          ("test_audit_2026_12_21.py", 60),
                          ("test_template_relevance.py", 120),
                          ("test_worker_resume.py", 120),
                          ("test_worker_info.py", 60),
                          ("test_metrics.py", 60),
                          ("test_update_settings.py", 60),
                          ("test_explorer.py", 60),
                          ("test_verified_cache.py", 60),
                          ("test_rate_limit_sync.py", 60),
                          ("test_wallet_send_masters.py", 60),
                          ("test_checkpoints.py", 60),
                          ("test_trusted_masters.py", 60),
                          ("test_verify_cancel.py", 60),
                          ("test_peer_cleanup.py", 60),
                          ("test_secure_exchange.py", 90),
                          ("test_local_config_overlay.py", 60)):
        script = os.path.join(TEST, name)
        if not os.path.exists(script):
            step(name, "SKIP", "file not found")
            continue
        t0 = time.time()
        rc, out = run_cmd([sys.executable, script], timeout=timeout, cwd=ROOT)
        tail = [ln for ln in out.splitlines() if ln.strip()][-6:]
        for ln in tail:
            print(f"  | {ln}")
        step(name, "PASS" if rc == 0 else "FAIL",
             f"code {rc}, {time.time() - t0:.1f} s")

    # Node-only checks: a zombie must not look alive to the panel (its Stop
    # button cannot kill one), and the page must keep escaping names/URLs that
    # come from other nodes.
    node_tests = ("test_pidstate.js", "test_panel_escape.js", "test_adopt.js",
                  "test_one_master.js", "test_one_mace.js", "test_mace_final.js",
                  "test_worker_card.js",
                  "test_mace_report.js", "test_secure_clients.js",
                  "test_verifybar.js",
                  "test_update.js", "test_getjson.js", "test_known_masters.js",
                  "test_master_cleanup.js", "test_panel_boot.js",
                  "test_peer_rekey.js", "test_worker_rekey.js",
                  "test_config_text.js", "test_password_auth.js")
    if not shutil.which("node"):
        for name in node_tests:
            step(name, "SKIP", "node not found")
    else:
        for name in node_tests:
            node_test = os.path.join(TEST, name)
            if not os.path.exists(node_test):
                step(name, "SKIP", "file not found")
                continue
            t0 = time.time()
            rc, out = run_cmd(["node", node_test], timeout=60, cwd=ROOT)
            tail = [ln for ln in out.splitlines() if ln.strip()][-6:]
            for ln in tail:
                print(f"  | {ln}")
            step(name, "PASS" if rc == 0 else "FAIL",
                 f"code {rc}, {time.time() - t0:.1f} s")


def step_props_parsers():
    """
    Parsers of physical observables - on the freshest ready log (CP2K is not started).
    The main thing is checked: the energy decomposition converges, the spectrum agrees with the gap, a dipole is present.
    """
    hr("4a. PHYSICAL OBSERVABLES FROM THE LOG (no CP2K)")
    try:
        from dftnet.worker import cp2k as cp2k_runner
    except Exception as e:  # noqa: BLE001
        step("import cp2k_runner", "FAIL", f"{e}")
        return
    logs = sorted(glob.glob(os.path.join(RESULTS, "*", "**", "*.out"), recursive=True),
                  reverse=True)
    if not logs:
        step("observable parsers", "SKIP", "no .out at all")
        return
    # Take the first log that has the full set (not just the newest file:
    # truncated runs without Mulliken may lie next to it).
    log = props = None
    for candidate in logs[:20]:
        try:
            candidate_props = cp2k_runner.collect_physical_props(candidate)
        except Exception:  # noqa: BLE001
            continue
        if candidate_props.get("homo_ev") is not None and candidate_props.get("charges_mulliken"):
            log, props = candidate, candidate_props
            break
    if props is None:
        step("observable parsers", "SKIP", "no .out with the full set (a run with &MULLIKEN and &MO_CUBES is needed)")
        return
    print(f"  log: {log}")

    problems = []
    residual = props.get("energy_components_residual_hartree")
    if residual is None or residual > 1e-8:
        problems.append(f"energy decomposition does not converge (residual={residual})")
    charges = props.get("charges_mulliken") or []
    if not charges:
        problems.append("no Mulliken charges")
    homo, lumo = props.get("homo_ev"), props.get("lumo_ev")
    gap = cp2k_runner.parse_homo_lumo(log, 27.211386245988)
    if homo is None or lumo is None:
        problems.append("no eps_HOMO/eps_LUMO")
    elif gap is not None and abs((lumo - homo) - gap) > 1e-2:
        problems.append(f"gap from the spectrum {lumo - homo:.4f} != {gap:.4f} eV")
    if props.get("dipole_total_debye") is None:
        problems.append("no dipole")

    note = "; ".join(problems) if problems else (
        f"IP={props.get('ip_koopmans_ev'):.3f} eV, EA={props.get('ea_koopmans_ev', float('nan')):.3f} eV, "
        f"dipole={props.get('dipole_total_debye', 0):.2e} D, charges {len(charges)}, "
        f"{len(json.dumps(props).encode())} bytes")
    step("observable parsers", "PASS" if not problems else "WARN", note)


def build_cfgs(cfg, cfg_cmd):
    """Builds cfg for the worker and the master from the project config.json."""
    return {
        "cp2k_cmd": cfg_cmd or cfg.get("cp2k_cmd", "cp2k"),
        "verbose_cp2k": False,
        "hartree_to_ev": cfg.get("hartree_to_ev", 27.211386),
        "hartree_bohr_to_ev_ang": cfg.get("hartree_bohr_to_ev_ang", 51.422067),
        "atom_diameter": cfg.get("atom_diameter", 2.0),
    }


def step_element_chain(cp2k_runner, cfg, element, cp2k_cmd, keep=False):
    """Real chain: the worker computes Cu2/Fe2 -> the master accepts the state."""
    hr(f"5. REAL MINI RUN: {element}2")
    base = build_cfgs(cfg, cp2k_cmd)
    try:
        potential = cp2k_runner.get_potential(element)
    except Exception as e:
        step(f"{element}: pseudopotential", "FAIL", f"{e}")
        return

    workdir = os.path.join(RESULTS, element, "checkup")
    os.makedirs(workdir, exist_ok=True)
    worker_cfg = dict(base, element=element, potential=potential, output_dir=workdir)
    master_cfg = dict(worker_cfg)

    import numpy as np
    coords = np.array([[0.0, 0.0, 0.0], [2.4, 0.0, 0.0]], dtype=float)
    print(f"  geometry: {coords.shape[0]} atoms, d = "
          f"{float(((coords[0] - coords[1]) ** 2).sum() ** 0.5):.3f} Å")

    # --- master: isolated atom energy (once, cached) ---
    print(f"  [master] isolated atom energy of {element}...")
    iso_cfg = dict(worker_cfg)
    iso_cfg["isolated_atom_energy_file"] = os.path.join(
        workdir, f"{element}_isolated_atom_energy.txt")
    t0 = time.time()
    e_iso = cp2k_runner.calculate_isolated_atom_energy(iso_cfg)
    t_iso = time.time() - t0
    step(f"{element}: isolated atom energy",
         "PASS" if e_iso is not None else "WARN",
         f"{e_iso:.6f} eV in {t_iso:.1f} s" if e_iso is not None else "not computed")
    worker_cfg["e_isolated_atom"] = e_iso
    master_cfg["e_isolated_atom"] = e_iso

    # --- worker: full SCF ---
    print(f"  [worker] full SCF {element}2 (may take minutes)...")
    t0 = time.time()
    res = cp2k_runner.run_dft_for_single_structure(
        coords=coords, n_atoms=2, dim=3, struct_id=f"checkup_{element}",
        cfg=worker_cfg, force_recompute=True, save_wfn=True,
    )
    t_worker = time.time() - t0
    if res.get("error"):
        step(f"{element}: worker calculation", "FAIL",
             f"rc={res.get('rc')} in {t_worker:.1f} s; log: {workdir}")
        # diagnostics: the last .out and force files in the directory
        logs = sorted(glob.glob(os.path.join(workdir, f"*{element}*.out")),
                      key=os.path.getmtime)
        if logs:
            print(f"  --- last lines of {os.path.basename(logs[-1])} ---")
            with open(logs[-1], "r", encoding="utf-8", errors="replace") as f:
                for ln in f.read().splitlines()[-15:]:
                    print(f"    | {ln[:180]}")
        forces = sorted(glob.glob(os.path.join(workdir, "*.forces")))
        print(f"  force files in the directory: {[os.path.basename(p) for p in forces] or 'none'}")
        return
    print(f"  [worker] E = {res['energy_ev']:.6f} eV, convergence: "
          f"{res.get('scf_converged')} in {res.get('scf_steps')} steps, {t_worker:.1f} s "
          f"({t_worker / max(1, res.get('scf_steps') or 1):.1f} s/step), "
          f"box = {res.get('cell_size', '?')} Å")
    if e_iso is not None:
        be = (e_iso * 2 - res["energy_ev"]) / 2
        print(f"  [worker] E_binding/atom = {be:.6f} eV | gap = {res.get('gap')} | "
              f"mag = {res.get('mag')}")
    step(f"{element}: worker SCF converged", "PASS" if res.get("scf_converged") else "WARN",
         f"{t_worker:.1f} s, E={res['energy_ev']:.4f} eV")
    step(f"{element}: forces computed",
         "PASS" if len(res.get("forces_ev_ang") or []) == 2 else "FAIL",
         f"{len(res.get('forces_ev_ang') or [])} rows")

    wfn = res.get("wfn_path")
    if not wfn or not os.path.exists(wfn):
        step(f"{element}: state file (-RESTART.wfn)", "FAIL", f"not created in {workdir}")
        return
    head = cp2k_runner.parse_wfn_header(wfn)
    print(f"  [state] size {head['size']} bytes, nao={head['nao']}, "
          f"nspin={head['nspin']}, columns={head['columns']}")
    step(f"{element}: state header parse", "PASS" if head["ok"] else "FAIL",
         head.get("reason") or f"nao={head['nao']} per atom {head['nao'] // 2}")

    # --- master: acceptance by state ---
    print("  [master] state acceptance: one SCF step from the submitted file...")
    t0 = time.time()
    vres = cp2k_runner.verify_state_from_wfn(
        coords, wfn, master_cfg, project=f"checkup_verify_{element}",
        compute_gap=True,
    )
    t_master = time.time() - t0
    if not vres.get("ok"):
        reason = vres.get("reason", "?")
        print(f"  [master] refusal: {reason}")
        log = vres.get("log_path")
        if log and os.path.exists(log):
            print(f"  --- restart lines from {log} ---")
            with open(log, "r", encoding="utf-8", errors="replace") as f:
                for ln in f:
                    if any(k in ln.upper() for k in ("RESTART", "WFN", "WAVEFUNCTION", "GUESS")):
                        print(f"    | {ln.rstrip()[:160]}")
        soft = ("confirmation" in reason.lower() or "restart" in reason.lower())
        step(f"{element}: state acceptance by the master", "WARN" if soft else "FAIL", reason)
        if soft:
            print("  (this may be only a wording difference in the CP2K log - "
                  "send the lines above)")
        return

    print(f"  [master] E = {vres['energy_ev']:.6f} eV (computed by the master), "
          f"convergence in {vres['scf'].get('steps')} steps, {t_master:.1f} s")
    print(f"  [master] system nao = {(vres.get('sysinfo') or {}).get('nao')}, "
          f"occupied = {(vres.get('sysinfo') or {}).get('n_occ')}, "
          f"first OT residual = {(vres.get('first_step') or {}).get('grad')}")
    step(f"{element}: state acceptance by the master", "PASS",
         f"ΔE = {abs(vres['energy_ev'] - res['energy_ev']):.4f} eV, "
         f"worker {t_worker:.1f} s / master {t_master:.1f} s "
         f"(x{t_worker / max(t_master, 1e-9):.1f} cheaper)")

    # --- observables: the master computes them in the same run as E ---
    props = vres.get("props") or {}
    if props.get("homo_ev") is not None:
        step(f"{element}: observables from the master", "PASS",
             f"IP={-props['homo_ev']:.3f} eV (Koopmans), "
             f"dipole={props.get('dipole_total_debye', 0):.2e} D, "
             f"charges: {props.get('charges_mulliken')}")
    else:
        step(f"{element}: observables from the master", "WARN",
             "spectrum/dipole not parsed - fewer fields will go into the block")
    gap = props.get("homo_lumo_gap_ev")
    step(f"{element}: deterministic HOMO-LUMO gap",
         "PASS" if gap is not None else "FAIL",
         f"gap={gap:.4f} eV (alpha={props.get('gap_alpha_ev')}, "
         f"beta={props.get('gap_beta_ev')}), gap pass "
         f"{vres.get('gap_elapsed') or 0:.1f} s"
         if gap is not None else "gap pass produced no virtual spectrum")

    if not keep:
        print(f"  (CP2K logs remain in {workdir})")


def print_summary():
    hr("SUMMARY")
    n_fail = sum(1 for _n, s, _c in STEPS if s == "FAIL")
    n_warn = sum(1 for _n, s, _c in STEPS if s == "WARN")
    n_pass = sum(1 for _n, s, _c in STEPS if s == "PASS")
    for name, status, note in STEPS:
        if status in ("FAIL", "WARN"):
            print(f"  {status:5s} {name} :: {note}")
    print(f"\n  PASS={n_pass}  WARN={n_warn}  FAIL={n_fail}   "
          f"time {time.time() - START_TS:.1f} s")

    hr("PASTE THIS INTO THE CHAT (for diagnostics)")
    print(f"project: {ROOT}")
    print(f"python: {sys.version.split()[0]}")
    if STEPS:
        print(f"PASS={n_pass} WARN={n_warn} FAIL={n_fail}")
    for p in PROBLEMS:
        print(f"  {p}")
    print(f"full log: {LOG_PATH}")
    print("--- last 60 log lines ---")
    try:
        with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        for ln in lines[-60:]:
            print(ln)
    except Exception as e:
        print(f"(log not read: {e})")

    return 1 if n_fail else 0


def main():
    ap = argparse.ArgumentParser(description="Health check of the CP2K+MACE project (zero-trust)")
    ap.add_argument("--no-cp2k", action="store_true", help="do not run CP2K calculations")
    ap.add_argument("--elements", default="", help="comma-separated element list (default: the element from config.json)")
    ap.add_argument("--keep-files", action="store_true", help="keep CP2K logs (they are kept by default too)")
    args = ap.parse_args()

    setup_logging()
    hr("CP2K + MACE PROJECT CHECK (zero-trust)")
    print(f"start: {time.strftime('%Y-%m-%d %H:%M:%S')}")

    rc = 0
    try:
        step_env()
        cfg, pot, _worker_mod = step_project_modules()
        cp2k_cmd = find_cp2k((cfg or {}).get("cp2k_cmd"))
        has_cp2k = step_cp2k(cp2k_cmd)
        step_offline_tests()
        step_props_parsers()

        if args.no_cp2k:
            step("real mini runs", "SKIP", "--no-cp2k")
        elif not has_cp2k:
            step("real mini runs", "SKIP", "CP2K not found")
        elif cfg is None:
            step("real mini runs", "SKIP", "config.json was not read")
        else:
            from dftnet.worker import cp2k as cp2k_runner
            if args.elements:
                elements = [e.strip() for e in args.elements.split(",") if e.strip()]
            else:
                # Default: only the system from config.json: Fe2 runs long
                # (almost degenerate d states); enable it with --elements Cu,Fe.
                system = cfg.get("system") or {}
                comp = system.get("composition") or {}
                name = system.get("name") or cfg.get("element", "Cu")
                if len(comp) > 1:
                    step("real mini runs", "SKIP",
                         f"system {name} has several elements - offline checks only")
                    elements = []
                else:
                    elements = [name]
            for el in elements:
                try:
                    step_element_chain(cp2k_runner, cfg, el, cp2k_cmd,
                                       keep=args.keep_files)
                except Exception as e:
                    step(f"{el}: mini run", "FAIL", f"{type(e).__name__}: {e}")
                    traceback.print_exc()
    except KeyboardInterrupt:
        print("\ninterrupted by the user")
        rc = 130
    except Exception as e:
        step("health-check", "FAIL", f"{type(e).__name__}: {e}")
        traceback.print_exc()
        rc = 1

    rc = max(rc, print_summary())
    sys.stdout = _orig_out
    sys.stderr = _orig_err
    return rc


if __name__ == "__main__":
    sys.exit(main())
