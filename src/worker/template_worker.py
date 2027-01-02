#!/usr/bin/env python3
"""Start a v30.1 template worker (pool style: reward address + node key).

The prologue is the v30 worker's own flow: node key, payout address,
registration, sessions, heartbeat. The work loop is TemplateRunner: ask any
master for a template, compute the draw through runner.run_task, submit the
result; busy/unreachable keeps it in the outbox and the next cycle delivers it
to another master. The physics (`cfg`) travels with the offer and is never
trusted by the master, which re-checks the block against its own config.
"""

import argparse
import functools
import json
import os
import re
import sys
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))          # src/

from dftnet.core import identity  # noqa: E402
from dftnet.core import quarantine  # noqa: E402
from dftnet.core import local_token as local_token_mod  # noqa: E402
from dftnet.protocol import crypto  # noqa: E402
from dftnet.wallet import store as wallet_store  # noqa: E402
from dftnet.worker import (  # noqa: E402
    client,
    profile_policy,  # noqa: E402
    runner,
)
from dftnet.worker import masters as worker_masters  # noqa: E402
from dftnet.worker import status as worker_status  # noqa: E402
from dftnet.worker.relevance import (  # noqa: E402
    RELEVANCE_STATUS_TIMEOUT_SEC,
    ask_masters,
)
from dftnet.worker.job_store import PendingJob  # noqa: E402
from dftnet.worker.template_client import Outbox  # noqa: E402
from dftnet.worker.template_compute import compute_with_runner  # noqa: E402
from dftnet.worker.template_http import (  # noqa: E402
    http_post,
    state_uploader,
    template_status,
)
from dftnet.worker.template_runner import TemplateRunner  # noqa: E402


def _is_private_worker_refusal(exc: Exception) -> bool:
    """Did the master refuse THIS worker by policy (HTTP 403)?

    A private master accepts only its own workers and answers
    `{"detail": "Private worker policy"}`. That is not a network
    failure (do not advance the no-response ladder) and not a broken
    registration: put it on a long cooldown instead of logging the
    same warning every registration cycle.
    """
    resp = getattr(exc, "response", None)
    if resp is None or int(getattr(resp, "status_code", 0) or 0) != 403:
        return False
    try:
        body = resp.json() or {}
    except Exception:  # noqa: BLE001 - fall back to the text body
        body = {}
    detail = (body.get("detail") if isinstance(body, dict) else body) \
        or getattr(resp, "text", "") or ""
    return "private worker policy" in str(detail).lower()


def _safe_name(name: str) -> str:
    """A file-name-safe worker label (the outbox is per worker)."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", str(name or ""))[:40]
    return cleaned or "worker"


def main() -> int:
    """Parse, register like the v30 worker, then run the template loop."""
    parser = argparse.ArgumentParser(description="Start the CP2K template worker")
    parser.add_argument("--name", default=None, help="worker label (wallet name)")
    parser.add_argument("--reward-address", default=None,
                        help="payable dft1... address (or WORKER_REWARD_ADDRESS)")
    parser.add_argument("--wallet", default=None,
                        help="legacy wallet name (or WORKER_WALLET): its latest "
                             "address is the payout address")
    parser.add_argument("--master", action="append", default=None,
                        help="master URL (several allowed; the first is primary)")
    parser.add_argument("--retry-delay", type=int, default=10,
                        help="pause between registration attempts (s)")
    parser.add_argument("--element-filter", default=None,
                        help="take only templates of this element (or "
                             "WORKER_ELEMENT_FILTER); empty = any element")
    args = parser.parse_args()
    element_filter = str(args.element_filter
                         or os.environ.get("WORKER_ELEMENT_FILTER")
                         or "").strip()
    if element_filter and not re.match(
            r"^[A-Za-z][A-Za-z0-9._-]{0,63}$", element_filter):
        sys.stderr.write("FAIL --element-filter must be an element symbol; "
                         f"got {element_filter!r}\n")
        return 2

    worker_cfg = runner.load_worker_config(None)
    results_root = os.path.join(
        runner.PROJECT_ROOT,
        str(os.environ.get("WORKER_RESULTS_DIR")
            or worker_cfg.get("results_dir") or "results"))
    worker_name = args.name or identity.new_worker_name()
    local_token_path = local_token_mod.token_path(results_root)

    def local_token_value() -> str:
        """The master's loopback trust token of this machine ("" -> remote)."""
        return local_token_mod.read_token(local_token_path)

    node_seed = None
    try:
        from dftnet.transport import identity as node_identity
        from dftnet.transport.client import SecureClient
        node_seed = node_identity.load_or_create(
            node_identity.path_for(results_root, "worker", worker_name))
        client.CLIENT = SecureClient(
            node_seed, os.path.join(results_root, "worker_trust.json"))
    except Exception as e:  # noqa: BLE001 - a master answers 426 without it
        sys.stderr.write(f"WARN transport encryption unavailable ({e})\n")
        client.CLIENT = None

    reward = (args.reward_address
              or os.environ.get("WORKER_REWARD_ADDRESS") or "").strip()
    wallet = None
    wallet_name = args.wallet or os.environ.get("WORKER_WALLET")
    if not reward and wallet_name:
        # Legacy wallet mode: the payout address is the wallet's latest key;
        # registration proves its ownership instead of the node-key claim.
        conn = wallet_store.open_db(os.path.join(results_root, "keys.db"))
        password = os.environ.get("WORKER_PASSWORD")
        if password is None and sys.stdin.isatty():
            import getpass
            password = getpass.getpass("Worker password: ")
        if password is None:
            sys.stderr.write(
                "FAIL worker password is required (WORKER_PASSWORD)\n")
            return 2
        try:
            wallet = wallet_store.open_wallet(conn, wallet_name, password)
        except wallet_store.WalletError as e:
            sys.stderr.write(f"FAIL {e}\n")
            return 2
        key = wallet.latest_key()
        reward = str((key or {}).get("address") or "")
    if not reward or not crypto.address_is_valid(reward):
        sys.stderr.write(
            f"FAIL a worker needs a payable --reward-address; got {reward!r}\n")
        return 2
    if node_seed is None:
        sys.stderr.write("FAIL the node identity is unavailable - cannot sign\n")
        return 2
    if wallet is not None:
        public_key = str((wallet.latest_key() or {}).get("public_key") or "")
        client.PAYOUT_SIGNER = None
    else:
        from dftnet.transport import secure as transport_secure
        ed_seed = transport_secure.node_ed_seed(node_seed)
        public_key = crypto.public_key_from_seed(ed_seed).hex()
        client.PAYOUT_SIGNER = lambda msg: crypto.sign(ed_seed, msg)

    masters = [str(m).rstrip("/") for m in (args.master or []) if str(m).strip()]
    if not masters:
        masters = ["http://127.0.0.1:8000"]
    reg, primary = client.register_with_retry(
        masters, worker_name, reward, public_key, wallet=wallet,
        retry_delay=args.retry_delay)
    lock = threading.Lock()
    refresh_lock = threading.Lock()
    sessions = {primary: {"worker_id": reg["worker_id"],
                          "session": reg["session"]}}
    worker_id = reg["worker_id"]
    logger = runner.setup_logger(
        worker_id, os.path.join(runner.PROJECT_ROOT, "logs", "workers"))
    logger.info(f"Template worker {worker_id} registered (name={worker_name})")
    wstatus = worker_status.WorkerStatus(runner.PROJECT_ROOT, worker_name)
    wstatus.update(worker_id=worker_id)
    wstatus.idle()

    def session_of(master: str) -> dict:
        """This master's worker_id/session ({} when there is none yet)."""
        with lock:
            return dict(sessions.get(master) or {})

    def usable_network_masters() -> list[str]:
        """Masters not in quarantine (exponential 300..10400 s, then removed).

        A quarantined address is not contacted at all: the refresh loop pings
        it again when its cooldown is over. An empty list means every known
        master is quarantined - the template loop then waits for the next
        refresh instead of hammering dead (or NAT-hidden) addresses.
        """
        return worker_masters.usable_masters(masters)

    def ensure_sessions() -> None:
        """Register on every usable master that has no session (fresh or dropped).

        A registration that fails because the master does not answer (refused,
        timed out, reset) feeds the same exponential ladder as a failed ping:
        after MASTER_QUARANTINE_FAILS contacts the address is not tried again
        until its cooldown, and after the last round it is removed. The log gets
        one line per quarantine transition, not an exception string per cycle.
        """
        with lock:
            missing = [m for m in usable_network_masters() if m not in sessions]
        for master in missing:
            try:
                one = client.register_once(master, worker_name, reward,
                                           public_key, wallet=wallet)
            except Exception as exc:  # noqa: BLE001 - one dead master
                text = str(exc)
                if _is_private_worker_refusal(exc):
                    worker_masters.note_policy_refusal(
                        master, logger,
                        reason="HTTP 403: Private worker policy")
                    continue
                if quarantine.is_no_response(text):
                    res = worker_masters.note_failure(
                        master, logger, reason=quarantine.short_reason(text))
                    if res.get("removed"):
                        with refresh_lock:
                            masters[:] = [m for m in masters if m != master]
                    continue
                logger.warning(f"{master}: registration failed: {exc}")
                continue
            if not one:
                continue
            worker_masters.note_success(master, logger)
            with lock:
                sessions[master] = {"worker_id": one["worker_id"],
                                    "session": one["session"]}
            logger.info(f"Template worker {one['worker_id']} registered "
                        f"(name={worker_name}) on {master}")

    def forget_session(master: str) -> None:
        """Drop a session the master refuses; ensure_sessions renews it."""
        if not master:
            return
        with lock:
            gone = sessions.pop(master, None)
        if gone:
            logger.warning(f"{master}: the session was refused - "
                           f"re-registering on the next cycle")

    def auth_params(master: str) -> dict:
        """The credential of exactly this master (none is shared across nodes)."""
        rec = session_of(master)
        return {"worker_id": rec.get("worker_id") or "",
                "session": rec.get("session") or ""}

    def uploader_for(master: str):
        """The streamed state upload bound to this master's own session."""
        def wid() -> str:
            return session_of(master).get("worker_id") or ""

        def sid() -> str:
            return session_of(master).get("session") or ""
        return state_uploader(master, wid, sid, logger)

    ensure_sessions()
    client.start_heartbeat(sessions, lock, logger)

    box: dict = {}

    def get_cfg() -> dict:
        """Offer physics + this worker's local execution paths."""
        current = box.get("runner")
        raw = dict(current.cfg) if current is not None else {}
        if not raw:
            return {}
        # Re-read worker.json so a panel edit (template deadline, timeout,
        # max_scf, ...) applies to the next template without a restart.
        local = runner.load_worker_config(None) or worker_cfg
        return runner._local_cfg(raw, runner.PROJECT_ROOT, results_root,
                                 worker_cfg=local)

    def check_relevance(template: dict) -> dict:
        """Ask every known master whether this template is still worth CP2K."""
        def ask(master: str, tpl: dict) -> dict:
            post = http_post(
                master, timeout=RELEVANCE_STATUS_TIMEOUT_SEC,
                params=functools.partial(auth_params, master),
                local_token=local_token_value)
            return template_status(post, tpl)
        return ask_masters(template, usable_network_masters(), ask)

    def reset_requested() -> bool:
        """Did the panel ask to drop THIS task (not the worker)?

        The panel writes logs/workers/status/<pid>.reset with the task's
        started_at. A marker from another (older) task is ignored, and the
        marker is consumed here; the active run is cancelled and the saved
        pending job is cleared, so the next cycle asks for a new template.
        """
        path = worker_status.reset_flag_path(runner.PROJECT_ROOT)
        if not os.path.exists(path):
            return False
        marker = {}
        try:
            with open(path, encoding="utf-8") as f:
                raw = f.read()
            parsed = json.loads(raw) if raw else {}
            marker = parsed if isinstance(parsed, dict) else {}
        except (OSError, ValueError) as exc:
            logger.warning(f"Reset marker is unreadable: {exc}")
        try:
            os.remove(path)
        except OSError as exc:
            logger.warning(f"Reset marker is not removed: {exc}")
        current = wstatus.data.get("started_at")
        wanted = marker.get("started_at")
        try:
            stale = (wanted is not None and current is not None
                     and abs(float(wanted) - float(current)) > 1.0)
        except (TypeError, ValueError):
            stale = False
        if stale:
            logger.warning("Ignored a reset request from a previous task")
            return False
        pending.clear()
        logger.warning("Reset of the current task requested from the panel")
        return True

    raw_compute = compute_with_runner(runner.run_task, get_cfg, logger,
                                      relevance=check_relevance,
                                      should_cancel=reset_requested)

    def compute(template, species, points):
        """Run one draw and show it on the worker card while CP2K works."""
        cfg = get_cfg() or {}
        template = template or {}
        runner_now = box.get("runner")
        source = str(getattr(runner_now, "task_master", "") or "")
        wstatus.working(
            element=cfg.get("element"), potential=cfg.get("potential"),
            n_atoms=int(template.get("n_atoms") or len(species)),
            dim=int(template.get("dim") or 3),
            struct_id=f"t{str(template.get('template_hash'))[:12]}",
            master=source, started_at=time.time())
        # A CP2K run can last many minutes. The main loop is blocked inside
        # it, so without this thread the worker never learns about masters
        # discovered by gossip in the meantime and asks /template-status only
        # the old list (live 2026-12-22: after a reorg the new masters were
        # learned only after the wasted run finished).
        def _refresh_during_run() -> None:
            refresh_masters_now()
            ensure_sessions()

        refresher = worker_masters.BackgroundRefresh(
            _refresh_during_run, worker_masters.PEER_REFRESH_SEC, logger)
        refresher.start()
        try:
            return raw_compute(template, species, points)
        finally:
            refresher.close()
            wstatus.idle()

    templates_dir = os.path.join(results_root, "templates")
    outbox_path = os.path.join(templates_dir,
                               f"outbox-{_safe_name(worker_name)}.json")
    legacy = os.path.join(templates_dir, "outbox.json")
    if not os.path.exists(outbox_path) and os.path.exists(legacy):
        # One outbox per worker: two workers on one node must not overwrite
        # each other's kept results. The single file of older runs moves to
        # the first worker that starts.
        try:
            os.replace(legacy, outbox_path)
            logger.info(f"the legacy outbox moved to {outbox_path}")
        except OSError as exc:
            logger.warning(f"the legacy outbox is not moved: {exc}")
    outbox = Outbox(outbox_path)
    # The job being computed right now: a stop of the worker must not lose
    # the template and the CP2K run already paid for it (resumed on start).
    pending = PendingJob(os.path.join(
        templates_dir, f"job-{_safe_name(worker_name)}.json"))
    initial_masters = usable_network_masters()
    template_runner = TemplateRunner(
        worker_address=reward, worker_id=worker_id,
        posts=[http_post(m, params=functools.partial(auth_params, m),
                         local_token=local_token_value)
               for m in initial_masters],
        compute=compute, outbox=outbox,
        upload_state=[uploader_for(m) for m in initial_masters],
        masters=initial_masters, ensure=ensure_sessions,
        on_auth=forget_session,
        profile_check=profile_policy.make_check(worker_cfg),
        pending=pending, relevance=check_relevance,
        element_filter=element_filter)

    def refresh_masters_now() -> None:
        """Ping masters, learn new ones (get_masters/peers), adopt the list.

        Quarantined masters stay in `masters` for the cooldown, but the
        transports (fetch, submit, state upload) only see the usable ones,
        so a dead address costs no connect timeout on every cycle.
        """
        with refresh_lock:
            worker_masters.refresh_masters(masters, logger, client._http())
            active = usable_network_masters()
            current = list(getattr(template_runner.client, "masters", [])
                           or [])
            if active != current:
                template_runner.reconfigure(
                    masters=active,
                    posts=[http_post(m, params=functools.partial(auth_params, m),
                                     local_token=local_token_value)
                           for m in active],
                    upload_state=[uploader_for(m) for m in active])
                logger.info(f"Masters after discovery: {len(active)}: "
                            + ", ".join(active))

    template_runner.refresh = refresh_masters_now
    box["runner"] = template_runner
    logger.info(f"Template loop: {len(masters)} master(s); outbox "
                f"{outbox.path}; element filter: {element_filter or 'any'}")
    try:
        template_runner.run()
    except KeyboardInterrupt:
        logger.info("Template worker stopped by the user")
    except Exception as exc:  # noqa: BLE001 - the loop must not die on one offer
        logger.error(f"Template loop crashed: {type(exc).__name__}: {exc}")
        return 1
    finally:
        wstatus.clear()
    return 0


if __name__ == "__main__":
    sys.exit(main())
