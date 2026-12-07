#!/usr/bin/env python3
"""A peer address may be typed as host:port, without http://.

The panel field and `master-cli.py peers add` used to demand a full URL: the
master only stripped spaces and a trailing slash, so "192.168.1.10:8000" was
refused by the scheme check. The operator writes the address the way it is
written on paper; normalize() adds http:// for them.

No network, no CP2K. Run: python3 test/test_peer_url.py
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master.peers import normalize  # noqa: E402

TOTAL = 0
FAILED = 0


def check(name, got, want):
    global TOTAL, FAILED
    TOTAL += 1
    if got == want:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name} - got {got!r}, want {want!r}")


def main():
    check("host:port gets http://", normalize("192.168.1.10:8000"),
          "http://192.168.1.10:8000")
    check("spaces are trimmed", normalize("  192.168.1.10:8000  "),
          "http://192.168.1.10:8000")
    check("a full URL is kept", normalize("http://192.168.1.10:8000"),
          "http://192.168.1.10:8000")
    check("a trailing slash is dropped", normalize("http://192.168.1.10:8000/"),
          "http://192.168.1.10:8000")
    check("https stays https", normalize("https://node.example:8443/"),
          "https://node.example:8443")
    check("the scheme case is normalised", normalize("HTTP://Host:8000"),
          "http://Host:8000")
    check("hostname without a port is accepted", normalize("node.local"),
          "http://node.local")
    check("IPv6 with brackets keeps them", normalize("[::1]:8000"),
          "http://[::1]:8000")
    check("a bare IPv6 literal gets brackets", normalize("::1"),
          "http://[::1]")
    check("empty stays empty", normalize(""), "")
    check("None stays empty", normalize(None), "")
    check("a path after the port is kept",
          normalize("http://192.168.1.10:8000/sync"),
          "http://192.168.1.10:8000/sync")
    check("host:port and the full URL are the same peer",
          normalize("192.168.1.10:8000"), normalize("http://192.168.1.10:8000/"))

    print()
    print(f"TOTAL: {TOTAL - FAILED}/{TOTAL} checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
