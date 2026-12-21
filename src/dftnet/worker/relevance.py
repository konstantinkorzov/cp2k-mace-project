"""Background check: is the template this worker computes still relevant?

A CP2K run can take tens of minutes. While it runs the chain moves on: the
template base (an anchor among the last TEMPLATE_WINDOW_BLOCKS blocks at issue
time) can leave the window, the size floor can rise above n, or the size quota
can be filled by another result. The master then rejects the result at
acceptance and the work is wasted.

The worker asks every known master `POST /template-status` every
RELEVANCE_EVERY_STEPS SCF steps, in a daemon thread so the CP2K output loop is
never blocked, and kills CP2K when every reachable master says the template is
stale. One `relevant` answer (or only busy/unreachable answers) keeps the run
going: a single lagging master or a dead one must not throw work away.
"""

import threading
from concurrent.futures import ThreadPoolExecutor

RELEVANCE_EVERY_STEPS = 2
RELEVANCE_STATUS_TIMEOUT_SEC = 5.0


def aggregate_answers(answers) -> dict:
    """Turn per-master answers into one decision.

    Answers use the common client vocabulary:
      {"status": "ok", "relevant": True/False, "reason", "code"} - a vote;
      busy / unreachable / auth / rejected / anything else - an abstention.
    A stale verdict needs at least one stale vote and no relevant vote.
    """
    stale = 0
    relevant = 0
    checked = 0
    reason = ""
    code = None
    for answer in answers or ():
        checked += 1
        if not isinstance(answer, dict) or answer.get("status") != "ok":
            continue
        if answer.get("relevant") is True:
            relevant += 1
        elif answer.get("relevant") is False:
            stale += 1
            if not reason:
                reason = str(answer.get("reason") or "template is stale")
                code = answer.get("code")
    if relevant:
        status = "relevant"
    elif stale:
        status = "stale"
    else:
        status = "unknown"
    return {"status": status, "stale": stale, "relevant": relevant,
            "checked": checked, "reason": reason, "reason_code": code}


def _safe_ask(ask, url: str, template: dict) -> dict:
    """One master's answer; an exception is an abstention, not a failure."""
    try:
        answer = ask(url, template)
    except Exception as e:  # noqa: BLE001 - one dead master must not stop the poll
        return {"status": "unreachable", "master": url,
                "reason": f"{type(e).__name__}: {e}"}
    if not isinstance(answer, dict):
        return {"status": "unreachable", "master": url,
                "reason": "the master answered no object"}
    return dict(answer, master=str(answer.get("master") or url))


def ask_masters(template: dict, masters, ask) -> dict:
    """Poll every known master in parallel; ask(master, template) -> answer."""
    urls = [str(m).rstrip("/") for m in (masters or []) if str(m).strip()]
    if not urls:
        result = aggregate_answers([])
        result["answers"] = []
        return result
    workers = max(1, min(8, len(urls)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        answers = list(ex.map(lambda url: _safe_ask(ask, url, template), urls))
    result = aggregate_answers(answers)
    result["answers"] = answers
    return result


class RelevanceMonitor:
    """Counts SCF steps and polls the masters in a background thread.

    `step()` is called from the CP2K progress hook (the output-reading loop);
    the network calls happen off that loop, at most one poll in flight, every
    `every_steps` SCF steps. A "stale" answer sets the shared `cancel` event
    with reason "template_stale"; cp2k_run's watcher then kills the child.
    """

    def __init__(self, template: dict, check, logger, cancel,
                 every_steps: int = RELEVANCE_EVERY_STEPS) -> None:
        self._template = template if isinstance(template, dict) else {}
        self._check = check
        self._logger = logger
        self._cancel = cancel
        self._every = max(1, int(every_steps))
        self._lock = threading.Lock()
        self._steps = 0
        self._checking = False
        self._stopped = False
        self._reported = ""
        self.checks = 0

    def step(self) -> None:
        """One SCF step seen; starts a poll every `every_steps` steps."""
        with self._lock:
            if self._stopped or self._checking:
                return
            self._steps += 1
            if self._steps < self._every:
                return
            self._steps = 0
            self._checking = True
        threading.Thread(target=self._run, daemon=True,
                         name="template-relevance").start()

    def _run(self) -> None:
        try:
            self.checks += 1
            outcome = self._check(self._template)
            if not isinstance(outcome, dict):
                outcome = {}
            status = str(outcome.get("status") or "unknown")
            if status == "relevant":
                if self._reported != status:
                    self._reported = status
                    self._logger.info(
                        f"Template {self._label()} is still relevant on "
                        f"{int(outcome.get('relevant') or 0)} master(s) - "
                        f"the run continues")
            elif status == "stale":
                with self._lock:
                    stopped = self._stopped
                if not stopped and not self._cancel.is_set():
                    reason = str(outcome.get("reason")
                                 or "the template is stale on the masters")
                    self._logger.warning(
                        f"Template {self._label()} is stale on all reachable "
                        f"masters ({int(outcome.get('stale') or 0)}/"
                        f"{int(outcome.get('checked') or 0)}): {reason} - "
                        f"cancelling the run")
                    setattr(self._cancel, "reason", "template_stale")
                    setattr(self._cancel, "relevance", outcome)
                    self._cancel.set()
        except Exception as e:  # noqa: BLE001 - a poll must not die silently
            self._logger.warning(
                f"Template relevance check failed: {type(e).__name__}: {e}")
        finally:
            with self._lock:
                self._checking = False

    def _label(self) -> str:
        return str(self._template.get("template_hash") or "")[:12] + "..."

    def stop(self) -> None:
        """The run is over: an in-flight poll must not cancel anything."""
        with self._lock:
            self._stopped = True
