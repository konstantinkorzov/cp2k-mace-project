"""Wire shapes for the template client: plain callables over an HTTP post.

The client takes `fetch(worker_address)` and `submit(record)`; this module is
how the live worker binds them to the master API. The transport itself is
injected as `post(path, body) -> dict`, so the encrypted client, a test double
and a different transport all look the same here.

A transport failure is an ANSWER, not an exception: the client treats
`unreachable` as "keep the result and try another master".
"""

RESULT_FIELDS = ("template", "geometry", "species", "state_sha256",
                 "energy_ev", "forces_ev_ang", "e_isolated_atom")


def _ask(post, path: str, body: dict) -> dict:
    """One POST; a transport error becomes {"status": "unreachable"}."""
    try:
        answer = post(path, body)
    except (OSError, TimeoutError, RuntimeError) as e:
        return {"status": "unreachable", "reason": f"{type(e).__name__}: {e}"}
    return answer if isinstance(answer, dict) else {
        "status": "rejected", "reason": "the master answered no JSON object"}


def fetch_template(post, worker_address: str) -> dict:
    """Ask a master for one template for this payout address."""
    return _ask(post, "/get-template", {"worker_address": str(worker_address)})


def submit_result(post, record: dict) -> dict:
    """Submit one finished result (only the fields the protocol knows)."""
    body = {key: record.get(key) for key in RESULT_FIELDS}
    return _ask(post, "/submit-template-result", body)


def upload_state(post, worker_id: str, state_path: str) -> str:
    """Upload a state file and return its sha256 ("" when it did not land).

    The route streams the file; a real transport streams it too, so `post`
    here receives the path as the body. A refusal is an empty string: the
    client then reports a failed run instead of submitting a result whose
    state no master can find.
    """
    answer = _ask(post, "/submit-state", {"worker_id": str(worker_id),
                                          "path": str(state_path)})
    sha = answer.get("sha256") if answer.get("status") == "ok" else None
    return sha if isinstance(sha, str) and len(sha) == 64 else ""
