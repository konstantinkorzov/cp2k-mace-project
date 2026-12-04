"""CLI guards shared by the entry points (master, worker)."""

import sys


def refuse_password_flag(env_name: str, argv: list[str] | None = None) -> None:
    """Refuse `--password` on the command line: it lands in ps and cmdline.

    `env_name` is the variable that replaces it ("MASTER_PASSWORD" or
    "WORKER_PASSWORD"); `argv` is for tests, the process arguments by default.
    """
    for arg in sys.argv[1:] if argv is None else argv:
        if arg == "--password" or arg.startswith("--password="):
            sys.stderr.write(
                f"FAIL --password is not accepted: {env_name} (env) or the prompt. "
                f"It is visible in ps and /proc/<pid>/cmdline.\n")
            raise SystemExit(2)
