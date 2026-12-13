"""Run the v30.1 template client against masters over an injected transport.

The pieces are already separate: TemplateClient knows the protocol and the
outbox, template_http knows the wire shapes, `post(path, body)` is the
transport and `compute(template, species, points)` is the CP2K run. This module
is the loop that joins them: one client per worker, one entry per master, and
a backoff that slows down while every master says busy/unreachable.

Nothing here opens a socket or starts CP2K by itself; the entry point passes
those two callables.
"""

import functools
import time

from . import template_http as wire
from .template_client import Outbox, TemplateClient

BACKOFF_MIN_SEC = 5.0
BACKOFF_MAX_SEC = 300.0
BUSY_OR_UNREACHABLE = ("unreachable", "busy")


class TemplateRunner:
    """Bound template client: transport + masters + backoff."""

    def __init__(self, *, worker_address: str, worker_id: str, posts,
                 compute, outbox: Outbox | None = None,
                 upload_state=None) -> None:
        """posts: one callable or a list; upload_state: the streamed upload."""
        self.worker_id = str(worker_id)
        self.posts = list(posts) if not callable(posts) else [posts]
        if not self.posts:
            raise ValueError("at least one master transport is required")
        self.cfg: dict = {}
        fetches = [self._fetcher(post) for post in self.posts]
        submits = [functools.partial(wire.submit_result, post)
                   for post in self.posts]
        primary = self.posts[0]
        upload = upload_state or (lambda path: wire.upload_state(
            primary, self.worker_id, path))
        self.client = TemplateClient(
            worker_address=worker_address, fetch=fetches, compute=compute,
            upload_state=upload, submit=submits, outbox=outbox)

    def _fetcher(self, post):
        """fetch(worker_address) that remembers the physics of the offer."""
        def fetch(worker_address):
            answer = wire.fetch_template(post, worker_address)
            cfg = answer.get("cfg") if isinstance(answer, dict) else None
            if isinstance(cfg, dict):
                self.cfg = dict(cfg)
            return answer
        return fetch

    def cycle(self) -> dict:
        """One step of the client (deliver kept work, else one new result)."""
        return self.client.run_once()

    def run(self, *, cycles: int | None = None, sleep=time.sleep) -> list:
        """Run `cycles` steps (None - for ever), backing off while nobody takes.

        The backoff is reset by any answer that is not busy/unreachable, so a
        master that is merely syncing costs a few seconds, not the maximum.
        """
        answers: list = []
        delay = BACKOFF_MIN_SEC
        while cycles is None or len(answers) < cycles:
            answer = self.cycle()
            answers.append(answer)
            if answer.get("status") in BUSY_OR_UNREACHABLE:
                sleep(delay)
                delay = min(BACKOFF_MAX_SEC, delay * 2)
            else:
                delay = BACKOFF_MIN_SEC
        return answers
