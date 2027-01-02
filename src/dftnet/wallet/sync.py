"""The wallet's own chain view: blocks from the masters, not from the local node.

The wallet used to read ``results/<system>`` - the chain of the master running
on THIS host. With that master stopped the chain stopped there too: payments
after the last sync were invisible and a transfer could be built on an output
that was already spent. Here the wallet keeps its own view under
``results/.wallet/chain/<system>``: seeded from the local chain by hardlinks (no
copy of the data), extended with the blocks any reachable master serves through
the public ``/chain/block/{seq}``. Balances, transactions and transfer building
only need blocks; ``.wfn`` blobs and the CP2K verification stay with the master.

Trust: the view takes the blocks as the master serves them - exactly what the
old path did with the local master's files. Structural continuity (seq,
prev_id, the identity of block 1) is checked so two chains cannot be mixed;
signatures and DFT are NOT re-verified here: that is a master's job, and a
wallet is a client.
"""

from __future__ import annotations

import os
import shutil

from .. import chain as chain_mod
from ..core import durable
from ..core import log as applog
from . import transport as wallet_transport

VIEW_DIR = ".wallet/chain"
HTTP_TIMEOUT = 4
MAX_NEW_BLOCKS = 2000       # one call's tail: the wallet is not a chain archive
REBUILD_MAX_BLOCKS = 5000   # a fork rebuild is allowed only for a small chain
# How many missing blocks are fetched at once. One request per block, one
# after another, made a wallet opening after an idle period time out before
# the JSON answer was printed (live 2027-01-01: the view was ~70 blocks behind
# the head, the panel kills webwallet.py info after 20 s). Order and prev_id
# links are still checked in sequence below before a block is written.
FETCH_PARALLEL = 8


def view_dir(root: str, system: str) -> str:
    """Directory of the wallet's own copy of one chain."""
    return os.path.join(root, VIEW_DIR, system)


def _master_height(url: str, system: str, root: str | None = None) -> dict:
    """{height, forkid} of a master that serves THIS system; {} otherwise."""
    try:
        r = wallet_transport.get(str(url).rstrip("/") + "/chain/height",
                                 timeout=HTTP_TIMEOUT, root=root)
        if r.status_code != 200:
            return {}
        info = r.json() or {}
        if str(info.get("element") or "") != str(system):
            return {}
        return {"height": int(info.get("height") or 0),
                "forkid": info.get("forkid")}
    except Exception:  # noqa: BLE001 - an unreachable master is just skipped
        applog.event(f"wallet sync: {url} did not answer",
                     event="wallet.sync_master", level="debug", url=str(url))
        return {}


def _fetch_block(url: str, seq: int, root: str | None = None) -> bytes:
    """One block zip from a master; b"" when it cannot be had."""
    try:
        r = wallet_transport.get(
            f"{str(url).rstrip('/')}/chain/block/{int(seq)}",
            timeout=HTTP_TIMEOUT * 3, root=root)
        if r.status_code != 200:
            return b""
        return r.content or b""
    except Exception:  # noqa: BLE001 - a timeout is a missing block, not a crash
        applog.event(f"wallet sync: block {seq} of {url} was not fetched",
                     event="wallet.sync_fetch", level="debug", seq=int(seq))
        return b""


def _header_of(data: bytes) -> dict:
    """The header of a block zip; {} when the bytes are not a block."""
    try:
        header, _dft, _txs, _names = chain_mod.read_block_bytes(data)
        return header if isinstance(header, dict) else {}
    except Exception:  # noqa: BLE001 - broken bytes are not a block
        return {}


def _blocks_in(where: str) -> list[dict]:
    """Blocks of a directory (ascending seq); [] when there is no chain."""
    try:
        return chain_mod.list_blocks(where)
    except Exception:  # noqa: BLE001 - an empty or broken view is "empty"
        return []


def _forkid_of(where: str) -> str | None:
    """Identity of the chain in `where` (block 1), or None."""
    try:
        return chain_mod.forkid(where)
    except Exception:  # noqa: BLE001 - no block 1 yet
        return None


def _link_or_copy(src: str, dst: str) -> bool:
    """Hardlink a local block into the view; copy when linking is not possible."""
    try:
        os.link(src, dst)
        return True
    except OSError:
        try:
            shutil.copy2(src, dst)
            return True
        except OSError as e:
            applog.event(f"wallet sync: block {os.path.basename(src)} was not "
                         f"seeded: {e}", event="wallet.sync_seed", level="warn")
            return False


def _write_block(path: str, data: bytes) -> bool:
    """Write a fetched block atomically."""
    try:
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        durable.atomic_replace(tmp, path)
        return True
    except OSError as e:
        applog.event(f"wallet sync: block was not written: {e}",
                     event="wallet.sync_write", level="warn", path=path)
        return False


def _seed_from_local(where: str, local_by_seq: dict, upto: int) -> int:
    """Hardlink the local chain's blocks into the view; returns how many."""
    blocks = os.path.join(where, "blocks")
    linked = 0
    for seq in range(1, int(upto) + 1):
        block = local_by_seq.get(seq)
        if block is None:
            continue
        dst = os.path.join(blocks, os.path.basename(block["path"]))
        if os.path.exists(dst):
            continue
        if _link_or_copy(block["path"], dst):
            linked += 1
    return linked


def _master_header(url: str, seq: int, root: str | None = None) -> dict:
    """Block id of one height at a master; {} when it is not served."""
    try:
        r = wallet_transport.get(
            f"{str(url).rstrip('/')}/chain/header/{int(seq)}",
            timeout=HTTP_TIMEOUT, root=root)
        if r.status_code != 200:
            return {}
        data = r.json() or {}
        header = data.get("header") if isinstance(data, dict) else None
        bid = str(data.get("block_id") or "") if isinstance(data, dict) else ""
        if not bid and isinstance(header, dict):
            bid = str(header.get("block_id") or "")
        return {"block_id": bid} if bid else {}
    except Exception:  # noqa: BLE001 - one header is not a verdict on the view
        applog.event(f"wallet sync: header {seq} of {url} was not fetched",
                     event="wallet.sync_header", level="debug", seq=int(seq))
        return {}


def _clean_prefix(blocks: list[dict]) -> bool:
    """Exactly seq 1..N once each: no gap, no duplicate files from a fork."""
    return [int(b["seq"]) for b in blocks] == list(range(1, len(blocks) + 1))


def _prefix_matches(blocks: list[dict], source: str, target_height: int,
                    root: str | None = None) -> bool:
    """Is this chain the target master's chain up to its available height?"""
    if not blocks or not _clean_prefix(blocks):
        return False
    check = min(len(blocks), int(target_height))
    if check < 1:
        return False
    want = str(_master_header(source, check, root).get("block_id") or "")
    if not want:
        want = str(
            _header_of(_fetch_block(source, check, root)).get("block_id") or "")
    if not want:
        return False
    return str(blocks[check - 1].get("block_id") or "") == want


def _local_prefix(local_by_seq: dict, source: str,
                  target_height: int, root: str | None = None) -> bool:
    """May the local chain be hardlinked in as the target's prefix?"""
    if not local_by_seq:
        return False
    seqs = sorted(int(s) for s in local_by_seq)
    if seqs != list(range(1, len(seqs) + 1)):
        return False
    blocks = [local_by_seq[s] for s in seqs]
    return _prefix_matches(blocks, source, target_height, root)


def ensure_view(root: str, system: str, masters, *,
                local_dir: str | None = None,
                max_new: int = MAX_NEW_BLOCKS,
                progress=None) -> dict:
    """Bring the wallet's chain view up to the best reachable master.

    `progress` (optional callable) receives phase events while working:
    {"phase":"height","target":N} after the best master is known and
    {"phase":"download","target":N,"have":H,"done":D,"total":T,
     "percent":P} before and after every fetched block.

    Returns {"ok", "dir", "height", "forkid", "fetched", "linked", "source",
    "reason"}. ok=False means "use the local chain as before": no master
    answered, or the view cannot be trusted (another genesis, too deep a reorg).
    """
    where = view_dir(root, system)
    os.makedirs(os.path.join(where, "blocks"), exist_ok=True)

    from concurrent.futures import ThreadPoolExecutor

    urls = [str(u).rstrip("/") for u in (masters or []) if str(u).strip()]
    targets = []
    if urls:
        with ThreadPoolExecutor(max_workers=max(1, min(8, len(urls)))) as ex:
            infos = list(ex.map(
                lambda u: _master_height(u, system, root), urls))
        for url, info in zip(urls, infos):
            if info:
                targets.append((int(info["height"]), info.get("forkid"), url))
    local = _blocks_in(local_dir) if local_dir and os.path.isdir(local_dir) else []
    local_by_seq = {int(b["seq"]): b for b in local}
    local_height = max(local_by_seq) if local_by_seq else 0

    if not targets:
        head = _blocks_in(where)
        height = int(head[-1]["seq"]) if head else local_height
        if not height:
            return {"ok": False, "dir": where, "reason": "no master answered",
                    "height": 0, "fetched": 0, "linked": 0}
        return {"ok": True, "dir": where, "height": height,
                "forkid": _forkid_of(where), "fetched": 0,
                "linked": 0, "reason": "no master: cached view"}

    targets.sort(key=lambda t: t[0], reverse=True)
    target_height, target_fork, source = targets[0]
    if progress is not None:
        progress({"phase": "height", "target": int(target_height),
                  "source": source})

    # Another genesis in the view: the wallet follows the master's chain.
    view_blocks = _blocks_in(where)
    view_fork = _forkid_of(where) if view_blocks else None
    if view_fork and target_fork and view_fork != target_fork:
        if target_height > REBUILD_MAX_BLOCKS:
            return {"ok": False, "dir": where, "height": 0, "fetched": 0,
                    "linked": 0, "reason": "the view is another chain"}
        shutil.rmtree(where, ignore_errors=True)
        os.makedirs(os.path.join(where, "blocks"), exist_ok=True)
        view_blocks = []
        applog.event(f"wallet sync: rebuilding the view of {system} from "
                     f"{source} (another genesis)",
                     event="wallet.sync_rebuild", level="warn",
                     system=system, seq=1)

    # A view that is longer than the target master is NOT trusted: it may be an
    # old fork (same genesis, height 98 while the current chain is 26). Check
    # the shared height against the master's header and rebuild on mismatch.
    view_ok = False
    view_height = 0
    if view_blocks:
        if _prefix_matches(view_blocks, source, target_height, root):
            view_ok = True
            view_height = len(view_blocks)
        else:
            if target_height > REBUILD_MAX_BLOCKS:
                return {"ok": False, "dir": where, "height": 0,
                        "fetched": 0, "linked": 0,
                        "reason": "the view is another chain"}
            stale_height = len(view_blocks)
            shutil.rmtree(where, ignore_errors=True)
            os.makedirs(os.path.join(where, "blocks"), exist_ok=True)
            view_blocks = []
            applog.event(f"wallet sync: rebuilding the view of {system} from "
                         f"{source} (stale fork)",
                         event="wallet.sync_rebuild", level="warn",
                         system=system, seq=min(stale_height or 1,
                                                target_height))
    if view_ok and view_height > target_height:
        if progress is not None:
            progress({"phase": "download", "target": int(view_height),
                      "have": int(view_height), "done": 0, "total": 0,
                      "percent": 100})
        return {"ok": True, "dir": where, "height": view_height,
                "forkid": _forkid_of(where) or target_fork, "fetched": 0,
                "linked": 0, "source": source, "reason": ""}

    height = int(target_height)
    have = _blocks_in(where)
    linked = 0
    if not have and _local_prefix(local_by_seq, source, target_height, root):
        linked = _seed_from_local(where, local_by_seq,
                                  min(local_height, target_height))
        have = _blocks_in(where)
    if have and not _clean_prefix(have):
        shutil.rmtree(where, ignore_errors=True)
        os.makedirs(os.path.join(where, "blocks"), exist_ok=True)
        have = []
    head_seq = len(have)
    prev_id = str(have[-1].get("block_id")) if have else chain_mod.ZERO_HASH
    if head_seq > height:
        head_seq = height

    fetched = 0
    rebuilt = False
    budget = max(1, int(max_new))
    total_missing = max(0, int(height) - int(head_seq))
    if progress is not None:
        progress({"phase": "download", "target": int(height),
                  "have": int(head_seq), "done": 0,
                  "total": int(total_missing),
                  "percent": 100 if total_missing == 0 else 0})
    seq = head_seq + 1
    while seq <= height and fetched < budget:
        # Fetch the missing tail in parallel: the HTTP round trip of one block
        # is 0.2-1 s, so a long idle gap (a view dozens of blocks behind) used
        # to outlive the panel's command timeout. The batch is checked in
        # sequence: seq, system and prev_id, and only then written.
        last = min(height, seq + (budget - fetched) - 1)
        batch = list(range(seq, last + 1))
        workers = max(1, min(FETCH_PARALLEL, len(batch)))
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                got = list(pool.map(
                    lambda n: _fetch_block(source, n, root), batch))
        else:
            got = [_fetch_block(source, n, root) for n in batch]
        restart = False
        for n, data in zip(batch, got):
            if not data:
                return {"ok": False, "dir": where, "height": head_seq,
                        "fetched": fetched, "linked": linked,
                        "reason": f"block {n} was not served"}
            header = _header_of(data)
            if int(header.get("seq") or 0) != n:
                return {"ok": False, "dir": where, "height": head_seq,
                        "fetched": fetched, "linked": linked,
                        "reason": f"block {n} has another number"}
            if str(header.get("system") or system) != str(system):
                return {"ok": False, "dir": where, "height": head_seq,
                        "fetched": fetched, "linked": linked,
                        "reason": f"block {n} belongs to "
                                  f"{header.get('system')!r}"}
            if str(header.get("prev_id") or "") != prev_id:
                # A reorg (or another chain): the view's top is not the parent
                # the master builds on. Rebuild once from the master when the
                # chain is small; otherwise report and let the local chain be
                # the fallback.
                if rebuilt or height > REBUILD_MAX_BLOCKS:
                    return {"ok": False, "dir": where, "height": head_seq,
                            "fetched": fetched, "linked": linked,
                            "reason": "the master's chain does not continue "
                                      "the view"}
                rebuilt = True
                shutil.rmtree(where, ignore_errors=True)
                os.makedirs(os.path.join(where, "blocks"), exist_ok=True)
                applog.event(f"wallet sync: rebuilding the view of {system} "
                             f"from {source} (block {n})",
                             event="wallet.sync_rebuild", level="warn",
                             system=system, seq=n)
                head_seq, prev_id, fetched, seq = 0, chain_mod.ZERO_HASH, 0, 1
                total_missing = int(height)
                restart = True
                break
            name = (f"{n:06d}_{str(header.get('system') or system)}_"
                    f"{int(header.get('n_atoms') or 0)}.zip")
            if not _write_block(os.path.join(where, "blocks", name), data):
                return {"ok": False, "dir": where, "height": head_seq,
                        "fetched": fetched, "linked": linked,
                        "reason": "the block could not be written"}
            prev_id = str(header.get("block_id") or "")
            head_seq = n
            fetched += 1
            seq = n + 1
            if progress is not None:
                progress({
                    "phase": "download", "target": int(height),
                    "have": int(head_seq), "done": int(fetched),
                    "total": int(total_missing),
                    "percent": (min(100, int(100 * fetched / total_missing))
                                if total_missing else 100),
                })
        if restart:
            continue

    return {"ok": True, "dir": where, "height": head_seq,
            "forkid": _forkid_of(where) or target_fork, "fetched": fetched,
            "linked": linked, "source": source,
            "reason": "" if head_seq >= height else "tail is longer than one call"}
