#!/usr/bin/env python3
"""Competing branches as headers only: ranking, first-seen order and limits.

A master never stores an unverified block. A branch that does not extend our
chain is reduced to its headers, checked against the cheap rules (block_id,
prev_id chain, schedule size and time) and remembered with a work
value. Full blocks and state files are downloaded only when the branch claims
more work than our own segment above the common ancestor.

Work is `n_atoms^3` - the difficulty of the block, not how long it took. Bitcoin
ranks a chain by the sum of its targets' difficulty, never by wall-clock time;
`created_at` is chosen by the producer, so leaving it out is what makes the
ranking unforgeable (a peer used to inflate a branch by spacing fake blocks up
to the interval cap). A tie (equal work) keeps the incumbent: first-seen wins,
as in Bitcoin.

Only work that was verified with CP2K on this node is allowed to defend a chain
or to justify a switch: a structural fast-sync tail is provisional, and the
branch's own claim pays only for the deep pass. The deep pass checks the last
RECENT_WINDOW blocks of the branch first (ascending), then older blocks at
random; as soon as the CP2K-verified work exceeds our verified work the branch
is applied early, and verification continues after the switch (rest of the
tail, then random older blocks) until every block is checked - a proven lie
restores the saved branch. `n^3` from a header is never the final word - see
`branch_is_better`.

The store is bounded: 8 branches, 64 headers each, 24 h TTL, 1 MiB file. It is
runtime data under results/<element>/ and never part of the chain API.
"""

import json
import os
import threading
import time
from typing import Any, Callable

from ..core import durable, log
from ..protocol import consensus
from ..protocol.block import parse_block_time, validate_header
from ..protocol.hashing import ZERO_HASH, block_id_of
from . import branch_backup, peers, reorg


def _peer_key(peer: object) -> str:
    """One canonical peer form for the fork store (`push:...` and
    `http://push:...` must be the same candidate owner).
    """
    return peers.normalize(peer)

FORK_MAX_BRANCHES = 8
FORK_MAX_HEADERS = 64
FORK_TTL_SEC = 24 * 3600
FORK_MAX_FILE_BYTES = 1024 * 1024
FORK_FILE = "forks.json"
# One announcement may not hold catch-up BUSY for 64 x fetch timeout: the whole
# header walk has its own clock (audit 2026-12-06, A-05).
FORK_OBSERVE_MAX_SEC = 120.0

# Header fields worth keeping: enough to re-rank and to show the branch, no
# cp2k_params/composition bulk. The full block is downloaded again before it can
# enter the chain, so nothing here is trusted as data.
_COMPACT = ("version", "seq", "system", "n_atoms", "dim",
            "atom_diameter", "created_at", "prev_id", "block_id",
            "state_sha256", "dft_sha256", "tx_root", "nonce", "geom_version")


# Repeated `[Fork] ... kept ours` lines from one looping/spamming peer used to
# fill master.log every second or two. The ranking/gate itself is unchanged:
# only the log line is throttled per (peer, verdict); a changed verdict logs
# at once and the suppressed count rides on the next line.
FORK_LOG_INTERVAL_SEC = 120.0
_FORK_LOG_LOCK = threading.Lock()
_FORK_LOG_LAST: dict[tuple[str, bool], tuple[float, int]] = {}
_FORK_LOG_MAX_KEYS = 1024


def _log_fork_ranked(peer: str, work: int, local_verified: int,
                     provisional: int, better: bool,
                     now: float | None = None) -> None:
    """Log the fork ranking at most once per FORK_LOG_INTERVAL_SEC per peer."""
    ts = time.time() if now is None else float(now)
    key = (str(peer), bool(better))
    with _FORK_LOG_LOCK:
        last = _FORK_LOG_LAST.get(key)
        if last is not None and ts - last[0] < FORK_LOG_INTERVAL_SEC:
            _FORK_LOG_LAST[key] = (last[0], last[1] + 1)
            return
        suppressed = int(last[1]) if last is not None else 0
        _FORK_LOG_LAST[key] = (ts, 0)
        if len(_FORK_LOG_LAST) > _FORK_LOG_MAX_KEYS:
            oldest = sorted(_FORK_LOG_LAST.items(), key=lambda kv: kv[1][0])
            for old_key, _val in oldest[:max(1, len(oldest) // 2)]:
                _FORK_LOG_LAST.pop(old_key, None)
    extra = f" ({suppressed} repeated suppressed)" if suppressed else ""
    log.event(f"[Fork] {peer}: claimed {work}, our verified {local_verified} "
              f"(+{provisional} provisional) - "
              f"{'worth a deep check' if better else 'kept ours'}{extra}",
              event="sync.fork_ranked", peer=peer, work=work,
              local_verified=local_verified, provisional=provisional,
              better=better, suppressed=suppressed)


def block_work(header: dict, prev_time: int | None = None) -> int:
    """Work of one block: n^3 - the difficulty, NOT how long it took.

    Like Bitcoin: the work of a block is its difficulty (here the cluster size),
    not the distance to the previous block. `created_at` is chosen by the block
    producer, so it must not buy work; `prev_time` is accepted for the call
    sites and ignored.
    """
    n = header.get("n_atoms")
    if type(n) is not int or n < 1:
        return 0
    return int(n) ** 3


def headers_work(headers: list[dict], ancestor_time: int | None = None) -> int:
    """Cumulative work of a header list above the common ancestor."""
    return sum(block_work(header) for header in headers)


def _compact(header: dict) -> dict:
    return {key: header.get(key) for key in _COMPACT}


def local_block(chain: Any, element_dir: str, seq: int) -> dict | None:
    """Block at a height through the index when present, else by listing.

    The master uses the real chain package; tests (and the CLI repair tools)
    may hand in a small stand-in without `.index`.
    """
    index = getattr(chain, "index", None)
    if index is not None and hasattr(index, "block_by_seq"):
        found = index.block_by_seq(element_dir, int(seq))
        if found is not None:
            return found
    for block in chain.list_blocks(element_dir):
        if int(block["seq"]) == int(seq):
            return block
    return None


def _header_time(chain: Any, element_dir: str, seq: int) -> int | None:
    """created_at of a local block, or None for the genesis/undefined height."""
    if seq <= 0:
        return None
    found = local_block(chain, element_dir, int(seq))
    if not found:
        return None
    try:
        return parse_block_time(chain.read_header(found["path"]).get("created_at"))
    except Exception:  # noqa: BLE001
        return None


def segment_work(chain: Any, element_dir: str, ancestor: int,
                 dft_status: Any = None) -> tuple[int, int]:
    """(verified, provisional) work of OUR blocks above the ancestor.

    `verified` counts only blocks whose exact `block_id` at that height passed
    CP2K on this node (`dft_status.is_verified`); `provisional` is the rest - a
    structurally accepted block whose dft.json is still a claim. The metric is
    `n^3` per block, the same as a branch.

    No status object (tests, CLI tools, old chains) means the pre-fast-sync
    rule: every local block was recomputed when it entered the chain, so all of
    it counts as verified.
    """
    prev = _header_time(chain, element_dir, int(ancestor))
    verified = provisional = 0
    for block in chain.list_blocks(element_dir):
        seq = int(block["seq"])
        if seq <= int(ancestor):
            continue
        try:
            header = chain.read_header(block["path"])
        except Exception:  # noqa: BLE001
            continue
        work = block_work(header, prev)
        if dft_status is None or dft_status.is_verified(
                seq, header.get("block_id")):
            verified += work
        else:
            provisional += work
        created = parse_block_time(header.get("created_at"))
        if created is not None:
            prev = created
    return verified, provisional


def local_segment_work(chain: Any, element_dir: str, ancestor: int) -> int:
    """All claimed work of OUR blocks above the ancestor (verified + claimed)."""
    verified, provisional = segment_work(chain, element_dir, ancestor)
    return verified + provisional


def local_verified_work(chain: Any, element_dir: str, ancestor: int,
                        dft_status: Any = None) -> int:
    """Work of OUR blocks that passed CP2K here - the only work that defends."""
    return segment_work(chain, element_dir, ancestor, dft_status)[0]


def branch_is_better(branch_work: int, local_verified: int) -> bool:
    """Does a branch carry strictly more VERIFIED work than our chain?

    A provisional local tail never protects the incumbent and never gives the
    branch a right to reorg: only work that was actually recomputed counts. The
    cheap pre-filter uses the branch's claimed work; the reorg deep pass then
    verifies blocks (tail window first, then random older) and applies the
    branch as soon as the CP2K-verified work beats ours - verification keeps
    going after the switch until every block is checked. A tie keeps the
    incumbent (first-seen), as in Bitcoin.
    """
    return int(branch_work) > int(local_verified)


def branch_work_from_blocks(chain: Any, element_dir: str, branch: list,
                            ancestor: int) -> int:
    """Work of a downloaded branch above the ancestor (headers from the zips)."""
    prev = _header_time(chain, element_dir, int(ancestor))
    total = 0
    for _seq, data in branch:
        try:
            header = chain.read_block_bytes(data)[0]
        except Exception:  # noqa: BLE001
            return 0
        total += block_work(header, prev)
        created = parse_block_time(header.get("created_at"))
        if created is not None:
            prev = created
    return total


class ForkStore:
    """Per-element candidate branches, persisted as one small JSON file."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._data: dict[str, dict] = {}

    def _path(self, element_dir: str) -> str:
        return os.path.join(os.path.abspath(str(element_dir)), FORK_FILE)

    def _load(self, element_dir: str) -> dict:
        key = os.path.abspath(str(element_dir))
        found = self._data.get(key)
        if found is not None:
            return found
        found = {"forkid": None, "branches": {}}
        try:
            with open(self._path(key), encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict) and isinstance(raw.get("branches"), dict):
                found = {"forkid": raw.get("forkid"),
                         "branches": raw["branches"]}
        except (OSError, ValueError):
            pass
        self._data[key] = found
        return found

    def _save(self, element_dir: str, data: dict) -> None:
        path = self._path(element_dir)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            for _ in range(FORK_MAX_BRANCHES + 1):
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, sort_keys=True,
                              separators=(",", ":"))
                if os.path.getsize(tmp) <= FORK_MAX_FILE_BYTES:
                    break
                if len(data["branches"]) <= 1:
                    # One branch must fit: keep its newest headers only.
                    for branch in data["branches"].values():
                        branch["headers"] = list(
                            branch.get("headers") or [])[:FORK_MAX_HEADERS // 2]
                    continue
                weakest = min(data["branches"].values(),
                              key=lambda b: (int(b.get("work") or 0),
                                             int(b.get("first_seen") or 0)))
                data["branches"].pop(str(weakest.get("tip_block_id")), None)
            durable.atomic_replace(tmp, path)
        except OSError:
            # Runtime diagnostics must never break block acceptance.
            pass

    def record(self, element_dir: str, forkid: str, candidate: dict,
               *, now: float | None = None) -> dict:
        """Insert or touch a branch; the first sighting keeps its timestamp."""
        now = time.time() if now is None else float(now)
        tip = str(candidate.get("tip_block_id") or "")
        if not tip:
            return candidate
        candidate = dict(candidate)
        if candidate.get("peer") is not None:
            candidate["peer"] = _peer_key(candidate.get("peer"))
        with self._lock:
            data = self._load(element_dir)
            data["forkid"] = forkid
            branches = data["branches"]
            old = branches.get(tip)
            if old is not None:
                if candidate.get("peer") is not None:
                    old["peer"] = _peer_key(candidate.get("peer"))
                old["last_seen"] = now
                old["work"] = max(int(old.get("work") or 0),
                                  int(candidate.get("work") or 0))
                old["local_work"] = int(candidate.get("local_work") or 0)
                old["local_verified"] = int(candidate.get("local_verified") or 0)
                old["provisional_work"] = int(
                    candidate.get("provisional_work") or 0)
                old["headers"] = (candidate.get("headers")
                                  or old.get("headers") or [])
                if candidate.get("status") in ("prechecked", "verified",
                                               "failed"):
                    old["status"] = candidate["status"]
                elif old.get("status") == "failed":
                    # A system failure/restart left a stale failed row:
                    # a fresh observation makes it a retry, not a verdict.
                    old["status"] = "seen"
                    old.pop("reason", None)
                    old.pop("verify_done", None)
                    old.pop("verify_total", None)
                self._prune(data, now)
                self._save(element_dir, data)
                return old
            candidate["first_seen"] = now
            candidate["last_seen"] = now
            candidate["status"] = str(candidate.get("status") or "seen")
            # A peer that extended its branch announces a new tip that
            # contains the old tip in its own headers. The old row of the
            # SAME peer above the SAME ancestor is obsolete; keeping it left
            # old "failed" rows in the panel. Unrelated candidates of the
            # same peer/ancestor (a different competing fork) stay.
            peer_key = _peer_key(candidate.get("peer"))
            try:
                anc_key = int(candidate.get("ancestor"))
            except (TypeError, ValueError):
                anc_key = None
            new_ids = {str(h.get("block_id") or "")
                       for h in (candidate.get("headers") or [])
                       if isinstance(h, dict)}
            if peer_key and anc_key is not None and new_ids:
                for key, other in list(branches.items()):
                    if (key != tip and key in new_ids
                            and _peer_key(other.get("peer")) == peer_key
                            and int(other.get("ancestor") or 0) == anc_key):
                        branches.pop(key, None)
            branches[tip] = candidate
            self._prune(data, now)
            self._save(element_dir, data)
            return candidate

    def progress(self, element_dir: str, *, peer: str, ancestor: int,
                 tip_seq: int, tip_block_id: str | None = None,
                 **fields) -> dict | None:
        """Record live verification progress of one candidate.

        Only one candidate may be in `verifying` at a time: a second long branch
        would double the CP2K work for a branch that may never become active.
        Returns None when the slot is taken by another tip (or the candidate
        cannot be found and has no tip id).
        """
        now = time.time()
        peer_key = _peer_key(peer)
        with self._lock:
            data = self._load(element_dir)
            branches = data["branches"]
            tip = str(tip_block_id or "")
            branch = branches.get(tip) if tip else None
            if branch is None:
                for key, cand in branches.items():
                    if (_peer_key(cand.get("peer")) == peer_key
                            and int(cand.get("ancestor") or 0) == int(ancestor)
                            and int(cand.get("tip_seq") or 0) == int(tip_seq)):
                        branch = cand
                        tip = key
                        break
            if str(fields.get("status") or "") == "verifying":
                for key, cand in branches.items():
                    if key != tip and cand.get("status") == "verifying":
                        return None
            if branch is None:
                if not tip:
                    return None
                # A system/busy retry writes only "seen"; if the branch
                # is no longer a candidate (it became lighter and was
                # forgotten), do not fabricate a zero-work ghost row in
                # the panel - it would look like a queued branch with
                # work=0/heavier=false for ever.
                if (str(fields.get("status") or "seen") == "seen"
                        and not fields.get("work")
                        and not fields.get("headers")):
                    return None
                branch = {"peer": peer_key, "ancestor": int(ancestor),
                          "tip_seq": int(tip_seq), "tip_block_id": tip,
                          "work": int(fields.get("work") or 0),
                          "local_work": int(fields.get("local_work") or 0),
                          "local_verified": int(
                              fields.get("local_verified") or 0),
                          "provisional_work": int(
                              fields.get("provisional_work") or 0),
                          "headers": list(fields.get("headers") or []),
                          "status": "seen", "first_seen": now}
                branches[tip] = branch
            branch["last_seen"] = now
            branch["updated_at"] = now
            for key in ("status", "verify_done", "verify_total", "reason",
                        "work", "local_work", "local_verified",
                        "provisional_work"):
                if key not in fields or fields[key] is None:
                    continue
                if key in ("work", "local_work", "local_verified",
                           "provisional_work"):
                    branch[key] = max(int(branch.get(key) or 0),
                                      int(fields[key] or 0))
                else:
                    branch[key] = fields[key]
            self._prune(data, now)
            self._save(element_dir, data)
            return dict(branch)

    def forget(self, element_dir: str, *, tip_block_id: str | None = None,
               peer: str | None = None, ancestor: int | None = None,
               tip_seq: int | None = None) -> int:
        """Remove a candidate (a failed branch is discarded, not kept)."""
        with self._lock:
            data = self._load(element_dir)
            branches = data["branches"]
            dead = []
            for key, cand in branches.items():
                if tip_block_id:
                    if key == str(tip_block_id):
                        dead.append(key)
                    continue
                if (peer is not None
                        and _peer_key(cand.get("peer")) != _peer_key(peer)):
                    continue
                if (ancestor is not None
                        and int(cand.get("ancestor") or 0) != int(ancestor)):
                    continue
                if (tip_seq is not None
                        and int(cand.get("tip_seq") or 0) != int(tip_seq)):
                    continue
                if peer is None and ancestor is None and tip_seq is None:
                    continue
                dead.append(key)
            for key in dead:
                branches.pop(key, None)
            if dead:
                self._save(element_dir, data)
            return len(dead)

    def _prune(self, data: dict, now: float) -> None:
        """TTL, count cap, and first-seen as the tie-break."""
        branches = data["branches"]
        dead = [tip for tip, branch in branches.items()
                if now - float(branch.get("last_seen") or 0) > FORK_TTL_SEC]
        for tip in dead:
            branches.pop(tip, None)
        ordered = sorted(branches.values(),
                         key=lambda b: (-int(b.get("work") or 0),
                                        float(b.get("first_seen") or 0)))
        for branch in ordered[FORK_MAX_BRANCHES:]:
            branches.pop(str(branch.get("tip_block_id")), None)
        for branch in branches.values():
            branch["headers"] = list(branch.get("headers") or [])[:FORK_MAX_HEADERS]

    def list(self, element_dir: str) -> list[dict]:
        """Candidates, heaviest first; equal work keeps first-seen order."""
        with self._lock:
            branches = list(self._load(element_dir)["branches"].values())
        return sorted(branches, key=lambda b: (-int(b.get("work") or 0),
                                               float(b.get("first_seen") or 0)))

    def drop_canonical(self, element_dir: str,
                       canonical: dict[int, str]) -> None:
        """Forget branches whose tip is already one of our accepted blocks."""
        with self._lock:
            data = self._load(element_dir)
            branches = data["branches"]
            dead = [tip for tip, branch in branches.items()
                    if canonical.get(int(branch.get("tip_seq") or 0)) == tip]
            for tip in dead:
                branches.pop(tip, None)
            if dead:
                self._save(element_dir, data)

    def summary(self, element_dir: str, local_height: int,
                local_head: str) -> dict:
        """Panel view: candidates only, sorted by work, no full headers."""
        branches = []
        for branch in self.list(element_dir):
            item = {key: branch.get(key) for key in
                    ("tip_seq", "tip_block_id", "ancestor", "peer", "work",
                     "local_work", "local_verified", "provisional_work",
                     "first_seen", "last_seen", "status", "verify_done",
                     "verify_total", "reason", "updated_at")}
            item["headers"] = len(branch.get("headers") or [])
            floor = branch.get("local_verified")
            if floor is None:
                floor = branch.get("local_work")
            item["heavier"] = int(branch.get("work") or 0) > int(floor or 0)
            branches.append(item)
        return {"ok": True, "height": int(local_height), "head": local_head,
                "branches": branches,
                "rollback": branch_backup.metadata(element_dir),
                "limits": {
                    "branches": FORK_MAX_BRANCHES,
                    "headers": FORK_MAX_HEADERS,
                    "ttl_sec": FORK_TTL_SEC,
                    "unverified_long_branches": 1}}

    def clear_stale_verifying(self, element_dir: str) -> int:
        """Drop live-state candidates (`verifying` / `seen` / `failed`) of a restart.

        `verifying` is the live progress of the one verifier thread; `seen` is a
        header observation of that same run; `failed` is written just before a
        candidate is forgotten or was left by an interrupted run. After a
        restart no thread owns them, yet the persisted `verifying` slot made
        `progress()` refuse every new branch and the panel showed an old tip
        waiting for a check that will never run. A fresh sync re-observes and
        recreates the candidate. Returns how many stale candidates were dropped.
        """
        with self._lock:
            data = self._load(element_dir)
            branches = data["branches"]
            stale = [tip for tip, branch in branches.items()
                     if isinstance(branch, dict)
                     and branch.get("status") in ("verifying", "seen",
                                                  "failed")]
            for tip in stale:
                branches.pop(tip, None)
            if stale:
                self._save(element_dir, data)
            return len(stale)

    def reset(self, element_dir: str | None = None) -> None:
        """Forget the store (tests and a chain reset)."""
        with self._lock:
            if element_dir is None:
                self._data.clear()
            else:
                self._data.pop(os.path.abspath(str(element_dir)), None)


_APP = ForkStore()


def app_forks() -> ForkStore:
    """The process-wide candidate store (the master and the panel share it)."""
    return _APP


def observe_peer_tip(*, cfg: dict, chain: Any, peer: str, remote: int,
                     peer_head: str,
                     fetch_header: Callable[[str, int], dict | None],
                     ancestor: int | None = None,
                     expected_forkid: str | None = None,
                     now: float | None = None,
                     dft_status: Any = None,
                     deadline_sec: float | None = FORK_OBSERVE_MAX_SEC) -> dict:
    """Cheap look at a peer tip: headers only, no blocks and no CP2K.

    Returns ok/same/better/ancestor/work/local_work/local_verified/
    provisional_work/reason. `unsupported` means the peer did not serve
    /chain/header - the caller falls back to the old block-based ancestor
    search.

    `better` is "worth a deep check": the branch's CLAIMED work beats the work
    THIS node verified with CP2K (a provisional fast-sync tail buys nothing).
    The branch's own numbers become evidence only after the deep pass, so the
    same rule is applied again under the lock - a claim never switches a chain.

    `expected_forkid` is the identity the peer advertises. When it differs
    from ours this is ANOTHER chain: the common ancestor is 0, its block 1 is
    the genesis, and the work of both whole chains decides (v24, Bitcoin-like
    selection: the most work wins, nothing is configured).
    """
    started = time.monotonic()
    element_dir = cfg["output_dir"]
    local_blocks = chain.list_blocks(element_dir)
    local_by_seq = {int(b["seq"]): str(b["block_id"]) for b in local_blocks}
    local_height = max(local_by_seq) if local_by_seq else 0
    if str(peer_head or "") == local_by_seq.get(local_height, ""):
        # The peer is on OUR head: no competing branch of it is active.
        # A cached row may be from a fork that lost or from a node that
        # was on another chain during downtime - drop every old row of
        # this peer, not just the one with a matching ancestor.
        app_forks().forget(element_dir, peer=peer)
        return {"ok": True, "same": True}
    ours = chain.forkid(element_dir)
    peer_id = str(expected_forkid or "")
    foreign = bool(peer_id and ours and peer_id != ours)
    forkid = peer_id if foreign else ours
    if not forkid:
        return {"ok": False, "reason": "chain has no identity yet"}

    probe = fetch_header(peer, min(local_height, int(remote)))
    if probe is None:
        return {"ok": False, "unsupported": True,
                "reason": "peer has no /chain/header"}
    if foreign:
        ancestor = 0
    elif ancestor is None:
        floor = max(0, min(local_height, int(remote)) - FORK_MAX_HEADERS)
        ancestor = None
        for seq in range(min(local_height, int(remote)), floor - 1, -1):
            if deadline_sec is not None and time.monotonic() - started > deadline_sec:
                return {"ok": False,
                        "reason": f"ancestor search exceeded {deadline_sec:.0f} s"}
            if seq == 0:
                ancestor = 0
                break
            header = probe if seq == min(local_height, int(remote)) \
                else fetch_header(peer, seq)
            if header and str(header.get("block_id") or "") == local_by_seq.get(seq):
                ancestor = seq
                break
    if ancestor is None:
        return {"ok": False, "reason": "no common ancestor within the fork window"}
    span = int(remote) - int(ancestor)
    if span <= 0:
        return {"ok": True, "same": True}
    if span > FORK_MAX_HEADERS:
        # A long newborn/stale rejoin: the header walk already found the common
        # ancestor; the whole branch is checked by reorg_from_peer (the reset
        # gate), not ranked here. Returning the ancestor keeps sync_from_peer
        # away from the block-by-block fallback, which downloads full blocks
        # and can hit its 120 s budget on a slow peer - that timeout used to
        # quarantine an honest peer instead of starting the newborn reset.
        return {"ok": False, "long_branch": True,
                "ancestor": int(ancestor),
                "reason": f"branch {span} blocks > {FORK_MAX_HEADERS}"}
    if local_height - int(ancestor) > FORK_MAX_HEADERS:
        # A branch that forked deeper than the window cannot be compared without
        # reading the whole local tail; reorg is bounded to this depth anyway.
        return {"ok": False, "reason": "fork is deeper than the candidate window"}

    window, prev_time = reorg.branch_time_context(cfg, chain, int(ancestor))
    ancestor_time = prev_time
    headers: list[dict] = []
    prev = local_by_seq.get(int(ancestor)) if ancestor else ZERO_HASH
    now_sec = int(time.time() if now is None else now)
    for seq in range(int(ancestor) + 1, int(remote) + 1):
        if deadline_sec is not None and time.monotonic() - started > deadline_sec:
            return {"ok": False,
                    "reason": f"header walk exceeded {deadline_sec:.0f} s"}
        header = fetch_header(peer, seq)
        if not header:
            return {"ok": False, "reason": f"peer did not give header {seq}"}
        if (header.get("seq") != seq
                or str(header.get("prev_id") or "") != str(prev)):
            return {"ok": False, "reason": f"header {seq} breaks the chain"}
        if seq == 1 and foreign \
                and str(header.get("block_id") or "") != forkid:
            # A foreign branch must start with the block whose hash the peer
            # advertised as its identity; prev_id is ZERO_HASH there.
            return {"ok": False, "reason": "block 1 is not the announced chain"}
        try:
            problems = validate_header(
                header, expected_seq=seq, expected_system=cfg.get("element"),
                prev_time=prev_time, time_window=window, now_sec=now_sec)
            if problems:
                return {"ok": False, "reason": f"header {seq}: {problems[0]}",
                        "problems": problems[:3]}
            if block_id_of(header) != header.get("block_id"):
                return {"ok": False,
                        "reason": f"header {seq}: block_id does not match"}
        except Exception as e:  # noqa: BLE001 - a bad peer header is a verdict
            return {"ok": False,
                    "reason": f"header {seq}: {type(e).__name__}: {e}",
                    "problems": [f"{type(e).__name__}: {e}"]}
        headers.append(_compact(header))
        created = parse_block_time(header.get("created_at"))
        if created is not None:
            prev_time = created
            window = (window + [created])[-consensus.V17_MTP_WINDOW:]
        prev = str(header["block_id"])

    if peer_head and str(headers[-1]["block_id"]) != str(peer_head):
        return {"ok": False,
                "reason": "peer tip header does not match the announced head"}

    work = headers_work(headers, ancestor_time)
    status = dft_status if dft_status is not None else cfg.get("dft_status")
    local_verified, provisional = segment_work(
        chain, element_dir, int(ancestor), status)
    local_work = local_verified + provisional
    better = branch_is_better(work, local_verified)
    _log_fork_ranked(peer, work, local_verified, provisional, better, now)
    tip = str(peer_head or headers[-1]["block_id"])
    if not better:
        # A branch lighter than our CP2K-verified work is ignored outright:
        # remembering it only polluted the panel/forks.json with candidates
        # that can never win (and dropped any earlier stale entry for it).
        app_forks().forget(element_dir, tip_block_id=tip)
        app_forks().forget(element_dir, peer=peer)
        return {"ok": True, "ancestor": int(ancestor), "work": work,
                "local_work": local_work, "local_verified": local_verified,
                "provisional_work": provisional, "better": False,
                "candidate": None}
    candidate = app_forks().record(element_dir, str(forkid), {
        "peer": peer, "ancestor": int(ancestor), "tip_seq": int(remote),
        "tip_block_id": tip, "work": work, "local_work": local_work,
        "local_verified": local_verified, "provisional_work": provisional,
        "headers": headers, "status": "seen",
    }, now=now)
    return {"ok": True, "ancestor": int(ancestor), "work": work,
            "local_work": local_work, "local_verified": local_verified,
            "provisional_work": provisional, "better": better,
            "candidate": candidate}


def observe_supplied_headers(*, cfg: dict, chain: Any, peer: str,
                             ancestor: int, remote: int, peer_head: str,
                             headers: list, expected_forkid: str | None = None,
                             now: float | None = None,
                             dft_status: Any = None) -> dict:
    """Rank a branch whose headers were supplied by a PUSHING peer.

    A node behind NAT cannot be fetched from, so the sender carries its
    headers over the push channel. The receiver trusts nothing: every header
    is validated exactly as in `observe_peer_tip` (seq/prev_id chain, header
    fields, time window against the branch's own history, block_id), the
    ancestor must be a block of OUR chain, and the branch work is compared with
    the work THIS node verified with CP2K. `better` only says "worth a deep
    check": CP2K verification of the pushed blocks still decides a switch.
    """
    element_dir = cfg["output_dir"]
    local_blocks = chain.list_blocks(element_dir)
    local_by_seq = {int(b["seq"]): str(b["block_id"]) for b in local_blocks}
    local_height = max(local_by_seq) if local_by_seq else 0
    if peer_head and str(peer_head) == local_by_seq.get(local_height, ""):
        app_forks().forget(element_dir, peer=peer)
        return {"ok": True, "same": True}
    ours = chain.forkid(element_dir)
    peer_id = str(expected_forkid or "")
    if peer_id and ours and peer_id != ours:
        return {"ok": False, "reason": "another genesis - ignored"}
    forkid = ours or peer_id
    if not forkid:
        return {"ok": False, "reason": "chain has no identity yet"}
    try:
        ancestor = int(ancestor)
        remote = int(remote)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "bad branch bounds"}
    if ancestor < 0 or remote <= ancestor:
        return {"ok": False, "reason": "bad branch bounds"}
    if not isinstance(headers, list) or len(headers) != remote - ancestor:
        return {"ok": False,
                "reason": "header list does not match the branch length"}
    if remote - ancestor > FORK_MAX_HEADERS:
        return {"ok": False,
                "reason": f"branch {remote - ancestor} blocks > {FORK_MAX_HEADERS}"}
    if local_height - ancestor > FORK_MAX_HEADERS:
        return {"ok": False, "reason": "fork is deeper than the candidate window"}
    if ancestor > 0 and local_by_seq.get(ancestor) is None:
        return {"ok": False, "reason": f"ancestor {ancestor} is not on our chain"}
    if ancestor == 0:
        # The identity of a chain is its block 1. A pushed branch from height 0
        # must start with THIS node's genesis: a spoofed payload.forkid must not
        # make another network's genesis rank as our branch (audit 2026-12-20,
        # A-3).
        first = headers[0] if isinstance(headers, list) and headers else None
        if (not isinstance(first, dict)
                or str(first.get("block_id") or "") != str(ours or "")
                or str(first.get("seq")) != "1"):
            return {"ok": False, "reason": "block 1 is not this network's genesis"}
        if local_height > 0:
            # A same-genesis branch from height 0 would overlap our block 1;
            # its real common ancestor is block 1, and replaying the genesis
            # through precheck only produces a dead branch (audit A-7).
            return {"ok": False,
                    "reason": "ancestor 0 is not a fork point of this chain"}
    window, prev_time = reorg.branch_time_context(cfg, chain, ancestor)
    ancestor_time = prev_time
    compact: list[dict] = []
    prev = local_by_seq.get(ancestor) if ancestor else ZERO_HASH
    now_sec = int(time.time() if now is None else now)
    for offset, header in enumerate(headers):
        seq = ancestor + 1 + offset
        if not isinstance(header, dict):
            return {"ok": False, "reason": f"header {seq} is not an object"}
        hseq = header.get("seq")
        if type(hseq) is not int or hseq != seq or str(
                header.get("prev_id") or "") != str(prev):
            return {"ok": False, "reason": f"header {seq} breaks the chain"}
        try:
            problems = validate_header(
                header, expected_seq=seq, expected_system=cfg.get("element"),
                prev_time=prev_time, time_window=window, now_sec=now_sec)
            if problems:
                return {"ok": False, "reason": f"header {seq}: {problems[0]}",
                        "problems": problems[:3]}
            if block_id_of(header) != header.get("block_id"):
                return {"ok": False,
                        "reason": f"header {seq}: block_id does not match"}
        except Exception as e:  # noqa: BLE001 - a bad peer header is a verdict
            return {"ok": False,
                    "reason": f"header {seq}: {type(e).__name__}: {e}"}
        compact.append(_compact(header))
        created = parse_block_time(header.get("created_at"))
        if created is not None:
            prev_time = created
            window = (window + [created])[-consensus.V17_MTP_WINDOW:]
        prev = str(header["block_id"])
    if peer_head and str(compact[-1]["block_id"]) != str(peer_head):
        return {"ok": False,
                "reason": "tip header does not match the announced head"}
    work = headers_work(compact, ancestor_time)
    status = dft_status if dft_status is not None else cfg.get("dft_status")
    local_verified, provisional = segment_work(
        chain, element_dir, ancestor, status)
    local_work = local_verified + provisional
    better = branch_is_better(work, local_verified)
    _log_fork_ranked(peer, work, local_verified, provisional, better, now)
    tip = str(compact[-1]["block_id"])
    if not better:
        # Lighter than our CP2K-verified work: ignore, do not remember.
        app_forks().forget(element_dir, tip_block_id=tip)
        app_forks().forget(element_dir, peer=peer)
        return {"ok": True, "ancestor": ancestor, "remote": remote,
                "tip_block_id": tip, "work": work, "local_work": local_work,
                "local_verified": local_verified,
                "provisional_work": provisional, "better": False}
    app_forks().record(element_dir, str(forkid), {
        "peer": peer, "ancestor": ancestor, "tip_seq": remote,
        "tip_block_id": tip, "work": work, "local_work": local_work,
        "local_verified": local_verified, "provisional_work": provisional,
        "headers": compact, "status": "seen",
    }, now=now)
    return {"ok": True, "ancestor": ancestor, "remote": remote,
            "tip_block_id": tip, "work": work, "local_work": local_work,
            "local_verified": local_verified,
            "provisional_work": provisional, "better": better}
