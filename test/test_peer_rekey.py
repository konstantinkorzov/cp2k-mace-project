#!/usr/bin/env python3
"""Re-pinning a rebuilt peer's node key (TOFU rotation by the operator).

A changed node key is refused on purpose. When the operator knows the peer was
rebuilt, the admin API can forget the old pin and keep the new key:

  * TrustStore.forget() drops one record and persists the rest;
  * peer_trust.inspect()/rekey() compare the pin with a verified /secure/hello
    and change nothing until confirm is true;
  * POST /admin/peers answers 409 with the old/new fingerprints instead of a
    flat 400 when the pin is the only reason the address was refused;
  * POST /admin/trust/rekey re-pins only a verified master with an old pin.

No network, no CP2K. Run: python3 test/test_peer_rekey.py
"""

import os
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from fastapi import HTTPException  # noqa: E402

from dftnet.master import peer_http, peer_trust  # noqa: E402
from dftnet.master.http import admin_routes  # noqa: E402
from dftnet.master.http.app import PeerAdd, PeerRekey  # noqa: E402
from dftnet.master.peers import normalize  # noqa: E402
from dftnet.transport import secure  # noqa: E402
from dftnet.transport.client import SecureClient  # noqa: E402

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


class Resp:
    def __init__(self, body, status=200):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


def raises_http(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except HTTPException as e:
        return e
    return None


OLD_SEED = b"o" * 32
NEW_SEED = b"n" * 32
OLD_PUB = secure.transport_public(OLD_SEED).hex()
NEW_PUB = secure.transport_public(NEW_SEED).hex()
URL = "http://peer.test:8000"


def hello_new(_url, **_kw):
    return secure.hello_payload(NEW_SEED)


def main():
    tmp = tempfile.mkdtemp(prefix="peer_rekey_")

    print("--- 1. TrustStore.forget ---")
    trust_path = os.path.join(tmp, "trust1.json")
    store = secure.TrustStore(trust_path)
    check("forget of an unknown host is False",
          store.forget("http://a:8000") is False)
    store.pin("http://a:8000", OLD_PUB)
    store.pin("http://b:8000", NEW_PUB)
    check("forget of a pinned host is True",
          store.forget("http://a:8000") is True)
    check("the other pin is kept", store.get("http://b:8000") == NEW_PUB)
    check("the forgotten pin is gone on disk",
          secure.TrustStore(trust_path).get("http://a:8000") is None)
    check("the other pin is still on disk",
          secure.TrustStore(trust_path).get("http://b:8000") == NEW_PUB)

    print("--- 2. inspect plans the old -> new pair ---")
    path2 = os.path.join(tmp, "trust2.json")
    client = SecureClient(b"c" * 32, path2)
    client.trust.pin(URL, OLD_PUB)
    client.trust.pin("http://other:8000", NEW_PUB)
    info = peer_trust.inspect(URL, trust=client.trust, hello=hello_new)
    check("the hello is verified", info["verified"] is True, info)
    check("the key change is seen", info["changed"] is True, info)
    check("old is the pinned key", info["old"] == OLD_PUB, info)
    check("new is the hello key", info["new"] == NEW_PUB, info)
    check("inspect writes nothing", client.trust.get(URL) == OLD_PUB)

    print("--- 3. rekey without confirm changes nothing ---")
    plan = peer_trust.rekey(URL, trust=client.trust, hello=hello_new)
    check("needs confirm", plan["needs_confirm"] is True, plan)
    check("not rekeyed", plan["rekeyed"] is False and plan["ok"] is False, plan)
    check("reason is confirm_required", plan["reason"] == "confirm_required", plan)
    check("the pin is still the old key", client.trust.get(URL) == OLD_PUB)

    print("--- 4. rekey with confirm replaces the pin and the cache ---")
    client._peers[URL] = OLD_PUB
    done = peer_trust.rekey(URL, trust=client.trust, confirm=True,
                            on_rekey=client.clear_peer_cache,
                            hello=hello_new)
    check("rekeyed", done["rekeyed"] is True and done["ok"] is True, done)
    check("reason is rekeyed", done["reason"] == "rekeyed", done)
    check("the trust store has the new key", client.trust.get(URL) == NEW_PUB)
    check("the new key is on disk",
          secure.TrustStore(path2).get(URL) == NEW_PUB)
    check("the in-memory hello cache is cleared", URL not in client._peers)
    check("another peer's pin is untouched",
          client.trust.get("http://other:8000") == NEW_PUB)

    print("--- 5. a matching key is not a change ---")
    same = peer_trust.rekey(URL, trust=client.trust, confirm=True,
                            hello=hello_new)
    check("unchanged is ok", same["ok"] is True, same)
    check("unchanged is not rekeyed", same["rekeyed"] is False, same)
    check("reason is unchanged", same["reason"] == "unchanged", same)
    check("the pin stays", client.trust.get(URL) == NEW_PUB)

    print("--- 6. an unverified hello is refused ---")
    bad = peer_trust.rekey(URL, trust=client.trust, confirm=True,
                           hello=lambda *_a, **_k: None)
    check("not verified", bad["ok"] is False and bad["verified"] is False, bad)
    check("reason is unverified", bad["reason"] == "unverified", bad)
    check("the pin stays", client.trust.get(URL) == NEW_PUB)

    old_get = peer_http.get
    try:
        forged = dict(secure.hello_payload(NEW_SEED), x=OLD_PUB)
        peer_http.get = lambda _url, **_kw: Resp(forged)
        info_bad = peer_trust.inspect(URL, trust=client.trust)
        check("a forged hello signature is not trusted",
              info_bad["verified"] is False, info_bad)
    finally:
        peer_http.get = old_get

    print("--- 7. an address with no pin is refused ---")
    client2 = SecureClient(b"d" * 32, os.path.join(tmp, "trust3.json"))
    unpinned = peer_trust.rekey(URL, trust=client2.trust, confirm=True,
                                hello=hello_new)
    check("not pinned", unpinned["ok"] is False, unpinned)
    check("reason is unpinned", unpinned["reason"] == "unpinned", unpinned)
    check("no pin is created", client2.trust.get(URL) is None)

    print("--- 8. the trust host is scheme://netloc ---")
    check("a trailing slash is dropped",
          peer_trust.trust_host("http://peer.test:8000/")
          == "http://peer.test:8000")
    check("a path is dropped",
          peer_trust.trust_host("http://peer.test:8000/x")
          == "http://peer.test:8000")
    check("the scheme is lower-cased",
          peer_trust.trust_host("HTTP://peer.test:8000")
          == "http://peer.test:8000")

    print("--- 9. admin routes: 409 on add, rekey with confirm ---")
    path4 = os.path.join(tmp, "trust4.json")
    admin_client = SecureClient(b"a" * 32, path4)
    admin_client.trust.pin(URL, OLD_PUB)
    saved_peers = []
    cfg = {"peers": [], "element": "Cu"}
    ctx = types.SimpleNamespace(
        cfg=cfg,
        normalize_peer=normalize,
        is_master=lambda _url: False,
        peer_client=lambda: admin_client,
        persist_peers=lambda peers: (saved_peers.append(list(peers)),
                                     cfg.update(peers=list(peers))),
        tr=lambda s, **_kw: s,
        trf=lambda s, **_kw: s,
    )
    old_ctx = admin_routes._CTX
    old_is_self = peer_http.is_self
    old_get = peer_http.get
    admin_routes._CTX = ctx
    peer_http.is_self = lambda *_a, **_k: False
    peer_http.get = lambda _url, **_kw: Resp(secure.hello_payload(NEW_SEED))
    try:
        listed = admin_routes.admin_trust()
        check("GET /admin/trust lists the pinned peer key",
              listed.get("available") is True
              and listed.get("pins") == [{"url": URL, "key": OLD_PUB}], listed)
        err = raises_http(admin_routes.admin_peer_add, PeerAdd(url=URL))
        detail = err.detail if err else None
        check("adding a re-keyed peer is 409",
              err is not None and err.status_code == 409, detail)
        check("the 409 names the code",
              isinstance(detail, dict)
              and detail.get("code") == "peer_key_changed", detail)
        check("the 409 carries the old key",
              isinstance(detail, dict) and detail.get("old") == OLD_PUB, detail)
        check("the 409 carries the new key",
              isinstance(detail, dict) and detail.get("new") == NEW_PUB, detail)
        check("the peer was not added", cfg["peers"] == [], cfg["peers"])

        plan = admin_routes.admin_trust_rekey(PeerRekey(url=URL))
        check("the plan reports a change",
              plan["ok"] is True and plan["changed"] is True
              and plan["needs_confirm"] is True and plan["rekeyed"] is False,
              plan)
        check("the plan names the keys",
              plan["old"] == OLD_PUB and plan["new"] == NEW_PUB, plan)
        check("the plan writes nothing",
              admin_client.trust.get(URL) == OLD_PUB)

        done = admin_routes.admin_trust_rekey(
            PeerRekey(url=URL, confirm=True))
        check("confirm re-pins", done["rekeyed"] is True, done)
        check("the store has the new key",
              admin_client.trust.get(URL) == NEW_PUB)
        check("the new key is on disk",
              secure.TrustStore(path4).get(URL) == NEW_PUB)

        ctx.is_master = lambda _url: True
        added = admin_routes.admin_peer_add(PeerAdd(url=URL))
        check("the peer is added after the re-pin",
              added.get("peers") == [URL] and cfg["peers"] == [URL], added)
        check("persist_peers was called", saved_peers == [[URL]])

        # No pin left: rekey is a 400, never a silent first-contact pin.
        admin_client.trust.forget(URL)
        err_np = raises_http(admin_routes.admin_trust_rekey,
                             PeerRekey(url=URL, confirm=True))
        check("rekey without a pin is 400",
              err_np is not None and err_np.status_code == 400
              and "remembered key" in str(err_np.detail),
              err_np.detail if err_np else None)

        # A dead / unsigned address is a flat 400 on add, not a key change.
        ctx.is_master = lambda _url: False
        peer_http.get = lambda _url, **_kw: Resp({"x": OLD_PUB})
        err_dead = raises_http(admin_routes.admin_peer_add, PeerAdd(url=URL))
        check("a dead address is still 400",
              err_dead is not None and err_dead.status_code == 400
              and "node key signature" in str(err_dead.detail),
              err_dead.detail if err_dead else None)
        err_unv = raises_http(admin_routes.admin_trust_rekey,
                              PeerRekey(url=URL, confirm=True))
        check("rekey of a dead address is 400",
              err_unv is not None and err_unv.status_code == 400,
              err_unv.detail if err_unv else None)

        # No peer client: a clear 503, not a crash.
        old_client_getter = ctx.peer_client
        ctx.peer_client = lambda: None
        listed_nc = admin_routes.admin_trust()
        check("GET /admin/trust without a client is empty",
              listed_nc == {"pins": [], "available": False}, listed_nc)
        err_nc = raises_http(admin_routes.admin_trust_rekey,
                             PeerRekey(url=URL, confirm=True))
        check("no peer client is 503",
              err_nc is not None and err_nc.status_code == 503,
              err_nc.detail if err_nc else None)
        ctx.peer_client = old_client_getter
    finally:
        admin_routes._CTX = old_ctx
        peer_http.is_self = old_is_self
        peer_http.get = old_get

    print()
    print(f"TOTAL: {TOTAL - FAILED}/{TOTAL} checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
