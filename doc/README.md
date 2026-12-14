# Documentation / Документация

Canonical documentation lives here, in two languages:

| English | Русский |
|---|---|
| [doc/en](en/) | [doc/ru](ru/) |

Each document is a self-contained translation of the same revision; if they
disagree, the code and the English version are authoritative, and the
discrepancy is a bug.

**Start here / Начните здесь:** first run —
[en/QUICKSTART.md](en/QUICKSTART.md) · [ru/QUICKSTART.md](ru/QUICKSTART.md)
(step by step, with the usual mistakes of the first 10 minutes).

## Status / Статус

| Area | English | Русский | State |
|---|---|---|---|
| First run (quickstart) | [en/QUICKSTART.md](en/QUICKSTART.md) | [ru/QUICKSTART.md](ru/QUICKSTART.md) | **done** (step by step, first-run mistakes, CLI) |
| Architecture map (where to change what) | [en/ARCHITECTURE.md](en/ARCHITECTURE.md) | [ru/ARCHITECTURE.md](ru/ARCHITECTURE.md) | **done** (one page for humans and AI agents) |
| Threat model (assets, boundaries, attack surface -> test) | [en/THREAT_MODEL.md](en/THREAT_MODEL.md) | [ru/THREAT_MODEL.md](ru/THREAT_MODEL.md) | **done** |
| Protocol format | [en/FORMAT.md](en/FORMAT.md) | [ru/FORMAT.md](ru/FORMAT.md) | **done** |
| Consensus rules (templates, rewards, quotas) | [en/CONSENSUS.md](en/CONSENSUS.md) | [ru/CONSENSUS.md](ru/CONSENSUS.md) | **done** |
| README | [README.md](../README.md) | [README_RU.md](../README_RU.md) | **done** (root of the repo) |
| Measurements | [en/MEASUREMENTS.md](en/MEASUREMENTS.md) | [ru/MEASUREMENTS.md](ru/MEASUREMENTS.md) | **done** |
| Publishing | [en/PUBLISHING.md](en/PUBLISHING.md) | [ru/PUBLISHING.md](ru/PUBLISHING.md) | **done** |
| Whitepaper | [en/WHITEPAPER.md](en/WHITEPAPER.md) | [ru/WHITEPAPER.md](ru/WHITEPAPER.md) | **done** |
| Audit prompt | [en/AUDIT_PROMPT.md](en/AUDIT_PROMPT.md) | [ru/AUDIT_PROMPT.md](ru/AUDIT_PROMPT.md) | **done** (report must be in Russian) |
| Production audit prompt | [en/PRODUCTION_AUDIT_PROMPT.md](en/PRODUCTION_AUDIT_PROMPT.md) | [ru/PRODUCTION_AUDIT_PROMPT.md](ru/PRODUCTION_AUDIT_PROMPT.md) | **done** |
| Security audit status | [en/AUDIT.md](en/AUDIT.md) | [ru/AUDIT.md](ru/AUDIT.md) | **done** (current posture and repro) |
| Source code (`src/**`) | — | — | **done**: English, ASCII except `Å`/`μB` |
| Web panel (`ejs`/`js`) | — | — | **done**: English default, `EN \| RU` switch, `lang` cookie |
| Tests (`test/**`) | — | — | **done**: English labels; `reason_code` instead of text matching |

## Order of work / Порядок работ

1. **Docs, per file**: `ru` copy (current behaviour) + `en` translation; both
   updated against the code, not against the previous doc.
2. **Code, per file**: comments and user-facing strings → English, ASCII-only;
   every assertion in `test/` that matches a translated string is updated in
   the same commit; `test_zero_trust`, `attack_suite`, `test_secure`,
   `check_project --no-cp2k` must be green before the next file.
3. **Web panel**: English by default, `EN | RU` switch in the header, choice
   stored in the `lang` cookie for the next visit.

Documents are written after the code translation, so they describe the final
English messages rather than the Russian ones that are about to disappear.
