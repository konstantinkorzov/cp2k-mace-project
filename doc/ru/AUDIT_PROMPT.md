# Независимое задание на аудит: сеть zero-trust DFT-расчётов

> Аудит безопасности и корректности протокола. Для готовности к production
> используйте `doc/ru/PRODUCTION_AUDIT_PROMPT.md`.

> Скопируйте этот файл аудитору целиком. Отчёт должен быть на русском языке.

> **Снимок:** форк `v32` (2026-12-20): новый генезис (`GENESIS_NONCE = 2083236895`,
> `GENESIS_TIME = 2026-12-20T00:00:00Z`), `PROTOCOL_VERSION = "v32"`,
> `BLOCK_VERSION = 32`, `PROPS_VERSION = 2`, ветка `v30.1`. Пол профиля v32 —
> cutoff 600 Ry и box_padding 5 A (сетка v31 CUTOFF 400 не была сошедшейся
> для сил, MEASUREMENTS section 21). Изменения v32 и чек-лист — §2.9. Живая
> цепь v30.2 заархивирована, на живом узле засеян генезис v32; подписанный тег
> `v32.0.3` опубликован (85a8a11), исправления аудита 2026-12-20
> (5975f13 и далее) идут после него (перед раскаткой нужен следующий подписанный тег).
> Проверьте реальный
> HEAD (`git log -1`), состояние дерева и числа сами; этот бриф не является
> доказательством.

## 0. Роль

Вы — независимый аудитор безопасности и корректности распределённых систем.
Вы аудируете **реализацию**, а не дизайн. Задача — найти дыры и расхождения, а не
подтвердить, что всё хорошо. Для каждой находки уровня High нужен исполняемый
repro (файл:строка плюс команда или скрипт).

В отчёте прямо ответьте на вопрос: **готов ли проект к production**?
(`Go` / `Go с оговорками` / `No-Go` — с обоснованием.)

Аудируйте **текущий HEAD целиком**. Не доверяйте этому брифу: читайте код,
проверяйте константы и число тестов сами; числа ниже — снимок и устаревают.
Документация может отставать от кода; расхождение — это Info-находка, а не
оправдание.

Аудит читающий по отношению к репозиторию и живым цепям: временные repro-скрипты
держите в `/tmp` внутри тестового контейнера, не атакуйте чужие хосты и живые
серверы, разрушительные проверки запускайте только на локальных фикстурах.
Зафиксируйте в отчёте точный HEAD (`git rev-parse --short HEAD`), ветку, дату и
контейнер/образ.

## 1. Цель проекта

Децентрализованная сеть научных DFT-расчётов на обычных ПК, кластерах и
суперкомпьютерах:

1. мастера выдают **шаблоны** и проверяют результаты своим CP2K;
2. независимые воркеры считают draw шаблона и сдают состояние;
3. мастеров может быть много, они работают одновременно, а воркеры могут
   пользоваться любым мастером;
4. результаты проверяемы и записываются в UTXO-блокчейн;
5. монетами можно безопасно распоряжаться; покупка монет за фиат и заказ работ
   вне протокола и не должны обещаться им.

Аудит отвечает: ломают ли находки эти свойства; реализованы ли свойства на
самом деле (а не только спроектированы); может ли участник украсть монеты,
обойти проверку DFT, заморозить сеть или уничтожить данные с ограниченной
стоимостью.

## 2. Текущий снимок протокола (проверяйте по коду)

- **Версия протокола:** `PROTOCOL_VERSION = "v32"`, `BLOCK_VERSION = 32`,
  `TX_VERSION = 8`, `TEMPLATE_VERSION = 3`, `PROPS_VERSION = 2`. Константы — в
  `src/dftnet/protocol/consensus.py` и `template.py`.
- **Блоки:** блок 1 — детерминированный консенсусный genesis (без DFT, состояния
  и coinbase, фиксированные `GENESIS_NONCE`/`GENESIS_TIME`, система/состав/химия/
  заряд/мультиплетность/диаметр из конфига; **23 поля заголовка**). Каждый
  следующий блок — **шаблонный**: те же поля плюс `template_hash`, `base` и
  `worker_address` (**26 полей**). У блока 1 `geom_version = 5`; у шаблонных
  блоков `geom_version` 7, 8 или 9 (7 — scatter с jitter гомоядерных связей в
  `geometry_v301`, 8 — компактный bounded с valence-aware химией в
  `geometry_v8`, 9 — fragment-mode молекулы в `geometry_v9`;
  `template_geometry_version` в config.json по умолчанию 8, 9 — opt-in; пиры
  принимают все три, каждый блок проверяется своим генератором).
  `state_path` должен быть ровно `blobs/<state_sha256>.wfn`; это проверяется в
  `validate_header` и до приёма push.
- **Шаблон:** неподписанный
  `{version: 3, system, composition, dim, n_atoms, nonce, base_id,
  worker_address, geom_version, cp2k_params, template_hash}`;
  `template_hash = sha256("cp2k-template-v1\0" + Wire(body))`;
  `seed = int(sha256("cp2k-template-seed-v1\0" + template_hash bytes))`.
  `base_id` должен быть предком не старше `TEMPLATE_WINDOW_BLOCKS = 10`.
  `worker_address` входит в хеш; шаблон не может платить на другой адрес без
  изменения структуры и хеша. `cp2k_params` тоже входит в хеш и заголовок.
- **Геометрия:** детерминированный draw шаблонного seed; species из состава;
  координаты канонизируются до 1e-3 Å; v7 использует scatter-сэмплер и jitter
  гомоядерных связей, ломающий симметричные тримеры, v8 растит компактный
  valence-aware кластер (химия степеней окисления: без O-O в оксидах и Na-Na в
  солях), v9 оставляет v8 для одной формульной единицы и размещает независимые
  молекулы на ван-дер-ваальсовом расстоянии для многоединичных молекулярных
  систем. С v32 `geometry_v8` перерисовывает гомоядерный тример (n=3, один
  элемент), у которого стороны различаются менее чем на 3 % (правило v7).
  `atom_diameter` заголовка выводится из нарисованной структуры
  (`draw_diameter`), а `system.atom_diameter` в конфиге задаёт масштаб draw.
  Результаты с WAVELET boundary warning CP2K (`Density non-zero on the edges of
  the unit cell`, печатается при коде выхода 0!) отвергаются воркером и
  проверкой мастера/пиров; правило ячейки — `box_padding >= 5 Å`,
  `min_cell_size >= 12 Å`.
- **Профиль CP2K:** консенсус фиксирует гамильтониан (PBE-D3(BJ), базис/потенциал
  из химии, WAVELET/PERIODIC NONE, правило ячейки/вакуума, заряд, правило
  мультиплетности) и пол качества; мастер выбирает численный профиль в пределах
  `profile_valid`: cutoff 600..800, rel_cutoff 50..100, 0 < eps_default <= 1e-10,
  0 < eps_scf <= 1e-5, max_scf 1..2000, box_padding 5..12, min_cell_size 12..24,
  белый список OT-ключей или валидированный финальный SMEAR-решатель
  (`scf_solver: SMEAR`, 0 < smear_temperature <= 300 K, границы mixer/alpha/beta/
  added_mos; полная энергия SMEAR включает электронный энтропийный член −T·S).
  Консенсусный профиль по умолчанию `CP2K_PROFILE`: cutoff 600 (пол v32; был 400),
  rel_cutoff 50, eps_default 1e-10, eps_scf 1e-5 (пол v30.2; был 1e-6),
  max_scf 200, box_padding 5.0 (пол v32; был 4.0), min_cell_size 12.0, OT DIIS + FULL_SINGLE_INVERSE. Пиры
  проверяют `profile_valid` и пересчитывают с профилем заголовка. В v32 пол
  поднят до cutoff >= 600 и box_padding >= 5 (400/4 отвергаются; устаревший
  локальный `cp2k_profile` заменяется профилем релиза в
  `scripts/merge_local_settings.py`); формат блока и gap-проход v31 не менялись.
- **Приём:** форма/хеш шаблона и выплата, окно base, draw для `geom_version`
  блока, квота размера, новизна структуры (`NOVELTY_DELTA_ANG = 0.1 Å`),
  детерминированная мультиплетность (`protocol/spin.py`), CP2K от сданного
  состояния с точным профилем заголовка: сходимость SCF за **3 шага для OT / 6
  шагов для SMEAR** (`RESTART_VERIFY_SCF` / `RESTART_VERIFY_SCF_SMEAR`), E/силы/
  наблюдаемые из прогона мастера, карта изолированных атомов только в первом
  вычисленном блоке, отсутствие WAVELET boundary warning. Coinbase: минимум один
  обычный `p2pkh`-выход ровно `REWARD_VALUE` на адрес шаблона и не более одного
  другого выхода с остатком плюс комиссии сборщику (если адрес воркера
  совпадает со сборщиком, блок несёт два таких выхода на него: награду и
  остаток).
- **Физика воркера (v32):** локальная SCF-лестница (дедлайн по умолчанию
  5400 с; фазы 0.45/0.60/0.78/0.93/0.96/0.98/1.0: baseline OT DIIS ->
  OT DIIS FULL_ALL с `patient_until` 0.65 -> SMEAR-подготовка ->
  `smear_finalize` (OT DIIS + FULL_ALL, `patient_until` 0.95) -> варианты
  OT CG -> consensus polish без override; для SMEAR-профиля шаблона —
  локальная OT FULL_ALL подготовка, затем точный SMEAR) никогда не меняет
  финальный профиль блока; финальное состояние всегда проверяется
  `restart_verify_steps(cfg)` =
  3 OT / 6 SMEAR; WFN с лишними SMEAR-столбцами — только подготовка, он должен
  отвергаться как финальный результат.
- **Деньги:** UTXO, целые базовые единицы (`1 DFT = 1 000 000`), гибридные
  Ed25519 + ML-DSA-65, bech32-адреса `dft1...`, `forkid = block_id(блока 1)` в
  каждой транзакции, `COINBASE_MATURITY = 30`, `COINBASE_VALUE = 50 000 000`,
  `REWARD_VALUE = 25 000 000`. Политики: `p2pkh`, `m_of_n` (<= 15 ключей),
  `timelock`, `hashlock`, `or` (<= 4 ветвей, не более одного `or` на тратимом
  пути). UTXO-множество связано `utxo_root` (Patricia-trie, снимки и
  доказательства). `MAX_TXS_PER_BLOCK = 2000`;
  `max_state_bytes(n) = max(64 MiB, 4096*n^2)`.
- **Выбор ветки и окончательность (локальная политика мастера, консенсус не
  менялся):** ветка ранжируется только по **проверенной CP2K работе**
  (`sum n_atoms^3`) строго **выше общего предка**; общий префикс сокращается, наша
  сторона тоже считает только проверенные здесь блоки. Ветка проверяется **от
  головы вниз** (`remote, remote-1, ...`): как только проверенная работа строго
  превысила нашу проверенную работу над предком, ветка применяется (verified
  помечаются только проверенные высоты, `verified_seqs`), а ленивый верификатор
  продолжает остаток ветки до конца. Если даже заявленная работа всей ветки не
  больше нашей проверенной, CP2K не запускается (длиннее, но легче — никогда не
  побеждает). **Абсолютного окна реорга и особого newborn/stale reset нет:**
  длинная ветка (`span > REORG_MAX_BLOCKS`) идёт через тот же work-гейт
  (потоковый структурный/денежный precheck всей ветки без state-блобов,
  побайтовая привязка, затем CP2K от головы вниз; `_reset_to_ancestor` только
  после победы по работе); newborn с одним блоком присоединяется по тому же
  правилу. Старая ветка сохраняется (`rollback.json`) и восстанавливается при
  доказанной лжи. `peer did not give blob` — ошибка пира: ветка не применяется,
  пир карантинится; в ленивом верификаторе отказ карантинит пира и считается
  **по ветке** (tip `block_id`), после `MAX_TRANSIENT_TRIES` сбоев ветки
  непроверенный хвост сбрасывается/старая ветка восстанавливается.
  **Деньги для кошелька:** локальная политика `dft_finality` в `src/wallet.json`
  (`block` по умолчанию / `warn` / `off`): UTXO финален только когда блок его
  создания и ancestry до генезиса непрерывно CP2K-проверены на этом узле
  (`chain/finality.py` по `dft_status.json`); выше — «подтверждено, DFT не
  проверено» (`awaiting_dft`), при `block` не зачисляется и не тратится
  (`available_utxos(max_utxo_height=...)`). UTXO-множество в консенсусе не
  меняется: другие мастера решают сами.
- **История воркеров и квоты:** квоты приёма — политика узла (`cluster.limits`):
  на воркера 40 своих задач / 12 ready в час, весь узел 60 в час, один IP 24 в
  час; у ключей без принятой истории пул нового ключа: 2 ready / 2 своих задачи /
  15 всего на узле / 4 на IP в час. Живые офферы шаблонов тоже ограничены:
  доверенный — 4 на воркера; недоверенный — 1 на воркера, 2 на адрес выплаты,
  4 на IP, 16 недоверенных офферов на узле (старые вытесняются).
  `max_registered_workers = 200`, `max_workers_per_address = 8`,
  `reg_limit_per_ip = 60` за окно 60 с (перекрывается config/env). Принятые
  **шаблонные** блоки пишут `results/workers_history.json`
  (`HISTORY.note_accepted` в template wiring); если файл отсутствует, он
  восстанавливается из заголовков цепи (`History.backfill_from_chain` по
  `worker_address`). История доверяется по опубликованному адресу только при
  доказанной выплате из кошелька; pool-заявка ключуется идентичностью узла.
  Потеря файла не должна превращать проверенного воркера в «новый ключ».
- **Сеть:** шифрованный транспорт вне loopback (X25519 + HKDF-SHA256 +
  AES-256-GCM, защита от replay), подписанный `/secure/hello`, ключ узла в
  `<results>/node/` отдельный от ключей кошелька и не выводится из seed кошелька;
  TOFU-пины и явный re-pin; push/pull mempool; sync/push пиров; пул ленивого
  CP2K-верификатора (`verify_max_concurrent`), гейт последних 30 блоков для
  выдачи шаблонов (`tail_verified` в `TemplateService`); структурная быстрая
  синхронизация с `dft_status.json` (ленивый верификатор проверяет хвостовое
  окно новейшими первыми, затем случайные старые блоки; голова и последние 30
  должны быть проверены до выдачи шаблонов; доказанно непроверяемый блок
  откатывает непроверенный хвост). Политика SSRF (`netpolicy`) проверяет и
  строку URL, и каждый разрешённый адрес, и разворачивает IPv4-mapped, 6to4 и
  Teredo IPv6-адреса до проверки блок-листа link-local/metadata.
- **Воркер и состояние:** `/get-template`, `/submit-state` (потоковый бинарный по
  одноразовому тикету или loopback), `/submit-template-result`; локальный outbox
  воркера; загрузка состояния каждому мастеру; результат переносится другому
  мастеру, пока base свеж, без пересчёта CP2K. Регистрация — одноразовое
  nonce-доказательство и сессия; heartbeat каждые 30 с.
- **Ссылки:** `doc/ru/FORMAT.md`, `doc/ru/CONSENSUS.md`,
  `doc/ru/WHITEPAPER.md`, `doc/ru/ARCHITECTURE.md`, `doc/ru/THREAT_MODEL.md`.

### 2.1 Исправления аудита 2026-12-19 (перепроверить; регрессии в `attack_suite`)

- **A-1 (SSRF):** `netpolicy._address_blocked` разворачивает `ipv4_mapped`,
  `sixtofour` и `teredo` до проверки `_BLOCKED_NETS`;
  `fetch_allowed("http://[::ffff:169.254.169.254]/...")` обязан быть `False`.
- **A-2 (огромные целые из JSON):** `profile_valid` не конвертирует целые поля
  профиля в `float`; `_is_finite_number` отвергает слишком большие целые;
  `acceptance.compare_numbers` укреплён. Мусорные `10**400` должны давать
  кодированную проблему, а не `OverflowError`/HTTP 500.
- **A-3 (не-объекты в транзакции):** `tx_shape_problems` возвращает `TX_SHAPE`
  для не-объектных `inputs`/`outputs`; `tx_root_of`, `_check_txs` и
  `accept_peer_block(structure_checked=True)` больше не вызывают `txid_of` и не
  падают на таких данных.
- **A-4 (доки/константы):** упоминания кластерного `eps_scf` и fallback-константы
  соответствуют консенсусу v30.2 (`1e-5`).

В `test/attack_suite.py` на них 9 регрессий (первый раунд). Не открывайте
пункт A заново без работающего контрпримера; ищите обходы вокруг этих
исправлений и тот же класс падений в других вердикт-функциях.

### 2.2 Исправления второго аудита 2026-12-19 (перепроверить; регрессии в `attack_suite`)

- **A-1 (SSRF воркера):** каждый исходящий запрос воркера проходит
  `netpolicy.fetch_allowed` (строка + разрешённый адрес): gossip в
  `worker/masters.py`, регистрация/heartbeat/outbox в `worker/client.py`
  (`_CheckedRequests`) и `transport/client.py` (`SecureClient.request`,
  `peer_key`, `upload_state`). DNS-имя, ведущее на link-local/metadata, не
  должно изучаться и получать запросы.
- **A-2 (огромные заявки воркера):** `result_shape_problems` проверяет
  `energy_ev`, `forces_ev_ang` и `e_isolated_atom` на конечные числа ДО CP2K;
  `report_run`, `check_isolated_atoms`, `mean_iso`, `recompute_mismatch`
  используют `_finite_float`; `TemplateService.accept` и маршрут шаблона
  превращают неожиданные ошибки в кодированные 400.
- **A-3 (огромные целые в геометрии):** `template_geometry_problems` в
  `geometry_v301`/`geometry_v8`/`geometry_v9` отвергает огромные/нефинитные
  координаты как `BLOCK_GEOMETRY`; `TemplateService.accept` ловит неожиданные
  ошибки геометрии как `BLOCK_GEOMETRY`.
- **A-4 (`_check_txs`):** списки coinbase/transfer отфильтровывают не-dict
  элементы до `.get`; не-объект в tx — `TX_SHAPE`, а не `AttributeError`.
- **A-5 (Infinity в заголовках):** `validate_header` считает нецелые counts
  композиции `BLOCK_COMPOSITION` без арифметики; `observe_peer_tip` ловит
  сбои заголовка как вердикт; JSON заголовков/снимков пиров и тела результата
  используют `parse_constant` для отказа от `NaN`/`Infinity`.
- **A-6 (`_dft_problems`):** арифметика charge/multiplicity/e_isolated_atom
  защищена (`_is_finite_number`/`_finite_float`); огромные/бесконечные значения
  `dft.json` дают `DFT_NUMBER`, а не `OverflowError`.
- **A-7 (`np.asarray`):** `verify_state_payload`, `check_coords` и
  `_dft_problems` оборачивают преобразование координат; огромная координата —
  `GEOMETRY_MISMATCH`/`BLOCK_GEOMETRY`, а не `OverflowError`.
- **A-8 (NaN-геометрия):** нефинитная координата — `BLOCK_GEOMETRY` уже на
  проверке отрисовки шаблона (все три генератора); JSON `NaN`/`Infinity`
  отвергается при разборе до отравления fingerprint.
- **A-9 (NAT64/IPv4-compatible):** `netpolicy._address_blocked` разворачивает и
  `64:ff9b::/96`, `64:ff9b:1::/48`, и IPv4-compatible `::/96` (вместе с
  mapped/6to4/Teredo).
- **A-10 (история pool-воркера):** привязка `node:<id> -> payout` и счётчик
  принятого pool-воркера лежат в durable сайдкаре `results/workers_bindings.json`;
  потеря `workers_history.json` больше не превращает проверенного pool-воркера
  в новый ключ.
- **A-11 (флейк теста):** `test_shm_cleanup.py` ждёт маркер в
  `/proc/<pid>/cmdline` перед проверкой живого процесса.

### 2.3 Исправления третьего аудита 2026-12-19 (перепроверить; регрессии в `attack_suite`)

- **A-1 (редиректы):** `_CheckedRequests.get/post` воркера и все GET в
  `worker/masters.py` ставят `allow_redirects=False`; ответ 3xx возвращается
  вызывающему, а не исполняется переход на непроверенный хост.
- **A-2 (замок `issue`):** `TemplateService.issue()` делает под `_lock` только
  дешёвые проверки; O(n^2)-отрисовка/фингерпринт идут вне замка, затем
  `_issue_commit` перепроверяет под замком свежие правила, квоту размера,
  дубликаты и лимиты живых офферов (`issue_cheap_problems`). Медленная отрисовка
  не заставляет конкурентный `accept()` отвечать `busy`.
- **A-3 (`/chain/height`):** `sync_from_peer` и `peer_heights` требуют JSON-объект
  с целым `height >= 0`; `sync_all_peers` ловит исключение одного
  `sync_one(peer)` и карантинит этого пира; `start_sync` логирует сбой прохода
  вместо падения с traceback.
- **A-4 (`invalid_outputs`):** не-dict `tx` даёт `TX_SHAPE`, а не `AttributeError`.
- **A-5 (DNS rebinding):** `requests.Session` монтируется с pin-адаптером
  urllib3: имя разрешается один раз при соединении, каждый разрешённый адрес
  проверяется `_address_blocked`, и сокет подключается к проверенному sockaddr
  (TLS SNI/сертификат по-прежнему использует hostname). Имя с rebinding не может
  пройти проверку одним IP, а подключиться к другому.
- **A-6 (доки):** число `attack_suite` в §3 уже было 57 на `4994ff0`; теперь 66
  после регрессий третьего раунда.

### 2.4 Исправления четвёртого аудита 2026-12-19 (перепроверить; регрессии в `attack_suite`)

- **F-1 (multiplicity в task_cfg):** `TemplateService.task_cfg` копирует поля
  конфига, кроме `multiplicity`; при заданном `n_atoms` всегда ставит
  `multiplicity_fn(n)` (консенсусный `effective_multiplicity`), поэтому
  `multiplicity: 0` из `config.json` больше не затирает спин, который считает
  воркер (строка `MULTIPLICITY` в CP2K-входе).
- **F-2 (спин при перепроверке пира):** `acceptance.peer_recompute` переносит в
  `run_cfg` `multiplicity`, `charge`, `composition` и `chemistry` из заголовка;
  `recompute_mismatch` сверяет и композицию заголовка.
- **F-3 (replay-guard):** `ReplayGuard` хранит per-sender корзины; отправитель на
  своём лимите вытесняет только свою самую старую запись; replay проверяется
  до любых решений о ёмкости, поэтому один ключ не может открыть replay жертвы.
  (Расширено A-11 в разделе 2.5: известные отправители защищены от флуда
  произвольных ключей, а полный кэш известных отклоняет незнакомца.)
- **F-4 (замок pump):** элементы очереди несут fingerprint; `ready_for_block` с
  сохранённым `mine` делает только shape/cheap/context-проверки и не перерисовывает
  O(n^2)-геометрию; `pump()` под `_lock` больше не блокирует `/get-template`.
- **F-5 (`validate_tx`):** не-список/не-объектные `inputs`/`outputs` дают
  `TX_SHAPE` до `txid_of`.
- **F-6 (gossip мастеров):** `absorb_worker_masters` игнорирует не-list/tuple и
  не-строковые элементы; маршрут оборачивает `absorb_masters` в try/except, чтобы
  мусорный gossip не давал HTTP 500.
- **F-7 (lazy recovery):** `LazyVerifier._recover` делает truncate под
  `wiring.chain_lock`, помечает блобы удалённых блоков unused, удаляет их orphan
  frames и чистит `dft_status` выше оставленной высоты.
- **D-1 (доки):** загруженный бриф устарел; бриф в HEAD теперь содержит
  актуальные числа (89 / 20 / 25, см. разделы 2.2-2.5).

### 2.5 Исправления пятого аудита 2026-12-19 (перепроверить; регрессии в `attack_suite`)

- **A-11 (High, флуд replay-кэша):** `ReplayGuard` делит ёмкость между
  известными и незнакомыми отправителями (`unknown_share = 0.5`). Известные —
  это пины пиров (`master_trust.json`) и зарегистрированные воркеры (`node_id`);
  проводка в `master/main.py`: `known_provider = peer_trust.provider(CONFIG,
  _STATE)`. Незнакомые ключи занимают не больше `unknown_max` записей (первым
  вытесняется их самый старый nonce), поэтому флуд произвольных
  аутентифицированных ключей не заполняет весь кэш, не блокирует и не вытесняет
  nonce известного отправителя. Известный отправитель получает слот всегда
  (сначала освобождается слот незнакомца; только кэш целиком из известных
  отправителей вытесняет самую старую запись своей наибольшей корзины);
  незнакомец при полном кэше известных получает отказ (`envelope: replay cache
  is full`) вместо вытеснения чужого nonce; replay проверяется первым.
  Регрессии A-11 в `test/attack_suite.py` и `test/test_secure.py`.
- **A-12 (Low, падения вердиктов):** `_utxo_apply` и `sum_outputs` игнорируют
  не-список `outputs`; `_check_txs` перебирает только списочный `inputs`;
  `_verify_block` преобразует `n_atoms` в try; `novelty.block_problems` /
  `_add_block` / `_subtract_block` используют безопасный `_n_atoms`;
  `witness_problems` на не-хексовый `tid` возвращает проблему `TX_TXID`, а не
  `ValueError`. Мусорные `outputs: true` / `inputs: true` дают вердикт
  `TX_SHAPE`.
- **A-13 (Low, падение снимка):** `verify_snapshot` проверяет типы `addresses`
  (список строк), `value`/`height` (int), `coinbase` (bool) и возвращает
  проблемы; `utxo_trie.value_hash` терпит не-список `addresses`;
  `snapshot_sync.maybe_apply` ловит исключение `apply_snapshot` одного пира и
  пробует следующего.
- **A-14 (Info, доки):** бриф синхронизирован с HEAD; числа ниже обновлены
  (`attack_suite` 89, `test_secure` 24, `test_snapshot_sync` 25).
- **A-15 (Info, пиннинг + env-прокси):** `install_pinned_requests` ставит
  `Session.trust_env = False` (HTTP_PROXY/HTTPS_PROXY/ALL_PROXY игнорируются),
  а `PinnedHTTPAdapter.proxy_manager_for` бросает `ValueError`, поэтому
  env-прокси или явный прокси не выводит запрос узла из pinned-DNS пула.
В `test/attack_suite.py` теперь 89 проверок (23 исходных + 9 + 25 + 9 + 11 + 12
регрессий пятого раунда).

### 2.6 Живые исправления после раунда 5 и эксплуатационные изменения (перепроверить)

- **State-файлы сохранённой ветки (`a572301`, найдено в живом инциденте):**
  `branch_backup.save` пишет `state_path` в манифест и пинит сохранённые `.wfn`
  в `blobs.used`; `branch_backup.pin_saved` (вызывается из
  `startup.check_chain_at_startup`) пинит их снова после рестарта; `restore`
  оставляет их used, `clear` освобождает пины, кроме восстановленных блоков.
  До этого откат + рестарт позволяли GC удалить состояния старой ветки, и
  `check_chain_integrity` понижал восстановленные проверенные блоки.
  Регрессии: раздел 5 `test/test_branch_rollback.py` и раздел 3
  `test/test_blob_recovery.py`.
- **Кандидаты форков после рестарта и длинная ветка (`aa4ccff`, `55ad850`):**
  `ForkStore.clear_stale_verifying` (вызывается из
  `startup.check_chain_at_startup`) удаляет сохранённых кандидатов в
  `verifying`/`seen` от прошлого процесса — они больше никому не принадлежат,
  свежий sync пересоздаёт кандидата; до этого один `verifying`-слот заставлял
  `progress()` возвращать None для новой ветки, и панель показывала старый tip
  без прогресса. `observe_peer_tip` возвращает `long_branch` и предка из
  заголовков при span > 64 вместо побайтового поиска по блокам (который мог
  упасть по лимиту 120 с на медленном пире и отправить его в карантин вместо
  work-гейт); `sync_from_peer` сразу вызывает `reorg_from_peer`, где длинная
  ветка идёт тем же work-гейтом (проверка от головы вниз). Регрессии: разделы 1
  и 2b
  `test/test_branch_rollback.py` и раздел 3 `test/test_blob_recovery.py`.
- **Наблюдаемость воркера (`6a7ea8e`, `a844010`):** карточка воркера показывает
  адрес мастера, у которого взята текущая задача (Task = `shortUrl(master)`;
  `template_client._ask` прикладывает источник, runner → `last_master`,
  `WorkerStatus.working(master=...)`); финальная локальная 3/6-шаговая проверка
  пишет прогресс start/finish/heartbeat через `run_cp2k_with_live_log`.
  Проверьте, что адрес мастера не принимается за доказательство/ключ, а логи
  не раскрывают секретов и не растут без лимита.
- **Обновление узлов одной командой (`0ff3a2c`):** `make update` →
  `scripts/update_remote.sh` (SSH): ключ копируется во временный файл 0600 с
  trap-очисткой, на сервере выполняется `docker exec -w /workspace
  <CONTAINER> bash scripts/panel_update.sh` (подпись тега проверяется до
  остановки ролей, `config.json`/`worker.json` сливаются), затем роли
  восстанавливаются по сохранённому `/proc/<pid>/cmdline`, печатаются хвост
  `logs/update.log`, версия/коммит/роли; `--dry-run`/`SERVERS=local` есть,
  `CONTAINER`/`UPDATE_TAG` проходят через `printf %q`. Проверьте инъекции и
  кавычки, `StrictHostKeyChecking=accept-new`, временные ключи, восстановление
  ролей и поведение при ошибке подписи/сети.

### 2.7 v31: детерминированный HOMO-LUMO gap (проверить)

- **Причина старой нестабильности (исправлено в v31).** CP2K OT не диагонализует
  виртуальные орбитали: `&MO_CUBES NLUMO` вызывает `ot_eigensolver` со случайным
  стартом, который может сойтись к возбуждённой виртуальной орбитали; старый
  `parse_homo_lumo` брал минимум из per-spin gap-строк. На Cu₇ (блок 114) и Cu₅
  (блок 120) это давало ложные «доказанные лжи» и откат ветки.
- **Как устроено в v31:** OT-прогон больше не просит незанятые орбитали
  (`print_mo_cubes=False`); после его успешной проверки выполняется отдельный
  ENERGY-only проход CP2K с диагонализацией (`DIAGONALIZATION`, `ADDED_MOS = 8`,
  `MAX_SCF = 1`, `&MO_CUBES NHOMO 1 NLUMO 1 WRITE_CUBE F`) от того же WFN.
  `homo_ev = max(occ_a, occ_b)`, `lumo_ev = min(unocc_a, unocc_b)`,
  `homo_lumo_gap_ev = lumo_ev - homo_ev`; `gap_alpha_ev`/`gap_beta_ev` хранятся
  отдельно. `PEER_TOL_PROP` сравнивает эти детерминированные поля. У SMEAR
  профилей (диагонализация с дробными занятиями) целочисленный gap не хранится.
- **Что проверить аудитору:** повторяемость gap-прохода между узлами/потоками,
  корректность глобальной формулы для открытой оболочки, что OT-путь не
  использует случайный `ot_eigensolver`, что `props_version = 2` и новые поля
  проходят валидацию, а SMEAR-блоки не выдают фиктивный gap.

### 2.8 Исправленная уязвимость: двойная трата через огромный неверифицированный префикс (2026-12-19)

- **Что было.** Без PoW и без локальной дисциплины атакующий без 51% мощности
  мог собрать ветку с 30 корректными последними блоками и огромным выдуманным,
  но структурно валидным префиксом; early switch сравнивал только работу
  проверенного хвоста с разреженной проверенной работой, а newborn/stale reset
  сбрасывал цепь после 30 CP2K-блоков без сравнения работы. Ленивый верификатор
  при `peer did not give blob` считал попытки на `seq`, а не на ветку, поэтому
  окно неопределённости можно было растянуть.
- **Исправлено локальной политикой мастера (без смены консенсуса, формата
  блоков, якоря `base`, метрики `n^3` и генезиса):**
  - работа сравнивается только проверенная и только **выше общего предка**;
    проверка идёт **от головы вниз** до строгого превышения (`sync.py`);
    длинная ветка, newborn, stale и взрослая цепь идут по одному правилу
    (`_verify_tail_before_reset` + `_reset_to_ancestor`), абсолютного окна нет;
  - дешёвый гейт по заявленной работе отсекает длинную, но лёгкую ветку без
    CP2K; ветка начинается только после структурного precheck всей ветки и
    побайтовой привязки; старая ветка сохраняется до полного покрытия;
  - missing state blob — ошибка пира: карантин; в `lazy_verify.py` счётчик
    ведётся по ветке (tip `block_id`), после `MAX_TRANSIENT_TRIES` ветка
    откатывается/восстанавливается;
  - локальная окончательность денег (`chain/finality.py`, `wallet.json`
    `dft_finality = block|warn|off`): UTXO доступен/тратится/зачисляется только
    если его блок и ancestry до генезиса непрерывно CP2K-проверены на этом узле
    (`dft_status.json`); `web.collect`/`send`, CLI и `views` показывают
    `awaiting_dft` и предупреждение; это локальная политика, UTXO в консенсусе
    не меняется.
- **Регрессии:** `test/test_work_gated_branch.py` (37), `test/test_local_finality.py`
  (17), обновлённые `test/test_reorg_window.py` (96) и
  `test/test_newborn_sync.py` (38), `check_project --no-cp2k` PASS=99.
- **Аудитору:** проверить, что ни один путь (reorg, reset, push, sync,
  `sync_from_peer`) не активирует ветку без проверенной работы выше предка; что
  missing blob карантинится и считается по ветке; что кошелёк не зачисляет и не
  тратит монеты выше локально проверенного префикса при `dft_finality=block`;
  дать количественную оценку времени до окончательности при выбранной политике.

### 2.9 v32: сетка 600 Ry, padding 5 A, лестница 5400 с (2026-12-20)

- **Зачем.** На полностью сошедшихся WFN профиль v31 (CUTOFF 400 Ry) при
  фиксированной ячейке менял энергию на 6-27 мэВ и силы на 0.17-0.47 эВ/A
  (rms 0.08-0.31); при 600 Ry зависимость от ячейки pad 4/5/6 падает до 1-6 мэВ
  / 0.03-0.07 эВ/A rms, Fe2O3 вакуумно сошёлся на pad 5, глобальный gap
  устойчив (<= 0.5 мэВ). Подробности и таблицы — MEASUREMENTS section 21.
- **Что изменено (проверить в коде):**
  - `consensus.CP2K_PROFILE`: cutoff 600, box_padding 5.0; `profile_valid`:
    cutoff 600..800, box_padding 5..12 (400/4 отвергаются); `src/config.json`
    по умолчанию 600/5.0; `scripts/merge_local_settings.py` заменяет устаревший
    локальный профиль (400/4) профилем релиза.
  - `GENESIS_NONCE = 2083236895`, `GENESIS_TIME = 2026-12-20T00:00:00Z`,
    `BLOCK_VERSION = 32`, `PROTOCOL_VERSION = "v32"`; формат блока и v31
    gap-проход не менялись.
  - `geometry_v8`: гомоядерный тример (n=3, один элемент) со сторонами,
    различающимися менее чем на 3 %, перерисовывается (правило v7); после
    исправления 0/720 почти симметричных в переписи 120 nonce Cu/Fe/Au 2D/3D.
  - Лестница воркера: `template_deadline_sec` по умолчанию 5400 с (`worker.json`,
    `template_compute.DEADLINE_SEC`); фазы `LADDER_STEPS` 0.45/0.60/0.78/0.93/
    0.96/0.98/1.0; `patient_until` 0.65 (`ot_diis_full`) и 0.95
    (`smear_finalize`); `smear_finalize` — OT DIIS + FULL_ALL; локальная
    3-шаговая проверка и `consensus_polish` — консенсусный профиль.
- **Аудитору:** проверить, что старые 400/4-профили отвергаются на всех путях
  (мастер, воркер, пиры, `merge_local_settings`), что `patient_until` реально
  останавливает patient-ступень (а не только `phase`), что `smear_finalize` с
  FULL_ALL не позволяет принять нестационарный WFN (локальная проверка
  консенсусная), что генезис/хеши/формат блоков не изменились сверх версии, и
  что `geometry_v8` гарантирует разносторонний тример детерминированно.
- **Снимок тестов:** `test_scf_ladder` 92, `test_geometry_v8` 48,
  `test_profile_v3` 49, `test_update_settings` 17, `check_project --no-cp2k`
  PASS=99, полный с CP2K PASS=106 (360.5 с на профиле v32).

### 2.10 Исправления аудита 2026-12-20 (HEAD d595323): Go с оговорками

- **Вердикт аудитора:** `Go с оговорками`; Blocker/High нет, 2 Medium
  (A-1, A-2), 1 Low (A-3), 2 Info (A-4, A-5). Отчёт —
  `C:/papa/AI/audit_report_zerotrust_2026-12-20_d595323.md`.
- **A-1 (Medium, TTL резерва < дедлайна):** `TemplateService.TTL_SEC` был
  3600 с при `DEADLINE_SEC = 5400` (v32): тяжёлый честный прогон терял слот.
  Теперь `TTL_SEC = 6000`; регрессия `test_v301_service` (59): `TTL_SEC >
  DEADLINE_SEC`, заявка старше `TTL_SEC - 1` держит слот, старше `TTL_SEC + 1`
  освобождает.
- **A-2 (Medium, нерисуемый шаблон от чужого мастера):** `RuntimeError`
  генератора геометрии (например, Fe2O3 n=5 dim=2 gv=8) больше не роняет
  воркер: `TemplateClient.run_once` → `bad_template` (лог `template.draw_failed`),
  `TemplateRunner.run` превращает падение цикла в `error`-ответ и продолжает
  (`worker.cycle_failed`), `template_worker` — последний перехват;
  `RuntimeError` добавлен в `template_geometry_problems` (v8/v9/v301),
  `templates.issue_check`/`result_geometry_problems` и `TemplateService.accept`;
  `/get-template` при сбое `issue` отвечает 503, не 500. Регрессии:
  `test_v301_client` (41), `test_v301_runner` (19), `test_v301_route` (19).
- **A-3 (Low, флейк `test_pidstate.js`):** обработчик SIGTERM в `PY_GROUP`
  вызывал `print()`, пока главный поток мог держать блокировку stdout внутри
  `print("READY")` → `RuntimeError: reentrant call`, и тест терял вердикт; плюс
  гонка `exit`. Теперь обработчик пишет через `os.write` + `os._exit`, тесты
  слушают `close`; 30/30 прогонов чистые.
- **A-5 (Info):** `PROPS_VERSION = 2` перенесён в `protocol/consensus.py`
  (`worker/observables.py` его реэкспортирует).
- **B-1 (найдено живьём при работе над отчётом; писатели настроек панели):**
  переключение языка панели (`i18n.saveConfigLang`) и пресет элемента
  (`presets.applyElementPreset`) переписывали `src/config.json` обычным
  `JSON.stringify`: `5.0`/`1e-05` становились `5`/`0.00001`, пропадал
  завершающий перевод строки (`test_config_text.js` падал). Оба теперь пишут
  через `configJsonText` (пресет — tmp+rename); `test_config_text.js`
  проверяет оба писателя.
- **A-4 (Info, без изменения кода):** оценка time-to-finality и стоимости
  реорга на живой цепи v32 записана в MEASUREMENTS section 22 (проверенная
  работа 136 atom^3; блок 2 — 72; один честный CP2K-блок n=5 (125) перевешивает
  блоки 2–3, n=6 (216) — ветку от генезиса; локальные блоки финальны сразу,
  пирские — после ленивой 3-шаговой проверки; `dft_finality=block` не защищает
  от реорга).

## 3. Где смотреть

- Репозиторий в WSL: `~/cp2k-mace-project-zerotrust`; запускайте всё в
  runtime-контейнере, монтирующем его в `/workspace` (например,
  `cp2k-mace-cpu-312`; проверьте `docker ps`).
- Структура: слоистый `src/dftnet/` (`core` -> `protocol` -> `chain`/`transport`
  -> `wallet` -> `worker`/`master`; проверяется `test/test_imports.py`). Точки
  входа: `src/master/main.py`, `src/master/startup.py`,
  `src/master/master-cli.py`, `src/worker/template_worker.py`,
  `src/worker/worker-cli.py`, `src/wallet/{wallet,webwallet}.py`. Панель —
  `src/webserver/`.
- Модули мастера: `master/templates.py`, `template_service.py`,
  `template_wiring.py`, `verification.py`, `acceptance.py`, `blocks.py`,
  `workers.py`, `states.py`, `state_quota.py`, `quotas.py`, `rate.py`,
  `blobs.py`, `mempool.py`, `peer_blocks.py`, `sync.py`, `reorg.py`, `forks.py`,
  `push.py`, `lazy_verify.py`, `snapshot_sync.py`, `http/*`.
- Модули воркера: `worker/template_client.py`, `template_runner.py`,
  `template_http.py`, `template_compute.py`, `runner.py`, `client.py`,
  `cp2k.py`, `cp2k_input.py`, `cp2k_run.py`, `cp2k_verify.py`, `cp2k_log.py`,
  `scf_ladder.py`, `scf_canary.py`, `profile_policy.py`, `status.py`.
- Цепь/протокол: `protocol/{consensus,template,geometry,geometry_v301,
  geometry_v8,geometry_v9,block,tx,wire,hashing,fingerprint,spin,genesis}.py`,
  `chain/{blocks,verify,novelty,schedule,utxo_commit,utxo_trie,index*,queries,
  files_views}.py`.
- Тесты: `test/test_zero_trust.py` (551 проверка), `test/attack_suite.py` (89),
  `test/test_secure.py` (24), `test/test_push_fork.py` (42),
  `test/test_reorg_window.py` (96),
  `test/test_scf_ladder.py` (92), `test/test_v301_templates.py` (71),
  `test/test_v301_service.py` (59), `test/test_v301_protocol.py` (53),
  `test/test_v301_block.py` (31), `test/test_v301_audit.py` (12),
  `test/test_audit_fixes.py` (12), `test/test_branch_rollback.py` (43),
  `test/test_blob_recovery.py` (11),
  `test/test_newborn_sync.py` (38), `test/test_push_sync.py` (20),
  `test/test_work_gated_branch.py` (37), `test/test_local_finality.py` (17),
  `test/test_lazy_parallel.py` (22), `test/test_v301_client.py` (41),
  `test/test_v301_runner.py` (19), `test/test_v301_compute.py` (21),
  `test/test_worker_status.py` (16), `test/test_v31_gap.py` (30),
  `test/test_geometry_v8.py` (48), `test/test_geometry_v8_chemistry.py` (61),
  `test/test_geometry_v8_dispatch.py` (38), `test/test_geometry_v9.py` (34),
  `test/test_profile_v3.py` (49), `test/test_update_settings.py` (17),
  `test/test_genesis.py` (22),
  `test/check_project.py --no-cp2k` (PASS=99) и полный с CP2K (PASS=106, 360.5 с на профиле v32),
  `test/test_docs.py` (100%),
  `ruff check src test` чисто, ratchet mypy в `test/test_types.py`
  (снимок: 49 ошибок <= 55 baseline, 23 файла).

## 4. Инварианты, которые должны выполняться (не находки; нарушения — да)

1. Числа берутся у мастера: E/силы/gap/mag/диполь/заряды — только из прогона
   CP2K мастера от сданного состояния; телеметрия воркера только для лога.
2. Геометрия — draw шаблона для `geom_version` блока, не выбор воркера;
   `template_hash` покрывает system, composition, dim, n_atoms, nonce, base,
   worker_address, geom_version и полный `cp2k_params`.
3. Блок пишется только после того, как физика прошла на этом узле: SCF сходится
   за 3 шага (OT) или 6 (SMEAR) с точным профилем заголовка, WAVELET boundary
   warning отсутствует, а блобы помечаются used только проверенным блоком.
4. Одна единица работы оплачивается один раз: дедуп по хешу шаблона и
   фингерпринту структуры до CP2K; точный выход награды только на адрес шаблона.
5. Приём списывается (квоты воркера/IP/узла, пул новых ключей) после дешёвых
   проверок и до CP2K; загрузка состояния списывает квоту до первого байта;
   история воркера пишется для шаблонных блоков и переживает пропажу файла
   через восстановление из цепи.
6. Деньги целые; эмиссия и зрелость — консенсус; `utxo_root` совпадает с
   множеством после каждого блока.
7. Выбор ветки — только проверенная CP2K работа и только выше общего предка;
   проверка от головы вниз до строгого превышения, без абсолютного окна и без
   особого newborn/stale reset; long/newborn/stale/adult идут одним work-гейтом;
   verified помечаются только проверенные высоты, проверка продолжается ленивым
   верификатором; доказанная ложь восстанавливает `rollback.json`; missing blob —
   карантин пира и счёт по ветке (см. §2.8). Деньги для кошелька — локальная
   политика `dft_finality` по `dft_status.json`.
8. Admin API только loopback или по токену; proxy-заголовкам не верим; транспорт
   вне loopback шифрован; `/submit-state` только по тикету/loopback; транспортный
   ключ узла не выводится из seed кошелька.
9. Пир не может заставить произвольный URL (включая IPv4-mapped, 6to4,
   Teredo, NAT64 и IPv4-compatible встроенные IPv4-адреса), блоб, огромное тело
   или неограниченный пересчёт; редиректы не исполняются, а соединение один раз
   разрешает имя и подключается к проверенному адресу (нет DNS rebinding);
   лимиты покрывают блок, блоб, состояние, архив, реорг, поиск веток, дедлайны
   CP2K и кэши очередей.
10. Идентичность цепи — `block_id` genesis; каждая транзакция несёт `forkid`;
    другой genesis — другая сеть.
11. Мусорный JSON/пирские данные не вылетают из вердикт-функции исключением:
    огромные целые, не-объекты в транзакции, нестроковый `txid`, `NaN`/
    `Infinity` (JSON-константы отвергаются при разборе) и плохие значения
    профиля дают кодированные проблемы (`TX_SHAPE`, `TX_TXID`, `DFT_NUMBER`,
    `BLOCK_COMPOSITION`, `BLOCK_GEOMETRY`, `TEMPLATE_SHAPE`, ...), а не HTTP 500
    и не обрыв глубокой проверки; стоимость ограничена.
12. Мультиплетность — консенсусные данные, а не переопределение из конфига:
    task cfg воркера вычисляет `effective_multiplicity(n, cfg)` (даже при
    `multiplicity: 0` в config.json), а блок пира пересчитывается с
    `multiplicity`, `charge`, `composition` и `chemistry` из заголовка.

13. Никакая ветка/цепь с неверифицированным префиксом выше общего предка не
    может считаться основной/окончательной для платежей, задач и транзакций:
    сравнение работы идёт только по CP2K-проверенным блокам и только выше
    общего предка, проверка — от головы вниз; особого newborn/stale reset и
    абсолютного окна нет; missing state blob — ошибка/карантин пира, счётчик
    по ветке; локальная окончательность денег (`dft_finality=block`) не даёт
    зачислить/потратить монеты из непроверенного ancestry. time-to-finality и
    стоимость атаки подтверждены количественно.

## 5. Что проверять

### 5.1 Деньги и консенсус

- Coinbase: точная награда воркера обычным `p2pkh`, единственный coinbase, потолок
  эмиссии, комиссии, нет двойной оплаты или запертого выхода; `or`/`timelock` не
  могут спрятать или заморозить награду воркера. Зрелость coinbase 30 блоков в
  `validate_tx` и гейтах блока.
- Переводы: целые значения, отрицательные/NaN/переполнение, двойная трата в
  одном блоке и между блоками, отсутствующие/чужие/повторные подписи, гибрид
  Ed25519 + ML-DSA-65, привязка `txid`, `forkid`, witness не в `txid`. Мусорные
  формы: не-объектные `inputs`/`outputs` -> `TX_SHAPE`, нестроковый `txid` ->
  `TX_TXID`, не-dict tx, огромные целые в `dft.json`/`cp2k_params` -> кодированная
  проблема, а не `OverflowError`, `AttributeError` или HTTP 500; `tx_root_of`
  возвращает несовпадение для мусорной tx.
- Политики: дубликаты/счёт/PQ-ключ `m_of_n`, `timelock`, длина/хеш preimage
  `hashlock`, индекс ветви `or` и правило одного `or`; неизвестные поля
  отвергаются.
- Шаблоны: изменение `worker_address`/`base`/`n_atoms`/`geom_version`/
  `cp2k_params` ломает `template_hash` и `block_id`; выплата внутри хеша; base
  вне окна 10 блоков; base в другой ветви; дубликат структуры отвергается до
  CP2K.
- Квоты/история: квота размера `min(80, round(10*s^1.5))` (`size_slots`, потолок
  80, база 10), пол не падает на закрытый размер, резервы и счётчики
  очереди/pending, нет обхода новым ключом или IP; живые офферы шаблонов:
  доверенный 4/воркер, недоверенный 1/воркер + 2/адрес + 4/IP + 16 на узел
  (старые вытесняются); гейт `tail_verified` требует проверки последних 30
  блоков до выдачи шаблона; шаблонные блоки пишутся в `workers_history.json`;
  отсутствующая история восстанавливается из заголовков цепи
  (`worker_address`); доверие по адресу только при доказанной выплате из
  кошелька, pool-заявка ключуется идентичностью узла; возврат квоты при
  временном отказе.
- Реорг/выбор ветки (локальная политика мастера, без смены консенсуса):
  - работа сравнивается только проверенная и только выше общего предка; проверка
    от головы вниз (`remote, remote-1, ...`), без абсолютного окна и без
    особого newborn/stale reset; одна ветка — один work-гейт;
  - дешёвый гейт по заявленной работе отсекает длинную, но лёгкую ветку без
    CP2K; длинная тяжёлая проходит потоковый структурный/денежный precheck всей
    ветки без state-блобов (заголовки, транзакции, coinbase, UTXO, utxo_root,
    новизна/окно base, `check_states=False`) до CP2K/отката, sha256-привязку
    байтов и `_reset_to_ancestor` только после победы по работе;
  - старая ветка сохраняется (`rollback.json`) и восстанавливается при
    доказанной лжи; равенство оставляет первую ветку;
  - missing blob — ошибка пира: ветка не применяется, пир карантинится; ленивый
    верификатор считает сбои по ветке (tip `block_id`), после
    `MAX_TRANSIENT_TRIES` откатывает/восстанавливает ветку;
  - локальная окончательность денег: `chain/finality.py` + `wallet.json`
    `dft_finality` (`block`/`warn`/`off`), `awaiting_dft`, `max_utxo_height`;
    UTXO-правила консенсуса не меняются;
  - подмена блоков в индексе/статусе после реорга.
- Снимки/доказательства: поддельный лист, чужой корень, неверный `seq`,
  доказательство для другого ключа, установка без проверенной головы или
  `--trust`.

### 5.2 Заголовок, хеши, сериализация

- Канонический `Wire`: порядок ключей, `-0.0` vs `0.0`, `400` vs `400.0`, NaN/Inf,
  неограниченные int, вложенные map/list; один объект = один хеш.
- Набор полей заголовка: 23 поля у genesis (`HEADER_FIELDS`) vs 26 у шаблонного
  блока (`HEADER_FIELDS_V301`); version, `block_id`, `prev_id`, `tx_root`,
  `utxo_root`, `dft_sha256`, `geom_version`, `template_hash`, `base`,
  `worker_address`, `state_path`; неизвестные/отсутствующие поля отвергаются;
  `state_path` должен равняться `blobs/<state_sha256>.wfn` (проверяется также в
  `PushSync.push_block`).
- Пересчёт хешей после любого изменения; проверка `dft.json`: конечные числа,
  согласованность species/геометрии/размера/заряда/мультиплетности/диаметра,
  карта изолированных атомов только в первом вычисленном блоке, вывод E_binding.

### 5.3 Приём DFT (ядро доверия)

- Валидация профиля шаблона (`profile_valid`): фиксированный гамильтониан,
  границы и строгость типов, неизвестные ключи, OT-ключи, полнота набора
  SMEAR-ключей и запрет устаревших ключей, потолок температуры SMEAR 300 K,
  границы `added_mos`; огромные целые из JSON в целых полях (`max_scf`,
  `cutoff`, ...) дают проблемы границ, а не `OverflowError`/HTTP 500; целые поля
  не конвертируются в `float`.
- Размер/квота загрузки состояния до первого байта; хеш состояния привязан к
  проверенному файлу; нет обхода через inline base64; `max_state_bytes(n)`;
  gzip-хранение — `state_sha256` по несжатым байтам.
- Вердикт CP2K: 3 шага SCF (OT) / 6 (SMEAR); restart реально прочитан (нет
  отката на ATOMIC GUESS); nao/columns/nspin, занятые столбцы открытой оболочки,
  столбцы SMEAR `n_occ + added_mos`, каноническая согласованность WFN;
  SMEAR-**подготовительный** WFN никогда не принимается как финальный.
- Отказ по WAVELET boundary warning в воркере, мастере и пути пиров (код выхода
  CP2K 0 — не успех!); правило ячейки `box_padding >= 5`, `min_cell_size >= 12`.
- Тинтованные E/силы/gap/mag/диполь; NaN/Inf; чужие species; неверная геометрия;
  `n_atoms` выше потолка; неверный `dim`/ячейка; энергия SMEAR включает −T·S и
  сообщает температуру профиля.
- Слоты проверки и `BUSY`: медленный CP2K не должен блокировать `/get-template`,
  офферы, коммиты очереди или event loop; O(n^2)-draw геометрии и CP2K идут вне
  замка template service (сначала дешёвые проверки, затем перепроверка под
  замком); timeout/busy не должен терять оплаченную работу.
- SCF-лестница: фазовые дедлайны, продолжение при `max_scf`, плоский хвост vs
  расходимость, SMEAR-подготовка никогда не сдаётся, финальный профиль
  консенсуса применяется, JSONL-статистика ограничена; провал локальной проверки
  сообщается как SCF-ошибка до загрузки. В v32: `profile_valid` отвергает
  cutoff < 600 и box_padding < 5; `patient_until` ограничивает patient-ступень
  долей дедлайна (0.65/0.95); `smear_finalize` — FULL_ALL, `consensus_polish`
  без override; дефолтный дедлайн 5400 с (`template_compute.DEADLINE_SEC`).
- Различия сборок CPU/ядра: допуски; маркер `.verified.json` не доверяется слепо
  в `verify_chain(deep=False)`.
- Кодированные вердикты: отказы результата/геометрии/шаблона несут стабильные
  коды (`TEMPLATE_SHAPE`, `GEOMETRY_MISMATCH`, `STATE_SYNTAX`, `NAO_MISMATCH`,
  `NOT_CONVERGED`, `STATE_TOO_LARGE`, `DFT_SPECIES`, ...); локальные сбои машины
  retryable (`BLOCK_STATE`), окончательно невалидные результаты — нет
  (`FINAL_REJECT`).

### 5.4 Сеть, транспорт, администрирование

- TOFU и подписанный `/secure/hello`; AAD конверта X25519/HKDF-SHA256/AES-256-GCM
  (from/to/method/path/ts), replay nonce/ts, подмена шифртекста, смена ключа;
  ключ узла — не ключ кошелька; явные пути re-pin (master-cli, worker trust,
  панель) проверяют новый ключ до замены пина.
- `/get-template` и `/submit-template-result` требуют валидную сессию; тело не
  может назвать чужой `worker_id`; тикет `/submit-state` одноразовый, с TTL, без
  раскрытия сессии; квота и лимит размера состояния до потока.
- Сессии воркера: registration nonce одноразовый, TTL, replay отвергается;
  проверка сессии в heartbeat; вытеснение молчащих воркеров; перезапуск мастера
  не пропускает старую сессию; несколько воркеров на кошелёк по ключу узла.
- Outbox воркера: готовый результат уходит другому мастеру, пока base свеж;
  временные отказы сохраняют работу и пробуют следующего мастера; окончательно
  невалидные результаты отбрасываются; загрузка состояния каждому мастеру
  кэшируется; пропавшее состояние сообщается.
- `workers_history.json`: шаблонные блоки пишут историю; восстановление из цепи;
  права/атомарная запись; историю нельзя сбросить пересозданием ключа/воркера или
  удалением файла; доверие по адресу только при доказанной выплате из кошелька,
  pool-заявка ключуется идентичностью узла.
- Пиры: кэпы gossip/кандидатов, SSRF/`netpolicy` (строка URL + разрешённый
  адрес; IPv4-mapped/6to4/Teredo разворачиваются), нормализация URL пиров, отказ
  от своего адреса по транспортному ключу, подписанный hello, push/pull mempool,
  ограниченные бюджеты sync/reorg, push применяется только после проверки
  (включая `state_path == blobs/<sha>.wfn`), ленивый откат.
- Администрирование: loopback или `MASTER_ADMIN_TOKEN`, без `?token=`, proxy-
  заголовки игнорируются; обновление панели только по подписанному тегу (список
  доверия смонтирован read-only), проверка до остановки, detached-перезапуск,
  слияние локальных `config.json`/`worker.json` сохраняет владельца и
  каноническое форматирование. `scripts/update_remote.sh` (`make update`):
  SSH-ключ во временном файле 0600 с trap-очисткой, `BatchMode=yes`,
  `ConnectTimeout=15`, `StrictHostKeyChecking=accept-new`; `CONTAINER`/
  `UPDATE_TAG` экранируются `printf %q`, подпись тега проверяется до остановки
  ролей, роли восстанавливаются по сохранённому `/proc/<pid>/cmdline` только
  после успеха `panel_update.sh`, ненулевой exit code при сбое любого сервера,
  секреты/ключ не печатаются в лог.
- Панель: сессия/CSRF/политика паролей (12 символов), экранирование XSS, область
  статики, `PANEL_BIND` по умолчанию и TLS; никаких секретов в логах и git.

### 5.5 Доступность и лимиты

- JSON/zip-бомбы, огромные тела, размеры блока/состояния/блоба, степень сжатия,
  чистка `incoming`, GC блобов; исчерпание памяти и диска; размер состояния против
  `max_state_bytes(n)`.
- Квота `/submit-state` списывается один раз (воркер/IP/узел), гонка резервации
  (N параллельных chunked-загрузок), возврат при timeout/oversize/empty.
- Флуд регистрации: `max_registered_workers` (по умолчанию 200),
  `max_workers_per_address` (по умолчанию 8), `reg_limit_per_ip` (по умолчанию 60
  за окно 60 с), Sybil/история/пул новых ключей (2 ready / 2 своих задачи / 15
  всего на узле / 4 на IP в час); живые офферы шаблонов ограничены как в §5.1.
- Mempool по числу+байтам, вытеснение по комиссии, правило замены, лимиты
  tx push/pull.
- Время и параллельность CP2K; отмена по дедлайну; никаких блокировок на время
  CP2K в template service; границы пула ленивого верификатора.
- Кэш префикса шаблонов ограничен (одна запись на цепь); инвалидация кэша
  индекса блоков; откат при битом `index.db`; битая очередь шаблонов сохраняется
  (не очищается молча).

### 5.6 Экономика и внепротокольный рынок

- Перевод монет, комиссия, подтверждения, зрелость, атомарность, двойная трата
  при реорге.
- Доказательство выполнения: `block_id` + `dft.json` + подписи; метаданных
  достаточно сопоставить оплату и кадр; в доках нет встроенного обещания escrow.
- Награду воркера нельзя украсть/заморозить сборщиком; нет сверхэмиссии; реорг не
  оставляет неоплаченный кадр.
- Sybil/квоты не дают сжечь бюджет узла; один кошелёк может запускать несколько
  воркеров в пределах `max_workers_per_address`.
- Масштаб: n=2..2000, 10^5 блоков, много мастеров; лимиты не отказывают
  нормальной работе.
- HTLC атомарный своп: hashlock+or+timelock, preimage только в claim, возврат
  после timelock, гонка claim/refund, защита от replay по `forkid`.

### 5.7 Файлы кошелька и хранение ключей

- Шифрование Argon2id + ChaCha20-Poly1305, привязка AAD к адресу, неверный пароль,
  испорченный файл/seed, backup/restore, смена пароля, переименование/удаление
  кошелька; файлы и бэкапы кошельков не в git; режим reward address не требует
  ключей кошелька.

### 5.8 Внепротокольные части рядом с протоколом

- MACE pipeline и light client читают цепь; клиент со структурным «доверием к
  хешу» не должен заявлять физическую проверку без CP2K (`physics_verified`).
- Дампы/бэкапы не содержат секретов.

### 5.9 Практическая окончательность, двойная трата и ленивая проверка

- Проверьте, что ветка ранжируется только по CP2K-проверенной работе и только
  **выше общего предка**, а проверка идёт от головы вниз до строгого
  превышения (`sync.py::_reorg_from_peer_impl`, `_verify_tail_before_reset`,
  `_reset_to_ancestor`). Нет абсолютного окна и нет особого newborn/stale reset:
  длинная ветка, newborn и взрослая идут через один work-гейт.
- Длинная, но лёгкая ветка должна отсекаться дешёвым гейтом без CP2K; длинная
  тяжёлая — структурно precheck'аться целиком до CP2K/отката, с побайтовой
  привязкой; старая ветка сохраняется (`rollback.json`) и восстанавливается при
  доказанной лжи.
- `peer did not give blob`: проверьте, что реорг не применяет ветку и
  карантинит пира, а `lazy_verify.py` ведёт счёт **по ветке** (tip `block_id`),
  после `MAX_TRANSIENT_TRIES` откатывает/восстанавливает ветку; per-seq счётчик не
  даёт бесконечного окна.
- Локальная окончательность денег: `chain/finality.py` строит непрерывный
  проверенный префикс по `dft_status.json` (genesis — по правилу; разрыв/чужой
  `block_id` останавливают); `wallet.json::dft_finality` = `block|warn|off`;
  `available_utxos(max_utxo_height=...)` не даёт тратить монеты выше префикса при
  `block`; `web.collect`/`send`, CLI и `views` показывают `awaiting_dft`.
  Проверьте, что это не меняет UTXO-правила консенсуса и что другие мастера
  решают сами.
- Оцените time-to-finality и стоимость атаки при `dft_finality=block` и `warn`;
  проверьте отсутствие обхода через push/первичный sync.

## 6. Требования к воспроизведению

Запускайте внутри контейнера (система по умолчанию — Cu в `src/config.json`;
офлайн-набор строит медные фикстуры):

```bash
python3 test/check_project.py --no-cp2k
python3 test/check_project.py
python3 test/test_zero_trust.py
python3 test/attack_suite.py
python3 test/test_secure.py
python3 test/test_snapshot_sync.py
python3 test/test_reorg_window.py
python3 test/test_work_gated_branch.py
python3 test/test_local_finality.py
python3 test/test_scf_ladder.py
python3 test/test_v301_service.py
python3 test/test_v301_templates.py
python3 test/test_v301_protocol.py
python3 test/test_v301_block.py
python3 test/test_v301_audit.py
python3 test/test_audit_fixes.py
python3 test/test_lazy_parallel.py
python3 test/test_imports.py
python3 test/test_architecture.py
python3 test/test_docs.py
python3 test/test_logs.py
python3 test/test_types.py
ruff check src test
```

Снимок на момент написания (v32 fork, 2026-12-20): `test_zero_trust` 551
проверка, `attack_suite` 89, `test_secure` 24, `test_reorg_window` 96,
`test_scf_ladder` 92, `test_v301_templates` 71, `test_v301_service` 59,
`test_v301_protocol` 53, `test_v301_block` 31, `test_v301_audit` 12,
`test_audit_fixes` 12, `test_branch_rollback` 43, `test_newborn_sync` 38,
`test_push_sync` 20, `test_lazy_parallel` 22, `test_snapshot_sync` 25,
`test_v301_client` 41, `test_v301_runner` 19, `test_v301_compute` 21,
`test_worker_status` 16, `test_v31_gap` 30, `test_geometry_v8` 48,
`test_geometry_v8_chemistry` 61, `test_geometry_v8_dispatch` 38,
`test_profile_v3` 49, `test_update_settings` 17, `test_genesis` 22,
`test_work_gated_branch` 37, `test_local_finality` 17, `test_docs` 100%,
`check_project --no-cp2k` PASS=99, полный с CP2K PASS=106 (360.5 с, профиль v32), `ruff`
чисто; ratchet mypy в `test/test_types.py` (49 ошибок <= 55 baseline, 23 файла).
`attack_suite`, `test_secure` и `test_snapshot_sync` гоняются отдельно от
`check_project` (`make test`).
Перезапустите и зафиксируйте реальные числа; для находки о правиле нужен новый
repro; если правило уже проверяется, покажите исполняемый контрпример.

## 7. Отчёт (на русском)

Для каждой находки:

```
ID: A-N
Severity: Blocker / High / Medium / Low / Info
Area: consensus/money | DFT | P2P | data | keys | operations | process
Where: file:line
Scenario: кто что делает, по шагам
Fact: что делает код (цитата/запуск)
Expected: какой инвариант нарушен
Repro: точная команда/скрипт и вывод
Fix: минимальное изменение + регрессионный тест
```

Итог: вердикт (Go/No-Go), HEAD-коммит/ветка/дата и контейнер/образ, таблица
находок по важности, что реально запускалось (команды и числа), что не
проверялось и почему, и три главных исправления.

## 8. Готово

- Каждый раздел §5 покрыт или явно помечен «не проверялось, причина».
- Каждая High/Blocker имеет исполняемый repro.
- Инварианты проверены чтением кода, а не только тестами; тесты проверены на
  тавтологию/пробелы.
- Отчёт на русском, без секретов и приватных ключей.
