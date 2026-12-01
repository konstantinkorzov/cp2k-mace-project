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
| `test/test_zero_trust.py` | 1 | переведён; осталась только русская строка-заголовок в `doc/ru/FORMAT.md` (данные). «Иглы» заменены кодами русских сообщений (`не та`, `диапазона`, `голов`, `квота`, `сумма`, `ветка`, `расходится`, `на узел`/`на IP`, `полон`, `дороже`, `адрес должен быть 64 hex`, `без адреса`) — их заменяют коды причин |
| `index.ejs` | 0 | готово: английские ключи, `T()`/`t()`, `src/webserver/i18n.js`, cookie `lang` |
| `test/check_project.py` | 0 | готово: английские сообщения; `PASS=16` |
| `test/attack_suite.py` | 0 | готово: английские метки; `21/21` |
| `doc/*` | 0 | готово: `README` (en) + `README_RU`, `WHITEPAPER`, `AUDIT_PROMPT`, `AUDIT` (en summary + ru история), `MEASUREMENTS`, `PUBLISHING`, `FORMAT`; `docs/` — указатели |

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

## 2. Рефакторинг всего кода: ядро + независимые модули

Цель — код как у команды профессионалов: у каждого модуля одна ответственность, модули
не знают о внутренностях друг друга, всё общение идёт через стабильный API ядра;
ни один файл не больше ~400–500 строк.

### 2.0. Принципы
- **Ядро** (`src/core/`) — контракты и общие типы: деньги (`int`), wire/канон,
  `block_id`/`txid`, policy, коды ошибок, конфиг, порты для fs/net/clock/rng.
  Ядро не импортирует прикладные модули.
- **Модули** — вертикальные срезы (`chain`, `wallet`, `worker`, `master`,
  `panel`, `transport`); наружу отдают узкий API (функции/классы), внутрь — ничего.
- **Зависимости в одну сторону**: core ← modules ← entrypoints (CLI, сервер,
  панель). Циклов нет — проверяется тестом импорта.
- **Внешние эффекты** (fs, net, subprocess, время, ГСЧ) — через явные порты
  (Protocol) в ядре; модуль получает их аргументами, а не из глобалов.
- **Взаимодействие через API**: HTTP — между мастером, воркером и панелью;
  Python API — между модулями. Никаких «теневых» глобальных переменных.
- Каждый этап — отдельный коммит, тесты зелёные, поведение не меняется.

### 2.1. Целевая раскладка
```
src/core/            # контракты без зависимостей
  money.py           # int-деньги, комиссии, границы
  errors.py          # ReasonCode, DomainError
  ports.py           # Clock, Random, Storage, HttpClient (Protocol)
  config.py          # схема конфига, загрузка/валидация
src/protocol/        # правила сети как чистые функции
  wire.py            # TLV-канон
  consensus.py       # версии, расписания, лимиты
  tx.py              # txid, validate_tx, policy
  block.py           # block_id, заголовок, verify_block
  crypto.py          # ключи, подписи, bech32
  geometry.py        # seed, генерация/проверка геометрии
src/chain/           # хранение и индекс
  store.py           # блоки/blobs/mempool на диске
  index.py           # SQLite-индекс
  verify.py          # verify_chain, базовые проверки
  views.py           # UTXO-представления (UtxoView)
src/wallet/          # кошелёк
  store.py           # SQLite-ключи
  wallet.py          # операции
  cli.py             # CLI
  web.py             # веб-адаптер
src/worker/
  client.py          # регистрация, heartbeat, сдача
  runner.py          # цикл задачи
  cp2k.py            # запуск/разбор CP2K
  wfn.py             # разбор wfn
src/master/          # мастер
  app.py             # сборка FastAPI
  state.py           # AppState: конфиг, локи, очереди
  runtime.py         # лог/pid/status
  geometry.py        # выдача задач
  quotas.py
  mempool.py
  blobs.py
  workers.py
  taskqueue.py
  blocks.py
  acceptance.py
  sync.py
  peers.py
  transport.py
  routes/*.py        # только HTTP-обвязка
  cli.py
src/panel/           # веб-панель
  server.py          # Express-приложение
  routes/*.js        # API-роуты
  views/             # EJS
  i18n.js
src/entrypoints/     # тонкие запускалки
```

### 2.2. Этапы (каждый — отдельный коммит, тесты зелёные)
- S0. `core/`: деньги, коды причин, порты, схема конфига; без переноса логики. **Сделано частично:** пакет `dftnet`, `pyproject.toml`, `pip install -e .`, `core/money.py`, `core/reasons.py`, тест границ импорта.
- S1. `protocol/`: wire/consensus/crypto/tx/block/geometry как чистые функции. **Сделано:** все шесть модулей в `src/dftnet/protocol/`; границы слоёв и отсутствие циклов проверяет `test/test_imports.py`.
- S2. `chain/`: store, index, verify, views. **Сделано:** `dftnet/chain/` (paths, blobs, store, files_views, txbuild, index, queries, verify, blocks); `dftnet/chain/__init__.py` — единственная точка импорта (паритет имён со старым фасадом), `python3 -m dftnet.chain <dir>` проверяет цепочку.
- S3. `wallet/` (store, операции, CLI, веб-адаптер). **Сделано:** `dftnet/wallet/{store,core,web}.py`; `src/wallet/{wallet,webwallet}.py` — тонкие точки входа CLI; тесты зелёные.
- S4. `worker/` (client, runner, cp2k, wfn). **Сделано:** `dftnet/worker/{cp2k,wfn,runner,stub}.py`, `dftnet/core/{elements,identity,netpolicy,paths}.py`, транспорт `dftnet/transport/{secure,http,client}.py`, `write_block` в `chain/blocks.py`; `src/worker/*.py` — тонкие точки входа.
- S5. `master/`: geometry → quotas → mempool → blobs → workers → taskqueue. **Сделано:** `peer_budget`, `quotas`, `state_quota`, `state` (AppState: очереди, реестры, локи, ready-дедуп), `mempool` (хранение, дебаунс-запись, выбор пачки по комиссии, prune), `blobs` (учёт used/pending, GC), `workers` (сессии, регистрация, вытеснение, забывание), `taskqueue` (стадии, записи задач, конфиг для воркера, `TaskQueue.sync_stage`/`refill`), `geometry` (геометрия по seed(prev_id, nonce), повторы и сдвиг), `tasks` (лизы, попытки, мягкие отказы, баны); `main.py` 6219 → 5673 строки; шимы в корне `src/` и фасад `chain.py` удалены. **S5 закрыт.**
- S6. `master/`: blocks/acceptance → sync/peers/transport → routes → app/cli. **Сделано частично:** `states` (загруженные state-файлы), `blocks` (coinbase/эмиссия, dft.json, подготовка блоба, проверки цепочки, карантин, `write_verified_block`); `main.py` 5576 → 5463 строки. Осталось: acceptance, sync/peers, routes, app/cli.
- S7. `panel/`: server, routes, views (без изменения поведения).
- S8. entrypoints/ и удаление старых монолитов.
- S9. Тест границ: запрет циклов импорта, лимит размера файла, `import core` только вниз.

### 2.3. Правила
- Никаких изменений поведения в рефакторинге; только перенос + явные зависимости.
- После каждого этапа: `py_compile`, `test_zero_trust`, `attack_suite`, `test_secure`,
  `check_project --no-cp2k`, `grep` на отсутствие дубликатов и мёртвых глобалов.
- Пока идёт перевод, сообщения не переписываются — переносятся как есть.
- Сначала рефакторинг, потом массовый `tr()` для `main`? Нет: `tr()` уже применяется в
  новых правках, код переносится вместе с обёртками.

### 2.4. README
- `README.md` в корне — **на английском** (основной для аудита/публикации).
- `README_RU.md` в корне — **на русском**, та же структура и команды.
- В начале каждого файла — ссылка на вторую языковую версию.
- `docs/` остаётся входной точкой в подробные документы (`doc/en` + `doc/ru`).
