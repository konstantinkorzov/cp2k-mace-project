"""Gossip bookkeeping: the candidate master addresses a node remembers.

The list arrives from strangers - a worker's `/submit-result` may carry
"masters", a peer's `/get_masters` another set - and it is never trusted: a
candidate is only *written down*, and the gossip loop checks each one with a
signed hello before it becomes a peer.

Because it is stranger-controlled and lives on disk (it is read back on every
gossip cycle), it must stay bounded. `netpolicy` already refuses an oversized
URL; this module caps how many of them are kept and rewrites the file merged,
deduplicated and sorted, so the same address coming back is not a new line.
Without the caps a single worker grew `peers_candidates.json` by 200 KB per
request (audit repro `audit_candidates2.py`/`audit_candidates3.py`: 1.4 MB and
56 entries after seven calls, all alike).
"""

import json
import os

from ..core import durable, log

CANDIDATES_NAME = "peers_candidates.json"

# Kept candidates. A real network has a handful of masters; the list is a
# fallback for peers that are not configured by hand.
MAX_CANDIDATES = 64

# One URL: the same cap `netpolicy.url_allowed` applies to a live address.
MAX_CANDIDATE_URL = 512


def candidates_file(results_root: str) -> str:
    """Where the candidate list of this results directory lives."""
    return os.path.join(str(results_root), CANDIDATES_NAME)


def load(results_root: str) -> list[str]:
    """Stored candidates ([] if the file is missing or unreadable)."""
    try:
        with open(candidates_file(results_root), "r", encoding="utf-8") as f:
            return [str(u) for u in (json.load(f) or [])][:MAX_CANDIDATES]
    except (OSError, ValueError):
        return []


def usable(url: object) -> bool:
    """May this string be remembered as a candidate address?"""
    return (isinstance(url, str) and 0 < len(url) <= MAX_CANDIDATE_URL
            and not any(ch in url for ch in "\n\r\t "))


def persist(results_root: str, urls: list[str]) -> list[str]:
    """Merge `urls` into the stored list, cap it, write it back, return it.

    Deduplicated on purpose: a repeated address (the normal case - a worker
    gossips the same masters on every submission) must not lengthen the file.
    Existing entries are kept as they are and new ones are appended only while
    there is room, so a flood cannot push a peer that is already remembered out
    of the list; once it is full, a new candidate has to wait for a promotion
    cycle to free a slot (promotion drops what does not answer).
    """
    out = load(results_root)
    seen = set(out)
    for url in urls or []:
        if not usable(url) or url in seen:
            continue
        if len(out) >= MAX_CANDIDATES:
            break
        out.append(url)
        seen.add(url)
    return save(results_root, out)


def save(results_root: str, urls: list[str]) -> list[str]:
    """Replace the stored list with exactly `urls` (deduplicated, capped).

    Used by the promotion cycle: what did not answer is forgotten, and the rest
    stays. A flood cannot get in here - the list is what the gossip loop
    produced, not what a stranger sent.
    """
    out, seen = [], set()
    for url in urls or []:
        if not usable(url) or url in seen:
            continue
        out.append(url)
        seen.add(url)
        if len(out) >= MAX_CANDIDATES:
            break
    try:
        tmp = candidates_file(results_root) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False)
        durable.atomic_replace(tmp, candidates_file(results_root))
    except OSError as e:
        # Not fatal (the list is a fallback), but not silent either: an unwritable
        # results directory is the operator's problem to see.
        log.event(f"[Peer] ! failed to save candidates: {e}",
                  event="peer.candidates_save_failed", level="warn")
    return out
