#!/usr/bin/env python3
"""The worker's TOFU re-pin path (worker_trust.json).

A worker has no listening port; it manages its trust book directly:

  * TrustStore reloads the file when it changes on disk, so a re-pin by the
    CLI or the panel reaches a running worker without a restart;
  * SecureClient drops its cached hello when the master rejects an envelope
    (a stale key after the master was rebuilt) and re-reads the pin;
  * a changed key is still refused until the operator confirms it;
  * worker-cli.py trust list / rekey plans, shows old -> new and applies on
    --confirm against a live /secure/hello.

No CP2K. Run: python3 test/test_worker_rekey.py
"""

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.transport import secure  # noqa: E402
from dftnet.transport.client import SecureClient, SecureError  # noqa: E402

TOTAL = 0
FAILED = 0


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


OLD_SEED = b"o" * 32
NEW_SEED = b"n" * 32
OLD_PUB = secure.transport_public(OLD_SEED).hex()
NEW_PUB = secure.transport_public(NEW_SEED).hex()
URL = "http://master.test:8000"
CLI = os.path.join(ROOT, "src", "worker", "worker-cli.py")


class Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.content = self._body
        self.text = self._body.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.content.decode("utf-8"))

    def raise_for_status(self):
        return None


class Transport:
    """A fake HTTP transport: hello answers, sealed posts are rejected (413)."""

    def __init__(self, payload=None):
        self.payload = payload
        self.posts = 0

    def get(self, url, **_kw):
        if url.endswith("/secure/hello") and self.payload is not None:
            return Resp(200, self.payload)
        return Resp(404, {"detail": "not found"})

    def post(self, url, **_kw):
        self.posts += 1
        # What the middleware answers when the envelope cannot be opened with
        # the sender's stale key: a plain (not sealed) rejection.
        return Resp(413, {"detail": "envelope: does not open"})


def run_cli(args, results_dir):
    env = dict(os.environ)
    env["WORKER_RESULTS_DIR"] = results_dir
    proc = subprocess.run(
        [sys.executable, CLI] + list(args), cwd=ROOT, env=env,
        capture_output=True, text=True, timeout=40)
    try:
        data = json.loads(proc.stdout.strip() or "{}")
    except ValueError:
        data = {"_raw": proc.stdout, "_err": proc.stderr}
    return proc.returncode, data


def main():
    tmp = tempfile.mkdtemp(prefix="worker_rekey_")

    print("--- 1. TrustStore reloads external edits ---")
    path = os.path.join(tmp, "worker_trust.json")
    store = secure.TrustStore(path)
    check("a missing book is empty", store.entries() == {})
    writer = secure.TrustStore(path)
    writer.pin(URL, OLD_PUB)
    check("a running store sees an external pin", store.get(URL) == OLD_PUB)
    check("entries returns the pins",
          store.entries() == {URL: OLD_PUB}, store.entries())
    writer.rekey(URL, NEW_PUB)
    check("a running store sees an external re-pin",
          store.get(URL) == NEW_PUB, store.get(URL))
    check("the re-pin is on disk",
          secure.TrustStore(path).get(URL) == NEW_PUB)
    store.rekey("http://b:8000", OLD_PUB)
    check("rekey adds a new host and persists",
          secure.TrustStore(path).get("http://b:8000") == OLD_PUB)
    check("forget removes one pin only",
          store.forget(URL) is True
          and store.get(URL) is None
          and store.get("http://b:8000") == OLD_PUB)

    print("--- 2. a stale cached hello is dropped on a rejected envelope ---")
    path2 = os.path.join(tmp, "worker_trust2.json")
    secure.TrustStore(path2).pin(URL, OLD_PUB)
    client = SecureClient(b"w" * 32, path2)
    client._peers[URL] = OLD_PUB
    transport = Transport(secure.hello_payload(NEW_SEED))
    client._http = transport
    r = client.get(URL + "/get-template")
    check("the rejected envelope comes back as 413", r.status_code == 413)
    check("the stale cached key was dropped", URL not in client._peers)
    check("the request really went out", transport.posts == 1)

    try:
        client.peer_key(URL)
        refused = None
    except SecureError as e:
        refused = str(e)
    check("without a re-pin the changed key is refused",
          refused is not None and "changed" in refused, refused)
    check("the refusal names the repair command",
          refused is not None and "trust rekey" in refused, refused)

    secure.TrustStore(path2).rekey(URL, NEW_PUB)
    got = client.peer_key(URL)
    check("the running client picks up the re-pinned key",
          got == bytes.fromhex(NEW_PUB), got.hex())
    check("the hello cache now holds the new key",
          client._peers.get(URL) == NEW_PUB)

    print("--- 3. worker-cli.py trust list ---")
    results = os.path.join(tmp, "cli_results")
    os.makedirs(results, exist_ok=True)
    cli_path = os.path.join(results, "worker_trust.json")
    secure.TrustStore(cli_path).pin(URL, OLD_PUB)
    rc, data = run_cli(["trust", "list"], results)
    check("list exits 0", rc == 0, data)
    check("list reports ok", data.get("ok") is True, data)
    pins = data.get("pins") or []
    check("list has the pinned master",
          pins == [{"url": URL, "key": OLD_PUB}], pins)

    print("--- 4. worker-cli.py trust rekey against a live hello ---")
    payload = secure.hello_payload(NEW_SEED)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0].rstrip("/") == "/secure/hello":
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, *_args):
            return None

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    live = f"http://127.0.0.1:{server.server_address[1]}"
    secure.TrustStore(cli_path).rekey(URL, OLD_PUB)
    live_store = secure.TrustStore(cli_path)
    live_store.rekey(live, OLD_PUB)
    try:
        rc, plan = run_cli(["trust", "rekey", "--url", live], results)
        check("plan exits 0", rc == 0, plan)
        check("plan sees the key change",
              plan.get("changed") is True and plan.get("needs_confirm") is True,
              plan)
        check("plan shows old and new",
              plan.get("old") == OLD_PUB and plan.get("new") == NEW_PUB, plan)
        check("plan writes nothing",
              secure.TrustStore(cli_path).get(live) == OLD_PUB)
        rc, done = run_cli(["trust", "rekey", "--url", live, "--confirm"],
                           results)
        check("confirm exits 0", rc == 0, done)
        check("confirm re-pins", done.get("rekeyed") is True, done)
        check("the trust book has the new key",
              secure.TrustStore(cli_path).get(live) == NEW_PUB)
        check("a running store reloads the new key without restart",
              live_store.get(live) == NEW_PUB)
        rc, again = run_cli(["trust", "rekey", "--url", live], results)
        check("again reports unchanged",
              rc == 0 and again.get("ok") is True
              and again.get("reason") == "unchanged", again)
        secure.TrustStore(cli_path).forget(live)
        rc, missing = run_cli(["trust", "rekey", "--url", live], results)
        check("an unpinned address is refused",
              rc != 0 and missing.get("reason") == "unpinned", missing)
    finally:
        server.shutdown()
        server.server_close()

    print()
    print(f"TOTAL: {TOTAL - FAILED}/{TOTAL} checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
