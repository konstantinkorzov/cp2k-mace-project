"""Locating project data regardless of layout (repo vs test sandbox).

In the repository the code is `src/dftnet/...` and data is `src/config.json`,
`src/elements.json`, `results/`. The test sandbox copies the package to
`<env>/dftnet/...` and data to `<env>/config.json` etc. Instead of counting
`dirname()` levels (which differs by one), look upwards for a marker file.
"""

import os


def find_up(start: str, *relative: str, limit: int = 6) -> str | None:
    """First existing path `start/relative...` walking up from `start`."""
    here = os.path.abspath(str(start))
    for _ in range(limit):
        candidate = os.path.join(here, *relative)
        if os.path.exists(candidate):
            return candidate
        parent = os.path.dirname(here)
        if parent == here:
            break
        here = parent
    return None


def project_root(start: str) -> str:
    """Repository root (has `src/config.json`) or sandbox root (`config.json`).

    The repository branch has priority over the sandbox one: `<repo>/src` also
    looks like a sandbox (it holds `config.json` and `dftnet/`), and returning it
    made the worker keep its wallet and logs in `src/results` instead of
    `results/` (found by the two-node run). The sandbox candidate is remembered
    and used only when no `src/config.json` exists anywhere above.
    """
    here = os.path.abspath(str(start))
    sandbox = None
    for _ in range(6):
        if os.path.isfile(os.path.join(here, "src", "config.json")):
            return here
        if sandbox is None and os.path.isfile(os.path.join(here, "config.json")) \
                and os.path.isdir(os.path.join(here, "dftnet")):
            sandbox = here
        parent = os.path.dirname(here)
        if parent == here:
            break
        here = parent
    return sandbox or os.path.dirname(here)


def data_file(start: str, name: str) -> str:
    """`src/<name>` in the repo, `<root>/<name>` in the sandbox."""
    found = find_up(start, name)
    if found:
        return found
    return os.path.join(project_root(start), "src", name)
