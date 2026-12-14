#!/usr/bin/env python3
"""Pool-style rewards: a role is started with an address, not a wallet.

Covered here:
  * the master's startup question (address -> no wallet; none -> refuses);
  * registration without the address key: the worker signs the nonce with its
    NODE key and names any payable address (`payout_proven=False`);
  * the legacy proven mode still requires the address keys.

No network, no CP2K. Run: python3 test/test_reward_address.py
"""

import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), os.path.join(ROOT, "src", "master"), ROOT]

from startup import configure_payout  # noqa: E402

from dftnet.master import workers  # noqa: E402
from dftnet.protocol import crypto  # noqa: E402
from dftnet.protocol import pq as pq_sig  # noqa: E402
from dftnet.worker import client as worker_client  # noqa: E402

TOTAL = 0
FAILED = 0

ED_SEED = b"r" * 32
ED_PUB = crypto.public_key_from_seed(ED_SEED)
PQ_PUB = b"\x07" * pq_sig.PUBLIC_BYTES
ADDRESS = crypto.address_v2_from_keys(ED_PUB, PQ_PUB)
SIGN_PREFIX = b"cp2k-mace-register:"


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


class Ctx:
    """Only the fields configure_payout touches."""

    def __init__(self, *, address=None, wallet=None, password=None):
        self.args = types.SimpleNamespace(reward_address=address, wallet=wallet,
                                          wallet_dir=None)
        self.cfg = {"wallet_dir": "/tmp/does-not-matter"}
        self._password = password
        self.asked = 0

    def password(self):
        self.asked += 1
        return self._password


class FakeWallet:
    name = "legacy"

    def keys(self):
        return [{"id": 1, "address": ADDRESS}]

    def latest_key(self):
        return {"id": 1, "address": ADDRESS}


class FakeHTTP:
    """The two calls /register-worker makes: the challenge and the POST."""

    def __init__(self, nonce):
        self.nonce = nonce
        self.register_payload = None

    class _Resp:
        def __init__(self, body):
            self._body = body
            self.status_code = 200

        def json(self):
            return self._body

        def raise_for_status(self):
            pass

    def get(self, url, params=None, timeout=None, **_kw):
        return self._Resp({"nonce": self.nonce})

    def _register(self, url, json=None, **_kw):
        self.register_payload = json
        return self._Resp({"worker_id": "worker_1", "session": "s"})

    def post(self, url, json=None, timeout=None, **_kw):
        if url.endswith("/register-worker"):
            return self._register(url, json=json)
        return self._Resp({"nonce": self.nonce})


def main():
    print("--- 1. the master takes an address, not a wallet ---")
    ctx = Ctx(address=ADDRESS)
    configure_payout(ctx)
    check("the reward address is stored",
          ctx.cfg.get("reward_address") == ADDRESS, ctx.cfg)
    check("no wallet is opened", ctx.cfg.get("wallet") is None)
    check("no password is asked", ctx.asked == 0)

    bad = Ctx(address="dft1" + "q" * 59)      # bad checksum
    try:
        configure_payout(bad)
        check("a broken address stops the master", False)
    except SystemExit as e:
        check("a broken address stops the master", e.code == 2, e.code)
    check("a broken address stores nothing", "reward_address" not in bad.cfg)

    empty = Ctx()
    try:
        configure_payout(empty)
        check("no address and no wallet stops the master", False)
    except SystemExit as e:
        check("no address and no wallet stops the master", e.code == 2, e.code)

    print("--- 2. registration without the address key ---")
    proof = workers.RegistrationProof(ttl=60, max_nonces=10, tr=str)
    nonce = proof.issue()
    signature = crypto.sign(ED_SEED, SIGN_PREFIX + bytes.fromhex(nonce))
    reason = proof.verify(nonce, ED_PUB.hex(), ADDRESS, signature.hex(),
                          None, proven=False)
    check("a node-key signature over a named address is accepted",
          reason is None, reason)
    check("the same nonce cannot be replayed",
          proof.verify(nonce, ED_PUB.hex(), ADDRESS, signature.hex(),
                       None, proven=False) is not None)

    nonce = proof.issue()
    wrong = crypto.sign(b"x" * 32, SIGN_PREFIX + bytes.fromhex(nonce))
    check("a foreign node key is refused",
          proof.verify(nonce, ED_PUB.hex(), ADDRESS, wrong.hex(),
                       None, proven=False) is not None)

    nonce = proof.issue()
    sig = crypto.sign(ED_SEED, SIGN_PREFIX + bytes.fromhex(nonce))
    check("a non-payable address is refused",
          proof.verify(nonce, ED_PUB.hex(), "dftk" + "q" * 58, sig.hex(),
                       None, proven=False) is not None)

    nonce = proof.issue()
    sig = crypto.sign(ED_SEED, SIGN_PREFIX + bytes.fromhex(nonce))
    check("the proven mode still needs the address keys",
          proof.verify(nonce, ED_PUB.hex(), ADDRESS, sig.hex(),
                       None, proven=True) is not None)

    nonce = proof.issue()
    sig = crypto.sign(ED_SEED, SIGN_PREFIX + bytes.fromhex(nonce))
    check("the proven mode accepts the full key pair",
          proof.verify(nonce, ED_PUB.hex(), ADDRESS, sig.hex(),
                       PQ_PUB.hex(), proven=True) is None)

    print("--- 3. the worker claims an address with its node key ---")
    http = FakeHTTP("ab" * 32)
    old_client, old_signer = worker_client.CLIENT, worker_client.PAYOUT_SIGNER
    try:
        worker_client.CLIENT = http
        worker_client.PAYOUT_SIGNER = lambda msg: crypto.sign(ED_SEED, msg)
        reg = worker_client._register_once("http://m:8000/register-worker",
                                           "w1", ADDRESS, ED_PUB.hex())
    finally:
        worker_client.CLIENT, worker_client.PAYOUT_SIGNER = old_client, old_signer
    check("the registration succeeds", bool(reg and reg.get("worker_id")), reg)
    payload = http.register_payload or {}
    check("the payout address is the claim", payload.get("pubkey_hash") == ADDRESS)
    check("no pq key is sent", not payload.get("pq_public_key"))
    check("the claim is marked unproven", payload.get("payout_proven") is False)
    check("the node key signs the nonce",
          crypto.verify(ED_PUB, SIGN_PREFIX + bytes.fromhex(payload.get("nonce", "")),
                        bytes.fromhex(payload.get("signature", ""))))

    print(f"\nTOTAL: {TOTAL}/{TOTAL}")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
