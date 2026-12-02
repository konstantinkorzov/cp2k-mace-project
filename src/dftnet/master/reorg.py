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


def precheck_branch(cfg: dict, chain: Any, peer: str, ancestor: int,
                    branch: list, *, fetch_blob: Callable, expected_n: Callable,
                    blobs: Any) -> None:
    """Reorg phase 1: download blobs and verify the branch WITHOUT rollback.

    Rollback is expensive and dangerous (orphan/, index rebuild). A peer must not
    force it with one announcement and then "not give the blob" (audit 12, M-02).
    Raises RuntimeError with the reason; downloaded states are released then.
    """
    element_dir = cfg["output_dir"]
    start = int(ancestor) + 1
    utxo = chain.utxo_set(element_dir, before_seq=start)
    prev = chain.previous_hash(element_dir, start)
    td = tempfile.mkdtemp(prefix="precheck_")
    fetched: list[str] = []
    # v17 block times come from the BRANCH, not from the local chain above the
    # ancestor: the first branch block follows the ancestor, the rest follow
    # each other. The 11-block median window starts with the local prefix.
    known = [t for t, _n in chain.block_times(element_dir)[:int(ancestor)]]
    window = known[-consensus.V17_MTP_WINDOW:]
    prev_time = window[-1] if window else None
    try:
        for seq, data in branch:
            path = os.path.join(td, f"{seq}.zip")
            with open(path, "wb") as f:
                f.write(data)
            header, _dft, txs, _names = chain.read_block_bytes(data)
            sha = str(header.get("state_sha256") or "")
            n_atoms = int(header.get("n_atoms") or 0)
            # n_atoms comes from a foreign header: without a gate a peer picks both
            # the download limit and the O(n^2) geometry (audit 16, H-01). Compare
            # with the schedule BEFORE blob and verify_block.
            want_n = expected_n(seq)
            if not 1 <= n_atoms <= consensus.MAX_N_ATOMS:
                raise RuntimeError(f"block {seq}: n_atoms {n_atoms} outside "
                                   f"1..{consensus.MAX_N_ATOMS}")
            if n_atoms not in (want_n, want_n + 1):
                raise RuntimeError(f"block {seq}: n_atoms {n_atoms} != schedule "
                                   f"{want_n} (at most one atom more)")
            blob_abs = os.path.join(chain.blobs_dir(element_dir), f"{sha}.wfn")
            if not os.path.exists(blob_abs):
                if fetch_blob(peer, sha, n_atoms) is None:
                    raise RuntimeError(f"block {seq}: peer did not give blob "
                                       f"{sha[:12]}...")
                fetched.append(f"blobs/{sha}.wfn")
            v = chain.verify_block(element_dir, path, expected_seq=seq,
                                   expected_prev=prev, utxo=utxo,
                                   expected_n_atoms=want_n,
                                   prev_time=prev_time, time_window=window)
            if not v["ok"]:
                raise RuntimeError(f"block {seq}: {'; '.join(v['problems'][:2])}")
            branch_time = parse_block_time(header.get("created_at"))
            if branch_time is not None:
                prev_time = branch_time
                window = (window + [branch_time])[-consensus.V17_MTP_WINDOW:]
            # Outputs are needed by the next branch block (UTXO grows along the way).
            chain._check_txs(txs, utxo, f"precheck {seq}", add_outputs=True,
                             height=seq, n_atoms=n_atoms)
            prev = str(header.get("block_id") or prev)
    except Exception:
        # The branch failed - downloaded states are not needed (audit 15, H-01).
        for rel in fetched:
            blobs.mark_unused(rel)
            blobs.schedule_delete(rel)
        raise
    finally:
        shutil.rmtree(td, ignore_errors=True)
