"""v30.1 worker client: one template from any master to a submitted result.

The worker never watches the chain head: its work is bound to the template
hash (and the template's base), so a new block does not invalidate a running
CP2K job. A finished result lives in a persistent outbox until a master takes
it; busy, unreachable and auth-failed answers keep it for the next cycle
instead of paying for the computation again.

A result follows its base to another master WITHOUT a second run: the worker
keeps its state file and uploads it to the master that is about to answer.
Each master stores states under its own ticket and session, and a master that
never saw the file cannot verify the result - so the upload is per master too.

The transport is injected: fetch/template, upload_state and submit are plain
callables returning dicts (the HTTP client maps its exceptions to
{"status": "unreachable"}). Nothing here reads config or builds CP2K input.
"""

import json
import os
import time

from ..core import durable, log
from ..core import reasons as rc
from ..protocol import geometry
from ..protocol import template as job

SETTLED = ("queued", "duplicate")
# Answers that keep the result: another cycle (and another master) may take it.
KEEP = ("unreachable", "busy", "auth")
# A proved-invalid result: every master would refuse it for the same reason
# (stale base, closed size and a trimmed upload are retryable and NOT here:
# the paid result is kept and the next master is asked).
FINAL_REJECT = (rc.TEMPLATE_SHAPE, rc.TEMPLATE_HASH, rc.TEMPLATE_PAYOUT,
                rc.TEMPLATE_REWARD, rc.TEMPLATE_DUPLICATE,
                rc.INVALID_PAYLOAD, rc.N_ATOMS_OUT_OF_RANGE,
                rc.STATE_TOO_LARGE, rc.STATE_SYNTAX, rc.NAO_MISMATCH,
                rc.GEOMETRY_MISMATCH, rc.NOT_CONVERGED, rc.DFT_NUMBER,
                rc.DFT_ENERGY, rc.DFT_SPECIES, rc.DFT_BINDING,
                rc.DFT_DIAMETER, rc.BLOCK_GEOMETRY, rc.BLOCK_PROFILE)


class Outbox:
    """Finished results waiting for a master (atomic JSON, restart-safe)."""

    SCHEMA = 1

    def __init__(self, path: str | None = None) -> None:
        """Attach the outbox to a file (memory only when path is None)."""
        self.path = str(path) if path else None
        self._items: dict[str, dict] = {}
        self._load()

    def __len__(self) -> int:
        """How many results are kept."""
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
        """Write the outbox atomically; a failure is logged, not raised."""
        path = self.path
        if not path:
            return
        payload = {"schema": self.SCHEMA, "items": list(self._items.values())}
        tmp = path + ".tmp"
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False,
                          separators=(",", ":"))
            durable.atomic_replace(tmp, path)
        except OSError as e:
            log.event(f"[Worker] the outbox is not saved: {e}",
                      event="template.outbox_save_failed", level="error")

    def _load(self) -> None:
        """Read the outbox; a broken file is reported and starts empty."""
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
    upload_state(state_path) -> sha256 hex for the master it is bound to;
    submit(record) -> master answer.

    fetch, submit and upload_state may be single callables or lists aligned
    with the masters (the order is the preference). busy, unreachable and
    auth-failed masters are skipped for the next one, so a finished result
    follows its base to another master instead of being recomputed.
    """

    # A paid result that every tried master refuses for a non-final reason is
    # retried for a bounded number of cycles: a base no master knows after a
    # reorg, or a size whose floor moved while the answer was in flight (the
    # block built from this very result can lift the floor above it). After
    # this many cycles the result is dropped so the worker asks for fresh work
    # instead of retrying for ever.
    BASE_RETRY_LIMIT = 12
    # A failed state upload is not retried to the same master before its rate
    # windows pass: the master allows one ticket per 6 s and one state per
    # 10 s per worker, and a retry inside them is answered 429 (the worker
    # kept the result and asked again 5 s later - live 2026-12-21).
    UPLOAD_RETRY_SEC = 12.0

    def __init__(self, *, worker_address: str, fetch, compute, upload_state,
                 submit, outbox: Outbox | None = None, masters=None,
                 profile_check=None) -> None:
        """Wire the client: who gets paid and how to reach the masters."""
        self.worker_address = str(worker_address)
        self.profile_check = profile_check
        self.fetch = _as_list(fetch)
        self.compute = compute
        self.uploads = _as_list(upload_state)
        self.submit = _as_list(submit)
        self.outbox = outbox if outbox is not None else Outbox()
        self.masters = [str(m).rstrip("/") for m in (masters or [])]
        # (master, template_hash) -> state sha: the master keeps the file on
        # disk, so a busy/unreachable retry must not push it again.
        self._uploads: dict[tuple[str, str], str] = {}
        # (master, template_hash) -> epoch seconds: a failed upload is not
        # repeated before the master's ticket/state rate windows have passed.
        self._upload_wait: dict[tuple[str, str], float] = {}
        self._refusals: dict[str, int] = {}
        # The master that answered the last fetch: the worker card names the
        # address the running task was taken from (not a template hash).
        self.last_master = ""

    def set_targets(self, *, fetch, submit, upload_state, masters) -> None:
        """Replace the transports and master order after peer discovery."""
        self.fetch = _as_list(fetch)
        self.submit = _as_list(submit)
        self.uploads = _as_list(upload_state)
        self.masters = [str(m).rstrip("/") for m in (masters or [])]

    def deliver(self) -> dict:
        """Try every kept result once; returns the last answer."""
        last: dict = {"status": "empty"} if not len(self.outbox) else {}
        for record in self.outbox.items():
            answer = self._submit(record)
            last = answer
            if answer.get("status") in KEEP or answer.get("kept"):
                break       # the next kept result waits for the same masters
        return last

    def run_once(self) -> dict:
        """One cycle: deliver what is kept, otherwise take a new template."""
        if len(self.outbox):
            return self.deliver()
        answer = self._ask(self.fetch, self.worker_address)
        self.last_master = str(answer.get("master") or "")
        if answer.get("status") != "ok":
            # A silent cycle is undiagnosable: say why no template came back.
            # busy/unreachable are normal (the loop backs off), anything else
            # is a refusal worth reading.
            status = str(answer.get("status"))
            log.event(f"[Worker] no template: {status}: "
                      f"{answer.get('reason') or 'no reason'}",
                      event="template.fetch_refused",
                      level="info" if status in ("busy", "unreachable")
                      else "warn",
                      status=status, code=answer.get("code"),
                      master=answer.get("master"))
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
        # A template is unsigned: a master may hand out one that pays someone
        # else, and the block would pay THAT address (the payout is inside the
        # hash). A worker must not burn CP2K on work it cannot be paid for.
        if str(template.get("worker_address") or "") != self.worker_address:
            return {"status": "bad_template",
                    "problems": ["the template pays another address"]}
        # Worker-local profile policy: consensus has already validated the
        # profile shape (template_shape_problems), but THIS worker may refuse
        # settings outside its own limits. The template is not changed.
        if self.profile_check is not None:
            try:
                why = list(self.profile_check(template) or [])
            except Exception as e:  # noqa: BLE001 - a broken local policy refuses
                why = [f"local profile check failed: {type(e).__name__}: {e}"]
            if why:
                reason = "; ".join(str(x) for x in why)
                log.event(f"[Worker] template "
                          f"{str(template.get('template_hash'))[:12]}... "
                          f"rejected locally: {reason[:200]}",
                          event="template.rejected_local", level="warn")
                return {"status": "rejected_local", "reason": reason}
        try:
            species, points = geometry.expected_template_geometry(template)
        except Exception as e:  # noqa: BLE001 - a foreign offer is a verdict
            log.event(f"[Worker] template "
                      f"{str(template.get('template_hash'))[:12]}... "
                      f"cannot be drawn: {type(e).__name__}: {e}",
                      event="template.draw_failed", level="warn")
            return {"status": "bad_template",
                    "problems": [f"the structure cannot be drawn: {e}"]}
        made = self.compute(template, species, points.tolist()) or {}
        state_path = made.get("state_path")
        if not state_path:
            return {"status": "failed",
                    "reason": str(made.get("error")
                                  or "the run produced no state")}
        # The state hash is minted by the upload of the master that answers:
        # the record keeps the local file, so the next cycle re-uploads it
        # instead of paying for CP2K again.
        record = {"template": template, "geometry": points.tolist(),
                  "species": species, "state_path": str(state_path),
                  "energy_ev": made.get("energy_ev"),
                  "forces_ev_ang": made.get("forces_ev_ang"),
                  "e_isolated_atom": made.get("e_isolated_atom")}
        return self._submit(record)

    def _master(self, index: int) -> str:
        """A readable name of the index-th master (logs, re-registration)."""
        if index < len(self.masters):
            return self.masters[index]
        return f"master-{index + 1}"

    def _upload_for(self, index: int):
        """The upload bound to the index-th master (None - no target)."""
        if not self.uploads:
            return None
        if index < len(self.uploads):
            return self.uploads[index]
        return self.uploads[0]

    def _call(self, call, arg) -> dict:
        """One transport call; an exception is an answer, not a crash."""
        try:
            answer = call(arg) or {}
        except (OSError, TimeoutError, RuntimeError) as e:
            return {"status": "unreachable", "reason": str(e)}
        return answer if isinstance(answer, dict) else {
            "status": "rejected", "reason": "the master answered no object"}

    def _ask(self, callables, arg) -> dict:
        """First master that answers anything other than keep-worthy answers."""
        last: dict = {"status": "unreachable"}
        for index, call in enumerate(callables):
            answer = dict(self._call(call, arg),
                          master=self._master(index))
            if answer.get("status") not in KEEP:
                return answer
            last = answer
        return last

    def _forget_upload(self, template_hash: str) -> None:
        """Drop the upload cache and pacing of one result (settled/dropped)."""
        for key in [k for k in self._uploads if k[1] == template_hash]:
            self._uploads.pop(key, None)
        for key in [k for k in self._upload_wait if k[1] == template_hash]:
            self._upload_wait.pop(key, None)

    def _uploaded(self, record: dict, index: int) -> str:
        """The state hash for this master: upload now, or the legacy one.

        An empty string means the state is not where this master can see it;
        the caller skips that master instead of submitting a result it would
        have to reject. A failed upload is paced: the master answers 429
        inside its 6 s ticket / 10 s state windows, so the same state is not
        offered to the same master again before both pass.
        """
        path = record.get("state_path")
        upload = self._upload_for(index)
        if path and upload is not None:
            key = (self._master(index),
                   str((record.get("template") or {}).get("template_hash")
                       or ""))
            cached = self._uploads.get(key)
            if isinstance(cached, str) and len(cached) == 64:
                return cached
            if time.time() < float(self._upload_wait.get(key) or 0.0):
                return ""
            try:
                sha = upload(str(path))
            except (OSError, TimeoutError, RuntimeError) as e:
                self._upload_wait[key] = time.time() + self.UPLOAD_RETRY_SEC
                log.event(f"[Worker] the state is not uploaded: {e}",
                          event="template.state_upload_failed", level="warn")
                return ""
            if isinstance(sha, str) and len(sha) == 64:
                self._uploads[key] = sha
                self._upload_wait.pop(key, None)
                return sha
            self._upload_wait[key] = time.time() + self.UPLOAD_RETRY_SEC
            return ""
        sha = record.get("state_sha256")
        return sha if isinstance(sha, str) and len(sha) == 64 else ""

    def _submit(self, record: dict) -> dict:
        """Hand one result to the masters in order, each with its own upload.

        The state file is local and content addressed; the storage is per
        master, so the upload goes to the master that is about to answer. No
        master is trusted to already have the file, and no second CP2K run is
        needed to deliver a kept result elsewhere.
        """
        template_hash = str((record.get("template") or {}).get("template_hash")
                            or "")
        path = record.get("state_path")
        if path and not os.path.exists(str(path)):
            self.outbox.pop(template_hash)
            self._forget_upload(template_hash)
            log.event(f"[Worker] template {template_hash[:12]}...: the local "
                      f"state is gone - dropped", event="template.state_missing",
                      level="error", path=str(path))
            return {"status": "failed", "reason": "the local state is gone"}
        last: dict = {"status": "unreachable"}
        refusal: dict | None = None
        all_stale = True
        submitted = 0
        for index, submit in enumerate(self.submit):
            master = self._master(index)
            sha = self._uploaded(record, index)
            if not sha:
                last = {"status": "unreachable", "master": master,
                        "reason": "the state was not uploaded"}
                all_stale = False
                continue
            submitted += 1
            answer = self._call(submit, dict(record, state_sha256=sha))
            status = answer.get("status")
            answer = dict(answer, master=master)
            if status in SETTLED:
                self.outbox.pop(template_hash)
                self._forget_upload(template_hash)
                self._refusals.pop(template_hash, None)
                log.event(f"[Worker] template {template_hash[:12]}... is "
                          f"{status}", event="template.result_settled",
                          outcome=status, master=master)
                return answer
            if status in KEEP:
                last = answer
                all_stale = False
                continue
            code = answer.get("code")
            # The master stores the uploaded state on its own disk: a refusal
            # for another reason (stale base, closed size, quota) does not
            # remove it, and re-uploading on every retry only hits the 6 s
            # ticket and 10 s state rate windows (live 2026-12-21). Only a
            # master that says the state itself is missing gets a fresh
            # upload; a trimmed state comes back as BLOCK_STATE next time.
            if code == rc.BLOCK_STATE:
                self._uploads.pop((master, template_hash), None)
            if code not in FINAL_REJECT:
                # This master refuses (a lagging chain, a closed size, a state
                # it lost) but another one may not: keep the paid result and
                # ask the next master. Only a proved-invalid result is dropped.
                last = answer
                refusal = answer
                if code != rc.TEMPLATE_BASE:
                    all_stale = False
                continue
            # Rejected for good (stale base, duplicate structure, a bad run):
            # a retry would pay for CP2K again and could never be accepted.
            self.outbox.pop(template_hash)
            self._forget_upload(template_hash)
            self._refusals.pop(template_hash, None)
            log.event(f"[Worker] template {template_hash[:12]}... is dropped: "
                      f"{answer.get('reason')}", event="template.result_dropped",
                      level="warn", code=answer.get("code"), master=master)
            return answer
        if refusal is not None:
            if all_stale and submitted > 0:
                # Every master that answered says the template base is outside
                # its chain window (the master reorged/synced while the worker
                # was computing). Nobody can accept this paid result: drop it
                # now so the worker asks for fresh work instead of blocking
                # the outbox for BASE_RETRY_LIMIT backoff cycles (live
                # 2026-12-20 on 91.201.54.219: the worker sat 11 minutes on a
                # stale template after its master switched branches).
                self.outbox.pop(template_hash)
                self._forget_upload(template_hash)
                self._refusals.pop(template_hash, None)
                log.event(f"[Worker] template {template_hash[:12]}... is "
                          f"dropped: template base is stale on every master",
                          event="template.result_dropped", level="warn",
                          code=refusal.get("code"),
                          reason=refusal.get("reason"))
                return refusal
            tries = self._refusals.get(template_hash, 0) + 1
            if tries >= self.BASE_RETRY_LIMIT:
                self.outbox.pop(template_hash)
                self._forget_upload(template_hash)
                self._refusals.pop(template_hash, None)
                log.event(f"[Worker] template {template_hash[:12]}... is "
                          f"dropped after {tries} refused cycles: "
                          f"{refusal.get('reason')}",
                          event="template.result_dropped", level="warn",
                          code=refusal.get("code"), reason=refusal.get("reason"))
                return refusal
            self._refusals[template_hash] = tries
        self.outbox.add(record)
        log.event(f"[Worker] template {template_hash[:12]}... is kept: "
                  f"{last.get('status')}", event="template.result_kept",
                  level="warn", outcome=last.get("status"),
                  reason=last.get("reason"))
        # kept=True tells the runner this cycle made no progress: the result
        # is still in the outbox, so the loop must back off, not spin.
        return dict(last, kept=True)


def _as_list(value) -> list:
    """One callable or a sequence of masters (the order is the preference)."""
    if callable(value):
        return [value]
    return list(value or [])
