# Documentation / Документация

Canonical documentation lives here, in two languages:

| English | Русский |
|---|---|
| [doc/en](en/) | [doc/ru](ru/) |

`docs/` keeps only files that have not been migrated yet (see the status table
below). Each document is a self-contained translation of the same revision; if
they disagree, the code and the English version are authoritative, and the
discrepancy is a bug.

## Status / Статус

Measured at the start of the translation work (repo at `5cf5719`):

| Area | Cyrillic lines | Total lines | State |
|---|---|---|---|
| `doc/en`,`doc/ru` — format | — | 240 | **done: FORMAT** (protocol v16, tx v3, fixed int-2 vector) |
| `docs/README` → README | 642 | 1003 | pending |
| `docs/WHITEPAPER` | 293 | 439 | pending |
| `docs/AUDIT_PROMPT` | 356 | 491 | pending |
| `docs/AUDIT` (audit log, 39 sections) | 949 | 1266 | pending (ru history + en summary) |
| `docs/MEASUREMENTS` | 67 | 112 | pending |
| `docs/PUBLISHING` | 69 | 164 | pending |
| `src/**` + `test/**` code | 6 609 | 24 000 | pending (file-by-file, tests green after each) |
| web panel (`ejs`/`js`) | 448 | 4 200 | pending |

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
