#!/usr/bin/env python3
"""The worker's side of the master protocol: sessions, submission, heartbeat.

Everything here is a network call to a master; none of it runs CP2K. The task
loop (runner.py) decides WHAT to compute, this module decides HOW to reach a
master: registration with proof of key, state upload, result delivery, the
payout check and the background heartbeat.

The client is per address: one master's worker_id/session proves nothing to
another, so registration and heartbeat happen separately for each master.
"""

import json
import os
import sys
import threading
import time

import requests

from ..protocol import crypto
from ..protocol.tx import policy_addresses, policy_pays_alone
from .masters import alive_masters

RETRY_DELAY = 5  # seconds between connection attempts to the server

# Encrypted master client. None - plain requests (offline tests).
CLIENT = None

# Pool-style payout: the worker starts with a reward ADDRESS and no wallet. The
# registration nonce is then signed with the worker's own NODE key (the same
# identity the transport uses), and the address is only a claim: the master pays
# it, so a wrong address costs the worker, not the master. `None` means the
# legacy wallet path (proof that the worker holds the address keys).
PAYOUT_SIGNER = None
SIGN_PREFIX = b"cp2k-mace-register:"


def _http():
    """Client for master requests: encrypted when configured."""
    return CLIENT if CLIENT is not None else requests


HEARTBEAT_SEC = 30       # how often to tell the master "I am alive" (also during a run)

# A master answer that will never change by retrying the same result: the state
# was verified and rejected, or the task head moved on. Only busy/unreachable
# answers are worth another attempt.
FINAL_STATUSES = frozenset({"rejected", "stale"})


def _upload_state(base_url: str, session: str, worker_id: str,
                  struct_id: str, path: str | None, logger,
                  timeout: int = 1800) -> str | None:
    """
    Uploads -RESTART.wfn to the master as a STREAM (requests reads the file in chunks).

    The state is not put into JSON: on a cluster that is gigabytes of base64 in
    memory on both sides. The master returns sha256, and that is passed to /submit-result.
    """
    if not path or not os.path.exists(path):
        logger.warning("no state file - nothing to upload")
        return None
    try:
        with open(path, "rb") as f:
            if CLIENT is not None:
                # session/ticket travel in an encrypted request, the file goes in the clear
                r = CLIENT.upload_state(
                    base_url + "/submit-state",
                    {"worker_id": worker_id, "session": session,
                     "struct_id": struct_id},
                    f, timeout=timeout)
            else:
                r = requests.post(
                    base_url + "/submit-state",
                    params={"worker_id": worker_id, "session": session,
                            "struct_id": struct_id},
                    data=f,
                    headers={"Content-Type": "application/octet-stream"},
                    timeout=timeout)
        if r.status_code != 200:
            logger.warning(f"master did not accept the state: HTTP {r.status_code} "
                           f"{r.text[:200]}")
            return None
        sha = str((r.json() or {}).get("sha256") or "")
        return sha or None
    except Exception as e:  # noqa: BLE001
        logger.warning(f"state upload error: {e}")
        return None


def _register_once(reg_url: str, name: str, pubkey_hash: str, public_key: str,
                   wallet=None) -> dict | None:
    """
    One registration attempt with proof of key.

    The master issues a one-time nonce, the worker signs it with the private key
    and gets worker_id + session. The session is the only credential: worker_id
    itself is public (/queue-status), tasks are not issued by it.
    Returns {"worker_id", "session", ...} or None.
    """
    payload = {"name": name, "pubkey_hash": pubkey_hash, "public_key": public_key}
    http = _http()
    if wallet is not None:
        # the one-time nonce also goes through the encrypted channel (it is the proof)
        challenge_url = reg_url.replace("/register-worker", "/register-challenge")
        ch = http.post(challenge_url, timeout=10) if CLIENT is not None \
            else http.get(challenge_url, timeout=10)
        ch.raise_for_status()
        nonce = str((ch.json() or {}).get("nonce") or "")
        if not nonce:
            return None
        payload["nonce"] = nonce
        payload["signature"] = wallet.sign(
            pubkey_hash, b"cp2k-mace-register:" + bytes.fromhex(nonce)).hex()
        # the payout address commits to both keys: registration proves both halves
        if crypto.address_pq_commitment(pubkey_hash) is not None:
            payload["pq_public_key"] = wallet.pq_public_for(pubkey_hash).hex()
    elif PAYOUT_SIGNER is not None:
        # Address-only claim: prove the node key, name the payout address.
        challenge_url = reg_url.replace("/register-worker", "/register-challenge")
        ch = http.post(challenge_url, timeout=10) if CLIENT is not None \
            else http.get(challenge_url, timeout=10)
        ch.raise_for_status()
        nonce = str((ch.json() or {}).get("nonce") or "")
        if not nonce:
            return None
        payload["nonce"] = nonce
        payload["signature"] = bytes(PAYOUT_SIGNER(
            SIGN_PREFIX + bytes.fromhex(nonce))).hex()
        payload["payout_proven"] = False
    reg_resp = http.post(reg_url, json=payload, timeout=10)
    reg_resp.raise_for_status()
    reg_data = reg_resp.json() or {}
    if reg_data.get("worker_id") and reg_data.get("session"):
        return reg_data
    return None


def register_with_retry(reg_urls, name: str, pubkey_hash: str, public_key: str,
                        wallet=None, retry_delay: int = RETRY_DELAY):
    """Registers until SOME master from the list issues a session.

    The list order is a hint, not a requirement: the worker used to block on
    master #1, and if it was down the other addresses were useless. Now it
    cycles through the list. Returns (reg, url) - where it registered.
    """
    urls = ([reg_urls] if isinstance(reg_urls, str) else list(reg_urls or []))
    while True:
        for base in urls:
            reg_url = str(base).rstrip("/") + "/register-worker"
            print(f"Registering on server {reg_url} "
                  f"(name={name}, pubkey={pubkey_hash[:12]}...)")
            try:
                reg = _register_once(reg_url, name, pubkey_hash, public_key, wallet)
                if reg:
                    return reg, str(base).rstrip("/")
                print("WARN server did not issue worker_id/session - trying the next one")
            except KeyboardInterrupt:
                print("\nWorker stopped by the user before registration.")
                sys.exit(0)
            except Exception as e:  # noqa: BLE001
                print(f"FAIL registration on {reg_url} did not succeed: {e}")

        print(f"No master from the list accepted the registration. "
              f"Retry in {retry_delay} s...")
        try:
            time.sleep(retry_delay)
        except KeyboardInterrupt:
            print("\nWorker stopped by the user before registration.")
            sys.exit(0)


def register_once(base_url: str, name: str, pubkey_hash: str,
                  public_key: str, wallet=None) -> dict | None:
    """One registration with one master (raises when it cannot be reached).

    The template worker registers with EVERY master it knows: one master's
    worker_id/session proves nothing to another, and a finished result may be
    delivered to any master that has the template's base. Reporting and
    skipping a dead master is the caller's business - this module only talks
    to one master and must not mix the sink into its print-based CLI output.
    """
    reg_url = str(base_url).rstrip("/") + "/register-worker"
    return _register_once(reg_url, name, pubkey_hash, public_key, wallet)


def _check_reward_in_chain(url: str, height, address: str, logger):
    """(paid, payees) for block `height`: coins to `address`, and to whom at all.

    The master answer (`reward_paid`) is a hint, not proof: a dishonest master
    would say "yes". The worker reads the block by height itself (audit 16, M-01).
    An output is canonical `{value, policy}` (a `p2pkh` with `address`, or a
    nested `timelock`/`hashlock`/`or`); the legacy `{value, address}` form is
    still read so an old block can be checked. Only an output we can spend
    ALONE (`p2pkh{us}`) counts as paid: a nested policy that merely lists our
    address can be taken or frozen by the master (audit 2026-12-14, B-1), so
    its address is still reported as a payee but its value is not claimed.
    Returns `(int, [str])` or None when the block could not be read.
    """
    if not height:
        return None
    try:
        # Public chain data goes in the CLEAR: the secure client speaks JSON
        # envelopes and cannot carry the zip (it read a JSON error instead of
        # the block - "File is not a zip file"). Integrity is the block hash.
        r = requests.get(f"{url}/chain/block/{int(height)}", timeout=30)
        if r.status_code != 200:
            return None
        import io as _io
        import zipfile
        with zipfile.ZipFile(_io.BytesIO(r.content)) as z:
            for name in z.namelist():
                if not (name.startswith("tx-") and name.endswith(".json")):
                    continue
                tx = json.loads(z.read(name).decode("utf-8"))
                if tx.get("type") != "coinbase":
                    continue
                total = 0
                seen: set[str] = set()
                for out in tx.get("outputs") or []:
                    if not isinstance(out, dict):
                        continue
                    policy = out.get("policy")
                    if isinstance(policy, dict):
                        payees = policy_addresses(policy)
                        ours = policy_pays_alone(policy, str(address))
                    elif isinstance(out.get("address"), str):
                        payees = {out["address"]}      # a pre-policy block
                        ours = out["address"] == str(address)
                    else:
                        payees, ours = set(), False
                    seen |= {str(p) for p in payees}
                    if ours:
                        try:
                            total += int(out.get("value") or 0)
                        except (TypeError, ValueError):
                            pass
                return total, sorted(seen)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"could not verify the payout in block {height}: {e}")
    return None


def reward_warning(url: str, struct_id: str, height: object,
                   reward_paid: object,
                   paid: tuple[int, list[str]] | None) -> str | None:
    """What to say when a master accepted a result but nobody paid us.

    `paid` is what `_check_reward_in_chain` returns: (value, payees) or None,
    never a bare number. Both submission paths (the primary one in runner.main
    and deliver_result here) build their warning through this function, because
    the primary path once compared the tuple itself with 0 - "TypeError: '<=' not
    supported between instances of 'tuple' and 'int'" on 2026-12-09 - and the
    crash hid exactly the warning it was there to print.

    Returns the sentence to log, or None when there is nothing to report.
    """
    block = f"block {height}"
    if paid is None:
        # The block could not be read (404, a zip without a coinbase): only the
        # master's own claim is left, and it is a hint, not proof.
        if reward_paid is True:
            return None
        return (f"Master {url} accepted {struct_id}, but there is no payout "
                f"confirmation (reward_paid={reward_paid}, {block}).")
    value, payees = paid
    if value <= 0:
        return (f"Master {url} accepted {struct_id}, but {block} has no output "
                f"I can spend alone (a plain p2pkh to my address) - the "
                f"reward was not paid (paid to: "
                f"{', '.join(payees) or 'nobody'}).")
    return None


def deliver_result(masters: list[str], primary: str, element: str, name: str,
                   pubkey_hash: str, struct_id: str, data: dict, logger,
                   attempts: int = 30, delay: int = 10,
                   wallet=None, public_key: str | None = None,
                   task: dict | None = None, state_path: str | None = None):
    """
    Looks for a master that will take a ready result (ready):
    GET /work/height (does it support the element) -> POST /register-worker with
    a nonce signature (worker_id + session) -> POST /submit-result ready.

    The ready request carries prev_id and nonce from the task: the work is bound
    to the chain head, and only a master with the same head can verify the frame
    (geometry == Generate(seed(prev_id, nonce))) and put it into a block.
    `/work/height` returns that head, so a master that has already moved on is
    skipped before registration and before the state upload; when every
    reachable master is past the task head, the work cannot be credited and the
    retries stop. Registration is per master: another master's worker_id proves
    nothing, and without a key signature nobody accepts a ready result.
    """
    order = [primary] + [m for m in masters if m != primary]
    want_head = str((task or {}).get("prev_id") or "")
    for attempt in range(1, attempts + 1):
        up = 0
        moved = 0
        for url in order:
            try:
                r = _http().get(url + "/work/height",
                                params={"element": element}, timeout=10)
                if r.status_code != 200:
                    continue
                info = r.json()
                if info.get("status") != "ok":
                    logger.info(f"{url}: {info.get('status')} - skipping")
                    continue
                up += 1
                head = str(info.get("head_sha256") or "")
                if want_head and head and head != want_head:
                    moved += 1
                    logger.info(
                        f"{url}: head {head[:12]}... is not the task head "
                        f"{want_head[:12]}... - work for an old head, skipping")
                    continue
                reg = _register_once(url + "/register-worker", name, pubkey_hash,
                                     public_key, wallet)
                if not reg:
                    logger.warning(f"{url}: registration with signature failed")
                    continue
                ready_data = dict(data or {})
                ready_data.pop("wfn_path", None)
                if state_path:
                    # another master - its own upload: its state is its own
                    sha = _upload_state(url, reg["session"], reg["worker_id"],
                                        struct_id, state_path, logger)
                    if not sha:
                        logger.warning(f"{url}: state was not uploaded")
                        continue
                    ready_data["state_sha256"] = sha
                if task:
                    # Binding to the head: (prev_id, nonce) is exactly the work the first
                    # master issued. Without it the new master can neither verify the frame
                    # nor put it into a block.
                    for field in ("prev_id", "nonce"):
                        if task.get(field) is not None:
                            ready_data[field] = task[field]
                sub = _http().post(url + "/submit-result", json={
                    "worker_id": reg["worker_id"],
                    "session": reg["session"],
                    "struct_id": struct_id,
                    "success": True,
                    "data": ready_data,
                    "ready": True,
                    "masters": alive_masters(masters),
                }, timeout=180)
                if sub.status_code != 200:
                    logger.warning(f"{url}: HTTP {sub.status_code}")
                    continue
                res = sub.json()
                status = str(res.get("status") or "")
                if status == "accepted":
                    paid = _check_reward_in_chain(url, res.get("height"),
                                                  pubkey_hash, logger)
                    note = reward_warning(url, struct_id, res.get("height"),
                                          res.get("reward_paid"), paid)
                    if note:
                        logger.warning(note)
                    return url, res
                if status in FINAL_STATUSES:
                    logger.warning(
                        f"{url}: {status} {res.get('reason', '')} - the result is "
                        f"final, not retrying")
                    return None, res
                logger.warning(f"{url}: {status} {res.get('reason', '')}")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"{url}: {e}")
        if want_head and up and moved == up:
            logger.warning(
                f"Every reachable master has moved past the task head "
                f"{want_head[:12]}... - the work cannot be credited")
            break
        if attempt < attempts:
            logger.info(f"All masters are busy (attempt {attempt}/{attempts}), "
                        f"waiting {delay} s and retrying")
            time.sleep(delay)
    return None, None


def session_lost(status_code: int, body) -> bool:
    """True when the master no longer knows this session.

    /heartbeat answers 200 with {"status": "unknown"} or {"status":
    "unauthorized"}; a restarted master is not required to answer 400/403, so
    the status code alone missed a lost session and the worker kept a stale
    one forever (seen live on 2026-12-13 after a master restart).
    """
    if int(status_code) in (400, 403):
        return True
    return isinstance(body, dict) and body.get("status") in (
        "unknown", "unauthorized")


def start_heartbeat(sessions: dict, lock: threading.Lock, logger,
                    interval: int = HEARTBEAT_SEC) -> threading.Thread:
    """Background heartbeat to EVERY master with a session.

    While CP2K runs (minutes to hours) the master must see that the task is not
    abandoned: without a heartbeat it hands it to another one only after the
    task_timeout_sec (hours/days).

    The worker talks to several masters, so the session is per master
    (another master's worker_id/session proves nothing) - and the heartbeat
    goes to each of them.
    """
    def loop():
        while True:
            with lock:
                items = list(sessions.items())
            for url, rec in items:
                try:
                    r = _http().get(url + "/heartbeat",
                                    params={"worker_id": rec["worker_id"],
                                            "session": rec["session"]},
                                    timeout=5)
                    try:
                        body = r.json()
                    except ValueError:
                        body = None
                    if session_lost(r.status_code, body):
                        # the master restarted and forgot the session: reset,
                        # the task loop will re-register on the next poll
                        with lock:
                            if sessions.get(url) is rec:
                                sessions.pop(url, None)
                        logger.warning(f"{url}: session is invalid - "
                                       f"will re-register on the next request")
                except Exception:  # noqa: BLE001
                    pass          # network gone - stay quiet, the task must not die
            time.sleep(interval)

    th = threading.Thread(target=loop, daemon=True, name="heartbeat")
    th.start()
    return th


def _session_for(url: str, name: str, pubkey_hash: str, public_key: str,
                 wallet, sessions: dict, lock: threading.Lock, logger):
    """Session at a master: its own registration, one per address.

    Without registration at a specific master its `/get-task` and
    `/submit-result` answer 400/403 - one master's worker_id proves nothing to another.
    """
    with lock:
        rec = sessions.get(url)
    if rec:
        return rec
    try:
        reg = _register_once(url.rstrip("/") + "/register-worker", name,
                             pubkey_hash, public_key, wallet)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"{url}: registration failed ({e})")
        return None
    if not reg:
        logger.warning(f"{url}: registration with signature failed")
        return None
    rec = {"worker_id": reg["worker_id"], "session": reg["session"]}
    with lock:
        sessions[url] = rec
    logger.info(f"Registered at {url}: {rec['worker_id']}")
    return rec


def _fetch_task(masters: list[str], name: str, pubkey_hash: str,
                public_key: str, wallet, sessions: dict,
                lock: threading.Lock, logger, start_index: int = 0,
                priority: str | None = None):
    """Polls masters in a circle until someone gives a task.

    The worker is independent: it takes work from any master in the list, not
    only the first. `priority` (the panel's paperclip) is asked FIRST and, if it
    has no task, the circle of the others follows - a pinned master is a
    preference, not a hard requirement: a worker must not idle because the
    pinned node is out of work. Returns (url, rec, task, statuses) or
    (None, None, None, statuses) - statuses are for the log.
    """
    statuses = []
    if priority and priority in masters:
        rest = [m for m in masters if m != priority]
        n = max(1, len(rest))
        k = int(start_index or 0) % n
        order = [priority] + rest[k:] + rest[:k]
    else:
        n = max(1, len(masters))
        k = int(start_index or 0) % n
        order = masters[k:] + masters[:k]
    for url in order:
        rec = _session_for(url, name, pubkey_hash, public_key, wallet,
                           sessions, lock, logger)
        if rec is None:
            statuses.append(f"{url}: no session")
            continue
        try:
            r = _http().get(url + "/get-task",
                            params={"worker_id": rec["worker_id"],
                                    "session": rec["session"]},
                            timeout=10)
            if r.status_code in (400, 403):
                with lock:
                    sessions.pop(url, None)
                statuses.append(f"{url}: session is invalid")
                continue
            r.raise_for_status()
            data = r.json()
        except Exception as e:  # noqa: BLE001
            statuses.append(f"{url}: {type(e).__name__}")
            continue
        status = data.get("status")
        if status == "ok" and data.get("task"):
            return url, rec, data["task"], statuses
        statuses.append(f"{url}: {status}")
    return None, None, None, statuses

