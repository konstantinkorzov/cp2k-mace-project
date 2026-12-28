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
from .job_store import PendingJob
from .observables import props_from_result


def _enrich_result(record: dict) -> dict:
    """Fill missing DFT fields from the worker's cached CP2K result.

    A result kept in the outbox by an older worker carries only the energy and
    the state path. The full CP2K result (forces, gap, observables) is next to
    the state file as `<project>.json`; the local master needs it to trust the
    result without a second CP2K run.
    """
    if not isinstance(record, dict):
        return record
    if (isinstance(record.get("forces_ev_ang"), list)
            and isinstance(record.get("props"), dict) and record.get("props")):
        return record
    path = str(record.get("state_path") or "")
    if not path.endswith("-RESTART.wfn"):
        return record
    cache = path[:-len("-RESTART.wfn")] + ".json"
    try:
        with open(cache, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return record
    if not isinstance(data, dict) or data.get("error"):
        return record
    out = dict(record)
    if not isinstance(out.get("forces_ev_ang"), list) \
            and isinstance(data.get("forces_ev_ang"), list):
        out["forces_ev_ang"] = data["forces_ev_ang"]
    for key in ("energy_hartree", "gap", "mag", "scf_steps"):
        if out.get(key) is None and data.get(key) is not None:
            out[key] = data[key]
    props = out.get("props")
    if not isinstance(props, dict) or not props:
        out["props"] = props_from_result(data)
    if out.get("scf") is None:
        out["scf"] = {"converged": True,
                      "steps": out.get("scf_steps")}
    return out


# `queued` WITH pending_verify=True is not final: the master light-accepted
# the result and still owes the lazy CP2K verdict. Keep the outbox and poll
# /template-result-status until written / finally dropped / rejected.
SETTLED = ("duplicate", "written", "confirmed")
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
                 profile_check=None, pending: PendingJob | None = None,
                 check_relevance=None, set_cfg=None,
                 element_filter: str | None = None,
                 result_status=None) -> None:
        """Wire the client: who gets paid and how to reach the masters."""
        self.worker_address = str(worker_address)
        # Operator filter: take only templates of this element into work
        # ("" - any element). Sent as `only_element` in /get-template, so a
        # new master never offers another system; an old master may offer
        # it, and the local check below refuses before CP2K.
        self.element_filter = str(element_filter or "").strip()
        self.profile_check = profile_check
        # The job being computed right now (None: no restart persistence).
        self.pending = pending
        # Asked before a saved job is resumed: the chain may have moved while
        # the worker was down and nobody would accept the paid result.
        self.check_relevance = check_relevance
        # Optional: template_hash -> final/pending state from the master.
        self.result_status = result_status
        self._awaiting: dict[str, str] = {}
        # Restore the physics that came with a saved offer (the runner's cfg).
        self.set_cfg = set_cfg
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
        """One cycle: deliver kept work, resume a saved job, or fetch new."""
        if len(self.outbox):
            # A stop between the outbox write and the job clear leaves both:
            # the saved job of a template whose result is already kept is
            # obsolete, otherwise the worker would compute it again later.
            if self.pending is not None:
                saved = self.pending.get()
                saved_hash = str(((saved or {}).get("template") or {})
                                 .get("template_hash") or "")
                kept = {str((item.get("template") or {}).get("template_hash")
                            or "") for item in self.outbox.items()}
                if saved_hash and saved_hash in kept:
                    self.pending.clear()
            return self.deliver()
        if self.pending is not None:
            saved = self.pending.get()
            if isinstance(saved, dict) and isinstance(saved.get("template"), dict):
                return self._resume(saved)
        return self._fetch_new()

    def _offer_problems(self, template: dict) -> dict | None:
        """Cheap checks of an offer before paying for CP2K (None - usable)."""
        # The worker checks the offer before paying for CP2K: a shape or hash
        # problem means the result could never be accepted.
        problems = job.template_shape_problems(template)
        if problems:
            return {"status": "bad_template", "problems": problems}
        if not self._element_matches(template):
            reason = (f"element filter is {self.element_filter}; "
                      f"the offer is {template.get('system')}")
            log.event(f"[Worker] template "
                      f"{str(template.get('template_hash'))[:12]}... "
                      f"filtered out: {reason}",
                      event="template.filtered", level="info")
            return {"status": "filtered", "reason": reason}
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
        return None

    def _element_matches(self, template: dict) -> bool:
        """Does the offer's system pass the operator's element filter?"""
        if not self.element_filter:
            return True
        system = str(template.get("system") or "").strip()
        return system.lower() == self.element_filter.lower()

    def _answer_acceptable(self, answer: dict) -> bool:
        """Scan for fetch: an ok offer must pass the element filter.

        An old master ignores `only_element` and may answer with another
        element; the client then asks the next master instead of stopping
        on an offer it will not compute.
        """
        if answer.get("status") != "ok":
            return True
        template = answer.get("template")
        if not isinstance(template, dict):
            return True
        return self._element_matches(template)

    def _draw(self, template: dict):
        """(species, points, None) of the offer or (None, None, answer)."""
        try:
            species, points = geometry.expected_template_geometry(template)
        except Exception as e:  # noqa: BLE001 - a foreign offer is a verdict
            log.event(f"[Worker] template "
                      f"{str(template.get('template_hash'))[:12]}... "
                      f"cannot be drawn: {type(e).__name__}: {e}",
                      event="template.draw_failed", level="warn")
            return None, None, {"status": "bad_template",
                                "problems": [
                                    f"the structure cannot be drawn: {e}"]}
        return species, points, None

    def _fetch_new(self) -> dict:
        """Ask the masters for a new template, save it as the job, compute."""
        answer = self._ask(self.fetch, self.worker_address,
                           accept=self._answer_acceptable)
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
        bad = self._offer_problems(template)
        if bad is not None:
            return bad
        species, points, bad = self._draw(template)
        if bad is not None:
            return bad
        if self.pending is not None:
            # Before CP2K, not after: a stop during the run must leave the
            # offer and its physics for the next process to resume.
            self.pending.save(template=template, cfg=answer.get("cfg"),
                              master=self.last_master,
                              worker_address=self.worker_address)
        return self._compute_and_submit(template, species, points)

    def _resume(self, saved: dict) -> dict:
        """Continue the unfinished job saved by a previous process.

        The chain may have moved while the worker was down: the masters are
        asked first (the same /template-status poll), and a job nobody calls
        relevant is dropped without spending CP2K. No reachable answer keeps
        the job and backs off: an offline worker must not compute on a guess.
        """
        template = saved["template"]
        self.last_master = str(saved.get("master") or "")
        bad = self._offer_problems(template)
        if bad is not None:
            self._clear_pending()
            return bad
        if self.check_relevance is not None:
            try:
                verdict = self.check_relevance(template) or {}
            except Exception as e:  # noqa: BLE001 - a poll failure is no verdict
                verdict = {}
                log.event(f"[Worker] the saved job relevance check failed: "
                          f"{type(e).__name__}: {e}",
                          event="template.job_relevance_failed", level="warn")
            status = str(verdict.get("status") or "unknown")
            if status == "stale":
                reason = str(verdict.get("reason") or "the template is stale")
                self._clear_pending()
                log.event(f"[Worker] template "
                          f"{str(template.get('template_hash'))[:12]}...: "
                          f"the saved job is stale - dropped: {reason[:200]}",
                          event="template.job_stale", level="info",
                          code=verdict.get("reason_code"))
                return self._fetch_new()
            if status != "relevant":
                log.event(f"[Worker] template "
                          f"{str(template.get('template_hash'))[:12]}...: "
                          f"the saved job is not confirmed relevant by any "
                          f"master - waiting", event="template.job_wait",
                          level="info")
                return {"status": "unreachable", "pending": True,
                        "reason": "no master confirmed the saved template "
                                  "is still relevant"}
        saved_cfg = saved.get("cfg")
        if not isinstance(saved_cfg, dict) or not saved_cfg:
            self._clear_pending()
            log.event("[Worker] the saved job carries no physics - dropped",
                      event="template.job_no_cfg", level="warn")
            return self._fetch_new()
        if callable(self.set_cfg):
            self.set_cfg(dict(saved_cfg))
        species, points, bad = self._draw(template)
        if bad is not None:
            self._clear_pending()
            return bad
        log.event(f"[Worker] template "
                  f"{str(template.get('template_hash'))[:12]}...: resuming "
                  f"the saved job", event="template.job_resumed", level="info")
        return self._compute_and_submit(template, species, points)

    def _clear_pending(self) -> None:
        """Forget the saved job (finished, stale or refused)."""
        if self.pending is not None:
            self.pending.clear()

    def _compute_and_submit(self, template: dict, species, points) -> dict:
        """Run CP2K, keep the result in the outbox, then submit it."""
        made = self.compute(template, species, points.tolist()) or {}
        state_path = made.get("state_path")
        if not state_path:
            self._clear_pending()
            return {"status": "failed",
                    "reason": str(made.get("error")
                                  or "the run produced no state")}
        # The state hash is minted by the upload of the master that answers:
        # the record keeps the local file, so the next cycle re-uploads it
        # instead of paying for CP2K again. It is persisted BEFORE the network
        # calls: a stop between CP2K and submission must not lose a paid run.
        record = {"template": template, "geometry": points.tolist(),
                  "species": species, "state_path": str(state_path),
                  "energy_ev": made.get("energy_ev"),
                  "energy_hartree": made.get("energy_hartree"),
                  "forces_ev_ang": made.get("forces_ev_ang"),
                  "gap": made.get("gap"),
                  "mag": made.get("mag"),
                  "props": made.get("props") or {},
                  "scf": made.get("scf"),
                  "scf_steps": made.get("scf_steps"),
                  "e_isolated_atom": made.get("e_isolated_atom")}
        self.outbox.add(record)
        self._clear_pending()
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

    def _ask(self, callables, arg, accept=None) -> dict:
        """First master that answers anything other than keep-worthy answers.

        With `accept`, a non-keep answer that fails the predicate (an offer
        for another element while the worker filters) does not end the scan:
        the next master is asked, and the skipped answer is returned when
        every master was skipped.
        """
        last: dict = {"status": "unreachable"}
        for index, call in enumerate(callables):
            answer = dict(self._call(call, arg),
                          master=self._master(index))
            if answer.get("status") not in KEEP:
                if accept is None or accept(answer):
                    return answer
                last = answer
                continue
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

    def _result_status_of(self, template_hash: str) -> dict:
        if self.result_status is None:
            return {"status": "unknown"}
        try:
            out = self.result_status(str(template_hash))
        except Exception as e:  # noqa: BLE001 - a status probe is best effort
            return {"status": "unreachable",
                    "reason": f"{type(e).__name__}: {e}"}
        return out if isinstance(out, dict) else {"status": "unknown"}

    def _settle_result(self, template_hash: str) -> None:
        self.outbox.pop(template_hash)
        self._forget_upload(template_hash)
        self._awaiting.pop(template_hash, None)
        self._refusals.pop(template_hash, None)

    def _submit(self, record: dict) -> dict:
        """Hand one result to the masters in order, each with its own upload.

        The state file is local and content addressed; the storage is per
        master, so the upload goes to the master that is about to answer. No
        master is trusted to already have the file, and no second CP2K run is
        needed to deliver a kept result elsewhere.
        """
        template_hash = str((record.get("template") or {}).get("template_hash")
                            or "")
        record = _enrich_result(record)
        # A light-accepted result waits for the lazy CP2K verdict/block: poll
        # the master status by template_hash instead of dropping the paid work.
        if template_hash in self._awaiting:
            st = self._result_status_of(template_hash)
            status = str(st.get("status") or "unknown")
            master = self._awaiting.get(template_hash, "")
            if status in ("written", "confirmed"):
                self._settle_result(template_hash)
                log.event(f"[Worker] template {template_hash[:12]}... is "
                          f"{status}", event="template.result_settled",
                          outcome=status, master=master)
                return dict(st, status=status, template_hash=template_hash,
                            master=master)
            if status in ("dropped", "rejected") or st.get("final") is True:
                self._settle_result(template_hash)
                log.event(f"[Worker] template {template_hash[:12]}... is "
                          f"dropped: {st.get('reason') or status}",
                          event="template.result_dropped", level="warn",
                          code=st.get("code"), master=master)
                return dict(st, status=status or "dropped",
                            template_hash=template_hash, master=master)
            if status in ("queued", "verifying", "pending"):
                return dict(st, status="queued", pending_verify=True,
                            template_hash=template_hash, master=master,
                            kept=True)
            if status in ("auth", "busy", "unreachable"):
                return dict(st, status=status, template_hash=template_hash,
                            master=master, kept=True)
            # Unknown / unsupported status: fall back to a normal submit.
            self._awaiting.pop(template_hash, None)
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
            if status == "queued" and answer.get("pending_verify") is True:
                # Light acceptance: the master queued the result and will run
                # CP2K/assemble later. Keep the outbox and poll the status.
                self._awaiting[template_hash] = master
                log.event(f"[Worker] template {template_hash[:12]}... is "
                          f"queued for verification on {master}",
                          event="template.result_pending", level="info",
                          template_hash=template_hash, master=master)
                return dict(answer, kept=True)
            if status in SETTLED or status == "queued":
                self._settle_result(template_hash)
                log.event(f"[Worker] template {template_hash[:12]}... is "
                          f"{status}", event="template.result_settled",
                          outcome=status, master=master)
                return answer
            if answer.get("final") is True:
                self._settle_result(template_hash)
                log.event(f"[Worker] template {template_hash[:12]}... is "
                          f"{status or 'final'}: "
                          f"{answer.get('reason') or ''}",
                          event="template.result_dropped", level="warn",
                          code=answer.get("code"), master=master)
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
