"""Apply a peer's UTXO snapshot at a block this node verified with its own CP2K.

A snapshot proves the SET matches the `utxo_root` of block N; it does not prove
the history. So the snapshot is used only as an accelerator of the derived UTXO
index, and only when its block is already CP2K-verified on THIS node: the anchor
is then exactly as strong as the replay it replaces. In every other case (the
normal one: a structurally synced chain is a long unverified tail) nothing is
installed and the index is built from the blocks, as before.

The decision is local policy, never consensus: a snapshot never enters a block,
a hash or a peer's verdict. An install also lets the startup gate skip its
own O(n) set comparison: that comparison is exactly the replay the snapshot
replaced, while the snapshot was checked leaf by leaf against a header this
node verified with CP2K.
"""

from typing import Any, Callable

from .. import chain as chain_mod
from ..chain import utxo_commit
from ..core import log

# A chain shorter than this is replayed faster than a snapshot is fetched,
# verified and installed: the accelerator stays off.
SNAPSHOT_MIN_BLOCKS = 1000
# One answer above this is refused before parsing: a snapshot of a large set is
# tens of MB, and an unfriendly peer must not choose the allocation size.
SNAPSHOT_MAX_BYTES = 64 * 1024 * 1024


def trust_anchor(status: Any, blocks: list[dict]) -> dict | None:
    """The highest block this node verified with its own CP2K (None if none).

    Only that block may anchor a snapshot: below it the history is our own
    replay, above it the tail is replayed from the block files. A node without
    a status file (an old chain, verified block by block before fast sync) is
    trusted as a whole, which is how `DftStatus.is_verified` already treats it.
    """
    for block in reversed(blocks):
        if status is None:
            return block
        seq = int(block.get("seq") or 0)
        if status.is_verified(seq, str(block.get("block_id") or "")):
            return block
    return None


def maybe_apply(element_dir: str, *, peers: list[str], status: Any,
                fetch: Callable[[str, int], dict | None] | None = None,
                min_blocks: int = SNAPSHOT_MIN_BLOCKS) -> dict:
    """Install one verified snapshot at the trust anchor, or leave the replay.

    Returns {"applied": bool, "reason": str, ...}. Never raises: the UTXO index
    is derived, so a failed shortcut must not stop the node - the caller's
    replay builds the same index from the blocks.
    """
    if fetch is None:
        from . import peer_http
        fetch = peer_http.fetch_snapshot
    blocks = chain_mod.list_blocks(element_dir)
    head = len(blocks)
    if head < int(min_blocks):
        return {"applied": False, "reason": f"chain is short ({head} blocks)"}
    applied = int(chain_mod.index.utxo_applied_seq(element_dir))
    if applied >= head:
        return {"applied": False, "reason": "the UTXO index is already synced"}
    anchor = trust_anchor(status, blocks)
    if anchor is None:
        return {"applied": False,
                "reason": "no block is CP2K-verified on this node"}
    seq = int(anchor.get("seq") or 0)
    if applied >= seq:
        return {"applied": False,
                "reason": f"the UTXO index is already past block {seq}"}
    try:
        header = chain_mod.read_header(anchor["path"])
    except Exception as e:  # noqa: BLE001 - a broken header is the replay's job
        return {"applied": False, "reason": f"block {seq} is unreadable: {e}"}
    root = str(header.get("utxo_root") or "")
    for peer in peers or []:
        doc = _fetch(fetch, peer, seq)
        if doc is None:
            continue
        try:
            out = utxo_commit.apply_snapshot(element_dir, doc,
                                             expect_root=root, status=status)
        except Exception as e:  # noqa: BLE001 - one peer's answer is not fatal
            log.event(f"[Snapshot] {peer} block {seq}: refused: "
                      f"{type(e).__name__}: {e}",
                      event="chain.snapshot_refused", level="warn",
                      peer=str(peer), seq=seq)
            continue
        if out.get("ok"):
            return {"applied": True, "seq": seq, "peer": str(peer),
                    "count": int(out.get("installed") or 0)}
        problems = out.get("problems") or ["?"]
        log.event(f"[Snapshot] {peer} block {seq}: refused: {problems[0]}",
                  event="chain.snapshot_refused", level="warn",
                  peer=str(peer), seq=seq)
    return {"applied": False, "reason": "no peer had a matching snapshot"}


def try_at_startup(cfg: dict) -> dict:
    """Run the snapshot accelerator for this node's chain; never raises.

    Called once from the startup gate, before the index parity check: an
    installed snapshot makes the index "synced up to the anchor" and only the
    tail is replayed. Off with `auto_snapshot: false` in config.json.
    """
    if not bool(cfg.get("auto_snapshot", True)):
        return {"applied": False, "reason": "auto_snapshot is off"}
    try:
        out = maybe_apply(str(cfg.get("output_dir") or ""),
                          peers=list(cfg.get("peers") or []),
                          status=cfg.get("dft_status"))
    except Exception as e:  # noqa: BLE001 - the replay below is the fallback
        log.event(f"[Snapshot] skipped: {type(e).__name__}: {e}",
                  event="chain.snapshot_error", level="warn")
        return {"applied": False, "reason": str(e)}
    if out.get("applied"):
        log.event(f"[Snapshot] UTXO index: {out.get('count')} outputs of block "
                  f"{out.get('seq')} installed from {out.get('peer')}; the "
                  f"tail is replayed", event="chain.snapshot_applied",
                  level="info", seq=out.get("seq"), peer=out.get("peer"))
    return out


def _fetch(fetch: Callable[[str, int], dict | None], peer: str,
           seq: int) -> dict | None:
    """One peer answer; an unreachable peer is logged and skipped."""
    try:
        doc = fetch(str(peer), int(seq))
    except Exception as e:  # noqa: BLE001 - a peer is best effort
        log.event(f"[Snapshot] {peer} is unreachable: {type(e).__name__}: {e}",
                  event="chain.snapshot_peer_error", level="warn",
                  peer=str(peer))
        return None
    return doc if isinstance(doc, dict) else None
