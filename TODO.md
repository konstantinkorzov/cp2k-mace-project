# TODO

## 1. Перевод и локализация

### 1.1. Сделано
- `tr(text, lang=None)` в `src/i18n.py`: английский по умолчанию, русский по словарю.
  Порядок выбора: аргумент → `CP2K_LANG` → `config.json → language.value` → `en`.
  Нет ключа — возвращается английский (перевод не обязателен для запуска).
- Русские строки — данные: `src/locales/ru.json` (исходники и панель используют один каталог).
- `tr_plural()` для «N блок(ов)»; `trf(text, **kw)` для шаблонов с `{placeholders}`
  (одна фраза — один ключ, без склейки из кусков).
- Тесты кладут `i18n.py` и `locales/` в песочницу и работают с `CP2K_LANG=ru`,
  поэтому старые проверки текста пока живы.
- Переведены на английский: весь `src/`, включая `main.py`; README ролей; `test_secure`, `probe_wfn`.
- `src/master/main.py`: 0 не-ASCII, кроме принятых обозначений (`Å`, `μB`); все
  пользовательские сообщения, включая причины отказов и HTTP `detail`, идут через
  `tr()`/`trf()` (105 `tr()` + 57 `trf()`), русские формулировки — в `src/locales/ru.json`
  (158 записей). `_is_fork_conflict` больше не ищет русскую подстроку: тест проверяет
  английский текст v5.

### 1.2. Осталось перевести (замер на текущем коммите)
| Файл | RU-строк | План |
|---|---|---|
| `src/master/main.py` | 0 | готово |
| `test/test_zero_trust.py` | 1 124 | метки проверок и фикстуры — английский; сравнения текста заменить кодами причин |
| `index.ejs` | 0 | готово: английские ключи, `T()`/`t()`, `src/webserver/i18n.js`, cookie `lang` |
| `test/check_project.py` | 160 | сообщения и шаги — английский |
| `test/attack_suite.py` | 60 | метки атак — английский (needle'ы уже английские) |
| `doc/*` | — | `doc/en` + `doc/ru`: README, WHITEPAPER, AUDIT_PROMPT, AUDIT, MEASUREMENTS, PUBLISHING |

### 1.3. Коды причин вместо сравнения текста (главное ускорение)
- Ввести `reason_code: int` в:
  - `chain._check_txs` / `verify_block` / `verify_chain` (проблемы — пары `(code, text)`);
  - `main.verify_state_payload` (вердикт мастера);
  - HTTP-ответы `submit_result`/`submit_state` (поле `code`).
- Тесты проверяют код, а не подстроку. Текст рисуется через `tr()`.
- До перехода тесты остаются на `CP2K_LANG=ru`.

### 1.4. Переключение языка
- Python: `CP2K_LANG`/`config.json → language` (уже).
- Панель: `src/webserver/i18n.js` — английский по умолчанию, переключатель
  `EN | RU` в шапке, выбор в cookie `lang` (HttpOnly, SameSite=Lax, год), на
  сервере — `res.locals.T`, в браузере — `t()` и встроенный каталог;
  строки динамики строятся через `t('...', {vars})`.
- Осталось: перевести правила/подсказки `check_project.py` и `attack_suite.py`;
  строки панели (`index.ejs`, `login.ejs`, `password.ejs`) уже в каталоге.
- CLI: `--lang` и `CP2K_LANG`.
- Обозначения (`Å`, `μB`, `eV`) не переводим.

### 1.5. Аудит: отчёт на русском
- `docs/AUDIT_PROMPT.md` §7 и §10 требуют: весь отчёт — по-русски, даже если
  код, логи и документация английские; английский допустим только в цитатах
  кода/логов.
- При следующей ревизии промпта проверять это требование и перенести ту же
  формулировку в `doc/en`/`doc/ru` (в английской копии — пояснить, что отчёт
  нужен на русском).

## 2. Рефакторинг `src/master/main.py` (6 348 строк → модули)

Цель: ни один модуль не больше ~400–500 строк, никаких «теневых» глобалов,
явное состояние приложения, зависимости в одну сторону.

### 2.1. Целевая раскладка
```
src/master/
  app.py           # FastAPI, middleware, startup/shutdown
  state.py         # AppState: config, locks, queues, registries, caches
  logging.py       # Tee, status/pid, signals
  config.py        # load_config, cluster settings
  geometry.py      # seed, issue geometry, checks, same_geometry, multiplicity
  taskqueue.py     # schedule, issue, stage sync, requeue/attempts
  workers.py       # registration, sessions, auth, lease/watchdog
  quotas.py        # verify/ready quotas, state quotas, history
  mempool.py       # persistence, conflicts, drain, prune
  blobs.py         # incoming, GC, marks
  blocks.py        # write block, persist frame, MACE export, quarantine
  acceptance.py    # verify_state_payload, submit_result, submit_state
  sync.py          # catch-up, precheck, reorg, fork search
  peers.py         # peers, gossip, netpolicy, peer client
  transport.py     # secure transport, tickets, hello
  routes/          # HTTP layer: tasks.py, workers.py, submit.py, state.py,
                   # admin.py, chain.py, peers.py, gossip.py
  cli.py           # argparse, main()
```

### 2.2. Этапы (каждый — отдельный коммит, тесты зелёные)
- S0. Инвентаризация и швы: вынести `AppState` с конфигом и глобалами; без переноса кода.
- S1. Чистые помощники: `logging.py`, `geometry.py` (без `CONFIG` — параметры явно).
- S2. `quotas.py` (включая историю ключей) — самая изолированная часть.
- S3. `mempool.py`.
- S4. `blobs.py` + `incoming`.
- S5. `workers.py` (регистрация, сессии, watchdog).
- S6. `taskqueue.py`.
- S7. `blocks.py`, `acceptance.py`.
- S8. `sync.py`, `peers.py`, `transport.py`.
- S9. `routes/*` — только HTTP-обвязка, логика уже снаружи.
- S10. `cli.py`, `app.py`, удаление остатков.

### 2.3. Правила
- Никаких изменений поведения в рефакторинге; только перенос + явные зависимости.
- После каждого этапа: `py_compile`, `test_zero_trust`, `attack_suite`, `test_secure`,
  `check_project --no-cp2k`, `grep` на отсутствие дубликатов и мёртвых глобалов.
- Пока идёт перевод, сообщения не переписываются — переносятся как есть.
- Сначала рефакторинг, потом массовый `tr()` для `main`? Нет: `tr()` уже применяется в
  новых правках, код переносится вместе с обёртками.
