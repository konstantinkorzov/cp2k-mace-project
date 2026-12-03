#!/usr/bin/env python3
"""The hashed locks must describe the pins, and every wheel must carry a hash.

`requirements*.txt` are the readable source: a direct pin per line, with the
comments that explain why. `requirements.lock` and `requirements-dev.lock` are
their full resolutions (`uv pip compile --generate-hashes`), and those are what
CI and the image install with `--require-hashes`: a package whose wheel hash is
not listed is refused, so a swapped artifact cannot enter the build, and a
transitive cannot drift between two builds of the same commit.

The check is offline and compares text: no network, no release metadata. When a
pin moves on purpose, regenerate with `make lock-deps`; this test then fails if
the lock still carries the old version.

There is deliberately no requirements-worker.lock: torch is installed from
download.pytorch.org as a CUDA build, so a PyPI hash describes a different
wheel. That limitation is stated in requirements.lock itself.

Run: python3 test/test_locks.py
"""

import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# `name==version`, optionally followed by a comment. Anything else in a source
# file (a range, an extra, a VCS URL) is a finding: the lock is generated from
# exact pins only.
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9._+!-]*)\s*(?:#.*)?$")
# The first line of a lock entry, with uv's trailing line continuation.
LOCK_HEAD = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9._+!-]*)\s*\\?$")
HASH = re.compile(r"--hash=sha256:([0-9a-f]{64})")
INCLUDE = re.compile(r"^-r\s+(\S+)\s*$")

RESULTS = []
PROBLEMS = []


def check(name, ok, extra=""):
    RESULTS.append(bool(ok))
    print(f"[{'OK ' if ok else 'FAIL'}] {name} {extra}".rstrip())


def problem(text):
    PROBLEMS.append(text)


def source_pins(name):
    """Direct pins and `-r` includes of a requirements*.txt file."""
    path = os.path.join(ROOT, name)
    pins, includes = {}, []
    with open(path, encoding="utf-8") as f:
        for lineno, raw in enumerate(f, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            m = INCLUDE.match(line)
            if m:
                includes.append(m.group(1))
                continue
            m = PIN.match(line)
            if not m:
                problem(f"{name}:{lineno}: not an exact pin: {line!r}")
                continue
            pins[m.group(1).lower()] = m.group(2)
    return pins, includes


def lock_entries(name):
    """Versions and sha256 hashes of every entry in a hashed lock."""
    path = os.path.join(ROOT, name)
    entries, other = {}, []
    current = None
    with open(path, encoding="utf-8") as f:
        for lineno, raw in enumerate(f, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            m = HASH.search(line)
            if m:
                if current is None:
                    problem(f"{name}:{lineno}: hash outside an entry")
                    continue
                entries[current]["hashes"].append(m.group(1))
                continue
            if line.startswith("--hash=") or line.startswith("--"):
                other.append((lineno, line))
                continue
            m = LOCK_HEAD.match(line)
            if not m:
                other.append((lineno, line))
                continue
            key = m.group(1).lower()
            if key in entries:
                problem(f"{name}:{lineno}: duplicate entry {key}")
            current = key
            entries[key] = {"name": m.group(1), "version": m.group(2), "hashes": []}
    return entries, other


def main():
    print("hashed dependency locks\n" + "=" * 60)

    # 1. The source files contain exact pins only, and the includes are the
    #    ones this test knows how to follow.
    master_pins, master_includes = source_pins("requirements.txt")
    dev_pins, dev_includes = source_pins("requirements-dev.txt")
    check("requirements.txt is all exact pins", bool(master_pins),
          f"{len(master_pins)} pins")
    check("requirements-dev.txt is all exact pins", bool(dev_pins),
          f"{len(dev_pins)} pins")
    check("requirements.txt has no includes", not master_includes,
          str(master_includes))
    check("requirements-dev.txt includes only requirements.txt",
          dev_includes == ["requirements.txt"], str(dev_includes))

    # 2. Every lock entry is pinned and has at least one wheel hash, and no
    #    line escapes that shape (a `-r`, a range, a stray requirement).
    locks = {}
    for name in ("requirements.lock", "requirements-dev.lock"):
        entries, other = lock_entries(name)
        locks[name] = entries
        check(f"{name} parses", bool(entries), f"{len(entries)} packages")
        check(f"{name} has no non-entry lines", not other, str(other[:3]))
        unhashed = sorted(k for k, v in entries.items() if not v["hashes"])
        check(f"{name}: every package carries a sha256", not unhashed,
              str(unhashed[:5]))
        # 64 hex chars are enforced by the HASH regex; a wrong length would
        # simply not be counted as a hash, which the check above catches.

    # 3. The lock is generated from the file it claims, and the command is
    #    recorded so a reader can regenerate it without guessing flags.
    for name, src in (("requirements.lock", "requirements.txt"),
                      ("requirements-dev.lock", "requirements-dev.txt")):
        text = open(os.path.join(ROOT, name), encoding="utf-8").read()
        check(f"{name} records its generator",
              "uv pip compile" in text and f"uv pip compile {src}" in text,
              name)
        check(f"{name} is self-contained (no -r)", "\n-r " not in text)

    # 4. The pins and the resolution agree. A transitive may be newer than a
    #    direct pin would suggest (it is whatever the resolution chose), but a
    #    direct pin itself must match byte for byte.
    for name, pins in (("requirements.lock", master_pins),
                       ("requirements-dev.lock", dev_pins)):
        entries = locks[name]
        for key, version in sorted(pins.items()):
            got = entries.get(key)
            check(f"{name}: {key}=={version} is locked",
                  got is not None and got["version"] == version,
                  "" if got is None else f"(lock has {got['version']})")

    # 5. The dev lock is a superset: CI installs it and gets the runtime too.
    dev_entries = locks["requirements-dev.lock"]
    missing = sorted(k for k in master_pins if k not in dev_entries)
    check("requirements-dev.lock contains the runtime pins", not missing,
          str(missing[:5]))

    # 6. Numeric stack: the versions that can move numbers are pinned in the
    #    source and therefore present in the runtime lock. This is the one
    #    place where "just a dependency" is a protocol concern.
    for pkg in ("numpy",):
        check(f"{pkg} is locked at the pinned version",
              pkg in locks["requirements.lock"]
              and locks["requirements.lock"][pkg]["version"] == master_pins.get(pkg))

    if PROBLEMS:
        print("\nproblems:")
        for line in PROBLEMS:
            print(" -", line)

    passed = sum(RESULTS)
    print("\n" + "=" * 60)
    print(f"TOTAL: {passed}/{len(RESULTS)} checks passed"
          + (f", {len(PROBLEMS)} problems" if PROBLEMS else ""))
    print("=" * 60)
    return 0 if passed == len(RESULTS) and not PROBLEMS else 1


if __name__ == "__main__":
    sys.exit(main())
