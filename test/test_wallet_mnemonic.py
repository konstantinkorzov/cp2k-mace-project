#!/usr/bin/env python3
"""BIP39 recovery phrases: export an existing wallet, import it anywhere.

Covers:
  * BIP39 English wordlist, checksum and standard zero-entropy vectors;
  * 12/15/18/21/24-word round trips and deterministic master seed mapping;
  * export of an existing wallet phrase and byte-identical restore on another
    store/server (addresses, Ed25519 and ML-DSA signatures);
  * 12-word phrases work too and their exported 24-word phrase restores the
    same wallet;
  * invalid phrase/name/password errors leave no file behind;
  * the webwallet import/recovery JSON API and that the phrase is not stored
    in clear in the wallet file.

No network, no CP2K. Run: python3 test/test_wallet_mnemonic.py
"""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.protocol import pq  # noqa: E402
from dftnet.wallet import file as wallet_file  # noqa: E402
from dftnet.wallet import mnemonic  # noqa: E402
from dftnet.wallet import store as wallet_store  # noqa: E402
from dftnet.wallet import web as webwallet  # noqa: E402
from dftnet.wallet.file import WalletError  # noqa: E402
from dftnet.wallet.mnemonic import MnemonicError  # noqa: E402

TOTAL = 0
FAILED = 0
PW = "wallet-pass-123"
PW2 = "other-pass-4567"


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def raises(fn, exc=MnemonicError):
    try:
        fn()
    except exc:
        return True
    return False


def main():
    print("--- 1. BIP39 vectors and checksum ---")
    zero12 = ("abandon " * 11 + "about").strip()
    check("the 12-word zero vector decodes to 16 zero bytes",
          mnemonic.from_mnemonic(zero12) == bytes(16),
          mnemonic.from_mnemonic(zero12).hex())
    zero24 = ("abandon " * 23 + "art").strip()
    check("the 24-word zero vector encodes/decodes 32 zero bytes",
          mnemonic.from_mnemonic(zero24) == bytes(32)
          and mnemonic.to_mnemonic(bytes(32)) == zero24,
          mnemonic.to_mnemonic(bytes(32)))
    check("a bad checksum is refused",
          raises(lambda: mnemonic.from_mnemonic("abandon " * 12)))
    check("an unknown word is refused",
          raises(lambda: mnemonic.from_mnemonic(
              zero12.replace("about", "notaword"))))
    check("a wrong word count is refused",
          raises(lambda: mnemonic.from_mnemonic("abandon " * 11)))
    check("normalize tolerates case and extra spaces",
          mnemonic.from_mnemonic("  ABANDON   abandon " + zero12.split(" ", 2)[2])
          == bytes(16))

    print("--- 2. generated phrases for every supported length ---")
    for count in (12, 15, 18, 21, 24):
        phrase = mnemonic.generate(count)
        words = phrase.split()
        entropy = mnemonic.from_mnemonic(phrase)
        check(f"{count} words round-trip",
              len(words) == count and mnemonic.to_mnemonic(entropy) == phrase,
              (len(words), phrase[:40]))
        check(f"{count} words give a deterministic master seed",
              mnemonic.master_seed_from_phrase(phrase)
              == mnemonic.master_seed_from_phrase(" " + phrase.upper() + " ")
              and len(mnemonic.master_seed_from_phrase(phrase)) == 32)
    check("12 words map through the domain hash",
          mnemonic.master_seed_from_phrase(zero12)
          == mnemonic.seed_for_entropy(bytes(16)))
    check("24 words encode the master seed directly",
          mnemonic.master_seed_from_phrase(zero24) == bytes(32))

    print("--- 3. export an existing wallet and restore it on another server ---")
    with tempfile.TemporaryDirectory() as tmp:
        root_a = os.path.join(tmp, "server_a")
        root_b = os.path.join(tmp, "server_b")
        store_a = wallet_store.open_db(os.path.join(root_a, "keys.db"))
        store_b = wallet_store.open_db(os.path.join(root_b, "keys.db"))
        original = wallet_store.create_wallet(store_a, "master", PW)
        original.add_key()                         # second HD address
        addresses = [k["address"] for k in original.keys()]
        phrase = original.recovery_phrase()
        check("an existing wallet exports a 24-word phrase",
              len(phrase.split()) == 24, len(phrase.split()))
        raw = open(wallet_file.wallet_path(root_a, "master"),
                   encoding="utf-8").read()
        check("the wallet file does not store the phrase in clear",
              phrase not in raw and "mnemonic" not in raw.lower())
        message = b"cp2k wallet import test"
        sig = original.sign(addresses[0], message)
        pq_sig = original.pq_sign(addresses[1], message)

        restored = wallet_store.import_wallet(
            store_b, "master-b", PW2, phrase, addresses=2)
        check("import restores the same addresses in the same order",
              [k["address"] for k in restored.keys()] == addresses,
              ([k["address"] for k in restored.keys()], addresses))
        check("the restored wallet signs with the same Ed25519 key",
              restored.sign(addresses[0], message) == sig)
        got_pq = restored.pq_sign(addresses[1], message)
        check("the restored wallet has the same ML-DSA key and signs",
              got_pq and got_pq.get("key") == pq_sig.get("key")
              and pq.verify(bytes.fromhex(got_pq["key"]), message,
                            bytes.fromhex(got_pq["signature"])), got_pq)
        check("the restored wallet exports the same phrase",
              restored.recovery_phrase() == phrase)
        check("the restored wallet needs its own password",
              wallet_store.unlock(store_b, "master-b", PW) is None
              and wallet_store.unlock(store_b, "master-b", PW2) is not None)

        one = wallet_store.import_wallet(store_b, "one-addr", PW2, phrase)
        check("import issues one address by default",
              len(one.keys()) == 1 and one.keys()[0]["address"] == addresses[0])
        one.add_key()
        check("new addresses continue the same HD sequence",
              one.keys()[1]["address"] == addresses[1])

        check("a duplicate wallet name is refused",
              raises(lambda: wallet_store.import_wallet(
                  store_b, "master-b", PW2, phrase), WalletError))
        check("a short password is refused",
              raises(lambda: wallet_store.import_wallet(
                  store_b, "shortpw", "123", phrase), WalletError))
        check("a bad phrase is refused without creating a file",
              raises(lambda: wallet_store.import_wallet(
                  store_b, "bad", PW2, "abandon " * 12), WalletError)
              and not os.path.exists(
                  wallet_file.wallet_path(root_b, "bad")))

    print("--- 4. a 12-word phrase restores deterministically ---")
    with tempfile.TemporaryDirectory() as tmp:
        phrase12 = mnemonic.generate(12)
        stores = [wallet_store.open_db(os.path.join(tmp, f"s{i}", "keys.db"))
                  for i in (1, 2)]
        w1 = wallet_store.import_wallet(stores[0], "w", PW, phrase12)
        w2 = wallet_store.import_wallet(stores[1], "w", PW, phrase12)
        addr = w1.keys()[0]["address"]
        check("the same 12 words give the same address on two servers",
              w2.keys()[0]["address"] == addr, addr)
        phrase24 = w1.recovery_phrase()
        w3 = wallet_store.import_wallet(stores[1], "w24", PW, phrase24)
        check("the exported 24-word phrase restores that same address",
              w3.keys()[0]["address"] == addr)

    print("--- 5. webwallet import/recovery API ---")
    with tempfile.TemporaryDirectory() as tmp:
        phrase = mnemonic.generate(24)
        made = webwallet.import_wallet(tmp, "panelimp", PW, phrase)
        check("the panel import answers ok with an address",
              made.get("ok") is True and made.get("address")
              and made.get("name") == "panelimp", made)
        got = webwallet.recovery_phrase(tmp, "panelimp", PW)
        check("the panel can show the recovery phrase with the password",
              got.get("ok") is True and got.get("phrase") == phrase, got)
        check("the panel refuses the phrase with a wrong password",
              webwallet.recovery_phrase(tmp, "panelimp", "wrong-pass-123")
              .get("ok") is False)
        check("the panel refuses a bad phrase",
              webwallet.import_wallet(tmp, "bad2", PW, "nope " * 12)
              .get("ok") is False)

    print(f"\nRESULT: {TOTAL - FAILED}/{TOTAL} PASS")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
