"""Startup gates and report: what must hold before the master serves requests.

These functions are the entry layer's UI: they check the chain against the node
configuration (charge, chemistry, CP2K build), open the wallet, look at the chain
integrity, and print what the operator sees. They do not run per request; the
runtime events are logged from the modules that own them.

Everything the checks need arrives in StartupContext (config, secure-transport
state, bind address, blobs, worker state, the quarantine sweep, the password
prompt): the entry point wires it once and the checks stay testable.
"""

import argparse
import os
import sys
from dataclasses import dataclass
from typing import Any, Callable

import uvicorn

from dftnet import chain as chain_mod
from dftnet.chain import genesis as genesis_mod
from dftnet.core import cli
from dftnet.master import blocks as block_assembly
from dftnet.master import snapshot_sync
from dftnet.protocol import crypto
from dftnet.wallet import settings as wallet_settings
from dftnet.wallet import store as wallet_store
from dftnet.worker import cp2k as cp2k_runner
from i18n import tr


@dataclass(frozen=True)
class StartupContext:
    """What the startup checks need from the master, wired once in main.

    Attributes:
        cfg: the loaded config (paths, chemistry, charge, CP2K build).
        secure: transport encryption is installed and connected.
        bind: master bind address; loopback means no encryption is acceptable.
        loopback_hosts: addresses treated as local.
        blobs: blob bookkeeping (`app_blobs()`).
        state: the master state (`app_state()`).
        args: parsed command line (wallet name, password, port).
        password: callable returning the master wallet password.
        quarantine_sweep: callable removing old quarantined blocks.
    """

    cfg: dict
    secure: bool
    bind: str
    loopback_hosts: Any
    blobs: Any
    state: Any
    password: Callable[[], str | None]
    quarantine_sweep: Callable[[], int]
    load_id_set: Callable[[str], set]
    queue_lock: Any
    sync_stage: Callable[[str], None]
    args: Any = None


def chemistry_brief(chem: dict) -> str:
    return ", ".join(f"{sym}: {rec.get('basis')}/{rec.get('potential')}"
                     for sym, rec in sorted((chem or {}).items()))


def check_chain_charge(ctx: StartupContext) -> None:
    """Charge is an input of the calculation: it cannot change mid-chain."""
    local = int(ctx.cfg.get("charge") or 0)
    pinned = chain_mod.chain_header(ctx.cfg["output_dir"]).get("charge")
    if pinned is None:
        print(f"[Master] {tr('System charge')}: {local}")
        return
    if int(pinned) != local:
        print(f"[Master] FAIL {tr('chain charge')} {pinned} != {tr('configuration')} {local}:")
        print(f"[Master]   {tr('charge is part of block_id and changes the electrons of the system.')}")
        sys.exit(3)
    print(f"[Master] {tr('Charge matches the chain')}: {local}")


def check_chain_chemistry(ctx: StartupContext) -> None:
    """Chemistry is a chain property: change basis/potential and it is another chain.

    Otherwise the master would append blocks with another basis to a chain computed
    others, and peers (and the master itself via verify_chain) rejected such a block.
    """
    local = ctx.cfg.get("chemistry") or {}
    pinned = chain_mod.chain_chemistry(ctx.cfg["output_dir"])
    if pinned is None:
        print(f"[Master] Chemistry: {chemistry_brief(local)}")
        return
    if pinned != local:
        print("[Master] FAIL element catalogue does not match the chain:")
        for sym in sorted(set(pinned) | set(local)):
            if pinned.get(sym) != local.get(sym):
                print(f"  - {sym}: chain {pinned.get(sym)}, "
                      f"node {local.get(sym)}")
        print("[Master]   Basis/potential are part of block_id: this is another chain.")
        print("[Master]   Restore the catalogue or run the chain under another system.name.")
        sys.exit(3)
    print(f"[Master] Chemistry matches the chain: {chemistry_brief(local)}")


def dry_run_cp2k_input(ctx: StartupContext) -> None:
    """Dry-run .inp of the current system without CP2K + check against image data."""
    problems = cp2k_runner.check_data_files(ctx.cfg.get("chemistry") or {})
    if problems:
        print("[Master] FAIL element catalogue diverges from CP2K data:")
        for p in problems:
            print(f"  - {p}")
        sys.exit(2)
    path = os.path.join(ctx.cfg["output_dir"], "dry_run",
                        f"{ctx.cfg['element']}_formula.inp")
    try:
        cp2k_runner.dry_run_input(ctx.cfg, ctx.cfg["composition"], path)
    except Exception as e:  # noqa: BLE001
        print(f"[Master] FAIL dry-run .inp was not built: {e}")
        sys.exit(2)
    print(f"[Master] Dry-run CP2K input built without a run: {path}")


def check_cp2k_build(ctx: StartupContext) -> None:
    """CP2K build: a reproducibility label, not a participation condition.

    A node with a local build (local CP2K, cluster image) used to either not
    start or fail to read its own blocks. The build is now in block_id (it makes
    the block byte-reproducible), but it does not pin the chain: a foreign block is
    verified by its own run from its .wfn, and numbers within tolerances decide.
    The function only reports which build computed the chain.
    """
    build = ctx.cfg["cp2k_build"]
    pinned = chain_mod.chain_build(ctx.cfg["output_dir"])
    # Build is a reproducibility label, not a tolerance: cp2k_build is in block_id,
    # but a block is verified by recomputation from its .wfn, so the chain can be
    # continued by another build - numbers are still compared. Here we only say
    # which build computed the chain.
    if pinned:
        if pinned != build:
            print(f"[Master] WARN chain {ctx.cfg['element']} was started by build:")
            print(f"          {pinned}")
            print(f"          this node computes with build {build!r}")
            print("[Master]   The build is in block_id for byte reproducibility;")
            print("[Master]   blocks are verified by recomputation, differences within")
            print("[Master]   tolerances (E 0.02 eV) are normal. Your own CP2K is not required.")
        else:
            print(f"[Master] CP2K build matches the chain: {pinned}")
        return
    if cp2k_runner.cp2k_build_allowed(build):
        print(f"[Master] CP2K build: {build}")
        return
    if not cp2k_runner.cp2k_build_identified(build):
        print("[Master] WARN CP2K_BUILD is not set (old image or run outside the "
              "image): the block will say 'build not specified'")
        return
    print(f"[Master] WARN CP2K build {build} is not in the network build list.")
    print("[Master]   This does not prevent computing: the build is written to block_id for")
    print("          reproducibility, and blocks are verified by recomputation.")
    print("          Add the build to the network list with: CP2K_ALLOW_BUILD=<digest>")
    for allowed in cp2k_runner.CP2K_BUILD_EXPECTED:
        print(f"  - {allowed}")


def check_secure_transport(ctx: StartupContext) -> None:
    """Fail-closed: without encryption listen on loopback only.

    Otherwise (audit, H1), without cryptography the master would silently run
    in clear text, and worker sessions, the admin token and task contents
    would travel over the LAN openly.
    """
    if ctx.secure:
        return
    if ctx.bind not in ctx.loopback_hosts:
        print(f"[Master] FAIL transport encryption is not connected (no cryptography "
              f"or the middleware did not install), while the master listens on {ctx.bind}.")
        print("[Master] FAIL refusing to start: sessions and the admin token would go in clear "
              "text. Install cryptography or run with "
              "ctx.bind=127.0.0.1 (local workers only).")
        raise SystemExit(2)
    print(f"[Master] ! transport encryption unavailable: the master listens only on "
          f"{ctx.bind}, network workers cannot connect")


def _say(text: str) -> None:
    """One startup line: stdout is teed to the master log by the entry point."""
    print(text)


def configure_payout(ctx: StartupContext) -> None:
    """Where the master's coinbase share goes: an address (default) or a wallet.

    Pool style: the master needs only a payable address and does not know any
    keys. The legacy `--wallet NAME` path still opens a wallet and uses its
    latest address, but a node started from the panel no longer does that.

    The address is checked before the chain is touched: a typo would destroy the
    emission, and the node must fail at start, not after hours of work.
    """
    address = (getattr(ctx.args, "reward_address", None)
               or os.environ.get("MASTER_REWARD_ADDRESS") or "").strip()
    wallet_name = getattr(ctx.args, "wallet", None) or os.environ.get("MASTER_WALLET")
    if address:
        if not crypto.address_is_valid(address):
            _say(f"[Master] FAIL reward address {address!r} is not a payable "
                 f"dft1... address")
            sys.exit(2)
        ctx.cfg["reward_address"] = address
        ctx.cfg["wallet"] = None
        _say(f"[Master] Reward address: {address} (no wallet is opened)")
        return
    if not wallet_name:
        _say("[Master] FAIL no reward address: pass --reward-address "
             "(or MASTER_REWARD_ADDRESS). The legacy --wallet NAME + "
             "MASTER_PASSWORD still works.")
        sys.exit(2)
    # A second master (results-<port>) may share one wallet store: --wallet-dir.
    wallet_dir = getattr(ctx.args, "wallet_dir", None) or ctx.cfg["wallet_dir"]
    conn = wallet_store.open_wallets(wallet_dir)
    ctx.cfg["wallet_conn"] = conn
    try:
        wallet = wallet_store.open_wallet(conn, wallet_name, ctx.password())
    except wallet_store.WalletError as e:
        print(f"[Master] FAIL {e}")
        sys.exit(2)
    ctx.cfg["wallet"] = wallet
    mkey = wallet.latest_key()
    ctx.cfg["reward_address"] = mkey["address"]
    _say(f"[Master] Wallet \"{wallet.name}\" (legacy mode): addresses "
         f"{len(wallet.keys())}, key #{mkey['id']}: {mkey['address']}")
    _say(f"[Master] Confirmations before the balance is available: "
         f"{wallet_settings.confirmations()} (src/wallet.json)")


def check_chain_at_startup(ctx: StartupContext) -> None:
    """We work only with an intact chain; a diverged UTXO index is rebuilt."""
    # Block 1 is the consensus genesis, not a task: write it before the
    # integrity check, so this node can never adopt a foreign genesis.
    try:
        seeded = genesis_mod.ensure(ctx.cfg["output_dir"], ctx.cfg)
    except genesis_mod.GenesisError as e:
        print(f"[Master] FAIL genesis: {e}")
        sys.exit(4)
    if seeded.get("seeded"):
        print(f"[Master] Genesis: seeded block 1 {seeded['block_id'][:16]}...")
    status = ctx.cfg.get("dft_status")
    if status is not None:
        status.migrate(chain_mod.list_blocks(ctx.cfg["output_dir"]))
    chk = block_assembly.check_chain_integrity(ctx.cfg, chain_mod, tr=tr)
    if not chk["ok"]:
        print("[Master] FAIL chain is damaged:")
        for p in chk["problems"][:10]:
            print(f"  - {p}")
        sys.exit(3)
    # The identity is consensus (every block and every transaction carries it),
    # so the operator sees which chain this node serves: two chains of one
    # element are different chains (audit 6e0b05f, M-01). It goes out with the
    # chain line above - this module is UI and does not mix print with the sink.
    print(f"[Master] Chain: {chk['blocks']} block(s), intact | identity "
          f"{(chain_mod.forkid(ctx.cfg['output_dir'])
             or 'none yet (block 1 defines it)')[:16]}")
    with ctx.blobs.lock:
        ctx.blobs.used.update(chk.get("used_blobs") or ())
    print(f"[Master] Blobs: in use {len(ctx.blobs.used)}, "
          f"garbage collection every 10 min")
    if ctx.quarantine_sweep():
        print("[Master] quarantine: old quarantined blocks removed")
    # A derived index may be built from a peer snapshot instead of a replay,
    # but only at a block this node verified with its own CP2K; otherwise the
    # replay below is the path (the function logs its own verdict).
    snap = snapshot_sync.try_at_startup(ctx.cfg)
    # The index is derived: compare COUNT/SUM of UTXO with the files (O(n), at
    # startup only). A mismatch means a rebuild, not silently wrong balances.
    # After an installed snapshot this comparison IS the replay the snapshot
    # just replaced - the set was checked leaf by leaf against a CP2K-verified
    # header, and the integrity check above tied the files to that header - so
    # it is skipped (the event chain.snapshot_applied is the record).
    if snap.get("applied"):
        return
    try:
        from dftnet.chain import index as chain_index_mod
        parity = chain_index_mod.assert_parity(ctx.cfg["output_dir"])
        if parity["ok"]:
            print(f"[Master] UTXO index: {parity['index_count']} outputs - "
                  f"matches the files (as a set)")
        else:
            print(f"[Master] ! UTXO index diverged from the files "
                  f"({parity['reason']}) - rebuilt from blocks")
    except Exception as e:  # noqa: BLE001
        print(f"[Master] ! index parity check failed: {e}")


def check_runtime(ctx: StartupContext) -> None:
    """CP2K build, chemistry and charge gates, then one dry run of the input."""
    ctx.cfg["cp2k_version"] = cp2k_runner.cp2k_version(ctx.cfg)
    ctx.cfg["cp2k_build"] = cp2k_runner.cp2k_build(ctx.cfg)
    print(f"[Master] CP2K {ctx.cfg['cp2k_version']}")
    check_cp2k_build(ctx)
    check_chain_chemistry(ctx)
    check_chain_charge(ctx)
    dry_run_cp2k_input(ctx)


def prepare_tasks(ctx: StartupContext) -> None:
    """Failed ids from disk, then the queue of the current stage."""
    print("\n" + "=" * 60)
    print("TASK SETUP (no structure generation by the master)")
    print("=" * 60)

    failed_ids = ctx.load_id_set(ctx.cfg["failed_ids_file"])
    with ctx.queue_lock:
        ctx.state.failed_tasks.update(failed_ids)

    ctx.sync_stage("start")
    stage = ctx.cfg["_stage_info"]
    print(f"[Master] Schedule: stage {stage['stage']}, cluster n={stage['n_atoms']}, "
          f"{stage['blocks']} blocks per stage ({stage['done']} done)")
    with ctx.queue_lock:
        print(f"[Server] Queue filled. Total tasks: {len(ctx.state.pending_tasks)}")


def get_args():
    """Master command line: port, wallet name, extra peers, results directory."""
    cli.refuse_password_flag("MASTER_PASSWORD")
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--port", type=int, default=None,
                        help="FastAPI server port (otherwise port from config.json or 8000)")
    parser.add_argument("--wallet", type=str, default=None,
                        help="legacy: master wallet name (otherwise MASTER_WALLET); "
                             "prefer --reward-address")
    parser.add_argument("--reward-address", type=str, default=None,
                        help="payable dft1... address the master's block reward goes "
                             "to (otherwise MASTER_REWARD_ADDRESS); no wallet is opened")
    parser.add_argument("--peer", action="append", default=None,
                        help="URL of another master for sync (several allowed)")
    parser.add_argument("--results-dir", default=None,
                        help="results directory (for a second master on the same machine)")
    parser.add_argument("--wallet-dir", default=None,
                        help="wallet files directory (default <results>/wallets); a "
                             "second master may share the wallets of the first one")
    args, _ = parser.parse_known_args()
    return args


def run_fastapi_server(app: Any, bind: str, port: int) -> None:
    """Serve the app; the entry point passes its own app and bind address."""
    uvicorn.run(app, host=bind, port=port, log_level="warning")
