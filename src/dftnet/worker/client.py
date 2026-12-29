#!/usr/bin/env python3
"""The worker's side of the master protocol: registration, state upload, heartbeat.

Everything here is a network call to a master; none of it runs CP2K. The
template loop (template_runner.py) decides WHAT to compute, this module decides
HOW to reach a master: registration with proof of key, state upload, the payout
check and the background heartbeat.

The client is per address: one master's worker_id/session proves nothing to
another, so registration and heartbeat happen separately for each master.
"""

import json
import os
import sys
import threading
import time
from typing import Any, Callable

import requests

from ..core import netpolicy
from ..core import version as build_version
from ..protocol import consensus, crypto
from ..protocol.tx import policy_addresses, policy_pays_alone

RETRY_DELAY = 5  # seconds between connection attempts to the server

# Encrypted master client. None - plain requests (offline tests).
CLIENT: Any = None

# Pool-style payout: the worker starts with a reward ADDRESS and no wallet. The
# registration nonce is then signed with the worker's own NODE key (the same
# identity the transport uses), and the address is only a claim: the master pays
# it, so a wrong address costs the worker, not the master. `None` means the
# legacy wallet path (proof that the worker holds the address keys).
PAYOUT_SIGNER: Callable[[bytes], bytes] | None = None
SIGN_PREFIX = b"cp2k-mace-register:"


class _CheckedRequests:
    """`requests` with the outgoing SSRF policy before every call.

    Worker-side twin of `peer_http.get/post`: an address that came from a
    foreign master (gossip or a configuration that was handed in) may resolve
    to link-local/metadata. The string check alone is not enough - the
    resolved address is checked too (audit 2026-12-19, A-1).
    """

    @staticmethod
    def _check(url) -> None:
        if not netpolicy.fetch_allowed(str(url)):
            raise ValueError("address is not allowed for an outgoing request "
                             "(link-local/metadata or unresolvable)")

    def get(self, url, **kw):
        """GET with the SSRF policy checked first; redirects are never followed."""
        self._check(url)
        kw["allow_redirects"] = False
        return requests.get(url, **kw)

    def post(self, url, **kw):
        """POST with the SSRF policy checked first; redirects are never followed."""
        self._check(url)
        kw["allow_redirects"] = False
        return requests.post(url, **kw)


_CHECKED_REQUESTS = _CheckedRequests()


def _http():
    """Client for master requests: encrypted when configured."""
    return CLIENT if CLIENT is not None else _CHECKED_REQUESTS


HEARTBEAT_SEC = 30       # how often to tell the master "I am alive" (also during a run)

def _upload_state(base_url: str, session: str, worker_id: str,
                  struct_id: str, path: str | None, logger,
                  timeout: int = 1800) -> str | None:
    """
    Uploads -RESTART.wfn to the master as a STREAM (requests reads the file in chunks).

    The state is not put into JSON: on a cluster that is gigabytes of base64 in
    memory on both sides. The master returns sha256, and that is passed in the template result.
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
                r = _CHECKED_REQUESTS.post(
                    base_url + "/submit-state",
                    params={"worker_id": worker_id, "session": session,
                            "struct_id": struct_id},
                    data=f,
                    headers={"Content-Type": "application/octet-stream"},
                    timeout=(5, timeout))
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
    payload: dict[str, Any] = {
        "name": name, "pubkey_hash": pubkey_hash,
        "public_key": public_key,
        # The master shows the worker's protocol and software subversion in
        # its registered-workers card (telemetry, not consensus).
        "protocol": consensus.PROTOCOL_VERSION,
        "version": build_version.software_version(),
    }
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
        r = _CHECKED_REQUESTS.get(f"{url}/chain/block/{int(height)}",
                                  timeout=30)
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
