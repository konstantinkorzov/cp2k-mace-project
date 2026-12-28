"""Run the v30.1 template client against masters over an injected transport.

The pieces are already separate: TemplateClient knows the protocol and the
outbox, template_http knows the wire shapes, `post(path, body)` is the
transport and `compute(template, species, points)` is the CP2K run. This module
is the loop that joins them: one client per worker, one entry per master with
its own state upload, and a backoff that slows down while every master says
busy/unreachable.

`ensure` is called before every cycle: the entry point (re)registers with a
master that has no session - a fresh worker, or a session the heartbeat dropped
because the master restarted. An `auth` answer also calls `on_auth(master)`, so
the next cycle registers again instead of retrying a session nobody accepts.
Neither hook is trusted with money or physics: they only maintain the address
book and the sessions of this worker.

Nothing here opens a socket or starts CP2K by itself; the entry point passes
those callables.
"""

import functools
import time

from ..core import log
from . import masters as worker_masters
from . import template_http as wire
from .template_client import Outbox, TemplateClient

BACKOFF_MIN_SEC = 5.0
BACKOFF_MAX_SEC = 300.0
PENDING_POLL_SEC = 5.0        # how often to poll a light-accepted result
BUSY_OR_UNREACHABLE = ("unreachable", "busy")


class TemplateRunner:
    """Bound template client: transport, masters, uploads and backoff."""

    def __init__(self, *, worker_address: str, worker_id: str, posts,
                 compute, upload_state=None, outbox: Outbox | None = None,
                 masters=None, ensure=None, on_auth=None, refresh=None,
                 profile_check=None, pending=None, relevance=None,
                 element_filter: str | None = None) -> None:
        """posts: one callable or a list; uploads: one per master or derived.

        upload_state is required: one callable or a list aligned with posts
        (each master stores states itself). The live entry point passes the
        streamed uploaders; the legacy JSON shape of /submit-state is not a
        real upload, so the runner refuses a missing uploader instead of
        failing silently. ensure() runs before every cycle and
        on_auth(master) after an auth answer; both are optional.
        """
        self.worker_id = str(worker_id)
        self.posts = list(posts) if not callable(posts) else [posts]
        if not self.posts:
            raise ValueError("at least one master transport is required")
        self.ensure = ensure
        self.on_auth = on_auth
        self.refresh = refresh
        self._last_refresh = 0.0
        # Optional operator element filter: passed to the client and sent as
        # `only_element` in every /get-template request (None - any element).
        self.element_filter = str(element_filter or "").strip()
        self.cfg: dict = {}
        fetches = [self._fetcher(post) for post in self.posts]
        submits = self._submits()
        uploads = upload_state
        if uploads is None:
            raise ValueError(
                "upload_state is required: the live entry point passes the "
                "streamed uploaders (the legacy JSON path of /submit-state "
                "is not a real upload)")
        if callable(uploads):
            uploads = [uploads]
        self.client = TemplateClient(
            worker_address=worker_address, fetch=fetches, compute=compute,
            upload_state=list(uploads), submit=submits, outbox=outbox,
            masters=masters, profile_check=profile_check, pending=pending,
            check_relevance=relevance, set_cfg=self._set_cfg,
            element_filter=self.element_filter,
            result_status=self._result_status)

    def _result_status(self, template_hash: str) -> dict:
        """Ask the masters for the state of a light-accepted result."""
        best: dict = {"status": "unknown"}
        for post in self.posts:
            try:
                ans = wire.result_status(post, template_hash)
            except Exception as e:  # noqa: BLE001 - try the next master
                log.event(f"[Worker] result status probe failed: "
                          f"{type(e).__name__}: {e}",
                          event="template.result_status_probe_failed",
                          level="debug")
                continue
            if not isinstance(ans, dict):
                continue
            st = str(ans.get("status") or "")
            if st in ("written", "confirmed", "dropped", "rejected") \
                    or ans.get("final") is True:
                return ans
            if st in ("queued", "verifying", "pending") \
                    and best.get("status") == "unknown":
                best = ans
        return best

    def _set_cfg(self, cfg: dict) -> None:
        """Adopt the physics saved with a resumed job (the offer's cfg)."""
        self.cfg = dict(cfg)

    @property
    def task_master(self) -> str:
        """The master URL that offered the task this worker computes now."""
        return str(getattr(self.client, "last_master", "") or "")

    def _submits(self):
        """submit callables carrying this worker's live masters as gossip."""
        return [functools.partial(
            wire.submit_result, post,
            masters=lambda: worker_masters.alive_masters(self.client.masters))
                for post in self.posts]

    def _fetcher(self, post):
        """fetch(worker_address) that remembers the physics of the offer."""
        def fetch(worker_address):
            answer = wire.fetch_template(
                post, worker_address,
                only_element=self.element_filter or None)
            cfg = answer.get("cfg") if isinstance(answer, dict) else None
            if isinstance(cfg, dict):
                self.cfg = dict(cfg)
            return answer
        return fetch

    def reconfigure(self, *, masters, posts, upload_state) -> None:
        """Adopt discovered/reordered masters without losing the outbox.

        An empty list is allowed: every known master is quarantined right now,
        so no transport is tried until the next refresh finds one alive again
        (the client then answers "unreachable" and the loop backs off).
        """
        self.posts = list(posts) if not callable(posts) else [posts]
        uploads = upload_state
        if callable(uploads):
            uploads = [uploads]
        fetches = [self._fetcher(post) for post in self.posts]
        self.client.set_targets(fetch=fetches, submit=self._submits(),
                                upload_state=list(uploads), masters=masters)

    def cycle(self) -> dict:
        """One step: refresh masters, (re)register, deliver kept work, else compute."""
        if self.refresh is not None:
            now = time.time()
            if now - self._last_refresh >= worker_masters.PEER_REFRESH_SEC:
                self._last_refresh = now
                self.refresh()
        if self.ensure is not None:
            self.ensure()
        answer = self.client.run_once()
        if answer.get("status") == "auth" and self.on_auth is not None:
            self.on_auth(str(answer.get("master") or ""))
        return answer

    def _retry_hint(self, answer: dict) -> float:
        """The master's Retry-After hint in seconds (0 when it gave none)."""
        raw = answer.get("retry_after")
        if raw is None:
            return 0.0
        try:
            return max(0.0, min(float(raw), BACKOFF_MAX_SEC))
        except (TypeError, ValueError):
            return 0.0

    def run(self, *, cycles: int | None = None, sleep=time.sleep) -> list:
        """Run `cycles` steps (None - for ever), backing off while nobody takes.

        Waiting is what the masters' answers ask for: a settled result
        (queued/duplicate) continues at once; busy/unreachable/error and a
        KEPT result (the outbox still holds it - even after a non-final
        refusal) back off exponentially, never below the master's own
        Retry-After hint. An auth answer is answered by a re-registration,
        not by a long wait. A refused offer or a dropped result is one
        minimum pause, so a rejecting master is not polled in a tight loop.
        """
        answers: list = []
        delay = BACKOFF_MIN_SEC
        while cycles is None or len(answers) < cycles:
            try:
                answer = self.cycle()
            except Exception as e:  # noqa: BLE001 - one bad offer is not fatal
                log.event(f"[Worker] cycle failed: {type(e).__name__}: {e}",
                          event="worker.cycle_failed", level="error")
                answer = {"status": "error",
                          "reason": f"{type(e).__name__}: {e}"}
            answers.append(answer)
            status = answer.get("status")
            if status == "queued" and answer.get("kept"):
                # Light-accepted: wait for the lazy verdict without spinning.
                sleep(max(PENDING_POLL_SEC, self._retry_hint(answer)))
                delay = BACKOFF_MIN_SEC
                continue
            if status in ("queued", "duplicate", "auth"):
                delay = BACKOFF_MIN_SEC
                continue
            hint = self._retry_hint(answer)
            if (status in BUSY_OR_UNREACHABLE or status == "error"
                    or answer.get("kept")):
                sleep(max(delay, hint))
                delay = min(BACKOFF_MAX_SEC, delay * 2)
            else:
                sleep(max(BACKOFF_MIN_SEC, hint))
                delay = BACKOFF_MIN_SEC
        return answers
