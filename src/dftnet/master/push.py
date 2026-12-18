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
and `state.wfn`. The envelope cap (8 MB) bounds this path; for a large state the
operator should use pull (if reachable) or copy the chain.

The module holds both sides: `PushSync` (the sender worker plus the receiver of
one pushed block) and the small pure helpers. The master supplies its callbacks,
so the logic is testable without a master, CP2K or network.
"""

import dataclasses
import hashlib
import io
import json
import os
import tempfile
import threading
import time
import zipfile
from urllib.parse import urlparse

from .. import chain as chain_mod
from ..core import durable, log
from ..protocol import consensus
from . import peer_http
from . import peers as peer_liveness

BLOCK_ENTRY = "block.zip"
STATE_ENTRY = "state.wfn"
# A failed round (peer down/restarting) must not wait for the next block: retry
# the same heights periodically. The receiver answers with its height, so a
# retry starts exactly where it stopped.
PUSH_RETRY_SEC = max(5, int(os.environ.get("MASTER_PUSH_RETRY_SEC") or 30))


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
        return {"ok": False, "pushed": 0, "reason": f"{peer}: {e}"}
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
            return {"ok": False, "pushed": pushed, "reason": f"{peer}: {e}"}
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


class PushSync:
    """The push worker and the receiver of one pushed block.

    The master passes its callbacks: the encrypted client, the head, the block
    paths, the same `accept` used by pull (with a local state file instead of a
    download), the busy flag and the prune/stage hooks.
    """

    def __init__(self, *, cfg: dict, client, local_head, peer_wiring, busy,
                 verify_busy, budget_error, prune_mempool, sync_stage=None,
                 block_max_bytes, timeout: float = 1800.0,
                 max_state: int = 6 * 1024 * 1024) -> None:
        self.cfg = cfg
        self.client = client
        self.local_head = local_head
        self.peer_wiring = peer_wiring
        self.busy = busy
        self.verify_busy = verify_busy
        self.budget_error = budget_error
        self.prune_mempool = prune_mempool
        self.sync_stage = sync_stage
        self.block_max_bytes = block_max_bytes
        self.timeout = float(timeout)
        self.max_state = int(max_state)
        self._wake = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        # While a sender pushes a sequence (height > seq), the chain head will
        # move again after this block. get-task pauses so a long CP2K run is not
        # made stale by the next pushed block.
        self._syncing_until = 0.0

    # ------------------------------------------------------------- receiver
    def allowed(self, client_ip: str, local_height: int) -> bool:
        """The route's gate: see sender_allowed()."""
        return sender_allowed(client_ip, peers=self.cfg.get("peers") or [],
                              local_height=local_height)

    def is_syncing(self) -> bool:
        """A multi-block push is in flight: do not hand out a long task."""
        return time.time() < float(self._syncing_until or 0.0)

    def push_block(self, seq: int, body: bytes, client_ip: str,
                   height: int = 0) -> dict:
        """One pushed block: the same verification as a pulled one, plus state.

        `height` is the sender's tip. While seq < height, more blocks are
        coming; after a block is ACCEPTED the flag pauses task issuing until the
        sequence ends. The declared height is not trusted before the bundle is
        parsed: a one-byte POST used to pause tasks for 300 s (audit 2026-12-08,
        H-1), so the flag is set only on success and only for a plausible
        remaining sequence (<= 64 blocks, 120 s).
        """
        local, head = self.local_head()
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
                                         verify_dft=False)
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
                self._round()
            except Exception as e:  # noqa: BLE001
                log.event(f"[Push] ! round: {e}", event="push.error", level="warn")

    def _round(self) -> None:
        client = self.client()
        if client is None:
            return
        local, _head = self.local_head()
        if local <= 0:
            return
        blocks = {int(b["seq"]): b["path"]
                  for b in chain_mod.list_blocks(self.cfg["output_dir"])}
        for peer in list(self.cfg.get("peers") or []):
            peer = peer_liveness.normalize(peer)
            if _is_loopback_peer(peer):
                continue
            try:
                res = push_blocks(
                    peer, element=self.cfg["element"], local_height=local,
                    get_height=lambda p: self._height(p, client),
                    bundle=lambda s: self._bundle(blocks.get(s)),
                    post_bundle=lambda p, s, d: self._post(p, s, d, client,
                                                           height=local))
            except Exception as e:  # noqa: BLE001
                res = {"ok": False, "pushed": 0, "reason": str(e)}
            if res.get("pushed"):
                log.event(f"[Push] {peer}: sent {res['pushed']} block(s), height "
                          f"{res.get('height')}", event="push.sent", peer=peer,
                          blocks=res["pushed"], height=res.get("height"))
            if not res.get("ok"):
                log.event(f"[Push] {peer}: not pushed ({res.get('reason')})",
                          event="push.failed", level="warn", peer=peer,
                          reason=res.get("reason"))

    def _height(self, peer: str, client) -> dict:
        r = peer_http.get(f"{peer}/chain/height", client=client, timeout=10)
        r.raise_for_status()
        return r.json() or {}

    def _post(self, peer: str, seq: int, data: bytes, client,
              height: int = 0) -> dict:
        url = f"{peer}/chain/push?seq={int(seq)}"
        if height:
            url += f"&height={int(height)}"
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
