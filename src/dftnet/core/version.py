"""Software build version for pings and monitoring (not consensus).

The consensus protocol generation is consensus.PROTOCOL_VERSION ("v32");
the release subversion is the signed git tag of this commit ("v32.0.65") and
every commit after a tag is a new subversion ("v32.0.65-1-gabc1234"); a dirty
working tree adds "-dirty". The DFTNET_VERSION environment variable overrides
the git lookup (images, CI, tarballs without .git).
"""

from __future__ import annotations

import os
import subprocess

_CACHED: str | None = None


def _git_describe(repo: str) -> str:
    try:
        done = subprocess.run(
            ["git", "-C", repo, "describe", "--tags", "--always",
             "--dirty", "--abbrev=7"],
            capture_output=True, text=True, timeout=2.0, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    if done.returncode != 0:
        return ""
    return str(done.stdout or "").strip()


def software_version() -> str:
    """The full software subversion of this build (never raises)."""
    global _CACHED
    env = os.environ.get("DFTNET_VERSION", "").strip()
    if env:
        return env
    if _CACHED:
        return _CACHED
    # src/dftnet/core/version.py -> src/dftnet/core -> src/dftnet -> src -> repo
    repo = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))))
    found = _git_describe(repo)
    _CACHED = found or "unknown"
    return _CACHED
