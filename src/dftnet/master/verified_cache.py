"""Local cache of blocks whose CP2K recomputation already passed on this node.

A reorg keeps only the active chain in `dft_status.json`: when a branch is
rolled back its verified records are removed, and re-adopting the same branch
later used to run CP2K for every block again. This cache is separate and
content-addressed by `block_id`, so a block verified once on this node (same
verifier fingerprint) is known as verified after any reorg.

Safety:
- the key is the block hash (`block_id`), which binds the header, dft_sha256 and
  state_sha256; the structural check and the state-file hash are still required
  before a cache hit is used;
- the file stores one `fingerprint` of the verifier environment: CP2K build /
  version / command, the element/composition/chemistry/charge/multiplicity,
  the CP2K profile, isolated-atom reference, tolerances and the verification
  rules version. Any change makes old entries unusable (cache miss, CP2K runs);
- only successful verdicts are cached; a local system failure (OOM, timeout)
  never reaches `remember`;
- the file is local policy, not consensus, and is written atomically.
"""

import hashlib
import json
import os
import threading
import time

from ..core import durable, log
from ..protocol import consensus
from . import verify_policy

CACHE_FILE = "verified_cache.json"
SCHEMA_VERSION = 1
MAX_ENTRIES = 50000


def _norm_tol_prop(tol_prop) -> dict:
    """JSON-friendly copy of {key: (tol, unit)}."""
    out = {}
    for key, value in dict(tol_prop or {}).items():
        if isinstance(value, (list, tuple)) and len(value) == 2:
            out[str(key)] = [value[0], value[1]]
        else:
            out[str(key)] = value
    return out


def fingerprint(cfg: dict, *, tol_prop=None,
                tol_force_ev_ang=None) -> str:
    """Hash of everything that affects a CP2K block verification result.

    A cache entry is usable only under the same fingerprint. The defaults are
    the node's peer tolerances from verify_policy; callers may pass the exact
    values they compare with.
    """
    tol = dict(verify_policy.PEER_TOL_PROP if tol_prop is None else tol_prop)
    force_tol = (verify_policy.PEER_TOL_FORCE_EV_ANG
                 if tol_force_ev_ang is None else tol_force_ev_ang)
    payload = {
        "schema": SCHEMA_VERSION,
        "rules": verify_policy.RULES_VERSION,
        "cp2k_build": cfg.get("cp2k_build"),
        "cp2k_version": cfg.get("cp2k_version"),
        "cp2k_cmd": cfg.get("cp2k_cmd"),
        "cp2k_binary": cfg.get("cp2k_binary"),
        "element": cfg.get("element"),
        "composition": cfg.get("composition"),
        "charge": cfg.get("charge"),
        "multiplicity": cfg.get("multiplicity"),
        "chemistry": cfg.get("chemistry"),
        "cp2k_profile": cfg.get("cp2k_profile"),
        "e_isolated_atom_by_element": cfg.get("e_isolated_atom_by_element"),
        "e_isolated_atom": cfg.get("e_isolated_atom"),
        "e_isolated_atom_ev": cfg.get("e_isolated_atom_ev"),
        "tol_prop": _norm_tol_prop(tol),
        "tol_force_ev_ang": force_tol,
        "peer_tol_energy_ev": [consensus.peer_tol_energy_ev(2),
                               consensus.peer_tol_energy_ev(2000)],
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class VerifiedCache:
    """Per-element persistent cache of CP2K-verified block ids."""

    def __init__(self, capacity: int = MAX_ENTRIES) -> None:
        self.capacity = max(1, int(capacity))
        self.lock = threading.Lock()
        self._data: dict[str, dict] = {}

    @staticmethod
    def _path(element_dir: str) -> str:
        return os.path.join(str(element_dir), CACHE_FILE)

    def _load(self, element_dir: str) -> dict:
        key = os.path.abspath(str(element_dir))
        cached = self._data.get(key)
        if cached is not None:
            return cached
        data = {"schema": SCHEMA_VERSION, "fingerprint": "", "entries": {}}
        path = self._path(element_dir)
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict) and raw.get("schema") == SCHEMA_VERSION \
                        and isinstance(raw.get("entries"), dict):
                    data = {
                        "schema": SCHEMA_VERSION,
                        "fingerprint": str(raw.get("fingerprint") or ""),
                        "entries": {
                            str(k): dict(v) for k, v in raw["entries"].items()
                            if isinstance(v, dict)
                        },
                    }
                else:
                    log.event(f"[Cache] ignoring {path}: another schema",
                              event="verified_cache.schema", level="debug",
                              path=path)
            except (OSError, ValueError) as e:
                log.event(f"[Cache] unreadable {path}: {e}",
                          event="verified_cache.unreadable", level="warn",
                          path=path)
        self._data[key] = data
        return data

    def _save(self, element_dir: str, data: dict) -> None:
        path = self._path(element_dir)
        tmp = path + f".tmp-{os.getpid()}-{threading.get_ident()}"
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
            durable.atomic_replace(tmp, path)
        except OSError as e:
            log.event(f"[Cache] cannot save {path}: {e}",
                      event="verified_cache.save_failed", level="warn",
                      path=path)
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError as exc:
                log.event(f"[Cache] cannot remove {tmp}: {exc}",
                          event="verified_cache.cleanup_failed", level="debug")

    def hit(self, element_dir: str, cfg: dict, block_id: str, *,
            tol_prop=None, tol_force_ev_ang=None) -> bool:
        """Has this exact block passed CP2K here under the current rules?"""
        bid = str(block_id or "")
        if not bid:
            return False
        fp = fingerprint(cfg, tol_prop=tol_prop,
                         tol_force_ev_ang=tol_force_ev_ang)
        with self.lock:
            data = self._load(element_dir)
            if str(data.get("fingerprint") or "") != fp:
                return False
            entry = (data.get("entries") or {}).get(bid)
            return bool(isinstance(entry, dict) and entry.get("verified"))

    def remember(self, element_dir: str, cfg: dict, block_id: str, *,
                 source: str = "", tol_prop=None,
                 tol_force_ev_ang=None) -> None:
        """Store one successful CP2K verdict (never called on a failure)."""
        bid = str(block_id or "")
        if not bid:
            return
        fp = fingerprint(cfg, tol_prop=tol_prop,
                         tol_force_ev_ang=tol_force_ev_ang)
        with self.lock:
            data = self._load(element_dir)
            if str(data.get("fingerprint") or "") != fp:
                data = {"schema": SCHEMA_VERSION, "fingerprint": fp,
                        "entries": {}}
                self._data[os.path.abspath(str(element_dir))] = data
            entries = data["entries"]
            entries[bid] = {"verified": True, "checked_at": time.time(),
                            "source": str(source or "")}
            if len(entries) > self.capacity:
                oldest = sorted(entries.items(),
                                key=lambda kv: float(
                                    (kv[1] or {}).get("checked_at") or 0.0))
                for old_key, _val in oldest[:len(entries) - self.capacity]:
                    entries.pop(old_key, None)
            self._save(element_dir, data)

    def clear(self, element_dir: str) -> None:
        """Forget every cached verdict of one element (diagnostics/tests)."""
        key = os.path.abspath(str(element_dir))
        with self.lock:
            self._data.pop(key, None)
            path = self._path(element_dir)
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError as e:
                log.event(f"[Cache] cannot remove {path}: {e}",
                          event="verified_cache.clear_failed", level="warn")


_APP: "VerifiedCache | None" = None


def app_cache() -> VerifiedCache:
    """The single verified-work cache of this master process."""
    global _APP
    if _APP is None:
        _APP = VerifiedCache()
    return _APP
