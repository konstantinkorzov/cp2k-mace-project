# AGENTS.md

One page for an AI agent (and a new human) who has to change this code without
reading 28k lines first. The project is a zero-trust network of verifiable DFT
runs: a master issues balanced work, a worker computes, the master re-runs CP2K
from the submitted state and only then writes files and pays.

## Golden rules (they are enforced, not advisory)

1. **One entity, one way to reach it.** No `NAME = module.attr` aliases in
   `src/master/main.py`, no one-line wrapper functions. `make ratchet` fails on
   growth; aliases and wrappers may only go down (`test/architecture_baseline.json`).
2. **Tests use the module that owns the behaviour**, not `main`. Entry-point
   names in tests (`main.X`) are a legacy surface that is shrinking; add new
   tests against `dftnet.*` or the route module directly.
3. **Reason codes, not text.** Refusals carry `code` from `dftnet/core/reasons.py`
   (1xxx acceptance, 2xxx mempool, 3xxx network/reorg, 4xxx block/history).
   Tests assert the code; the message is translated and may change.
4. **Modules never read CONFIG or environment.** Limits, paths and callbacks are
   passed on every call (see `master/policy.py`, `MasterContext`, `SyncContext`).
   Entry modules may read config; `dftnet/*` may not.
5. **Money is integer only.** No floats in amounts, fees or consensus values.
6. **Docs are bilingual**: `doc/en/<name>.md` + `doc/ru/<name>.md`, index in
   `doc/README.md`. Code comments and docstrings: English, ASCII except `Å`/`μB`.
7. **Every public function in `dftnet/master` keeps a docstring** and, where
   possible, full annotations: `test/test_docs.py` fails below the recorded
   share, and the share only goes up.
8. **A fixed vulnerability gets a regression check** named after its ID in
   `test/attack_suite.py` or `test/test_zero_trust.py` (see `doc/en/THREAT_MODEL.md`).
9. **Log an event, not only a sentence**: `dftnet.core.log.event(msg, event="area.what")`.
   A module that imports the sink must not call `print()` - `test/test_logs.py`
   fails on both, and the `print()` count in `src/` may only go down. The same
   file counts silent `except` handlers (body of `pass`/`continue`/`return None`):
   those may only shrink, and a silently swallowed failure that changes a
   decision is a bug, not a style question.

## Run the checks

Everything runs inside the runtime container (numpy/torch/mace live there; the
container needs no CP2K for these):

```
make test           # offline checks + attack suite + all ratchets (~30 s)
make test-list      # groups you can run alone
make test-only ONLY=peer,reorg
make audit          # adversarial suite: SSRF, reorg, quotas, limits
make audit-deps     # pip-audit over the pinned dependencies (needs network)
make audit-deps-env # full image audit; known mace/torch findings are in TODO 3
make ratchet        # architecture + documentation + logging + type ratchets
make lint           # ruff (F, E9, W29x, I - imports sorted)
make types          # mypy error count must not grow (test/test_types.py)
```

Without the container, the same scripts run if `fastapi`, `pydantic`,
`numpy`, `requests` are importable: `python3 test/check_project.py --no-cp2k`.
Tests write only into temp dirs; `results/` stays untouched.

The container's runtime is Python 3.12, not the base image's 3.10: a
self-contained CPython lives in a venv on `PATH` (see `Dockerfile`, `PYTHON_VERSION`).
`python3` inside the container means 3.12; the code and the pins are tested
against it, so do not assume the host interpreter is the same.

## Where to change what

| Task | File |
|---|---|
| Binary format, hashing, ids, transactions, block header | `dftnet/protocol/*` |
| Chain files, verification, index, UTXO | `dftnet/chain/*` |
| UTXO commitment (`utxo_root`), trie, snapshots, proofs | `dftnet/chain/{utxo_trie,utxo_commit}.py` |
| Master state, mempool, blobs, tasks, acceptance | `dftnet/master/*` |
| State-file verification (master rerun, verdict) | `dftnet/master/verification.py` (`VerificationContext`) |
| Worker CP2K run, parsing, uploads | `dftnet/worker/*` |
| Wallet keys, transfers, panel adapter | `dftnet/wallet/*` |
| Node limits and policy (env → config.json → default) | `dftnet/master/policy.py` |
| Logging: one line per event, NDJSON switch | `dftnet/core/log.py` |
| Dependency pins: master/checks, worker, tools; hashed locks | `requirements.txt`/`requirements.lock`, `requirements-worker.txt`, `requirements-dev.txt`/`requirements-dev.lock` |
| Image build, torch pin, base image digest | `Dockerfile` |
| HTTP routes | `dftnet/master/http/{admin,chain,worker,session,task,submit}_routes.py` |
| Middleware guards | `dftnet/master/http/guards.py` |
| Wiring, bootstrap, CLI | `src/master/main.py` (shrinking) |
| Startup gates and report (charge, chemistry, build, wallet, chain) | `src/master/startup.py` |

Full map: `doc/en/ARCHITECTURE.md`. Trust boundaries and attack surfaces:
`doc/en/THREAT_MODEL.md` (every rule there has a test; a finding without a
regression check is considered open). How to audit: `doc/en/AUDIT_PROMPT.md`
(report in Russian). Changing a hash, a header field or a consensus number is a
protocol fork: bump the constant and record what it breaks in
`doc/en/PROTOCOL_CHANGELOG.md`.

## Workflow for one change

1. Find the owner module in the map above; read its tests (`test/test_zero_trust.py`
   groups are named after the area, `--list` shows them).
2. Change the module, not the entry point. If the route must pass something new,
   add it to that route module's context instead of reading a global.
3. `make test-only ONLY=<group>` while iterating, `make test` before committing.
4. If the change is structural, lower the ratchet baselines only in a separate
   commit after the code commit: `python3 test/test_architecture.py --update`.
5. Commit messages: `type(scope): summary` (`refactor`, `fix`, `test`, `docs`),
   body explains why. Local commits only; nothing is pushed from here.

## Do not

- Weaken or delete a check to make a change pass; fix the cause or state why the
  invariant was wrong (and update the threat model).
- Add a second way to do something (alias, wrapper, parallel helper).
- Let a module import the entry point (`main`, `master.*_routes`) - `test_imports.py`
  and the ratchet both fail.
- Add a `print()` to a module that already logs through `dftnet.core.log`.
- Bump a dependency pin without `make test` and `make audit-deps`, or install a
  package into the image without adding it to a pinned requirements file
  (`doc/en/THREAT_MODEL.md`, "Supply chain").
- Put numbers into tests that production computes (limits, tolerances, sizes):
  take them from `policy`/`consensus` or pass them in.
