"""Reorg helpers: bounded ancestor search and a rollback-free branch precheck.

Both are the expensive, dangerous half of switching to a peer's branch, so they
live away from the route code. Limits (search depth, bytes, seconds) and the
callbacks (block/blob download, blob bookkeeping) are passed on every call: the
node policy stays in the master, the mechanics live here.
"""

import os
import shutil
import tempfile
import time
from typing import Any, Callable

from ..chain import novelty as chain_novelty
from ..protocol import consensus
from ..protocol.block import parse_block_time


def find_fork_ancestor(cfg: dict, chain: Any, peer: str, local_height: int, *,
                       fetch_block: Callable, depth: int, max_bytes: int,
                       max_sec: float, log: Callable = print) -> int | None:
    """Common ancestor height with a peer, descending from local_height.

    The search is LIMITED (depth, downloaded bytes, seconds). Without a limit a
    peer that returns a block with a foreign prev_id at every height made the
    master download the whole history (tens of GB) and held BUSY for hours - i.e.
    disabled the node (audit 5, H4).
    """
    mine = {b["seq"]: b["block_id"]
            for b in chain.list_blocks(cfg["output_dir"])}
    stop = max(0, int(local_height) - int(depth))
    fetched_bytes = 0
    started = time.time()
    for seq in range(int(local_height), stop, -1):
        if time.time() - started > max_sec:
            log(f"[Fork] ancestor search with {peer} stopped by time "
                f"(>{max_sec:.0f} s, height {seq})")
            break
        data = fetch_block(peer, seq)
        if data is None:
            continue
        fetched_bytes += len(data)
        if fetched_bytes > max_bytes:
            log(f"[Fork] ancestor search with {peer} stopped by size "
                f"({fetched_bytes} bytes)")
            break
        try:
            header, _dft, _txs, _names = chain.read_block_bytes(data)
        except Exception:  # noqa: BLE001
            continue
        if header.get("block_id") and header["block_id"] == mine.get(seq):
            return seq
    return None


def branch_time_context(cfg: dict, chain: Any,
                        ancestor: int) -> tuple[list[int], int | None]:
    """Time context of the local prefix before a branch.

    Returns (median-time window, previous block time): a branch block's time
    bounds are checked against the BRANCH's history, which starts at the
    ancestor.
    """
    prefix = chain.block_times(cfg["output_dir"])[:max(0, int(ancestor))]
    window = [t for t, _n in prefix][-consensus.V17_MTP_WINDOW:]
    return window, (window[-1] if window else None)


def next_base_window(window: list, block_id: str) -> list:
    """The v30.1 template-base window after one more branch block.

    The window is the last TEMPLATE_WINDOW_BLOCKS block ids of the BRANCH: a
    sibling branch's block may name another branch block as its template base,
    and the local chain cannot contain that id (2026-12-13: a fork at height
    11 made the branch "block 12: base ... is not an ancestor within 10
    blocks", so a template chain could never reorg across a fork).
    """
    if not block_id:
        return window
    return (window + [str(block_id)])[-consensus.TEMPLATE_WINDOW_BLOCKS:]


def precheck_branch(cfg: dict, chain: Any, peer: str, ancestor: int,
                    branch: list, *, fetch_blob: Callable,
                    blobs: Any, forkid: str | None = None,
                    check_states: bool = True,
                    deadline_sec: float | None = None) -> None:
    """Reorg phase 1: download blobs and verify the branch WITHOUT rollback.

    Rollback is expensive and dangerous (orphan/, index rebuild). A peer must not
    force it with one announcement and then "not give the blob" (audit 12, M-02).
    `check_states=False` runs the same structural, money, UTXO, novelty and
    base-window checks on every block but skips fetching/checking the state
    blobs: the reset gate uses it to verify the WHOLE branch cheaply before
    truncating the local chain (audit 2026-12-18 residual A-1).
    Raises RuntimeError with the reason; downloaded states are released then.
    """
    element_dir = cfg["output_dir"]
    start = int(ancestor) + 1
    genesis_id = cfg.get("genesis_id")
    if not genesis_id:
        try:
            genesis_id = chain.forkid(element_dir)
        except Exception:  # noqa: BLE001 - stand-in chain without identity
            genesis_id = None
    utxo = chain.utxo_set(element_dir, before_seq=start)
    prev = chain.previous_hash(element_dir, start)
    td = tempfile.mkdtemp(prefix="precheck_")
    fetched: list[str] = []
    # Times come from the branch above the ancestor - the first branch block
    # follows the ancestor, the rest follow each other.
    window, prev_time = branch_time_context(cfg, chain, ancestor)
    # The template-base window of the BRANCH: the local prefix below the
    # ancestor, then every branch block as it passes. Without this the base of
    # a branch block that names a sibling block is not found in the local chain.
    base_window = [str(b["block_id"])
                   for b in chain.list_blocks(element_dir)[:max(0, int(ancestor))]
                   if b.get("block_id")]
    base_window = base_window[-consensus.TEMPLATE_WINDOW_BLOCKS:]
    # Novelty/quota are rules of the BRANCH prefix: local blocks at and above
    # the first branch seq are about to be discarded and must not reject it.
    novelty_prefix = chain_novelty.prefix_state_before(element_dir, start)
    started = time.time()
    try:
        for seq, data in branch:
            if deadline_sec is not None and time.time() - started > float(deadline_sec):
                raise RuntimeError(
                    f"branch precheck exceeded {float(deadline_sec):.0f} s")
            path = os.path.join(td, f"{seq}.zip")
            with open(path, "wb") as f:
                f.write(data)
            header, _dft, txs, _names = chain.read_block_bytes(data)
            sha = str(header.get("state_sha256") or "")
            n_atoms = int(header.get("n_atoms") or 0)
            # n_atoms comes from a foreign header: without a gate a peer picks both
            # the download limit and the O(n^2) geometry (audit 16, H-01).
            if not 1 <= n_atoms <= consensus.MAX_N_ATOMS:
                raise RuntimeError(f"block {seq}: n_atoms {n_atoms} outside "
                                   f"1..{consensus.MAX_N_ATOMS}")
            # The block itself first; its state costs up to max_state_bytes(n)
            # of download and disk, so a peer must not get a blob written by a
            # block that fails a hash check (audit 2026-12-05, F-01).
            v = chain.verify_block(element_dir, path, expected_seq=seq,
                                   expected_prev=prev, utxo=utxo,
                                   prev_time=prev_time, time_window=window,
                                   forkid=forkid if seq > 1 else None,
                                   genesis_id=genesis_id,
                                   require_state=False,
                                   allowed_bases=(set(base_window)
                                                  if base_window else None),
                                   novelty_prefix=novelty_prefix)
            if not v["ok"]:
                raise RuntimeError(f"block {seq}: {'; '.join(v['problems'][:2])}")
            base_window = next_base_window(base_window,
                                           str(header.get("block_id") or ""))
            chain_novelty.prefix_add_block(novelty_prefix, header, _dft)
            if check_states:
                blob_abs = os.path.join(chain.blobs_dir(element_dir),
                                        f"{sha}.wfn")
                if not os.path.exists(blob_abs):
                    if fetch_blob(peer, sha, n_atoms) is None:
                        raise RuntimeError(f"block {seq}: peer did not give "
                                           f"blob {sha[:12]}...")
                    fetched.append(f"blobs/{sha}.wfn")
                state_problems = chain.state_problems(element_dir, header)
                if state_problems:
                    raise RuntimeError(f"block {seq}: {state_problems[0]}")
            branch_time = parse_block_time(header.get("created_at"))
            if branch_time is not None:
                prev_time = branch_time
                window = (window + [branch_time])[-consensus.V17_MTP_WINDOW:]
            # Outputs are needed by the next branch block (UTXO grows along the way).
            # The problems are NOT ignored: this is the cheap pass, and a block it
            # rejects must not reach the deep CP2K pass (audit 2026-12-05, F-02).
            _, tx_problems = chain._check_txs(
                txs, utxo, f"precheck {seq}", add_outputs=True,
                height=seq, n_atoms=n_atoms,
                forkid=(forkid if isinstance(forkid, str)
                          else chain.forkid(element_dir)))
            if tx_problems:
                raise RuntimeError(f"block {seq}: {tx_problems[0]}")
            prev = str(header.get("block_id") or prev)
    except Exception:
        # The branch failed - downloaded states are not needed (audit 15, H-01).
        for rel in fetched:
            blobs.mark_unused(rel)
            blobs.schedule_delete(rel)
        raise
    finally:
        shutil.rmtree(td, ignore_errors=True)
