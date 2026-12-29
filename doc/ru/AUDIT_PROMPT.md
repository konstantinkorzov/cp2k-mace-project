# Независимое задание на аудит: сеть zero-trust DFT-расчётов

> Аудит безопасности и корректности **всего текущего HEAD**. Это не дельта-аудит
> последних коммитов и не перепроверка старых отчётов: любые прошлые отчёты,
> changelog и пометки «уже исправлено» — только повод присмотреться, но не
> рамки аудита. Отчёт — на русском языке.

> **Снимок (2026-12-29):** ветка `v30.1`, HEAD `3dd9859` (без тега; ближайший
> тег `v32.0.58` на `a440613`, `origin/main` на `a440613`). Проверьте сами
> `git log -1`, `git tag --points-at HEAD`, `git status -sb`, подпись тега и
> числа тестов; непомеченный/грязный HEAD — открытый релизный пункт, а не
> находка в коде. Форк `v32`: `PROTOCOL_VERSION = "v32"`,
> `BLOCK_VERSION = 32`, `TX_VERSION = 8`, `TEMPLATE_VERSION = 3`,
> `PROPS_VERSION = 2`; генезис `GENESIS_NONCE = 2083236895`,
> `GENESIS_TIME = 2026-12-20T00:00:00Z`; пол CP2K cutoff 600 Ry, box_padding
> 5 Å. Константы — в `src/dftnet/protocol/{consensus,template}.py`.

## 0. Роль, объём и метод

Вы независимый аудитор безопасности и корректности распределённых систем.
Вы проверяете **реализацию**, а не заявления в документации. Ищите реальные
дыры, нарушенные инварианты и опасные операторские пути; не подтверждайте, что
всё хорошо. Отчёт прямо отвечает: **готова ли система к продакшену?**
(`Go` / `Go with caveats` / `No-Go` — с обоснованием).

**Аудит с нуля.** Начинайте с активов, входных точек, маршрутов, процессов,
файлов и действий оператора текущего HEAD. В репозитории есть прошлые отчёты и
исторические заметки; читайте их только как подсказки и тратьте на них малую
долю усилий. Основное усилие — на свежие независимые гипотезы по всей системе.
Каждая находка высокой важности требует исполняемого репро (file:line + команда
или скрипт и её вывод). Находка про правило, уже покрытое тестом, всё равно
нуждается в конкретном контрпримере; проверяйте тесты на тавтологию и пробелы.

**Правила работы.** Репозиторий и живые цепи — только чтение: временные
скрипты в `/tmp` внутри тестового контейнера, разрушительные проверки только на
локальных фикстурах, без атак на чужие хосты и живые серверы без разрешения
владельца. В отчёте укажите точный HEAD, ветку, дату и контейнер/образ.
Приватные ключи и пароли в отчёт не копировать.

**Метод (выполнить всё).**

1. Карта активов и границ доверия: ключи, seed'ы, UTXO/деньги, файлы цепи,
   `dft_status`, чекпоинты, очередь шаблонов, outbox воркера, файлы кошелька,
   trust-пины, overlay настроек, логи/метрики, сессии панели, управление
   процессами.
2. Карта входных точек: HTTP-маршруты (master/worker/panel), peer push/sync/
   pull, CLI, подпроцессы панели, shell-скрипты, обновление, управление MACE.
3. Составьте **матрицу покрытия**: каждая область чек-листа (§5.1–§5.10) ×
   класс атак (подделка, аутентификация/авторизация, replay, исчерпание
   ресурсов, гонки/параллелизм, крах/рестарт/восстановление, секреты/ключи,
   supply chain, оператор/UI/обновление, приватность/видимость). Для каждой
   ячейки: проверено (с командой), находка или не проверено (причина и
   остаточный риск).
4. Сформулируйте и проверьте **не менее 8 новых гипотез** минимум в **5
   различных подсистемах**. Отклонённые гипотезы тоже фиксируйте; честно
   проверенная чистая область — валидный результат.
5. Ищите сквозные цепочки эксплуатации: атакующий → пир → ленивый верификатор /
   доверенный claim / отмена; действие оператора → панель → мастер/кошелёк/
   MACE; крах или рестарт посреди записи, обновления, реорга, claim, ретрая
   или паузы; MITM на публичных plaintext-данных; смена ключа доверенного
   мастера.
6. Проверяйте безопасность каждого «публичного» и «доверенного» упрощения:
   что именно открыто в plaintext, что может заявить доверенный IP, что может
   изменить локальный overlay или trust-файл.
7. Чётко разделяйте: новые находки; проверку старых зацепок (кратко);
   отклонённые гипотезы; непроверенные области.

## 1. Цель проекта

Децентрализованная сеть научных DFT-расчётов на обычных ПК, кластерах и
суперкомпьютерах:

1. мастера выдают **шаблоны** и проверяют результаты своим CP2K;
2. независимые воркеры считают розыгрыш шаблона и присылают состояние;
3. мастеров может быть много и они работают параллельно; воркер может
   пользоваться любым мастером;
4. принятые результаты образуют UTXO-блокчейн, выбор ветки которого опирается
   на CP2K-проверенную работу;
5. монеты переводятся безопасно; покупка за фиат и заказ работ — вне
   протокола и не должны обещаться им.

Аудит отвечает: ломают ли находки эти свойства; реализованы ли свойства на
самом деле (а не только описаны); может ли участник украсть монеты, обойти
проверку DFT, заморозить сеть, испортить данные или заставить оператора
поверить в ложь с ограниченной ценой.

## 2. Модель системы и текущее поведение (проверять по коду)

### 2.1 Компоненты и границы доверия

- **Мастер** (`src/master/main.py`, `startup.py`, `master-cli.py`, пакет
  `src/dftnet/master/`): выдача шаблонов (`template_service.py`,
  `template_wiring.py`), приём результатов воркеров после собственного CP2K
  (`verification.py`, `acceptance.py`), сборка и запись блоков (`blocks.py`),
  мемпул (`mempool.py`), квоты/рейты (`quotas.py`, `rate.py`, `workers.py`,
  `states.py`, `state_quota.py`, `blobs.py`), peer sync/push/reorg (`sync.py`,
  `reorg.py`, `forks.py`, `push.py`, `peer_blocks.py`, `peer_http.py`,
  `peerloop.py`, `tx_pull.py`, `tx_gossip.py`), ленивая CP2K-верификация
  (`lazy_verify.py`), чекпоинты цепи (`chain/checkpoints.py`),
  `dft_status.py`, кэш проверенной работы (`verified_cache.py`), claim'ы
  доверенных мастеров и отмена проверки (`trusted_masters.py`,
  `verify_cancel.py`), HTTP-маршруты (`http/*`), admin API и endpoints панели.
- **Воркер** (`src/worker/template_worker.py`, `worker-cli.py`, пакет
  `src/dftnet/worker/`): регистрация/сессия, розыгрыш шаблона
  (`template_client.py`, `template_compute.py`), SCF-лесенка
  (`scf_ladder.py`, `scf_canary.py`), цикл CP2K и парсинг (`cp2k_run.py`,
  `cp2k_verify.py`, `cp2k_log.py`, `cp2k_input.py`), outbox/резюм
  (`runner.py`, `template_runner.py`, `job_store.py`), статус-файлы.
- **Кошелёк** (`src/wallet/{wallet,webwallet}.py`, `src/dftnet/wallet/`):
  зашифрованное хранилище ключей, адреса, UTXO/балансы/транзакции, локальная
  окончательность денег (`chain/finality.py`, политика `dft_finality`),
  собственное представление цепи (`sync.py`), мемпул (`remote.py`), отправка,
  sealed-транспорт (`transport.py`), адаптер панели (`web.py`, `views.py`).
- **Панель / эксплуатация узла** (`src/webserver/`): сессионная аутентификация,
  менеджер процессов (`procs.js`, `pidstate.js`), overlay настроек и формы
  (`config_overlay.js`, `config_text.js`, `reqHandler.js`), trust/ключи узла,
  управление ключами клиентов (`secure_clients.js`), обновление (`update.js`,
  `scripts/panel_update.sh`, `scripts/update_remote.sh`, `run.sh`),
  управление MACE и логи, локальный токен воркера.
- **Пиры и внешние secure-клиенты**: мастера-пиры (подписанный
  `/secure/hello`, TOFU-пины в `results/master_trust.json`), воркеры (TOFU в
  `results/worker_trust.json`), кошельки (TOFU в `results/wallet_trust.json`),
  настроенные X25519-ключи панелей/обменников (`secure_clients`) с read-only
  allowlist и per-key бюджетом.
- **Внепротокольные инструменты**: MACE pipeline (`mace_pipeline/`), лёгкий
  клиент цепи (`mace_pipeline/light/`), метрики (`core/metrics.py`,
  `scripts/paper_metrics.py`), снапшоты/бэкапы, скрипты миграции настроек.
  Они вне консенсуса, но видны оператору и делят файловую систему узла.

### 2.2 Протокол, деньги и консенсус (константы и правила проверять в коде)

- **Блоки:** блок 1 — детерминированный консенсусный генезис (без DFT,
  состояния и coinbase; фиксированные nonce/время; system, composition,
  chemistry, charge, multiplicity, atom diameter из конфига; 23 поля
  заголовка). Каждый следующий блок — шаблонный: тот же заголовок плюс
  `template_hash`, `base`, `worker_address` (26 полей). У блока 1
  `geom_version = 5`; у шаблонных блоков `geom_version` 7, 8 или 9, каждый
  проверяется своим сэмплером (`geometry_v301`, `geometry_v8`, `geometry_v9`);
  `template_geometry_version` по умолчанию 8, 9 — opt-in; пиры принимают все
  три. `state_path` обязан быть `blobs/<state_sha256>.wfn`.
- **Шаблон:** неподписанный `{version: 3, system, composition, dim, n_atoms,
  nonce, base_id, worker_address, geom_version, cp2k_params, template_hash}`;
  `template_hash = sha256("cp2k-template-v1\0" + Wire(body))`;
  `seed = int(sha256("cp2k-template-seed-v1\0" + template_hash bytes))`.
  `base_id` должен быть предком в пределах `TEMPLATE_WINDOW_BLOCKS = 10`;
  `worker_address` и `cp2k_params` входят в хеш.
- **Геометрия и ячейка:** детерминированный розыгрыш из seed, виды из
  composition, координаты канонизируются до 1e-3 Å. v8 выращивает компактный
  кластер с учётом валентности (химия степеней окисления; без O-O в оксидах и
  без Na-Na в солях); v9 берёт v8 для одной формульной единицы и размещает
  независимые молекулы на ван-дер-ваальсовом расстоянии; v8 перерисовывает
  гомоядерный тример, у которого стороны отличаются менее чем на 3 %.
  `atom_diameter` выводится из нарисованной структуры. Правило ячейки:
  `box_padding >= 5 Å`, `min_cell_size >= 12 Å`; результаты с предупреждением
  CP2K WAVELET (`Density non-zero on the edges of the unit cell`, код выхода
  0) отвергаются везде.
- **Профиль CP2K:** консенсус фиксирует гамильтониан (PBE-D3(BJ),
  базис/потенциал из химии, WAVELET/PERIODIC NONE, правило ячейки/вакуума,
  заряд, правило мультиплетности) и пол качества; мастер выбирает численные
  параметры в рамках `profile_valid`: cutoff 600..800, rel_cutoff 50..100,
  `0 < eps_default <= 1e-10`, `0 < eps_scf <= 1e-5`, max_scf 1..2000,
  box_padding 5..12, min_cell_size 12..24 и белый список ключей решателя, либо
  валидированный финальный SMEAR-профиль (0 < smear_temperature <= 300 K,
  ограниченные mixer/alpha/beta/added_mos; энергия SMEAR включает `-T*S`).
  Профиль по умолчанию: cutoff 600, rel_cutoff 50, eps_default 1e-10,
  eps_scf 1e-5, max_scf 200, box_padding 5, OT DIIS + FULL_SINGLE_INVERSE.
- **Приём результата:** форма/хеш/выплата шаблона, окно base, розыгрыш для
  `geom_version` блока, квота размера, новизна (`NOVELTY_DELTA_ANG = 0.1 Å`),
  детерминированная мультиплетность (`protocol/spin.py`), CP2K из присланного
  состояния с точным профилем заголовка: SCF сходится за **3 шага для OT / 6
  для SMEAR** (`RESTART_VERIFY_SCF` / `RESTART_VERIFY_SCF_SMEAR`), E, силы,
  gap, mag, диполь и прочие наблюдаемые — только из прогона мастера; карта
  изолированных атомов только в первом вычисленном блоке; без WAVELET-
  предупреждения. Coinbase: минимум один обычный `p2pkh`-выход ровно
  `REWARD_VALUE` на адрес шаблона и не более одного другого выхода с остатком
  и комиссиями на сборщика (если адрес воркера совпадает со сборщиком — два
  выхода на него).
- **Деньги:** UTXO, целые единицы (`1 DFT = 1 000 000`), гибридные подписи
  Ed25519 + ML-DSA-65, адреса bech32 `dft1...`, `forkid = block_id(блока 1)` в
  каждой транзакции, `COINBASE_MATURITY = 30`,
  `COINBASE_VALUE = 50 000 000`, `REWARD_VALUE = 25 000 000`. Политики:
  `p2pkh`, `m_of_n` (<= 15 ключей), `timelock`, `hashlock`, `or` (<= 4 веток,
  не более одного `or` на расходуемом пути). UTXO-корни/дерево/доказательства/
  снапшоты — `chain/utxo_commit.py`, `utxo_trie.py`, `snapshot_sync.py`.
- **Выбор ветки и реорг:** работа — `sum n_atoms^3` CP2K-проверенных блоков;
  ветки сравниваются только выше общего предка, сверху вниз, с дешёвым гейтом
  по заявленной работе (без CP2K для более лёгкой ветки) и полной структурной/
  денежной предпроверкой длинной ветки без state-блобов до CP2K или отката;
  абсолютного окна реорга и отдельного сброса newborn/stale нет. Старая ветка
  сохраняется в `rollback.json` и восстанавливается при доказанной лжи.
  Логика — `sync.py`, `reorg.py`, `forks.py`. Отсутствующий state-блоб — вина
  пира (карантин), считается по ветке в ленивом верификаторе.
- **Чекпоинты цепи:** закреплённый список `(forkid, height, block_id)` в
  `chain/checkpoints.py` (`CHECKPOINTS`, верификатор `BLOCK_CHECKPOINT = 4035`)
  позволяет новому мастеру доверять закреплённому префиксу по хешам блоков без
  CP2K и `.wfn`. Функции применения/проверки обязаны быть привязаны к `forkid`
  цепи и никогда не перезаписывать уже локально проверенную запись (§4).
- **Ленивая верификация и статус:** структурный быстрый sync пишет блоки с
  картой `dft_status.json` `seq -> {block_id, verified, source, checked_at,
  reason}`. Пул ленивого верификатора (`lazy_verify.py`) проверяет свежее окно
  (последние `RECENT_WINDOW = 30` блоков, голова первой, новые первыми), затем
  случайные старые высоты; ошибка головы останавливает выдачу шаблонов. Он
  вызывает тот же `accept_peer_block(write=False, verify_dft=True)`. `dft_status`
  различает `verified` (локальный CP2K, доверенный мастер/чекпоинт, ...),
  `is_trusted` (источник `checkpoint` или `trusted:*`), `cp2k_verified` (только
  локальный CP2K; генезис всегда CP2K-claim; легаси-цепь без файла статуса
  заявляет все блоки). Кэш проверенной работы (`verified_cache.py`) привязан к
  `block_id` и fingerprint верификатора.
- **Сложность и время блоков:** расписание консенсуса и правила догона времени
  в `protocol/consensus.py` / коде расписания; проверяйте измерение на блок и
  floor, кэшированные счётчики префикса и разделение догона.

### 2.3 Хранимые данные, восстановление и согласованность

- Файлы цепи в `results/<element>/`: `blocks/NNNNNN_<system>_<n>.zip`
  (`header.json`, `dft.json`, `tx-*.json`), `blobs/<sha>.wfn` (возможно gzip),
  `frames/`, `index.db` (SQLite, пересобираемая), `dft_status.json`,
  `mempool.json`, `workers_history.json`, `failed_ids`/`verified_ids`,
  `rollback.json` / backup ветки, снапшоты, живые логи `master_cp2k/`.
- Атомарные записи и бэкапы (`core/durable.py`, `chain/store.py`,
  `dft_status.py`, `checkpoint.py` в MACE): крах/рестарт не должен оставлять
  полузаписанный блок, статус, индекс, overlay, trust-файл или кошелёк.
- Overlay настроек: `results/config.local.json` и `results/worker.local.json`
  (`core/local_config.py`, `scripts/merge_local_settings.py`,
  `scripts/migrate_local_overlay.py`); отслеживаемые `src/config.json` и
  `src/worker.json` остаются релизными дефолтами. Слияние/обновление сохраняет
  владельца и канонический формат; изменение релизного профиля должно заменять
  устаревший локальный `cp2k_profile`.
- Очистка адресов за двое суток (`peer_cleanup.py`, `master_cleanup.js`):
  недоступные адреса забываются во всех настройках/панели по нормализованному
  `host:port`; loopback и собственный адрес узла никогда не удаляются.
  RFC1918-адреса (`10/8`, `172.16/12`, `192.168/16`) ДРУГИХ узлов — обычные
  пиры и удаляются (закреплено `test/test_peer_cleanup.py` и
  `test/test_master_cleanup.js`; аудит 2026-12-29, Info).
- Результаты шаблонов не финальны, пока `queued`: мастер держит ограниченный
  набор исходов по `template_hash`; `POST /template-result-status` возвращает
  `queued|verifying|written|dropped|rejected|unknown`; воркер сохраняет в outbox
  `pending_verify: true` и опрашивает статус. `finality.py` и `CONSENSUS.md`:
  окончательность следует `verified=true`, включая `checkpoint`/`trusted:*`.
- Бэкапы/снапшоты/GC: правила used/missing/GC блобов, снапшоты, скрипты
  бэкапа (`doc/*/BACKUP.md`), восстановление из `rollback.json`.

### 2.4 Доверенные мастера, CP2K-claim'ы и отмена проверки

- `config.json -> trusted_masters` — локальный операторский список IP/хостов
  (`trusted_masters.py`). Только доверенный источник может заявить CP2K-claim,
  и только на точный `block_id`, который у него есть.
- Транспорт claim: `X-CP2K-Verified: <block_id>` на `/chain/block` (внутри
  sealed-конверта, карта заголовков `h`; в plaintext вырезается),
  `verified=<block_id>` в peer push (push требует sealed-канал), и
  `cp2k_verified` / `block_id` в `/chain/block-meta/{seq}` (только sealed) для
  обновления на цикле ping (`sync.refresh_trusted_claims`). Claim принимается
  только если хост источника в `trusted_masters`, заявленный id равен точному id
  блока, и блок ещё не проверен; принятый claim помечается
  `source = "trusted:<host>"` и **не** является локальным CP2K-claim
  (`cp2k_verified` false). Генезис — всегда CP2K-claim.
- Обновление: ping `PeerLoop` запускает `_kick_trusted_claims` (`main.py`,
  с троттлингом и single-flight); он спрашивает доверенного мастера про самые
  новые непроверенные блоки ограниченной пачкой (`TRUSTED_CLAIM_BATCH = 30`).
  Ответ 429 от пира тихо останавливает проход. Claim на другой block_id на той
  же высоте не должен ничего ни помечать, ни отменять.
- **Отмена:** когда trusted-claim помечает блок проверенным, пока этот узел ещё
  считает тот же точный блок в CP2K (ленивый верификатор или приём ветки/пира),
  `verify_cancel.py` отменяет запуск по точному `block_id`:
  `peer_blocks.accept_peer_block` выполняет CP2K-recompute внутри
  `verify_cancel.scope(block_id)`; `sync.refresh_trusted_claims` и путь
  `trusted_now` вызывают `verify_cancel.cancel(bid)`; обёртка верификации
  мастера прокидывает thread-local событие отмены в
  `cp2k_verify.verify_state_from_wfn`, который передаёт его в основной и gap-
  прогоны CP2K (`run_cp2k_with_live_log(cancel=...)`, SIGKILL ребёнка).
  Отменённый прогон возвращает `{ok: False, cancelled: True}` — без вердикта,
  без карантина пира, без system-бэкоффа; предварительно отменённый прогон не
  должен запускать CP2K; уже доверенный блок вообще пропускает CP2K (локально
  CP2K-проверенный блок всё равно пересчитывается при смене fingerprint
  верификатора). Claim на другой `block_id` (например, блок ветки на той же
  высоте) не должен менять ничего.

### 2.5 Транспорт, видимость и secure-клиенты

- Вне loopback транспорт узла — X25519 → HKDF-SHA256 → AES-256-GCM с AAD
  (from/to/method/path/ts), replay guard (доли known/stranger), подписанный
  `/secure/hello`, transport-ключ узла в `<results>/node/<role>-<name>.json`
  (0600), отдельный от seed кошелька; TOFU-пины в `results/*_trust.json` и
  явные пути re-pin (master-cli, worker trust, панель). `/submit-state` —
  единственный потоковый путь без конверта, защищён одноразовым тикетом или
  loopback. `/state-ticket` требует шифрование.
- **Публичные plaintext-чтения:** блоки — публичные данные.
  `/chain/header/{seq}`, `/chain/block/{seq}`, `/chain/block-meta/{seq}`,
  `/chain/blob/{sha}` и запросы мемпула `/tx/mempool`, `/tx/by-id/{txid}`
  читаются по plaintext с любого адреса, чтобы кошелёк мог синхронизировать
  цепь и видеть pending-транзакции без шифрования. Вне sealed-канала
  `X-CP2K-Verified` вырезается, а `cp2k_verified` в JSON — false.
  `require_secure_reads` по умолчанию **false**; установка true (или
  `MASTER_REQUIRE_SECURE_READS=1`) — опциональное ужесточение, закрывающее
  `/tx/mempool` и `/tx/by-id` для не-loopback plaintext кодом 426, при этом
  блоки/заголовки остаются публичными.
- **Sealed-ответы:** `SecureASGIMiddleware` собирает и шифрует внутренний
  ответ; `http.response.pathsend` скрыт от внутреннего приложения, поэтому
  Starlette `FileResponse` стримит через `http.response.body`, а сырое
  pathsend-сообщение читается защитно с лимитом `RESPONSE_MAX_BYTES` (413 при
  превышении, 500 при нечитаемом файле); `inner_receive` после тела запроса
  блокируется до завершения ответа (uvicorn объявляет ASGI spec 2.3, и
  FileResponse следит за `receive()` на disconnect). 401/426 возвращаются
  обычными внешними HTTP-ошибками, не конвертом. Лимиты: `CONVERT_BYTES_PER_MIN
  = 512 MiB/мин`, `CONVERT_MAX_BYTES` под base64 64 MiB zip, `RESPONSE_MAX_
  BYTES = 128 MiB`, `PREAUTH_BYTES_PER_MIN`, лимиты на маршруты.
- **Secure-клиенты (`secure_clients`):** статические X25519-ключи (64 hex)
  панелей/обменников. Это известные отправители replay-guard с доступом только
  к read-only GET allowlist (`EXCHANGE_READ_PATHS`/`PATTERNS`: `/secure/hello`,
  `/chain/height`, `/chain/header/N`, `/chain/block-meta/N`, `/chain/block/N`,
  `/chain/blob/SHA`, `/tx/mempool`, `/tx/by-id/TXID`, `/utxo/snapshot`,
  `/utxo/proof`, `/peers`), с per-key бюджетом `EXCHANGE_BYTES_PER_MIN = 2
  GiB/мин` и `rate_key = "exchange:<hex>"`; `/tx/submit` в разрешённый набор
  не входит. Ключи берутся из `config.json`, `MASTER_SECURE_CLIENTS` или
  операторского overlay (`results/config.local.json`).
- **Управление ключами (admin/панель):** `GET/POST/DELETE
  /admin/secure-clients` (loopback или admin token) валидирует
  `^[0-9a-f]{64}$` после trim/lower-case, отклоняет дубли (409) и env-ключи
  (409 при удалении), обновляет живой `CONFIG["secure_clients"]`, сохраняет
  через `persist_value` в overlay и пишет лог `admin.secure_client_added/
  removed`. Эндпоинты панели `/api/master/secure-clients` (GET/add/remove)
  используют живой admin API, если мастер отвечает, иначе правят тот же
  overlay; карточка панели показывает env-ключи только для чтения;
  некорректный/дублирующий ввод — явная ошибка, ничего не меняется. Guard'ы
  admin token/loopback (`http/guards.py`): `/admin` и `/admin/*`; proxy-
  заголовки игнорируются; без `?token=`.
- Видимость и побочные эффекты: проверьте, может ли любой plaintext- или
  неаутентифицированный маршрут менять состояние, тратить бюджет, утекать
  CP2K-claim или служить SSRF/релеем.

### 2.6 Кошелёк

- Хранилище ключей: Argon2id + ChaCha20-Poly1305, AAD привязан к адресу;
  политика пароля 12+ символов; адреса `dft1...`, HD-импорт/экспорт,
  бэкап/восстановление, переименование, смена пароля, режим reward-address без
  ключей кошелька.
- Локальное представление и окончательность денег: кошелёк держит
  `results/.wallet/chain/<system>` (локальные блоки — hardlink, хвост
  скачивается с доступных мастеров); тела мемпула кэшируются в
  `results/.wallet/mempool.json`; опросы мемпула и мастеров параллельны и
  ограничены. Политика `dft_finality` (`src/wallet.json`: `block` по умолчанию /
  `warn` / `off`) использует `chain/finality.py` поверх `dft_status.json`; при
  `block` монета финальна, только если её блок и предки до генезиса непрерывно
  проверены; выше — `awaiting_dft`, не зачисляется и не тратится. Проверьте,
  что от этой локальной политики не зависит ни одно правило консенсуса.
- **Sealed-канал кошелька (`wallet/transport.py`):** все обращения кошелька к
  мастерам (`sync.py`, `remote.py`, `web.py`, `core.py`: height, header,
  block, mempool, tx/by-id, tx/submit) идут через `SecureClient` (X25519 +
  AES-GCM). У кошелька свой transport-ключ в `results/node/wallet.json` (0600,
  не выводится из seed кошелька). X25519-ключ каждого мастера пинится при
  первом контакте в `results/wallet_trust.json` (TOFU); смена ключа даёт
  `SecureError` и никогда не откатывается в plaintext; мастер без
  `/secure/hello` (404/405/501) читается по plaintext только до появления
  пина; после пина сломанный hello не должен давать даунгрейд. `webwallet.py
  info` отдаёт блок `transport` (`sealed`, `trust_file`, `node_key_file`,
  `pins`). Первый контакт остаётся TOFU (оператор сверяет отпечатки вне
  канала); публичные plaintext-чтения для остальных клиентов сохранены по
  замыслу.
- Панель/CLI кошелька: JSON-адаптер `src/wallet/webwallet.py`, переменные
  окружения для пароля/фразы, список мастеров из CLI/конфига, ограниченный
  таймаут мёртвого мастера, отправка всем мастерам параллельно (список
  принявших переживает мёртвого мастера), детали транзакций и мемпул; никаких
  секретов в выводе/логах.

### 2.7 Панель, управление процессами, настройки и обновления

- Панель (`src/webserver/`) — Node-процесс в контейнере: сессионная/cookie-
  аутентификация, политика пароля 12 символов (пароль кошелька отдельно),
  CSRF/сессии, область статики, TLS 8443/HTTP на loopback, семантика
  `PANEL_BIND`; XSS-экранирование всех внешних строк (`esc`/`t`), без
  небезопасного HTML. Менеджер процессов (`procs.js`, `pidstate.js`): один
  мастер и один MACE pipeline одновременно (панельный или подхваченный из
  `/proc`), блокировка полей и отказы API, остановка по дереву PID, зомби,
  реестр процессов/логи.
- Белый список настроек мастера (`MASTER_VISIBLE`): только операторские
  настройки мастера; trusted masters, `secure_clients`, `require_secure_reads`,
  verbose CP2K, таймауты, system и т.п. Сохранение настроек при работающем
  мастере запрещено; настройки пишутся в `results/config.local.json`, а не в
  отслеживаемые файлы. Trust-операции (ключи доверенных клиентов, ключи узла,
  peer trust, rekey) обязаны валидировать, сохранять и аудитировать; форма/API
  панели не должны быть путём traversal, инъекции команд, произвольной записи
  файлов или повышения привилегий через контейнер.
- Недавние функции панели — такие же полноценные поверхности для аудита:
  карточка и эндпоинты secure-clients; вкладка MACE (start/stop,
  **Pause/Resume**, таблица финальных CP2K-прогонов с **Retry**, ошибки строк,
  live-номер шага CP2K из самого свежего `.out`/`MAX_SCF`; `/api/mace/pause`,
  `/api/mace/final`, `/api/mace/retry`, файл очереди ретраев) и просмотр лога
  MACE; отпечатки ключей узла; проверка обновлений
  (`GET /api/update/check?force=1`) и поток обновления по подписанному тегу.
- Обновления/эксплуатация: `scripts/panel_update.sh`,
  `scripts/update_remote.sh`, `run.sh`: проверка подписанного тега до остановки
  ролей, слияние overlay сохраняет локальные настройки/владельца/канонический
  формат, роли восстанавливаются только после успешного обновления, ненулевой
  код выхода при сбое любого сервера, SSH-ключ в 0600 temp-файле с trap-
  очисткой, `BatchMode=yes`, `ConnectTimeout`, без секретов в логах;
  `make update`.
- Приоритет локального воркера: `X-Local-Token` совпадает с 0600
  `<results>/node/local_worker.token`; proxy-заголовки отвергаются по факту
  наличия; loopback сам по себе не доказывает «своего» воркера; локальные
  результаты проверяются CP2K как любые другие; локальный воркер удерживается
  занятым до одной попытки верификации.

### 2.8 Внепротокольные инструменты рядом с протоколом

- **Лёгкий клиент** (`mace_pipeline/light/`): читает кадры из цепи/кэша;
  структурное «доверие по хешу» должно отличаться от физической проверки
  (`physics_verified`); он не должен заявлять CP2K-проверенную работу без
  verified-статуса.
- **Метрики** (`core/metrics.py`, `scripts/paper_metrics.py`): NDJSON
  append-only, границы полей/строк, ротация, строгий JSON, без path traversal
  через element/struct_id; метрики локальны.
- **MACE pipeline** (`mace_pipeline/run_mace.py`, `search.py`, `final_dft.py`,
  `checkpoint.py`, `mace_control.py`, `final_dft_minima.py`,
  `xyz_to_html.py`, `light/`): внепротокольный операторский инструмент —
  обучает модель MACE на принятых кадрах цепи, ищет минимумы и запускает
  финальный CP2K по релаксированным структурам. Проверять: атомарные
  чекпоинты (`mace_state_<system>.json` + `.bak`) и резюм после краха; флаг
  паузы (`mace_pause_<system>.flag`, Pause/Resume в панели, ожидание на
  границах этапов, SIGSTOP/SIGCONT дочернего CP2K и исключение времени паузы
  из таймаута CP2K); очередь ретраев (`mace_retry_<system>.json`) и
  `--retry-final`; `RETRY_LADDER` (restart FULL_ALL → CG 2PNT → SMEAR-
  подготовка → smear finalize → CG 3PNT → consensus; ограниченные шаги/время;
  меняется только путь решателя, гамильтониан нет); несшедшийся SCF (MAX_SCF
  без "SCF run converged") — провал, включая легаси-записи без
  `scf_converged` (поиск по project JSON/логу CP2K) и историю попыток;
  таблица прогресса/шага в панели экранирует все строки и отдаёт только
  настроенные пути; пауза/ретрай/пути MACE не могут читать секреты, писать
  вне проекта/каталога вывода или влиять на мастера/кошелёк/консенсус.
- **Скрипты/утилиты** (`run.sh`, `panel.sh`, `scripts/*`, цели `make`):
  quoting/инъекции аргументов, symlink/temp-гонки, права файлов, trap'ы,
  бэкапы/восстановление, допущения контейнера.

### 2.9 Справочные документы

`doc/en/{ARCHITECTURE,THREAT_MODEL,FORMAT,CONSENSUS,WHITEPAPER,MEASUREMENTS,
RUNBOOK,BACKUP,PUBLISHING,AUDIT,CHANGELOG,QUICKSTART}.md` (и их русские
версии). Документация может отставать от кода; проверяйте код.

## 3. Где смотреть

- Репозиторий: `/home/papa/cp2k-mace-project-zerotrust` (WSL); всё запускать в
  runtime-контейнере, монтирующем его в `/workspace` (например,
  `cp2k-mace-cpu` или `cp2k-mace-cpu-312`; смотрите `docker ps`). Панель —
  Node-процесс; мастер/воркер — Python-процессы; тесты в `test/`.
- Раскладка: слоёный `src/dftnet/` (`core` -> `protocol` ->
  `chain`/`transport` -> `wallet` -> `worker`/`master`; проверяется
  `test/test_imports.py`). Точки входа: `src/master/main.py`, `startup.py`,
  `master-cli.py`; `src/worker/template_worker.py`, `worker-cli.py`;
  `src/wallet/{wallet,webwallet}.py`; `src/webserver/index.js`, `reqHandler.js`,
  `procs.js`, `views/pages/index.ejs`.
- Модули мастера: `master/templates.py`, `template_service.py`,
  `template_wiring.py`, `verification.py`, `acceptance.py`, `blocks.py`,
  `workers.py`, `states.py`, `state_quota.py`, `quotas.py`, `rate.py`,
  `blobs.py`, `mempool.py`, `peer_blocks.py`, `sync.py`, `reorg.py`, `forks.py`,
  `push.py`, `lazy_verify.py`, `snapshot_sync.py`, `checkpoints.py`,
  `dft_status.py`, `verified_cache.py`, `trusted_masters.py`, `verify_cancel.py`,
  `peer_http.py`, `peerloop.py`, `tx_pull.py`, `tx_gossip.py`, `http/*`.
- Модули воркера: `worker/{template_client,template_runner,template_http,
  template_compute,runner,client,cp2k,cp2k_input,cp2k_run,cp2k_verify,cp2k_log,
  scf_ladder,scf_canary,profile_policy,status,wfn}.py`.
- Цепь/протокол: `protocol/{consensus,template,geometry,geometry_v301,
  geometry_v8,geometry_v9,block,tx,wire,hashing,fingerprint,spin,genesis,pq}.py`,
  `chain/{blocks,verify,novelty,schedule,checkpoints,utxo_commit,utxo_trie,
  index,index_db,queries,files_views,store,finality,genesis,blob*}.py`.
- Транспорт/кошелёк: `transport/{secure,client,http,identity,seen,selfinfo}.py`,
  `wallet/{core,file,hd,mnemonic,remote,scan,settings,store,sync,transport,views,
  web}.py`.
- Рядом с протоколом: `mace_pipeline/` (все модули, включая `light/`),
  `core/{metrics,local_config,local_token,durable,paths,reasons,netpolicy}.py`,
  `scripts/*`, `run.sh`, `panel.sh`.
- JS/статика панели: `src/webserver/{auth,config_overlay,config_text,constants,
  i18n,known_masters,mace_report,master_cleanup,pidstate,presets,procs,
  reqHandler,secure_clients,update}.js`, `views/pages/index.ejs`,
  `static_pages/*`, `views/*.ejs` если есть.
- Тесты и проверки (числа — снимок 2026-12-29, они дрейфуют; перезапустите и
  запишите свои): `test/check_project.py --no-cp2k` (PASS=126 на этом снимке),
  полный CP2K `check_project.py`, `test/attack_suite.py`,
  `test/test_zero_trust.py`, `test/test_secure.py`,
  `test/test_secure_exchange.py`, `test/test_trusted_masters.py`,
  `test/test_verify_cancel.py`, `test/test_wallet_sync.py`,
  `test/test_wallet_sealed.py`, `test/test_wallet_mempool.py`,
  `test/test_wallet_send_masters.py`, `test/test_lazy_parallel.py`,
  `test/test_reorg_window.py`, `test/test_work_gated_branch.py`,
  `test/test_branch_rollback.py`, `test/test_checkpoints.py`,
  `test/test_local_finality.py`, `test/test_scf_ladder.py`,
  `test/test_worker_resume.py`, `test/test_v301_{client,service,runner,
  templates,protocol,block,audit,route,compute}.py`,
  `test/test_audit_fixes.py`, `test/test_verified_cache.py`,
  `test/test_peer_cleanup.py`, `test/test_master_cleanup.js`,
  `test/test_secure_clients.js`, `test/test_one_master.js`,
  `test/test_one_mace.js`, `test/test_mace_{report,checkpoint,selection,
  validation,search,analysis}.py`, `test/test_mace_final.js`,
  `test/test_mace_retry.py`, `test/test_logs.py`, `test/test_architecture.py`,
  `test/test_docs.py`, `test/test_types.py` (myPy может отсутствовать в
  runtime-образе и печатать SKIP; это непроверенный пункт, а не PASS),
  `ruff check src test` (может отсутствовать в runtime-образе; запускайте в
  dev/CI и фиксируйте результат).

## 4. Инварианты, которые должны выполняться (нарушения — находки)

1. **Числа — от мастера:** E, силы, gap, mag, диполь, заряды и прочие
   наблюдаемые — только из собственного CP2K-прогона мастера из присланного
   состояния; телеметрия воркера — только лог.
2. **Геометрия — розыгрыш шаблона** для `geom_version` блока;
   `template_hash` покрывает system, composition, dim, n_atoms, nonce, base,
   worker_address, geom_version и весь `cp2k_params`; `base` в пределах 10
   блоков; структуру не выбирает воркер.
3. **Блок пишется только после прохождения физики на этом узле** (кроме блока,
   явно принятого по claim доверенного мастера или по forkid-привязанному
   чекпоинту): SCF сходится за 3 (OT) / 6 (SMEAR) шагов с точным профилем
   заголовка, без WAVELET-предупреждения, и блоб становится «used» только по
   проверенному блоку.
4. **Правила доверенного claim:** заявлять может только источник из
   `trusted_masters`; claim должен прийти по аутентифицированному каналу
   (sealed-конверт / push-блок; никогда из подделанного plaintext-заголовка),
   совпадать с точным `block_id`, не помечать другой block_id на той же высоте
   и записываться как `trusted:*`, а не как локальный CP2K-claim. Генезис —
   всегда CP2K-claim; легаси-цепь без `dft_status.json` заявляет свои блоки.
   Trusted-claim на точный блок останавливает локальный CP2K-пересчёт этого
   блока (ребёнок убит, cancelled-вердикт, без вины пира), а claim на другой
   block_id на той же высоте не меняет ничего; локально CP2K-проверенный блок
   не пропускается молча при смене fingerprint верификатора.
5. **Одна единица работы оплачивается один раз:** дедупликация по template
   hash/fingerprint структуры до CP2K; ровно один обычный `p2pkh`-выход
   `REWARD_VALUE` на адрес шаблона; не более одного остаточного выхода на
   сборщика.
6. **Приём заряжается** (квоты воркера/IP/узла, new-key pool) после дешёвых
   проверок и до CP2K; загрузка состояния заряжает квоту до первого байта;
   `queued` у результата шаблона не финален; история пишется по шаблонным
   блокам и переживает пропажу файла через backfill из цепи; историю нельзя
   сбросить пересозданием воркера или удалением файла.
7. **Деньги — целые;** эмиссия, зрелость и расписание — консенсус;
   `utxo_root` совпадает с множеством после каждого блока; каждая транзакция
   несёт `forkid`.
8. **Выбор ветки — только по CP2K-проверенной работе**, выше общего предка,
   сверху вниз, с одним work gate для длинных/newborn/stale/adult веток (без
   абсолютного окна), дешёвым гейтом без CP2K для лёгкой ветки, полной
   структурной предпроверкой длинной ветки, откатом только после выигрыша по
   работе, восстановлением `rollback.json` при доказанной лжи, карантином пира
   за отсутствующий блоб с подсчётом по ветке. Локальная окончательность денег
   следует непрерывному проверенному префиксу при `dft_finality=block` и не
   меняет консенсус.
9. **Admin API — loopback или токен**, proxy-заголовки не доверенные, транспорт
   вне loopback зашифрован, `/submit-state` — только тикет/loopback,
   transport-ключи узла отдельны от ключей кошелька и не выводятся из его seed.
   Loopback сам по себе не доказывает своего воркера: приоритет требует loopback
   И совпадающего `X-Local-Token` (0600 секрет, fail closed, proxy-заголовки
   отвергаются по наличию); все результаты, включая локальные, CP2K-проверяются
   мастером; локальный воркер удерживается занятым до одной попытки проверки.
10. **Публичные данные vs sealed-claim'ы:** блоки, заголовки, block-meta,
    блобы и мемпул — публичные plaintext-чтения; `X-CP2K-Verified` и
    `cp2k_verified` никогда не отдаются и не принимаются вне sealed-канала
    (заголовок вырезан, JSON false); `require_secure_reads` — опциональное
    закрытие только mempool-маршрутов кодом 426. Sealed-ответы не теряют байты
    (FileResponse pathsend обработан, стриминг полный, 413/500 корректны, нет
    дедлока на receive drain). Ключи `secure_clients` валидируются, применяются
    к живому мастеру, сохраняются в overlay, env-ключи нельзя удалить;
    exchange-ключ получает только read-only allowlist и per-key бюджет; удаление
    ключа отзывает доступ (сразу или как задокументировано для остановленного
    мастера).
11. **Sealed-канал кошелька:** свой X25519-ключ узла кошелька не выводится из
    seed кошелька; ключи мастеров TOFU-пинятся в `wallet_trust.json`; смена
    ключа — отказ (`SecureError`) без plaintext-даунгрейда; легаси-мастер без
    `/secure/hello` читается по plaintext только до появления пина; после пина
    сломанный hello не может дать даунгрейд; представление цепи, мемпул, детали
    транзакций и отправка кошелька идут через этот канал; ограничение TOFU на
    первом контакте задокументировано и проверяемо вне канала.
12. **Никакого неограниченного потребления ресурсов:** тело, блок, блоб,
    состояние, архив, реорг, поиск ветки, дедлайн CP2K, отмена, пул ленивого
    верификатора, кэши очередей, файлы ретрая/паузы MACE и логи ограничены;
    пир/запрос не может заставить обратиться к произвольному URL (SSRF/
    `netpolicy`, включая встроенный IPv4), прислать огромное тело, zip-бомбу
    или бесконечный пересчёт; редиректы не выполняются, DNS резолвится один раз
    в проверенный адрес; в template service и ленивом верификаторе нет lock'а
    поверх CP2K.
13. **Идентичность цепи — `block_id` генезиса;** другой генезис — другая сеть;
    `forkid` связывает транзакции, блоки и чекпоинты; чекпоинт чужого forkid
    отвергается; `apply_status` никогда не перезаписывает проверенную запись
    данными checkpoint/trusted.
14. **Кривые данные не выходят из verdict-функции исключением:** огромные
    целые, не-объектные элементы транзакций, нестроковый `txid`,
    `NaN`/`Infinity` (отвергаются при разборе JSON), плохие значения профиля,
    неверный тип `version` (`8.0` вместо `8`) дают кодированные проблемы
    (`TX_SHAPE`, `TX_TXID`, `DFT_NUMBER`, `BLOCK_COMPOSITION`,
    `BLOCK_GEOMETRY`, `TEMPLATE_SHAPE`, ...), а не HTTP 500 или сломанный цикл;
    стоимость ограничена.
15. **Мультиплетность — консенсус** (`effective_multiplicity`), не переопределение
    конфига; пир пересчитывает с multiplicity, charge, composition и chemistry
    из заголовка.
16. **Восстановление согласовано:** крах/рестарт посреди записи блока,
    статуса, применения чекпоинта, результата шаблона, реорга/откката,
    обновления, смены secure-ключа, изменения wallet trust или чекпоинта/
    паузы/ретрая MACE оставляет узел либо в старом, либо в новом валидном
    состоянии; сделанная работа не теряется; устаревшее «queued»/«running»/
    «verified» не переживает откат или GC (пропавший `.wfn` понижает блок и
    возвращает его в очередь проверки).
17. **UI/API оператора не пересекает границы доверия:** формы/эндпоинты панели
    не могут читать/писать вне проекта или разрешённых каталогов, внедрять
    shell-аргументы в подпроцессы (master/worker/wallet/MACE/update), обходить
    блокировки процессов (один мастер, один MACE), ослаблять аутентификацию/
    CSRF/XSS, а пути обновления/восстановления не теряют локальные overlay-
    настройки и не останавливают роли до проверки.
18. **Внепротокольные инструменты остаются вне консенсуса:** MACE/лёгкий
    клиент/метрики/скрипты не меняют правила консенсуса, не обходят CP2K-
    верификацию, не раскрывают секреты кошелька/мастера, а их локальные
    заявления (`physics_verified`, финальные CP2K-результаты, счётчики шагов)
    честны и ограничены.

## 5. Что проверять

### 5.1 Деньги и консенсус
Форма/эмиссия/комиссии/зрелость coinbase, невозможность спрятать или заморозить
награду воркера через `or`/`timelock`/`m_of_n`; переводы: целые, отрицательные/
NaN/переполнение, двойная трата в/между блоками, отсутствующие/чужие/
повторные подписи, гибрид Ed25519 + ML-DSA-65, привязка `txid`, `forkid`,
witness; политики (`m_of_n <= 15`, `timelock`, `hashlock`, `or <= 4`, один
`or` на путь), гонка HTLC claim/refund; кривые формы → кодированные проблемы;
правила выбора ветки/реорга (только проверенная работа выше предка, сверху
вниз, предпроверка, byte binding, откат/восстановление, карантин за
отсутствующий блоб по ветке, пересборка индекса); квота размера и учёт
новизны/резервов; детерминированная мультиплетность; расписание сложности/
догон времени; чекпоинты (привязка к forkid, высоты, отсутствие утечки
CP2K-доверия, взаимодействие с реоргом/откатом/GC); правила claim генезиса;
история/квоты воркеров.

### 5.2 Заголовок, хеши, сериализация
Наборы полей заголовка (23/26), вычисление `block_id` совпадает с содержимым
заголовка, `tx_root`, `utxo_root`, `dft_sha256`, `state_path ==
blobs/<sha>.wfn`, обработка `geom_version`, канонические координаты/числа,
`TX_VERSION` строго int, строгость JSON, огромные числа, дубли полей/ключей при
разборе, неоднозначность wire-формата; `validate_header` vs пути разбора блока;
лёгкий клиент/снапшоты используют те же правила.

### 5.3 Приём DFT (ядро доверия)
- `verification.py` / `acceptance.py` / `cp2k_verify.py`: вход строится из
  конфига мастера + профиля заголовка (никогда из значений воркера);
  границы `profile_valid` и пол; рестарт из присланного WFN; подтверждение
  чтения restart (`check_restart_reading`,
  `require_restart_read_confirmation`); счётчики NAO/колонок; сходимость 3/6
  шагов; обработка `IGNORE_CONVERGENCE_FAILURE`; WAVELET-предупреждение;
  энтропийный член SMEAR и added MOs; допуски энергии/сил/наблюдаемых; карта
  изолированных атомов только в первом вычисленном блоке; канонический WFN;
  gap-проход (`_gap_spectrum`) и его отмена.
- Путь отправки воркера: тикет/сессия/квота состояния, размер/sha потока,
  структурные проверки WFN, квота/возврат/гонка состояния, отказ мусора до
  CP2K, никакого trusted-local вердикта; локальный токен — только приоритет.
- Путь пересчёта пира: профиль/химия/заряд/мультиплетность из заголовка, хит
  кэша проверенной работы привязан к `block_id` + fingerprint верификатора,
  инвалидация кэша (build/profile/tolerance) и отравление кэша, сбой записи в
  кэш, структурные проверки `accept_peer_block` при `structure_checked=True`,
  материализация/распаковка блоба, допуски, карантин только при доказанной лжи,
  cancelled-прогон не винит пира.
- Trusted claim/отмена: источник claim (`X-CP2K-Verified` / `verified=` /
  block-meta — sealed vs plaintext), точный id и доверенный IP, пачка/429/
  бэкофф обновления, гонка claim с локальной проверкой и отменой (точный id,
  отмена только своего id, пропуск запуска при предварительной отмене,
  пересчёт локально проверенного блока при смене fingerprint), claim генезиса,
  поведение легаси без статуса, семантика `cp2k_verified` vs `is_trusted` vs
  `is_verified` и её согласованность в HTTP-ответах, push-заголовках и push-
  URL.
- `verify_cancel.py` / `lazy_verify.py`: очистка реестра scope при исключении,
  несколько параллельных проверок одного block_id, отмена gap-прохода и
  основного прогона, реапинг убитого ребёнка, отменённый прогон не считается
  в transient/retry, отсутствие утечек temp/логов, изоляция thread-local между
  параллельными acceptor/ленивым верификатором/проверкой веток, невозможность
  отменить несвязанный блок на той же высоте.

### 5.4 Сеть, транспорт, администрирование, панель
- Конверт: привязка AAD (from/to/method/path/ts), seal/open, replay nonce/ts,
  подмена шифртекста, смена ключа, подпись `/secure/hello`, разделение ключей
  узла, TOFU и re-pin, `/state-ticket` и `/submit-state` (TTL/одноразовость/
  отсутствие раскрытия сессии), буферы/лимиты, расхождение часов, непустое
  тело.
- Публичные чтения и sealing: доступность plaintext `/chain/header`,
  `/chain/block`, `/chain/block-meta`, `/chain/blob`, `/tx/mempool`,
  `/tx/by-id` и отсутствие утечки CP2K-флага; `require_secure_reads` по
  умолчанию false и opt-in true (426 только mempool-маршруты),
  `MASTER_REQUIRE_SECURE_READS`; sealed FileResponse/pathsend/стриминг/HEAD/
  Range, дедлок/порядок receive drain, обработка too_big/read_error, plain-
  ответы 401/426, карта заголовков `h`.
- `secure_clients` / exchange-ключи: валидация (64 hex, trim/lower, дубль,
  пусто), неизменяемость env-ключей, живое обновление провайдера (решение
  `exchange` на каждом запросе), сохранение overlay и права, аутентификация
  admin API (loopback/token, утечка токена, proxy-заголовки), поведение
  карточки/API панели (живой/остановленный мастер), обход read-only allowlist
  (нормализация пути, метод, query, регистр, слэш, URL-encoding), корректность
  per-key бюджета, взаимодействие общих IP/бакетов, отзыв ключа, доступность
  endpoint'а ключей узла, аудит-лог (`log.event`, без секретов).
- P2P: нормализация URL/SSRF (`netpolicy`, IPv4-mapped/6to4/Teredo/NAT64/
  compatible, редиректы, DNS rebinding, свой адрес по transport-ключу),
  лимиты gossip/кандидатов, подписанный hello, 429/баны/кулдауны пиров, лимиты
  push/pull/sync/reorg, привязка push `state_path` и verified claim, лимиты
  gossip/pull мемпула, утечки информации `/peers`/`/get_masters`, очистка
  адресов за двое суток (нормализация `host:port`, защита loopback/своего
  узла; RFC1918-пиры удаляются,
  trust-списки панели), лимиты блоков/файлов/путей в sync.
- Admin и панель: аутентификация и побочные эффекты всех `/admin/*` (status/
  config/peers/trust/keys/secure-clients/passwd/balances/sync/node-keys);
  маршруты панели (start/stop/reset, сохранение config, trust/ключи узла,
  secure-clients, MACE plan/run/stop/pause/final/retry/report, update check/
  run, логи, подпроцессы кошелька); сессии/CSRF/политика пароля; adoption
  процессов/PID reuse/symlink/log path safety; блокировки полей и серверное
  правило один мастер/один MACE; whitelist настроек и слияние overlay; force-
  флаг проверки обновлений и проверка подписи тега; quoting и безопасность
  temp/прав в скриптах; `run.sh`, `panel_update.sh`, `update_remote.sh`;
  отсутствие секретов в логах/истории/env.

### 5.5 Доступность и лимиты
JSON/zip-бомбы, степень сжатия, огромные тела, лимиты блока/состояния/блоба/
архива/снапшота, `incoming` trim, GC блобов; `/submit-state` — квота один раз,
гонки/возвраты/пустое/таймаут; флуд регистраций (`max_registered_workers`,
`max_workers_per_address`, окно на IP), Sybil/new-key/history pool; лимиты
предложений шаблонов; count/bytes/вытеснение по комиссии/замена мемпула; таймауты
CP2K/дедлайны/слоты верификации/запас памяти (`memory.py`), отмена и
SIGSTOP/пауза; пул/бэкофф ленивого верификатора; троттлинг обновления
trusted-claim и DoS повторными claim; пачки/таймауты sync кошелька; чекпоинт/
пауза/очередь/лесенка ретраев MACE — ограниченное время и диск; ротация и права
логов/метрик; исчерпание диска/swap/RAM удалённым или локальным вводом.

### 5.6 Экономика и внепротокольный рынок
Комиссия/подтверждения/зрелость перевода, атомарность/двойная трата при
реорге, доказательство выполнения (`block_id + dft.json + подписи`) достаточно
для сопоставления платежа и кадра, никаких обещаний escrow, награду нельзя
украсть/заморозить сборщиком/мастером, нет переэмиссии, реорг не оставляет
неоплаченные кадры, Sybil-квоты, масштаб (n=2..2000, 10^5 блоков, много
мастеров), HTLC swap hashlock+or+timelock, preimage только в claim, возврат
после timelock, гонка claim/refund, защита от replay через `forkid`.

### 5.7 Файлы кошелька, хранение ключей и sealed-канал
Argon2id + ChaCha20-Poly1305, AAD-привязка к адресу, неверный пароль,
подделанный файл/seed, бэкап/восстановление, смена пароля, переименование/
удаление, права файлов, бэкапы не в git, режим reward-address; sync
представления кошелька (локальный seed, хвост, правила fork/пересборки,
MAX_NEW_BLOCKS, структурная непрерывность, отсутствие заявлений о проверке
подписей/DFT), кэш мемпула, локальная окончательность (`dft_finality=block|
warn|off`, `awaiting_dft`, без изменения консенсуса), fan-out отправки;
**sealed-канал:** путь/0600/не из seed кошелька для ключа узла, TOFU-записи и
права `wallet_trust.json`, документирование первого контакта/TOFU и re-pin,
`SecureError` при смене пина без plaintext-отката, legacy-откат 404/405/501
только до пина (без даунгрейда после пина), все запросы к мастерам через
sealed-клиент (`sync`, `remote`, `web`, `core`) и недостижимость plaintext-
отката после пина, отсутствие секретов в `info` transport, инъекции аргументов
CLI/подпроцессов кошелька, обработка env пароля/фразы, XSS/экранирование
вкладки кошелька.

### 5.8 Внепротокольные части рядом с протоколом
Лёгкий клиент: доверие по хешу vs физика; метрики: границы/ротация/строгий
JSON/безопасность путей; MACE (состояние/чекпоинт/резюм, путь и права флага
паузы, SIGSTOP/SIGCONT и взаимодействие с таймаутом, очередь и корректность
лесенки ретраев, сверка несшедшегося SCF/легаси в final_dft, проверки кэша,
XSS таблицы/шага в панели и ограничения путей, CLI-аргумент `--retry-final`,
подпроцессы, лимиты ресурсов, отсутствие общих секретов/изменений консенсуса);
скрипты, бэкапы, миграция, `merge_local_settings.py`, `paper_metrics.py`,
инструменты обновления; QCD/другие инструменты, если есть.

### 5.9 Практическая окончательность, двойная трата и ленивая проверка
Ветка ранжируется только по CP2K-проверенной работе выше общего предка,
строгое превосходство сверху вниз; лёгкая ветка отвергается дешёвым гейтом без
CP2K; длинная ветка — структурная предпроверка + byte binding; восстановление
`rollback.json`; свежее окно и случайная история ленивого верификатора,
приоритет свежей головы, `MAX_TRANSIENT_TRIES` по ветке, без неограниченного
окна на seq; правила непрерывного префикса локальной окончательности, обрыв
префикса при пропуске/чужом id, `available_utxos(max_utxo_height)`,
`dft_finality` `block|warn|off`, `awaiting_dft` в web/CLI/views, отсутствие
обхода через push/начальный sync/claim; префикс чекпоинта (привязка к forkid,
никогда не перезаписывает verified); trusted-claim'ы (доверенный IP, точный
id, не распространяется как CP2K-claim, нельзя внедрить plaintext-claim,
отмену нельзя использовать для DoS проверки другого блока); оценка
time-to-finality и цены атаки.

### 5.10 Свежие гипотезы и сквозные злоупотребления
Исходите из активов и задавайте сквозные вопросы, например: вредоносный пир
или MITM на публичных plaintext-данных; гонка trusted-claim с локальной
CP2K-отменой или реоргом; украденный/отозванный ключ `secure_clients` или
сессия панели; правка trust-файла/пина кошелька; крах во время реорга/
чекпоинта/overlay/обновления/ретрая MACE; symlink или path traversal через
config, имя element/system, struct_id, лог или файлы MACE; переменные
окружения (`MASTER_*`, `CP2K_*`, `WORKER_*`, `WEBUI_*`); гонка элементов
панели (пауза/ретрай/стоп/старт) с процессами пайплайна; исчерпание ресурсов
через ретрай MACE, HTTP, блоб, состояние, очистку адресов или метрики; ошибки
оператора в обновлении/восстановлении; supply chain зависимостей/образа.
Каждую гипотезу и её исход (находка, чисто, не проверено) запишите.

## 6. Требования к воспроизведению

Запускать внутри runtime-контейнера (система Cu по умолчанию в
`src/config.json`; оффлайн-набор строит медные фикстуры). Запишите точные
команды и результаты:

```bash
python3 test/check_project.py --no-cp2k     # оффлайн-набор + ratchets
python3 test/check_project.py               # полный набор с CP2K (если доступно)
python3 test/test_zero_trust.py
python3 test/attack_suite.py
python3 test/test_secure.py
python3 test/test_secure_exchange.py
python3 test/test_trusted_masters.py
python3 test/test_verify_cancel.py
python3 test/test_wallet_sync.py
python3 test/test_wallet_sealed.py
python3 test/test_wallet_mempool.py
python3 test/test_wallet_send_masters.py
python3 test/test_lazy_parallel.py
python3 test/test_reorg_window.py
python3 test/test_work_gated_branch.py
python3 test/test_branch_rollback.py
python3 test/test_checkpoints.py
python3 test/test_local_finality.py
python3 test/test_scf_ladder.py
python3 test/test_worker_resume.py
python3 test/test_v301_service.py
python3 test/test_v301_templates.py
python3 test/test_v301_protocol.py
python3 test/test_v301_block.py
python3 test/test_v301_audit.py
python3 test/test_audit_fixes.py
python3 test/test_verified_cache.py
python3 test/test_peer_cleanup.py
python3 test/test_mace_checkpoint.py
python3 test/test_mace_retry.py
python3 test/test_logs.py
python3 test/test_architecture.py
python3 test/test_docs.py
python3 test/test_types.py
ruff check src test
```

Node-тесты: `node test/test_mace_final.js`, `test/test_secure_clients.js`,
`test/test_one_mace.js`, `test/test_one_master.js`, `test/test_panel_boot.js`,
`test/test_panel_escape.js`, `test/test_master_cleanup.js`,
`test/test_mace_report.js`.

Снимок на момент написания (2026-12-29, HEAD `3dd9859`):
`check_project.py --no-cp2k` PASS=126; `test_verify_cancel` 15/15,
`test_verified_cache` 16/16, `test_trusted_masters` 54/54,
`test_secure_exchange` 70/70, `test_secure` 24/24, `test_wallet_sealed` 15/15,
`test_wallet_sync` 18/18, `test_wallet_send_masters` 9/9,
`test_lazy_parallel` 36/36, `test_v31_gap` 31/31. Перезапустите всё; числа
дрейфуют, а тест, который не может упасть, — не доказательство.
`test/test_types.py` (mypy) и ruff могут отсутствовать в runtime-образе
(`SKIP` — это не PASS); запустите их в dev/CI-образе и зафиксируйте результат.
Находке про существующее правило нужен новый исполняемый контрпример.

## 7. Отчёт (на русском)

Для каждой находки:

```
ID: A-N
Severity: Blocker / High / Medium / Low / Info
Area: consensus/money | DFT | P2P | data | keys | operations | process | MACE/off-chain
Where: file:line
Scenario: кто что делает, по шагам
Fact: что делает код (цитата/запуск)
Expected: какой инвариант нарушен
Repro: точная команда/скрипт и вывод
Fix: минимальное изменение + регрессионный тест
```

Обязательные разделы: вердикт (`Go`/`Go with caveats`/`No-Go`); HEAD/ветка/дата
и контейнер/образ; матрица покрытия (область чек-листа × класс атаки:
проверено/находка/не проверено + причина); **A. Новые находки** (свежие, а не
только перепроверка старых); **B. Перепроверка старых зацепок/известных
исправлений** (кратко); **C. Проверенные гипотезы без находок** (команды и
результаты, включая >= 8 свежих гипотез в >= 5 подсистемах); **D. Что не
проверено** и почему; сводная таблица; что реально запускалось (команды и
числа); три вещи, которые исправить первыми. Явно укажите, какие подсистемы и
новые файлы (sealed-транспорт кошелька, trusted claim/отмена, secure-clients в
панели/admin, публичные чтения, пауза/ретрай/финальный DFT MACE, чекпоинты/
forkid, ленивый верификатор, панель/обновление) были осмотрены.

## 8. Готово

- Каждый раздел §5 покрыт или явно помечен «не проверено, причина».
- Матрица покрытия полна; >= 8 свежих гипотез в >= 5 подсистемах
  задокументированы с командами и исходами; сквозные сценарии
  злоупотреблений проверены.
- Новые находки отделены от перепроверки старых зацепок; отчёт не является
  дельта-обзором.
- У каждой High/Blocker находки есть исполняемое репро.
- Инварианты проверены в коде, а не только тестами; тесты проверены на
  тавтологию и пробелы; реальный HEAD, тег, числа тестов и инструменты
  зафиксированы.
- Отчёт на русском; приватные ключи и секреты в него не скопированы.
