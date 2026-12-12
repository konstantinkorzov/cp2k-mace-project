"""v30.1 worker client: one template from any master to a submitted result.

The worker never watches the chain head: its work is bound to the template
hash (and the template's base), so a new block does not invalidate a running
CP2K job. A finished result lives in a persistent outbox until a master takes
it; busy and unreachable answers keep it for the next cycle instead of paying
for the computation again.

The transport is injected: fetch/template, upload_state and submit are plain
callables returning dicts (the HTTP client maps its exceptions to
{"status": "unreachable"}). Nothing here reads config or builds CP2K input.
"""

import json
import os

from ..core import log
from ..protocol import geometry_v301
from ..protocol import template as job


class Outbox:
    """Finished results waiting for a master (atomic JSON, restart-safe)."""

    SCHEMA = 1

    def __init__(self, path: str | None = None) -> None:
        """Attach the outbox to a file (memory only when path is None)."""
        self.path = str(path) if path else None
        self._items: dict[str, dict] = {}
        self._load()

    def __len__(self) -> int:
        return len(self._items)

    def items(self) -> list[dict]:
        """Kept results in arrival order (the oldest is delivered first)."""
        return list(self._items.values())

    def add(self, record: dict) -> bool:
        """Keep one result; False when the same template is already kept."""
        key = str((record.get("template") or {}).get("template_hash") or "")
        if not key or key in self._items:
            return False
        self._items[key] = record
        self._save()
        return True

    def pop(self, template_hash: str) -> dict | None:
        """Remove one kept result (None when it is not there)."""
        item = self._items.pop(str(template_hash), None)
        if item is not None:
            self._save()
        return item

    def _save(self) -> None:
        path = self.path
        if not path:
            return
        payload = {"schema": self.SCHEMA, "items": list(self._items.values())}
        tmp = path + ".tmp"
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, path)
        except OSError as e:
            log.event(f"[Worker] the outbox is not saved: {e}",
                      event="template.outbox_save_failed", level="error")

    def _load(self) -> None:
        path = self.path
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, ValueError) as e:
            log.event(f"[Worker] the outbox is unreadable, starting empty: {e}",
                      event="template.outbox_broken", level="error")
            return
        if not isinstance(payload, dict) or payload.get("schema") != self.SCHEMA:
            log.event("[Worker] the outbox has another schema, starting empty",
                      event="template.outbox_schema", level="warn")
            return
        for item in payload.get("items") or []:
            if not isinstance(item, dict):
                continue
            key = str((item.get("template") or {}).get("template_hash") or "")
            if key and key not in self._items:
                self._items[key] = item


class TemplateClient:
    """One worker's v30.1 loop: deliver kept results, else ask for work.

    fetch(worker_address) -> {"status": "ok", "template": T} or a refusal;
    compute(template, species, points) -> {"state_path", "energy_ev", ...};
    upload_state(state_path) -> sha256 hex; submit(record) -> master answer.

    fetch and submit may be one callable or a list of masters: a busy or
    unreachable one is skipped for the next, so a finished result follows its
    base to another master instead of being recomputed.
    """

    def __init__(self, *, worker_address: str, fetch, compute, upload_state,
                 submit, outbox: Outbox | None = None) -> None:
        """Wire the client: who gets paid and how to reach the masters."""
        self.worker_address = str(worker_address)
        self.fetch = _as_list(fetch)
        self.compute = compute
        self.upload_state = upload_state
        self.submit = _as_list(submit)
        self.outbox = outbox if outbox is not None else Outbox()

    def deliver(self) -> dict:
        """Try every kept result once; returns the last answer."""
        last: dict = {"status": "empty"} if not len(self.outbox) else {}
        for record in self.outbox.items():
            answer = self._submit(record)
            last = answer
            if answer.get("status") in ("unreachable", "busy"):
                break           # the next kept result waits for the same master
        return last

    def run_once(self) -> dict:
        """One cycle: deliver what is kept, otherwise take a new template."""
        if len(self.outbox):
            return self.deliver()
        answer = self._ask(self.fetch, self.worker_address)
        if answer.get("status") != "ok":
            return answer
        template = answer.get("template")
        if not isinstance(template, dict):
            return {"status": "bad_template",
                    "problems": ["the offer carries no template"]}
        # The worker checks the offer before paying for CP2K: a shape or hash
        # problem means the result could never be accepted.
        problems = job.template_shape_problems(template)
        if problems:
            return {"status": "bad_template", "problems": problems}
        species, points = geometry_v301.expected_template_geometry(template)
        made = self.compute(template, species, points.tolist()) or {}
        state_path = made.get("state_path")
        if not state_path:
            return {"status": "failed", "reason": "the run produced no state"}
        sha = self.upload_state(state_path)
        if not isinstance(sha, str) or len(sha) != 64:
            return {"status": "failed", "reason": "the state was not stored"}
        record = {"template": template, "geometry": points.tolist(),
                  "species": species, "state_sha256": sha,
                  "energy_ev": made.get("energy_ev"),
                  "forces_ev_ang": made.get("forces_ev_ang"),
                  "e_isolated_atom": made.get("e_isolated_atom")}
        return self._submit(record)

    def _ask(self, callables, arg) -> dict:
        """First master that answers anything other than busy/unreachable."""
        last: dict = {"status": "unreachable"}
        for call in callables:
            try:
                answer = call(arg) or {}
            except (OSError, TimeoutError, RuntimeError) as e:
                last = {"status": "unreachable", "reason": str(e)}
                continue
            last = answer
            if answer.get("status") not in ("unreachable", "busy"):
                return answer
        return last

    def _submit(self, record: dict) -> dict:
        """Hand one result to a master; keep it unless it is settled."""
        template_hash = str((record.get("template") or {}).get("template_hash")
                            or "")
        answer = self._ask(self.submit, record)
        status = answer.get("status")
        if status in ("queued", "duplicate"):
            self.outbox.pop(template_hash)
            log.event(f"[Worker] template {template_hash[:12]}... is {status}",
                      event="template.result_settled", outcome=status)
            return answer
        if status in ("unreachable", "busy"):
            self.outbox.add(record)
            log.event(f"[Worker] template {template_hash[:12]}... is kept: "
                      f"{status}", event="template.result_kept", level="warn",
                      outcome=status)
            return answer
        # Rejected for good (stale base, duplicate structure, a bad run): a
        # retry would pay for CP2K again and could never be accepted.
        self.outbox.pop(template_hash)
        log.event(f"[Worker] template {template_hash[:12]}... is dropped: "
                  f"{answer.get('reason')}", event="template.result_dropped",
                  level="warn", code=answer.get("code"))
        return answer


def _as_list(value) -> list:
    """One callable or a sequence of masters (the order is the preference)."""
    if callable(value):
        return [value]
    return list(value or [])
