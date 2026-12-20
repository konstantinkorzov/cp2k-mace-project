# Security and resilience audit

> [Whitepaper](WHITEPAPER.md) · [Threat model](THREAT_MODEL.md) · [Consensus](CONSENSUS.md)

This document records the current security posture of the network and the
procedure for reproducing the verification suite. It deliberately omits a
history of protocol versions: the code, `doc/en/THREAT_MODEL.md` and the tests
constitute the authoritative source.

## 1. Current obligations

The network operates under the **zero-trust principle**:

- a master does not trust numerical results reported by workers: it re-runs
  CP2K from the submitted state and takes energy, forces and observables only
  from its own run;
- a worker does not choose the geometry: the template hash fixes the draw, the
  species, the base block and the payout address;
- a block is accepted only after the template hash, draw, base window, novelty,
  quotas, transactions and CP2K recomputation have passed verification;
- a worker reward is a plain `p2pkh` output of exactly `REWARD_VALUE` to the
  template's `worker_address`; the remainder is assigned to the assembler;
- coins are integer base units with hybrid Ed25519 + ML-DSA-65 signatures and a
  chain identity (`forkid`) bound into every transaction's `txid`;
- the UTXO set is committed by `utxo_root` (Patricia trie), with snapshots and
  proofs verified against the header root;
- the state upload is streamed and quota-limited before the first byte;
  transport outside loopback is encrypted with a replay guard; administrative
  routes are loopback-only or token-authenticated;
- node identity keys, wallet keys and worker payout proofs are distinct entities.

## 2. Reproducing the checks

Inside the runtime container (the project is mounted at `/workspace`):

```bash
python3 test/check_project.py --no-cp2k   # offline suite + ratchets
python3 test/check_project.py             # full check with a real CP2K mini run
python3 test/test_zero_trust.py           # offline logic groups
python3 test/attack_suite.py              # adversarial protocol checks
python3 test/test_secure.py               # transport encryption
python3 test/test_imports.py              # layered import boundaries
python3 test/test_architecture.py         # architecture ratchet
python3 test/test_docs.py                 # documentation ratchet
python3 test/test_logs.py                 # logging / silent-except ratchet
python3 test/test_types.py                # typing ratchet
```

Expected on the current tree (v32 fork, 2026-12-20): `test_zero_trust`
551 checks, `attack_suite` 89 checks, `test_secure` 20 checks,
`test_reorg_window` 96, `test_scf_ladder` 92, `test_v301_service` 59,
`test_v301_templates` 71, `test_v301_protocol` 53, `test_v301_block` 31,
`test_newborn_sync` 38, `test_work_gated_branch` 37, `test_local_finality` 17, `test_push_sync` 20, `test_branch_rollback` 43,
`test_blob_recovery` 11, `test_snapshot_sync` 25, `test_v301_client` 41,
`test_v301_runner` 19, `test_v301_compute` 21, `test_worker_status` 16,
`test_v31_gap` 29, `test_docs` 100%, `check_project --no-cp2k` PASS=98 and
`check_project` with CP2K PASS=105 (360.5 s, v32 profile, in the test container); `ruff check
src test` clean; the mypy ratchet in `test/test_types.py` passes at 47 errors
<= 55 baseline (23 files).

## 3. Known residual risks (accepted or deferred)

- **Challenge/slashing** is a deferred design (`doc/en/CHALLENGE.md`), not part
  of the protocol: a participant proven to have submitted false results is not
  penalised on chain; peers re-verify the blocks that matter to them, and an
  invalid branch loses its own work.
- **One master per node** is enforced by the panel, not by consensus.
- **Quotas and work ranking** normalise work fairly, but a size draw can be much
  more expensive than another; worker deadlines bound the loss.
- **Panel exposure** defaults to `0.0.0.0` with a self-signed certificate; use a
  firewall or `PANEL_BIND=127.0.0.1` where appropriate.
- **Docker image tag** in production should be pinned by digest; a mutable tag is
  an operational risk, not a consensus flaw.
- **Cross-build physics**: blocks are verified by recomputation with tolerances;
  test the production CP2K image and the check image together in CI.
- **HOMO-LUMO gap** (fixed in v31): the OT run requests no virtual orbitals; a
  separate deterministic diagonalization pass yields the global gap
  `min(LUMO_a, LUMO_b) - max(HOMO_a, HOMO_b)` and `gap_alpha_ev`/`gap_beta_ev`
  (`props_version = 2`). Old blocks 114/120 with random-`ot_eigensolver`
  artifacts are not supported (new genesis).

## 4. Audit 2026-12-20 (HEAD d595323): Go with caveats

Independent audit per `PRODUCTION_AUDIT_PROMPT.md` on HEAD `d595323` (branch
`v30.1`, v32 fork): **Go with caveats**, no Blocker/High; 2 Medium, 1 Low,
2 Info. Full report: `C:/papa/AI/audit_report_zerotrust_2026-12-20_d595323.md`.
Fixed with regressions (details in section 2.10 of `AUDIT_PROMPT.md`): A-1
`TemplateService.TTL_SEC = 6000` (> the 5400 s deadline, `test_v301_service`
59); A-2 `RuntimeError` of an undrawable template → `bad_template` in the
client, `error` answer in the loop, 503 on `/get-template`, the worker no
longer dies (`test_v301_client` 41, `test_v301_runner` 19, `test_v301_route`
19); A-3 `test_pidstate.js` race fixed (os.write + `close`, 30/30); A-5
`PROPS_VERSION` in `protocol/consensus.py`. A-4 (time-to-finality and reorg
cost on the live chain) is recorded in MEASUREMENTS section 21. Found live while
working on the report and fixed (B-1): the panel language switch and the
element preset rewrote `src/config.json` with plain `JSON.stringify` (profile
`5.0`/`1e-05` -> `5`/`0.00001`, no trailing newline); both now use
`configJsonText`, and `test_config_text.js` covers both writers.

## 5. How to audit

Use `doc/en/AUDIT_PROMPT.md` for a protocol security audit and
`doc/en/PRODUCTION_AUDIT_PROMPT.md` for a production-readiness audit. Reports are
written in Russian. Every finding needs a file:line and an executable repro; a
finding without a regression check stays open.
