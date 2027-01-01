"""Push sync: a master with blocks sends them to peers that are behind.

Pull cannot help a master behind NAT: the peer it wants to sync from cannot
open a connection back. So a master that has a block also *pushes* it to every
peer that reports a lower height. The receiver does not trust the sender: the
block goes through the same path as a pulled one - `verify_block` checks the
header, `block_id`/`prev_id`, `tx_root`, `utxo_root`, `dft_sha256`, geometry,
transactions and UTXO - and is applied only if it extends the receiver's head.
The CP2K result is what fast sync defers: the lazy verifier recomputes it and
the verified-head gate holds task issuing until then. Nothing is written on the
receiver before its structure and transactions are checked.

A pushed block cannot be verified without its state file, and the receiver may
be unable to download it from the sender (that is the whole point of push), so
the block and the state travel together in one envelope: a zip with `block.zip`
and `state.wfn`. The envelope cap (48 MiB, ~5.1x JSON/base64 expansion) and an 8 MiB
state ceiling bound this path; for a larger state the operator should use pull
(if reachable) or copy the chain.

The module holds both sides: `PushSync` (the sender worker plus the receiver of
one pushed block) and the small pure helpers. The master supplies its callbacks,
so the logic is testable without a master, CP2K or network.
"""

import dataclasses
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import threading
import time
import zipfile
from urllib.parse import urlparse

from .. import chain as chain_mod
from ..core import durable, log
from ..protocol import consensus
from ..protocol.hashing import block_id_of
from . import blobs as blobs_mod
from . import forks, peer_http
from . import peers as peer_liveness

BLOCK_ENTRY = "block.zip"
STATE_ENTRY = "state.wfn"
# A failed round (peer down/restarting) must not wait for the next block: retry
# the same heights periodically. The receiver answers with its height, so a
# retry starts exactly where it stopped.
PUSH_RETRY_SEC = max(5, int(os.environ.get("MASTER_PUSH_RETRY_SEC") or 30))
# A pushing node behind NAT may be on a divergent (heavier) branch: it sends
# its headers, then the branch blocks + states into a private staging area.
# The receiver ranks them with the same work rule and verifies with CP2K
# before switching (see PushSync.push_headers / push_candidate_block).
PUSH_FORK_MAX_BYTES = 512 * 1024 * 1024
# Incomplete staged branches are abandoned uploads: keep them long enough for
# a slow sender to resume, but never forever (audit 2026-12-20, A-2).
PUSH_FORK_TTL_SEC = max(60, int(os.environ.get("MASTER_PUSH_FORK_TTL_SEC") or 600))
# Retry delay after a busy/system-failed branch verification (a repeated
# /chain/push/headers must not re-run precheck immediately).
PUSH_FORK_RETRY_SEC = max(30, int(os.environ.get("MASTER_PUSH_FORK_RETRY_SEC") or 120))
# Global staging budget (all senders) + per-sender quota, LRU-evicted.
PUSH_FORK_MAX_STAGES = max(1, int(os.environ.get("MASTER_PUSH_FORK_MAX_STAGES") or 4))
PUSH_FORK_ROOT_MAX_BYTES = max(8 * 1024 * 1024, int(
    os.environ.get("MASTER_PUSH_FORK_ROOT_BYTES") or 512 * 1024 * 1024))
PUSH_FORK_IP_MAX_BYTES = max(8 * 1024 * 1024, int(
    os.environ.get("MASTER_PUSH_FORK_IP_BYTES") or 512 * 1024 * 1024))
# Push state ceiling: a bundle + state must fit the 48 MiB encrypted envelope
# (~5.1x expansion); consensus allows more for very large clusters, so pull
# or a chain copy is the path beyond this limit.
PUSH_STATE_MAX_BYTES = 8 * 1024 * 1024
_TIP_RE = re.compile(r"[0-9a-f]{64}")


def build_bundle(block_bytes: bytes, state_bytes: bytes) -> bytes:
    """One envelope body: the block zip and its state file."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(BLOCK_ENTRY, block_bytes)
        z.writestr(STATE_ENTRY, state_bytes)
    return buf.getvalue()


def unpack_bundle(data: bytes, *, max_block: int | None = None,
                  max_state: int | None = None) -> tuple[bytes | None, bytes | None]:
    """(block zip, state) or (None, None) for a malformed or oversized bundle.

    The declared uncompressed sizes are checked BEFORE reading: an 8 MB envelope
    can hold a zip that expands to gigabytes, and this is a peer's body.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = set(z.namelist())
            if BLOCK_ENTRY not in names or STATE_ENTRY not in names:
                return None, None
            for name, cap in ((BLOCK_ENTRY, max_block), (STATE_ENTRY, max_state)):
                if cap and z.getinfo(name).file_size > int(cap):
                    return None, None
            return z.read(BLOCK_ENTRY), z.read(STATE_ENTRY)
    except Exception:  # noqa: BLE001 - a peer's bytes, never a crash
        return None, None


def sender_allowed(client_ip: str, *, peers, local_height: int) -> bool:
    """May this address push to us?

    Any address may: the genesis is a consensus rule applied at startup, so a
    sender cannot choose it, and every next block is structurally verified
    (`block_id`, `tx_root`, `utxo_root`, geometry, transactions, UTXO) before it
    is applied; CP2K is deferred to the lazy verifier. The recompute budgets
    bound the cost; the address list is not a trust anchor any more.
    """
    return True


def push_blocks(peer: str, *, element: str, local_height: int,
                get_height, bundle, post_bundle) -> dict:
    """Push `peer_height+1 .. local_height` to one peer.

    Stops at the first refusal: the receiver's `height` in the answer says where
    it is, and a retry starts from there. Returns
    {"ok", "pushed", "height", "reason"}.
    """
    try:
        info = get_height(peer)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "pushed": 0,
                "reason": f"{peer}: {peer_http.short_error(e)}"}
    if str((info or {}).get("element") or "") != element:
        return {"ok": False, "pushed": 0,
                "reason": f"{peer}: element {info.get('element')} != {element}"}
    try:
        remote = int((info or {}).get("height") or 0)
    except (TypeError, ValueError):
        return {"ok": False, "pushed": 0, "reason": f"{peer}: bad height"}
    if remote >= int(local_height):
        return {"ok": True, "pushed": 0, "height": remote}

    pushed = 0
    for seq in range(remote + 1, int(local_height) + 1):
        data = bundle(seq)
        if not data:
            return {"ok": False, "pushed": pushed,
                    "reason": f"block {seq} is not readable"}
        log.event(f"[Push] {peer}: sending block {seq}...",
                  event="push.sending", peer=peer, seq=seq)
        try:
            res = post_bundle(peer, seq, data)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "pushed": pushed,
                    "reason": f"{peer}: {peer_http.short_error(e)}"}
        if not (res or {}).get("ok"):
            return {"ok": False, "pushed": pushed,
                    "reason": str((res or {}).get("reason") or "refused"),
                    "height": (res or {}).get("height")}
        pushed += 1
    return {"ok": True, "pushed": pushed, "height": int(local_height)}


def _is_loopback_peer(url: str) -> bool:
    try:
        host = urlparse(str(url)).hostname or ""
    except Exception:  # noqa: BLE001
        return True
    return host in ("127.0.0.1", "::1", "localhost")


def push_fork(peer: str, *, element: str, local_height: int, local_head: str,
              local_by_seq: dict, header_of, local_forkid: str, info: dict,
              fetch_header, bundle_for, post_headers, post_bundle) -> dict:
    """Resolve a divergent peer branch over the push channel (sender side).

    When the receiver's head is on another branch, a block-by-block push can
    never extend it: the receiver answers "block does not extend our head" and
    the sender (often behind NAT, unreachable by pull) had no way to tell it
    about its heavier branch. Here the sender finds the common ancestor from
    the receiver's public headers, announces its own branch headers, and - only
    if the receiver ranks the branch as worth a deep check - pushes the branch
    blocks + states into the receiver's staging area. The receiver verifies
    them with CP2K and switches by the local work rule; this function never
    sends a reset or asks the receiver to trust a header claim.
    """
    info = info or {}
    try:
        remote = int(info.get("height") or 0)
    except (TypeError, ValueError):
        return {"ok": False, "pushed": 0, "reason": f"{peer}: bad height"}
    if str(info.get("element") or "") != str(element):
        return {"ok": False, "pushed": 0,
                "reason": f"{peer}: element {info.get('element')} != {element}"}
    peer_head = str(info.get("head_sha256") or "")
    if peer_head and str(peer_head) == str(local_head):
        return {"ok": True, "pushed": 0, "fork": "same", "height": remote}
    peer_fid = str(info.get("forkid") or "")
    if peer_fid and local_forkid and peer_fid != local_forkid:
        return {"ok": False, "pushed": 0,
                "reason": f"{peer}: another genesis ({peer_fid[:16]}...)"}
    if int(local_height) <= 0:
        return {"ok": True, "pushed": 0, "fork": "same", "height": remote}
    top = min(int(local_height), remote)
    if top <= 0:
        return {"ok": False, "pushed": 0, "reason": f"{peer}: empty peer chain"}
    probe = fetch_header(peer, top)
    if not probe:
        return {"ok": False, "pushed": 0,
                "reason": f"{peer}: no /chain/header for the fork"}
    ancestor = None
    floor = max(0, top - forks.FORK_MAX_HEADERS)
    for seq in range(top, floor, -1):
        header = probe if seq == top else fetch_header(peer, seq)
        if header and str(header.get("block_id") or "") == str(
                local_by_seq.get(seq) or ""):
            ancestor = seq
            break
    if ancestor is None:
        return {"ok": False, "pushed": 0,
                "reason": f"{peer}: no common ancestor within the fork window"}
    span = int(local_height) - int(ancestor)
    if span <= 0:
        return {"ok": True, "pushed": 0, "fork": "same", "height": remote}
    if span > forks.FORK_MAX_HEADERS:
        return {"ok": False, "pushed": 0,
                "reason": f"{peer}: branch {span} blocks > "
                          f"{forks.FORK_MAX_HEADERS} (push fork limit)"}
    headers = []
    for seq in range(int(ancestor) + 1, int(local_height) + 1):
        header = header_of(seq)
        if not isinstance(header, dict):
            return {"ok": False, "pushed": 0,
                    "reason": f"block {seq} header is not readable"}
        headers.append(header)
    if str(headers[-1].get("block_id") or "") != str(local_head):
        return {"ok": False, "pushed": 0,
                "reason": "local tip header does not match the announced head"}
    payload = {
        "element": str(element), "forkid": str(local_forkid or ""),
        "ancestor": int(ancestor), "height": int(local_height),
        "head": str(local_head), "headers": headers,
    }
    try:
        ans = post_headers(peer, payload)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "pushed": 0,
                "reason": f"{peer}: {peer_http.short_error(e)}"}
    if not isinstance(ans, dict):
        return {"ok": False, "pushed": 0,
                "reason": f"{peer}: bad headers answer"}
    if not ans.get("ok"):
        return {"ok": False, "pushed": 0,
                "reason": f"{peer}: {ans.get('reason') or 'branch refused'}"}
    if ans.get("same") or not ans.get("better"):
        return {"ok": True, "pushed": 0, "fork": "lighter", "height": remote,
                "ancestor": int(ancestor),
                "work": ans.get("work"),
                "local_verified": ans.get("local_verified")}
    if ans.get("busy") or ans.get("verifying"):
        return {"ok": True, "pushed": 0, "fork": "verifying",
                "height": int(local_height), "ancestor": int(ancestor)}
    need = ans.get("need")
    if not isinstance(need, list):
        need = list(range(int(ancestor) + 1, int(local_height) + 1))
    try:
        need = sorted({int(x) for x in need
                       if int(ancestor) < int(x) <= int(local_height)})
    except (TypeError, ValueError):
        return {"ok": False, "pushed": 0,
                "reason": f"{peer}: bad branch block list"}
    tip = str(ans.get("tip") or headers[-1].get("block_id") or "")
    pushed = 0
    for seq in need:
        data = bundle_for(seq)
        if not data:
            return {"ok": False, "pushed": pushed,
                    "reason": f"block {seq} is not readable"}
        log.event(f"[Push] {peer}: sending branch block {seq}...",
                  event="push.fork_sending", peer=peer, seq=seq)
        try:
            res = post_bundle(peer, seq, tip, data)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "pushed": pushed,
                    "reason": f"{peer}: {peer_http.short_error(e)}"}
        if not (res or {}).get("ok"):
            return {"ok": False, "pushed": pushed,
                    "reason": str((res or {}).get("reason") or "refused")}
        pushed += 1
    return {"ok": True, "pushed": pushed, "fork": "verifying",
            "height": int(local_height), "ancestor": int(ancestor)}


def staged_block_reader(stage: str):
    """Block reader for a pushed branch staged under `stage` (see sync.reorg)."""
    def _fetch_block(_peer, seq, limit_bytes=None):
        path = os.path.join(stage, "blocks", f"{int(seq)}.zip")
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return None
        if limit_bytes is not None and len(data) > int(limit_bytes):
            return None
        return data
    return _fetch_block


def staged_blob_fetcher(stage: str, element_dir: str,
                        published: list | None = None):
    """State fetcher for a pushed branch: copies a staged state into blobs/.

    The receiver verifies the sha256 again before publishing it to the normal
    blob directory; nothing is fetched over HTTP from the pusher (it may be
    behind NAT). Every file this call creates is appended to `published` (as
    `blobs/<sha>.wfn`), so the caller can remove the copies again when the
    branch is not applied instead of leaving them for the orphan sweep.
    """
    def _fetch_blob(_peer, sha, n_atoms=None):
        sha = str(sha or "")
        if not _TIP_RE.fullmatch(sha):
            return None
        src = os.path.join(stage, "states", f"{sha}.wfn")
        if not os.path.isfile(src):
            return None
        limit = consensus.max_state_bytes(int(n_atoms or 2))
        try:
            if os.path.getsize(src) > limit:
                return None
        except OSError:
            log.event(f"[Push] ! cannot stat staged state {src}",
                      event="push.fork_state_stat", level="debug")
            return None
        dst = os.path.join(chain_mod.blobs_dir(element_dir), f"{sha}.wfn")
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.exists(dst):
            return dst
        part = dst + ".pushfork.part"
        try:
            shutil.copyfile(src, part)
            if chain_mod.state_digest(part, limit) != sha:
                raise ValueError("staged state sha256 does not match")
            durable.atomic_replace(part, dst)
            if published is not None:
                published.append(f"blobs/{sha}.wfn")
        except Exception as e:  # noqa: BLE001
            log.event(f"[Push] ! staged state {sha[:12]} was not published: {e}",
                      event="push.fork_state_failed", level="debug")
            try:
                if os.path.exists(part):
                    os.remove(part)
            except OSError as exc:
                log.event(f"[Push] ! cannot remove {part}: {exc}",
                          event="push.fork_state_cleanup", level="debug")
            return None
        return dst
    return _fetch_blob

class PushSync:
    """The push worker and the receiver of one pushed block.

    The master passes its callbacks: the encrypted client, the head, the block
    paths, the same `accept` used by pull (with a local state file instead of a
    download), the busy flag and the prune/stage hooks.
    """

    def __init__(self, *, cfg: dict, client, local_head, peer_wiring, busy,
                 verify_busy, budget_error, prune_mempool, sync_stage=None,
                 block_max_bytes, timeout: float = 1800.0,
                 max_state: int = PUSH_STATE_MAX_BYTES,
                 run_fork_reorg=None, bad_peers=None,
                 verify_slot_free=None) -> None:
        self.cfg = cfg
        self.client = client
        self.local_head = local_head
        self.peer_wiring = peer_wiring
        self.busy = busy
        self.verify_busy = verify_busy
        self.verify_slot_free = verify_slot_free
        self.budget_error = budget_error
        self.prune_mempool = prune_mempool
        self.sync_stage = sync_stage
        self.block_max_bytes = block_max_bytes
        self.timeout = float(timeout)
        self.max_state = int(max_state)
        self._wake = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self.run_fork_reorg = run_fork_reorg
        self.bad_peers = bad_peers
        self._fork_lock = threading.RLock()
        self._fork_running = False
        self._fork_tip: str | None = None
        self._last_fork: dict[str, tuple] = {}
        # peer -> last logged failure reason: a dead peer must not print the
        # same "not pushed" line on every PUSH_RETRY_SEC round.
        self._peer_fail: dict[str, str] = {}
        # While a sender pushes a sequence (height > seq), the chain head will
        # move again after this block. get-task pauses so a long CP2K run is not
        # made stale by the next pushed block.
        self._syncing_until = 0.0
        # A restart has no upload threads and no reorg worker: staging left
        # from the previous process is garbage (audit 2026-12-20, A-2).
        self._clear_candidates_on_start()

    # ------------------------------------------------------------- receiver
    def allowed(self, client_ip: str, local_height: int) -> bool:
        """The route's gate: see sender_allowed()."""
        return sender_allowed(client_ip, peers=self.cfg.get("peers") or [],
                              local_height=local_height)

    def is_syncing(self) -> bool:
        """A multi-block push is in flight: do not hand out a long task."""
        return time.time() < float(self._syncing_until or 0.0)

    def _quarantined(self, client_ip: str) -> bool:
        """Is this sender currently quarantined (same label _bad_peer marks)?"""
        if self.bad_peers is None:
            return False
        try:
            label = peer_liveness.normalize(self._peer_label(client_ip))
            return bool(self.bad_peers.bad(label))
        except Exception as e:  # noqa: BLE001 - fail closed, not open
            log.event(f"[Push] ! quarantine book failed for {client_ip}: {e}",
                      event="push.quarantine_check_failed", level="debug")
            return True

    # ------------------------------------------------------ pushed branch
    def _cand_root(self) -> str:
        return os.path.join(os.path.abspath(str(self.cfg["output_dir"])),
                            "push_candidates")

    def _stage_dir(self, tip: str) -> str:
        return os.path.join(self._cand_root(), str(tip))

    @staticmethod
    def _meta_path(stage: str) -> str:
        return os.path.join(stage, "meta.json")

    def _read_meta(self, stage: str) -> dict | None:
        try:
            with open(self._meta_path(stage), encoding="utf-8") as f:
                meta = json.load(f)
            return meta if isinstance(meta, dict) else None
        except (OSError, ValueError):
            return None

    @staticmethod
    def _atomic_write(path: str, data: bytes) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + f".tmp-{os.getpid()}-{threading.get_ident()}"
        with open(tmp, "wb") as f:
            f.write(data)
        try:
            durable.atomic_replace(tmp, path)
        except Exception as e:  # noqa: BLE001
            log.event(f"[Push] ! cannot publish {path}: {e}",
                      event="push.atomic_write_failed", level="debug")
            try:
                os.remove(tmp)
            except OSError as exc:
                log.event(f"[Push] ! cannot remove {tmp}: {exc}",
                          event="push.temp_cleanup_failed", level="debug")
            raise

    def _write_meta(self, stage: str, meta: dict) -> None:
        self._atomic_write(self._meta_path(stage),
                           json.dumps(meta, ensure_ascii=False).encode("utf-8"))

    @staticmethod
    def _stage_size(stage: str) -> int:
        total = 0
        try:
            for root, _dirs, files in os.walk(stage):
                for name in files:
                    try:
                        total += os.path.getsize(os.path.join(root, name))
                    except OSError as e:
                        log.event(f"[Push] ! cannot stat {name}: {e}",
                                  event="push.stage_stat_failed", level="debug")
                        continue
        except OSError as e:
            log.event(f"[Push] ! cannot measure stage {stage}: {e}",
                      event="push.stage_size_failed", level="debug")
        return total

    def _missing_seqs(self, stage: str, ancestor: int, remote: int) -> list[int]:
        return [seq for seq in range(int(ancestor) + 1, int(remote) + 1)
                if not os.path.isfile(os.path.join(stage, "blocks",
                                                   f"{seq}.zip"))]

    @staticmethod
    def _entry_age(meta: dict, stage: str, now: float) -> float:
        """Absolute age of a staging directory from created_at or its mtime.

        The hard TTL is measured from created_at: a rejected upload or a
        repeated /chain/push/headers must not renew the lifetime forever
        (audit 2026-12-20_85a8a11, A-1).
        """
        value = meta.get("created_at")
        if type(value) in (int, float):
            return max(0.0, now - float(value))
        try:
            return max(0.0, now - os.path.getmtime(stage))
        except OSError:
            return 0.0

    def _candidate_infos(self, now: float) -> list[dict]:
        """Staged candidates with sizes and absolute creation times."""
        root = self._cand_root()
        try:
            names = os.listdir(root)
        except OSError as e:
            log.event(f"[Push] ! cannot list candidates {root}: {e}",
                      event="push.candidate_list_failed", level="debug")
            return []
        out = []
        for name in names:
            stage = os.path.join(root, name)
            meta = self._read_meta(stage) or {}
            created = meta.get("created_at")
            if type(created) not in (int, float):
                try:
                    created = os.path.getmtime(stage)
                except OSError:
                    created = now
            out.append({"name": name, "stage": stage, "meta": meta,
                        "size": self._stage_size(stage),
                        "ip": str(meta.get("ip") or ""),
                        "created": float(created)})
        return out

    def _make_room(self, keep_tip: str, client_ip: str | None,
                   need_bytes: int, now: float) -> bool:
        """Apply the global staging budget and the per-sender quota.

        Expired directories go first, then the oldest inactive ones are
        evicted (LRU) until the new bytes fit. An active reorg directory is
        never evicted.
        """
        infos = self._candidate_infos(now)
        keep = next((i for i in infos if i["name"] == str(keep_tip)), None)
        others = []
        for info in infos:
            if info["name"] == str(keep_tip):
                continue
            if self._entry_age(info["meta"], info["stage"], now) > PUSH_FORK_TTL_SEC:
                shutil.rmtree(info["stage"], ignore_errors=True)
                log.event(f"[Push] expired staging {info['name'][:12]} removed",
                          event="push.candidate_expired", level="info")
            else:
                others.append(info)
        total = (keep["size"] if keep else 0) + sum(i["size"] for i in others)
        same_ip = 0
        if client_ip is not None:
            ip = str(client_ip)
            if keep and keep["ip"] == ip:
                same_ip += keep["size"]
            same_ip += sum(i["size"] for i in others if i["ip"] == ip)
        if same_ip + int(need_bytes) > PUSH_FORK_IP_MAX_BYTES:
            return False
        others.sort(key=lambda i: (i["created"], i["name"]))
        while (len(others) + 1 > PUSH_FORK_MAX_STAGES
               or total + int(need_bytes) > PUSH_FORK_ROOT_MAX_BYTES):
            victim = None
            for info in others:
                with self._fork_lock:
                    if self._fork_running and self._fork_tip == info["name"]:
                        continue
                victim = info
                break
            if victim is None:
                break
            others.remove(victim)
            shutil.rmtree(victim["stage"], ignore_errors=True)
            total -= victim["size"]
            log.event(f"[Push] evicted staged branch {victim['name'][:12]} "
                      f"for staging budget", event="push.candidate_evicted",
                      level="info", size=victim["size"])
        return (len(others) + 1 <= PUSH_FORK_MAX_STAGES
                and total + int(need_bytes) <= PUSH_FORK_ROOT_MAX_BYTES)

    def _clear_candidates_on_start(self) -> int:
        """Drop every staged branch on process start (no owner thread yet)."""
        root = self._cand_root()
        try:
            names = os.listdir(root)
        except OSError as e:
            log.event(f"[Push] no candidate staging to clean in {root}: {e}",
                      event="push.candidate_clear_empty", level="debug")
            return 0
        removed = 0
        for name in names:
            shutil.rmtree(os.path.join(root, name), ignore_errors=True)
            removed += 1
        if removed:
            log.event(f"[Push] cleared {removed} staged push candidate(s) at start",
                      event="push.candidates_cleared", level="info",
                      count=removed)
        return removed

    def _sweep_candidates(self, now: float | None = None) -> int:
        """Remove staged branches older than PUSH_FORK_TTL_SEC."""
        root = self._cand_root()
        now = time.time() if now is None else float(now)
        try:
            names = os.listdir(root)
        except OSError as e:
            log.event(f"[Push] ! cannot list candidates {root}: {e}",
                      event="push.candidate_list_failed", level="debug")
            return 0
        removed = 0
        for name in names:
            stage = os.path.join(root, name)
            with self._fork_lock:
                if self._fork_running and self._fork_tip == name:
                    continue
            meta = self._read_meta(stage) or {}
            age = self._entry_age(meta, stage, now)
            if age <= PUSH_FORK_TTL_SEC:
                continue
            shutil.rmtree(stage, ignore_errors=True)
            removed += 1
            log.event(f"[Push] staged branch {name[:12]} expired "
                      f"({age:.0f} s > {PUSH_FORK_TTL_SEC} s) - removed",
                      event="push.candidate_expired", level="info",
                      age=int(age), ttl=PUSH_FORK_TTL_SEC)
        return removed

    def _remove_other_candidates(self, keep_tip: str, client_ip: str | None = None,
                                 now: float | None = None) -> None:
        """Drop our older staging only; never an active foreign sender's."""
        root = self._cand_root()
        now = time.time() if now is None else float(now)
        try:
            names = os.listdir(root)
        except OSError as e:
            log.event(f"[Push] ! cannot list candidates {root}: {e}",
                      event="push.candidate_list_failed", level="debug")
            return
        for name in names:
            if name == str(keep_tip):
                continue
            stage = os.path.join(root, name)
            meta = self._read_meta(stage) or {}
            same_sender = (client_ip is not None
                           and str(meta.get("ip") or "") == str(client_ip))
            stale = self._entry_age(meta, stage, now) > PUSH_FORK_TTL_SEC
            if same_sender or stale:
                shutil.rmtree(stage, ignore_errors=True)

    def push_headers(self, payload: dict, client_ip: str) -> dict:
        """A pushing peer announces a competing branch (headers only).

        The headers pass the same validation as a pulled branch; the work is
        compared with the CP2K-verified work of this node above the common
        ancestor. Only a branch worth a deep check is staged; the answer
        lists the branch blocks this node still needs.
        """
        if not isinstance(payload, dict):
            return {"ok": False, "reason": "bad payload"}
        if self._quarantined(client_ip):
            return {"ok": False, "reason": "peer is quarantined"}
        if str(payload.get("element") or "") != str(self.cfg.get("element") or ""):
            return {"ok": False, "reason": "element mismatch"}
        try:
            ancestor = int(str(payload.get("ancestor")))
            remote = int(str(payload.get("height")))
        except (TypeError, ValueError):
            return {"ok": False, "reason": "bad branch bounds"}
        headers = payload.get("headers")
        if not isinstance(headers, list) or not headers:
            return {"ok": False, "reason": "no branch headers"}
        peer_head = str(payload.get("head") or "")
        forkid = str(payload.get("forkid") or "")
        local, local_head = self.local_head()
        if peer_head and str(peer_head) == str(local_head):
            return {"ok": True, "same": True, "better": False}
        peer = self._peer_label(client_ip)
        observed = forks.observe_supplied_headers(
            cfg=self.cfg, chain=chain_mod, peer=peer, ancestor=ancestor,
            remote=remote, peer_head=peer_head, headers=headers,
            expected_forkid=forkid, dft_status=self.cfg.get("dft_status"))
        if not observed.get("ok"):
            return {"ok": False,
                    "reason": observed.get("reason") or "branch refused"}
        if observed.get("same") or not observed.get("better"):
            return {"ok": True, "better": False,
                    "ancestor": ancestor, "remote": remote,
                    "work": observed.get("work"),
                    "local_verified": observed.get("local_verified")}
        tip = str(observed.get("tip_block_id") or "")
        if not _TIP_RE.fullmatch(tip):
            return {"ok": False, "reason": "bad branch tip"}
        with self._fork_lock:
            if self._fork_running and self._fork_tip != tip:
                return {"ok": True, "better": True, "busy": True,
                        "reason": "another branch is being verified"}
            self._remove_other_candidates(tip, client_ip)
            stage = self._stage_dir(tip)
            meta = self._read_meta(stage)
            now = time.time()
            if meta is not None and self._entry_age(meta, stage, now) > PUSH_FORK_TTL_SEC:
                shutil.rmtree(stage, ignore_errors=True)
                meta = None
            if meta is not None and str(meta.get("ip") or "") != str(client_ip):
                return {"ok": False, "reason": "branch belongs to another sender"}
            if meta is not None and (
                    int(meta.get("ancestor") or -1) != ancestor
                    or int(meta.get("remote") or -1) != remote
                    or meta.get("headers") != headers):
                shutil.rmtree(stage, ignore_errors=True)
                meta = None
            if meta is None:
                if not self._make_room(tip, client_ip, 0, now):
                    return {"ok": False,
                            "reason": "push staging budget exhausted"}
                meta = {
                    "tip": tip, "ancestor": ancestor, "remote": remote,
                    "ip": str(client_ip), "peer": peer, "headers": headers,
                    "created_at": now, "updated_at": now,
                }
                os.makedirs(stage, exist_ok=True)
                self._write_meta(stage, meta)
            need = self._missing_seqs(stage, ancestor, remote)
            verifying = bool(self._fork_running and self._fork_tip == tip)
            retry_at = float(meta.get("next_retry_at") or 0.0)
            waiting = bool(not need and not verifying and time.time() < retry_at)
        if not need and not verifying and not waiting:
            verifying = self._start_fork_reorg(tip)
        return {"ok": True, "better": True, "ancestor": ancestor,
                "remote": remote, "tip": tip, "need": need,
                "verifying": verifying or waiting or not need,
                "work": observed.get("work"),
                "local_verified": observed.get("local_verified")}

    def push_candidate_block(self, seq: int, tip: str, body: bytes,
                             client_ip: str) -> dict:
        """One branch block + state pushed into the staging area.

        The receiver checks that the block is the announced header of this
        branch (block_id, prev_id, state sha256) and stores it privately; the
        chain is not touched. When every branch block is staged, the normal
        reorg path verifies them with CP2K and switches only if the verified
        work beats the local one.
        """
        if not _TIP_RE.fullmatch(str(tip or "")):
            return {"ok": False, "reason": "bad tip"}
        if self._quarantined(client_ip):
            return {"ok": False, "reason": "peer is quarantined"}
        stage = self._stage_dir(tip)
        meta = self._read_meta(stage)
        if meta is None:
            return {"ok": False, "reason": "unknown branch"}
        if str(meta.get("ip") or "") != str(client_ip):
            return {"ok": False, "reason": "branch belongs to another sender"}
        if self._entry_age(meta, stage, time.time()) > PUSH_FORK_TTL_SEC:
            shutil.rmtree(stage, ignore_errors=True)
            return {"ok": False, "reason": "branch staging expired"}
        try:
            ancestor = int(str(meta.get("ancestor")))
            remote = int(str(meta.get("remote")))
            seq = int(seq)
        except (TypeError, ValueError):
            return {"ok": False, "reason": "bad branch metadata"}
        if seq <= ancestor or seq > remote:
            return {"ok": False, "reason": "sequence outside the branch"}
        headers = meta.get("headers")
        if not isinstance(headers, list) or len(headers) != remote - ancestor:
            return {"ok": False, "reason": "branch metadata is broken"}
        expected = headers[seq - ancestor - 1]
        block_path = os.path.join(stage, "blocks", f"{seq}.zip")
        if os.path.isfile(block_path):
            need = self._missing_seqs(stage, ancestor, remote)
            verifying = bool(self._fork_running and self._fork_tip == tip)
            retry_at = float(meta.get("next_retry_at") or 0.0)
            waiting = bool(not need and not verifying and time.time() < retry_at)
            if not need and not verifying and not waiting:
                verifying = self._start_fork_reorg(tip)
            return {"ok": True, "seq": seq, "duplicate": True,
                    "received": remote - ancestor - len(need),
                    "total": remote - ancestor, "need": need,
                    "complete": not need,
                    "verifying": verifying or waiting or not need}
        block_bytes, state_bytes = unpack_bundle(
            body, max_block=self.block_max_bytes(), max_state=self.max_state)
        if block_bytes is None or state_bytes is None:
            return {"ok": False, "reason": "bad or oversized push bundle"}
        try:
            header, _dft, _txs, _names = chain_mod.read_block_bytes(block_bytes)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "reason": f"unreadable block: {e}"}
        try:
            block_seq = int(header.get("seq") or 0)
            n_atoms = int(header.get("n_atoms") or 0)
        except (TypeError, ValueError):
            return {"ok": False, "reason": "bad block header"}
        if not 1 <= n_atoms <= consensus.MAX_N_ATOMS:
            return {"ok": False, "reason": "n_atoms outside the consensus range"}
        if block_seq != seq:
            return {"ok": False, "reason": "sequence mismatch"}
        if str(header.get("block_id") or "") != str(
                expected.get("block_id") or ""):
            return {"ok": False, "reason": "block does not match the announced branch"}
        if block_id_of(header) != header.get("block_id"):
            return {"ok": False, "reason": "block_id does not match the header"}
        if seq == 1:
            want = str(self.cfg.get("genesis_id") or "")
            if not want:
                try:
                    want = str(chain_mod.forkid(self.cfg["output_dir"]) or "")
                except Exception:  # noqa: BLE001 - stand-in chain in tests
                    want = ""
            if want and str(header.get("block_id") or "") != want:
                return {"ok": False,
                        "reason": "block 1 is not the consensus genesis"}
        if str(header.get("prev_id") or "") != str(
                expected.get("prev_id") or ""):
            return {"ok": False, "reason": "prev_id does not match the announced branch"}
        sha = str(header.get("state_sha256") or "")
        if not sha or hashlib.sha256(state_bytes).hexdigest() != sha:
            return {"ok": False, "reason": "state does not match its sha256"}
        if str(header.get("state_path") or "") != f"blobs/{sha}.wfn":
            return {"ok": False, "reason": "state_path does not match state_sha256"}
        if len(state_bytes) > consensus.max_state_bytes(n_atoms):
            return {"ok": False, "reason": "state is too large for this system"}
        incoming = len(block_bytes) + len(state_bytes)
        if self._stage_size(stage) + incoming > PUSH_FORK_MAX_BYTES:
            return {"ok": False, "reason": "staged branch exceeds the push budget"}
        if not self._make_room(tip, client_ip, incoming, time.time()):
            return {"ok": False, "reason": "push staging quota exceeded"}
        state_path = os.path.join(stage, "states", f"{sha}.wfn")
        try:
            if not os.path.isfile(state_path):
                self._atomic_write(state_path, state_bytes)
            self._atomic_write(block_path, block_bytes)
        except OSError as e:
            return {"ok": False, "reason": f"cannot store the branch block: {e}"}
        meta["updated_at"] = time.time()
        meta.pop("next_retry_at", None)
        self._write_meta(stage, meta)
        with self._fork_lock:
            need = self._missing_seqs(stage, ancestor, remote)
            verifying = bool(self._fork_running and self._fork_tip == tip)
        if not need and not verifying:
            verifying = self._start_fork_reorg(tip)
        return {"ok": True, "seq": seq,
                "received": remote - ancestor - len(need),
                "total": remote - ancestor, "need": need,
                "complete": not need, "verifying": verifying or not need}

    def _start_fork_reorg(self, tip: str) -> bool:
        with self._fork_lock:
            if self._fork_running:
                return self._fork_tip == tip
            stage = self._stage_dir(tip)
            meta = self._read_meta(stage)
            if meta is None:
                return False
            self._fork_running = True
            self._fork_tip = tip
        t = threading.Thread(target=self._fork_reorg_worker,
                             args=(tip, stage, meta), daemon=True,
                             name="push-fork-reorg")
        t.start()
        return True

    def _drop_staged_blobs(self, published: list[str]) -> None:
        """Remove staged branch states published into blobs/ but not applied.

        `staged_blob_fetcher` has to publish the states into blobs/ because the
        precheck (`state_problems`) and the CP2K pass read them by their
        `state_path`. When the branch is refused, lighter or only kept for a
        retry, those copies must not stay: they would either be pinned in
        `used` by the branch verification or survive until the 1800 s orphan
        sweep. Unmark and delete only files no other owner keeps.
        """
        if not published:
            return
        book = blobs_mod.app_blobs()
        element_dir = str(self.cfg.get("output_dir") or "")
        removed = 0
        for rel in published:
            book.mark_unused(rel)
            with book.lock:
                still_used = rel in book.used
            if still_used:
                continue
            path = chain_mod.blob_path(element_dir, rel)
            try:
                os.remove(path)
                removed += 1
            except OSError as e:
                if os.path.exists(path):
                    log.event(f"[Push] ! cannot remove staged state {rel}: {e}",
                              event="push.fork_state_cleanup", level="debug")
        if removed:
            log.event(f"[Push] dropped {removed} staged state blob(s) of an "
                      f"unapplied branch", event="push.fork_blobs_dropped",
                      removed=removed)

    def _verify_slot_busy(self) -> bool:
        """Is the single CP2K verifier taken (lazy verifier/acceptance/reorg)?

        Checked BEFORE the fork reorg precheck: otherwise every retry
        published 10+ branch states into blobs/ only to drop them again
        when the deep pass answered `busy`, without a single CP2K run.
        """
        if self.verify_slot_free is not None:
            try:
                return not self.verify_slot_free()
            except Exception:  # noqa: BLE001
                return False
        try:
            from . import verification
            return not verification.app_slots().has_free()
        except Exception:  # noqa: BLE001
            return False

    def _fork_reorg_worker(self, tip: str, stage: str, meta: dict) -> None:
        peer = str(meta.get("peer") or "push")
        ancestor = int(meta.get("ancestor") or 0)
        remote = int(meta.get("remote") or 0)
        keep = False
        applied = False
        published: list[str] = []
        try:
            if self.run_fork_reorg is None:
                log.event(f"[Push] {peer}: fork branch {ancestor + 1}..{remote} "
                          f"staged, but no reorg callback is configured",
                          event="push.fork_no_reorg", level="warn", peer=peer)
                return
            if self._verify_slot_busy():
                keep = True
                log.event(f"[Push] {peer}: verifier is busy - fork branch "
                          f"{ancestor + 1}..{remote} waits; states not staged",
                          event="push.fork_busy", level="info", peer=peer)
                return
            fetch_block = staged_block_reader(stage)
            fetch_blob = staged_blob_fetcher(stage,
                                             str(self.cfg["output_dir"]),
                                             published)
            result = self.run_fork_reorg(
                peer, ancestor, remote,
                fetch_block=fetch_block, fetch_blob=fetch_blob) or {}
            applied = bool(result.get("accepted"))
            keep = bool(result.get("busy") or result.get("budget_exceeded"))
            errors = result.get("errors") or []
            if not keep and any(": system:" in str(err)
                                or str(err).endswith(": cancelled")
                                for err in errors):
                # Local CP2K/OOM/timeout is not a verdict on the branch:
                # keep the expensive upload so a retry does not re-send it.
                keep = True
            log.event(f"[Push] {peer}: fork branch {ancestor + 1}..{remote} "
                      f"checked, applied {result.get('accepted', 0)}, "
                      f"errors {errors}",
                      event="push.fork_done", peer=peer, ancestor=ancestor,
                      height=remote, result={
                          "accepted": result.get("accepted"),
                          "errors": errors,
                          "not_heavier": bool(result.get("not_heavier")),
                          "busy": bool(result.get("busy")),
                          "kept": keep,
                      })
        except Exception as e:  # noqa: BLE001
            log.event(f"[Push] ! fork branch {ancestor + 1}..{remote} from "
                      f"{peer}: {e}", event="push.fork_error", level="warn",
                      peer=peer)
        finally:
            if not applied:
                self._drop_staged_blobs(published)
            with self._fork_lock:
                if keep:
                    now = time.time()
                    meta["updated_at"] = now
                    meta["next_retry_at"] = now + PUSH_FORK_RETRY_SEC
                    try:
                        self._write_meta(stage, meta)
                    except OSError as exc:
                        log.event(f"[Push] ! cannot touch kept staging {stage}: {exc}",
                                  event="push.fork_keep_meta_failed", level="debug")
                    log.event(f"[Push] staging for branch {ancestor + 1}..{remote} "
                              f"kept for retry (TTL {PUSH_FORK_TTL_SEC} s, "
                              f"retry in {PUSH_FORK_RETRY_SEC} s)",
                              event="push.fork_stage_kept", level="info",
                              peer=peer, ttl=PUSH_FORK_TTL_SEC)
                else:
                    shutil.rmtree(stage, ignore_errors=True)
                if self._fork_tip == tip:
                    self._fork_running = False
                    self._fork_tip = None

    def push_block(self, seq: int, body: bytes, client_ip: str,
                   height: int = 0, verified: str = "") -> dict:
        """One pushed block: the same verification as a pulled one, plus state.

        `height` is the sender's tip. While seq < height, more blocks are
        coming; after a block is ACCEPTED the flag pauses task issuing until the
        sequence ends. The declared height is not trusted before the bundle is
        parsed: a one-byte POST used to pause tasks for 300 s (audit 2026-12-08,
        H-1), so the flag is set only on success and only for a plausible
        remaining sequence (<= 64 blocks, 120 s).
        """
        local, head = self.local_head()
        if self._quarantined(client_ip):
            return {"ok": False, "height": local, "reason": "peer is quarantined"}
        if seq != local + 1:
            return {"ok": False, "height": local, "reason": "not the next block"}
        block_bytes, state_bytes = unpack_bundle(
            body, max_block=self.block_max_bytes(), max_state=self.max_state)
        if block_bytes is None or state_bytes is None:
            return {"ok": False, "height": local,
                    "reason": "bad or oversized push bundle"}
        try:
            header, _dft, _txs, _names = chain_mod.read_block_bytes(block_bytes)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "height": local, "reason": f"unreadable block: {e}"}
        try:
            block_seq = int(header.get("seq") or 0)
            n_atoms = int(header.get("n_atoms") or 0)
        except (TypeError, ValueError):
            return {"ok": False, "height": local, "reason": "bad block header"}
        if block_seq != seq:
            return {"ok": False, "height": local, "reason": "sequence mismatch"}
        if seq == 1:
            # Defence in depth: startup writes the genesis, so an empty chain
            # should not exist; if it does, a sender still cannot pick block 1.
            want = self.cfg.get("genesis_id")
            if want and str(header.get("block_id") or "") != want:
                return {"ok": False, "height": local,
                        "reason": "block 1 is not the consensus genesis"}
        if str(header.get("prev_id") or "") != str(head):
            return {"ok": False, "height": local,
                    "reason": "block does not extend our head"}
        sha = str(header.get("state_sha256") or "")
        if not sha or hashlib.sha256(state_bytes).hexdigest() != sha:
            return {"ok": False, "height": local,
                    "reason": "state does not match its sha256"}
        if str(header.get("state_path") or "") != f"blobs/{sha}.wfn":
            return {"ok": False, "height": local,
                    "reason": "state_path does not match state_sha256"}
        if len(state_bytes) > consensus.max_state_bytes(n_atoms):
            return {"ok": False, "height": local,
                    "reason": "state is too large for this system"}
        blobs_dir = chain_mod.blobs_dir(self.cfg["output_dir"])
        os.makedirs(blobs_dir, exist_ok=True)
        path = os.path.join(blobs_dir, f"{sha}.wfn")
        # The state is NOT published before the block passes the receiver's
        # checks: a rejected push used to leave up to 6 MiB in blobs/ until the
        # 1800 s orphan sweep, which any address could repeat (audit 2026-12-09,
        # H-02). It lives in a private temp file until acceptance, then becomes
        # `blobs/<sha>.wfn` atomically; on every refusal it is deleted now.
        tmp = f"{path}.push-{os.getpid()}"
        try:
            with open(tmp, "wb") as f:
                f.write(state_bytes)
        except OSError as e:
            return {"ok": False, "height": local,
                    "reason": f"cannot store the state: {e}"}

        def _drop_push_state() -> None:
            try:
                os.remove(tmp)
            except OSError as e:
                log.event(f"[Push] cannot remove the rejected state {tmp}: {e}",
                          event="push.state_cleanup_failed", level="warn")

        peer = self._peer_label(client_ip)

        def _local_blob(_peer, want_sha, _n_atoms):
            return tmp if str(want_sha) == sha else None

        wiring = dataclasses.replace(self.peer_wiring(), fetch_blob=_local_blob)
        self.busy.set()
        try:
            ok, problems = wiring.accept(peer, seq, head, block_bytes,
                                         verify_dft=False,
                                         peer_verified=verified)
        except self.verify_busy:
            _drop_push_state()
            return {"ok": False, "height": local,
                    "reason": "busy verifying another block"}
        except self.budget_error as e:
            _drop_push_state()
            return {"ok": False, "height": local, "reason": str(e)}
        except Exception as e:  # noqa: BLE001
            _drop_push_state()
            log.event(f"[Push] ! verification of {seq} from {peer}: {e}",
                      event="push.verify_error", level="warn", peer=peer, seq=seq)
            return {"ok": False, "height": local,
                    "reason": f"verification error: {e}"}
        finally:
            self.busy.clear()
        if not ok:
            _drop_push_state()
            return {"ok": False, "height": local, "reason": "; ".join(problems)}
        try:
            durable.atomic_replace(tmp, path)
        except OSError as e:
            _drop_push_state()
            log.event(f"[Push] {peer}: block {seq} written but the state was not "
                      f"published: {e}", event="push.state_publish_failed",
                      level="error", peer=peer, seq=seq)
            return {"ok": False, "height": local,
                    "reason": f"cannot publish the state: {e}"}
        wiring.blobs.mark_used(header.get("state_path"))
        log.event(f"[Push] {peer}: block {seq} verified and written",
                  event="push.applied", peer=peer, seq=seq)
        if height:
            tip = int(height)
            if int(seq) < tip <= int(seq) + 64:
                self._syncing_until = time.time() + 120.0
            elif tip <= int(seq):
                self._syncing_until = 0.0
        self.prune_mempool("block from a push")
        if self.sync_stage is not None:
            self.sync_stage("block from a push")
        return {"ok": True, "height": seq}

    # --------------------------------------------------------------- sender
    def wake(self) -> None:
        """Start the single push worker (or wake it): no thread per block."""
        with self._lock:
            self._wake.set()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._worker, daemon=True,
                                                name="push-sync")
                self._thread.start()

    def _worker(self) -> None:
        while True:
            # Wake on a new block (or an explicit wake), but also every
            # PUSH_RETRY_SEC: a peer that was down at the previous round is
            # picked up without waiting for new work on this node.
            self._wake.wait(timeout=PUSH_RETRY_SEC)
            self._wake.clear()
            try:
                self._sweep_candidates()
                self._round()
            except Exception as e:  # noqa: BLE001
                log.event(f"[Push] ! round: {e}", event="push.error", level="warn")

    def _note_failure(self, peer: str, reason: str) -> None:
        """Log a push failure once per distinct reason per peer.

        A dead peer used to produce a full exception sentence every
        PUSH_RETRY_SEC (30 s x N peers); only the state change is worth a
        line, the repeats go to debug.
        """
        previous = self._peer_fail.get(peer)
        self._peer_fail[peer] = reason
        level = "debug" if previous == reason else "warn"
        log.event(f"[Push] {peer}: not pushed ({reason})",
                  event="push.failed", level=level, peer=peer, reason=reason)

    def _note_recovered(self, peer: str) -> None:
        """The peer answered again after a logged failure."""
        if self._peer_fail.pop(peer, None) is not None:
            log.event(f"[Push] {peer}: reachable again",
                      event="push.recovered", level="info", peer=peer)

    def _round(self) -> None:
        client = self.client()
        if client is None:
            return
        local, head = self.local_head()
        if local <= 0:
            return
        blocks = {int(b["seq"]): b["path"]
                  for b in chain_mod.list_blocks(self.cfg["output_dir"])}
        for raw_peer in list(self.cfg.get("peers") or []):
            peer = peer_liveness.normalize(raw_peer)
            if _is_loopback_peer(peer):
                continue
            # A quarantined (dead) peer is not poked every 30 s: the shared
            # negative cache already knows it does not answer (the same rule
            # as ping_peers/sync_all_peers). Otherwise each round cost a 10 s
            # timeout and printed ConnectTimeoutError to the panel log.
            if self.bad_peers is not None and self.bad_peers.bad(peer):
                continue
            try:
                info = self._height(peer, client)
            except Exception as e:  # noqa: BLE001
                self._note_failure(peer, peer_http.short_error(e))
                continue
            if str((info or {}).get("element") or "") != str(self.cfg["element"]):
                self._note_failure(
                    peer, f"element {(info or {}).get('element')} != "
                          f"{self.cfg['element']}")
                continue
            self._note_recovered(peer)
            try:
                remote = int((info or {}).get("height") or 0)
            except (TypeError, ValueError):
                remote = 0
            res: dict = {"ok": True, "pushed": 0, "height": remote}
            if remote < local:
                try:
                    res = push_blocks(
                        peer, element=self.cfg["element"], local_height=local,
                        get_height=lambda p, _i=info: _i,
                        bundle=lambda s: self._bundle(blocks.get(s)),
                        post_bundle=lambda p, s, d: self._post(
                            p, s, d, client, height=local,
                            verified=self._verified_claim(s)))
                except Exception as e:  # noqa: BLE001
                    res = {"ok": False, "pushed": 0,
                           "reason": peer_http.short_error(e)}
            peer_head = str((info or {}).get("head_sha256") or "")
            divergent = bool(peer_head and peer_head != str(head))
            refusal = (not res.get("ok")) and any(
                text in str(res.get("reason") or "")
                for text in ("does not extend our head", "not the next block",
                             "sequence mismatch"))
            need_fork = refusal or (
                res.get("ok") and not res.get("pushed")
                and remote >= local and divergent)
            if need_fork:
                try:
                    res = self._push_fork(peer, client, info, local, head,
                                          blocks)
                except Exception as e:  # noqa: BLE001
                    res = {"ok": False, "pushed": 0,
                           "reason": peer_http.short_error(e)}
            if res.get("pushed") and not res.get("fork"):
                log.event(f"[Push] {peer}: sent {res['pushed']} block(s), height "
                          f"{res.get('height')}", event="push.sent", peer=peer,
                          blocks=res["pushed"], height=res.get("height"))
            fork_state = res.get("fork")
            if fork_state:
                sig = (fork_state, res.get("height") or res.get("ancestor"))
                if self._last_fork.get(peer) != sig:
                    self._last_fork[peer] = sig
                    log.event(f"[Push] {peer}: fork {fork_state} "
                              f"(ancestor {res.get('ancestor')}, height "
                              f"{res.get('height')})", event="push.fork_status",
                              level="info", peer=peer, state=fork_state,
                              ancestor=res.get("ancestor"),
                              height=res.get("height"))
            elif res.get("ok"):
                self._last_fork.pop(peer, None)
            if not res.get("ok"):
                self._note_failure(peer, str(res.get("reason") or "refused"))
                self._last_fork.pop(peer, None)

    def _push_fork(self, peer: str, client, info: dict, local: int, head: str,
                   blocks: dict) -> dict:
        local_blocks = chain_mod.list_blocks(self.cfg["output_dir"])
        local_by_seq = {int(b["seq"]): str(b.get("block_id") or "")
                        for b in local_blocks}
        try:
            own_forkid = str(chain_mod.forkid(self.cfg["output_dir"]) or "")
        except Exception:  # noqa: BLE001
            own_forkid = str(self.cfg.get("genesis_id") or "")

        def fetch_header(_peer: str, seq: int):
            """Header of a peer block for the ancestor search."""
            return peer_http.fetch_header(_peer, seq, timeout=10, client=client)

        def header_of(seq: int):
            """Full local header of one branch block."""
            path = blocks.get(int(seq))
            if not path:
                return None
            try:
                return chain_mod.read_header(path)
            except Exception:  # noqa: BLE001
                return None

        def post_headers(_peer: str, payload: dict) -> dict:
            """Announce our branch headers; the answer says what to send."""
            try:
                r = peer_http.post(f"{_peer}/chain/push/headers",
                                   json_body=payload, timeout=60, client=client)
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "reason": str(e)}
            if r.status_code != 200:
                return {"ok": False,
                        "reason": f"HTTP {r.status_code}: {r.text[:120]}"}
            try:
                ans = r.json()
            except Exception:  # noqa: BLE001
                return {"ok": False, "reason": "bad answer"}
            return ans if isinstance(ans, dict) else {"ok": False,
                                                      "reason": "bad answer"}

        def post_bundle(_peer: str, seq: int, tip: str, data: bytes) -> dict:
            """Push one staged branch block + state to the receiver."""
            r = client.post(
                f"{_peer}/chain/push/block?seq={int(seq)}&tip={tip}",
                data=data, timeout=self.timeout)
            if r.status_code != 200:
                return {"ok": False,
                        "reason": f"HTTP {r.status_code}: {r.text[:120]}"}
            try:
                return json.loads(r.content or b"{}")
            except Exception:  # noqa: BLE001
                return {"ok": False, "reason": "bad answer"}

        return push_fork(
            peer, element=self.cfg["element"], local_height=local,
            local_head=head, local_by_seq=local_by_seq, header_of=header_of,
            local_forkid=own_forkid, info=info,
            fetch_header=fetch_header,
            bundle_for=lambda s: self._bundle(blocks.get(s)),
            post_headers=post_headers, post_bundle=post_bundle)

    def _height(self, peer: str, client) -> dict:
        r = peer_http.get(f"{peer}/chain/height", client=client, timeout=10)
        r.raise_for_status()
        return r.json() or {}

    def _verified_claim(self, seq: int) -> str:
        """The block id this node has CP2K-verified at `seq` ("" otherwise)."""
        status = self.cfg.get("dft_status")
        if status is None:
            return ""
        try:
            found = chain_mod.index.block_by_seq(self.cfg["output_dir"],
                                                 int(seq))
        except Exception as e:  # noqa: BLE001 - no claim, normal verification
            log.event(f"[Push] ! verification claim lookup for block {seq}: {e}",
                      event="push.claim_failed", level="debug", seq=seq)
            return ""
        bid = str((found or {}).get("block_id") or "")
        if not bid or not status.cp2k_verified(int(seq), bid):
            return ""
        return bid

    def _post(self, peer: str, seq: int, data: bytes, client,
              height: int = 0, verified: str = "") -> dict:
        url = f"{peer}/chain/push?seq={int(seq)}"
        if height:
            url += f"&height={int(height)}"
        if verified:
            url += f"&verified={verified}"
        r = client.post(url, data=data, timeout=self.timeout)
        if r.status_code != 200:
            return {"ok": False, "reason": f"HTTP {r.status_code}: {r.text[:120]}"}
        try:
            return json.loads(r.content or b"{}")
        except Exception:  # noqa: BLE001
            return {"ok": False, "reason": "bad answer"}

    def _bundle(self, path: str | None) -> bytes | None:
        """The block plus its state: the receiver may be unable to download it."""
        if not path:
            return None
        try:
            with open(path, "rb") as f:
                block_bytes = f.read()
            header = chain_mod.read_header(path)
            rel = str(header.get("state_path") or "")
            if not rel:
                return None
            state_path = os.path.join(self.cfg["output_dir"], rel)
            if os.path.getsize(state_path) > self.max_state:
                log.event(f"[Push] ! state {rel} is too large for an envelope - "
                          f"this peer needs pull or a chain copy",
                          event="push.state_too_large", level="warn", path=rel)
                return None
            # Blobs on disk may be gzip-compressed (store_blob). The receiver
            # hashes the bytes it gets against the UNCOMPRESSED state_sha256,
            # so materialize the blob before packing it.
            with tempfile.TemporaryDirectory(prefix="push_state_") as td:
                plain = chain_mod.materialize_blob(
                    self.cfg["output_dir"], rel,
                    os.path.join(td, "state.wfn"), max_bytes=self.max_state)
                with open(plain, "rb") as f:
                    state_bytes = f.read()
            if len(state_bytes) > self.max_state:
                return None
            return build_bundle(block_bytes, state_bytes)
        except Exception as e:  # noqa: BLE001
            log.event(f"[Push] ! cannot build a bundle for {path}: {e}",
                      event="push.bundle_failed", level="warn")
            return None

    def _peer_label(self, client_ip: str) -> str:
        """The peer URL of the sender when it is configured, else its address."""
        for peer in self.cfg.get("peers") or []:
            try:
                if urlparse(str(peer)).hostname == str(client_ip):
                    return peer_liveness.normalize(peer)
            except Exception:  # noqa: BLE001
                continue
        return f"push:{client_ip}"
