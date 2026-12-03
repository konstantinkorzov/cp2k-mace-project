# TODO

## 4. Консенсус: время в блоке и адаптивное число атомов (обсуждение)

Требования владельца (2026-12-02): делать **после** рефакторинга, сейчас только
сбор требований и вопросы.

1. **Время блока**: в заголовке **уже есть** `created_at` (ISO 8601 UTC, входит
   в `block_id`; сейчас проверяется только синтаксис) — новое поле не нужно.
   v17 проверяет его: ±1 день от предыдущего блока, строго позже медианы
   последних 11, не больше +2 ч от локальных часов. Мастер пишет свои часы,
   поднимая значение, если оно не строго больше предыдущего блока.
2. **Главное требование: в среднем блок ищется 10 минут.** Окно измерения —
   **10 блоков**.
3. Бутстрап **по старому расписанию**: n = 2 (10 блоков), 3 (28), 4 (52),
   5 (80) — всего 170 блоков; с высоты 170 начинается адаптив.
4. Правило шага: **«ближайшая ступень» с запасом 15 %** (сравнение в логарифмах,
   стоимость ~n³), шаг не больше одного атома за эпоху; пол 2.
5. **Мастера не отвергают более сложный блок, чем требует консенсус**: принимается
   `n ∈ {expected, expected+1}` (решение 2026-12-02). Проверка блока идёт по
   ЕГО `n` (размер state, геометрия), а не по расписанию; больше чем на ступень —
   отказ (иначе пир пришлёт `n=2000` и заставит пересчитывать часы — DoS).
   Такие блоки **не учитываются в замере эпохи**; если в эпохе меньше 6 блоков с
   `n == expected` — решение держать, а не менять. Событие
   `block.harder_accepted` в лог. На 2D-высотах блок с +1 может не влезть в
   ячейку — тогда он невалиден по геометрии, и это норма.
6. **Изолированный атом в первом блоке**: блок 1 несёт `e_isolated_atom`
   по **каждому элементу состава** — Cu/Fe один прогон, для Al2O3 — Al и O
   (существующий `blocks.isolated_atom_energy` уже считает по элементу). Мастер
   пересчитывает значение, как любое другое число, следующие кадры берут
   `E_binding` из него. Задача блока 1 становится составной (N изолированных
   атомов + кластер), и блок 1 тяжелее — его не надо учитывать в замере эпохи.

Решения (2026-12-02):
- понижение `n` требует двух медленных эпох подряд;
- время: ±1 день к предыдущему + MTP(11) + «не больше +2 ч» + клэмп интервала
  1200 с при замере;
- `E_iso` — по числу на элемент в блоке 1 (для Al2O3: Al и O);
- версия: `BLOCK_VERSION = 17`, набор полей заголовка не меняется; цепь пока
  пустая — миграция не нужна, нужно только согласие всех узлов;
- реорг: n на высоте вычисляется из времён ветки; при другой истории та же
  высота может требовать другого n — ветка проверяется целиком.

Сделано:
- [x] Этап 1 — чистое правило расписания в `consensus.py`: `Schedule`,
  `decide_atoms`, `median_time`, `block_time_problem`, константы `V17_*`.
  Тесты — группа `schedule_v17` (17 проверок: лестница, MTP, пол, запас 15 %,
  две медленные эпохи, границы времени, три синтетические цепи). **`BLOCK_VERSION`
  пока 16** — новое правило никуда не подключено, узлы работают по-старому.
- [x] Этап 2 — подключение (без смены версии): новый модуль
  `dftnet/chain/schedule.py` (времена и `n` из заголовков цепи, кэш по
  `block_id`) и `Schedule` по ним; `blocks.write_block` поднимает `created_at`
  до `prev + 1`; `validate_header`/`verify_block`/`verify_chain` проверяют
  `block_time_problem` (prev, окно 11, +2 ч) и берут ожидаемое `n` из цепи;
  `expected ≤ n ≤ expected+1` на приёмке пира (state, species, E_binding — по
  фактическому `n`), событие `block.harder_accepted`; задача, квоты state и
  `dim` идут от того же `n` (`taskqueue.stage_at_height`/`stage_now`);
  реорг-преcheck получает время и окно ветки. Тесты — `schedule_v17`, 30
  проверок. **`BLOCK_VERSION` ещё 16.**
- [x] Этап 3 — переключение: `BLOCK_VERSION = 17`. Правила времени и
  адаптивного расписания стали живыми правилами заголовка; `block_id` у всех
  блоков другие (версия входит в хэш), цепь была пустой — миграции нет.
  FORMAT/WHITEPAPER/PROTOCOL_CHANGELOG/ARCHITECTURE обновлены тем же
  коммитом; тест отвергает предыдущую версию. Полный прогон — 938/938,
  attack_suite 21/21, secure 15/15, `check_project --no-cp2k` PASS=20.
  Реальный CP2K-прогон (`--elements Cu`) — PASS=26, числа совпали с прежними.
- [x] Этап 4 — `E_iso` по элементам в блоке 1: первое задание составное
  (список элементов в задаче, воркер считает каждый изолированный атом,
  `compute_isolated_atoms`), мастер сверяет карту со своими стартовыми
  прогонами и пишет её в `dft.json`; следующие блоки берут `E_binding` из
  блока 1 (`acceptance.e_iso_from_chain`), а не из локального кэша. Чистые
  проверки в `_dft_problems`: карта только в блоке 1, ключи = состав,
  `e_binding` следует из карты и E. Тесты — группа `e_iso_block1` (12
  проверок); полный прогон 950/950.
- [x] Этап 5 — реорг/пиры: ожидаемый `n` ветки считается из ЕЁ времён и
  размеров (`reorg.branch_schedule`; блоки ветки записываются в `Schedule` по
  мере проверки), а не из высотной лестницы. Тест — `reorg_v17`; полный
  прогон 953/953.
- [x] CP2K 2026.2 на CPU-базе (2024.3 больше не нужна): `Dockerfile` и
  `Makefile` пинят `2026.2_mpich_generic_psmp`, GPU — `2025.1` (CUDA P100
  новее нет); `CP2K_BUILD_EXPECTED` принимает и 2024.3 — блоки проверяются
  пересчётом. Парсеры лога принимают оба формата (энергия `[hartree]` без
  двоеточия; силы блоком `FORCES|` вместо `.forces`). База Ubuntu 26.04:
  системный python под PEP 668 (ставится только uv), entrypoint `launch`
  перезаписывает PATH —venv возвращается wrapper'ом и profile.d. Живой
  прогон: E_iso и E совпали с 2024.3 (1e-9 / 1e-4), SCF 921 с против 1017 с;
  тесты — 960/960, новая группа `cp2k_parsers`.
- [x] Двухузловой прогон (2026-12-02): два контейнера (`netA`, `netB`),
  мастер + воркер на A, второй мастер на B (`--peer` через host-gateway).
  A собрал блок 1 v17 с картой `e_isolated_atom`, B скачал blob, пересчитал
  блок в CP2K и принял его: `block_id` и `dft_sha256` совпали байт-в-байт
  (`dd57bc4e…`, E = −2613.277250 эВ). Прогон нашёл и закрыл 4 дефекта:
  `E_iso` считался после старта catch-up; `project_root` принимал `<repo>/src`
  за песочницу (воркер держал кошелёк в `src/results`); `--results-dir`
  пересоздавал `CONFIG`, а HTTP-контексты держали старый словарь (upload и
  проверка смотрели в разные каталоги); `_fetch_blob` хэшировал gzip-байты
  вместо распакованного состояния. Плюс проверка выплаты воркером шла через
  шифрованный JSON-клиент и не могла прочитать zip. Тесты: `paths`,
  gzip-дайджест; полный прогон 956/956.
- [x] Согласованы все правила (бутстрап 10/28/52/80, полоса `expected+1`,
  замер без тяжёлых блоков, два медленных эпохи для понижения, MTP-11 + 2 ч +
  клэмп 1200 с, `E_iso` по элементу в блоке 1, v17).
- [x] Спецификация в доках: `doc/en|ru/FORMAT.md` — раздел «Draft: protocol v17»;
  `doc/en|ru/WHITEPAPER.md` — §5.5; код этапа 1 — в `consensus.py`.

Следующие этапы:
1. Двухузловая проба на составной системе (Al2O3): карта `E_iso` по Al и O,
   составное задание и приём второй стороной.
2. Двухузловая проба ветки с «более сложным» блоком (`expected+1`) и реорга.

Текущий статус пробы (2026-12-03, v20): **пройдена**. Перезапущены `netA`
(мастер+воркер) и `netB` (мастер с `--peer`), свежие каталоги `resultsA2` /
`resultsB2` (+ `results/` для кошелька воркера).

- оба мастера на старте генерировали разную идентичность пустой цепи
  (`e6c2e7bc…` у A, `37e416d1…` у B) — так и должно быть;
- стартовый `E_iso` — ~22 минуты CPU (22 SCF-шага), `E = −1306.140389 эВ`
  (−47.99977441 Ha) — совпало с известным значением;
- воркер взял задание `n2_t00000_…`, посчитал `E_iso` и кластер Cu2
  (1071 с): `E = −2612.114264 эВ`, `E_binding/atom = −0.083258 эВ`,
  `Gap = 0.3035 эВ`; мастер принял (3-шаговая проверка restart) и записал
  блок 1: высота 1, head `22ab155a…`, `chain_id` `e6c2e7bc…`;
- B догнал: скачал блок и blob, пересчитал CP2K (`peer_1.inp`, ~6 мин) и
  принял — **та же высота, тот же head, та же `chain_id`**; `python3 -m
  dftnet.chain` на обоих узлах: `ok: true, blocks: 1, problems: []`, и
  `sha256` файла блока и блоба совпадают (`066de98e…` / `07cfe0aa…`).
- прогон нашёл живой баг: `python3 -m dftnet.chain` падал на сериализации
  множества `used_blobs` (`TypeError: Object of type set is not JSON
  serializable`) — исправлено, CLI теперь ещё и возвращает код 0/1;
  регрессия `test/test_chain_cli.py`.

### Живая проба Al2O3 (2026-12-03, v20)

- составное задание выдано верно: `n=5` (кратно формуле), `species`
  Al/Al/O/O/O, в очереди 10 задач этапа 1;
- `E_iso` Al сошёлся: −52.880541 эВ (−1.94332406 Ha), 17 шагов, ~7 мин;
- **`E_iso` O не сошёлся**: OT упирается в 2.18e-4 (энергия при этом
  убывает на ~3e-7 Ha/шаг). Мастер пишет «E_iso not computed» и идёт
  дальше, но `acceptance.check_isolated_atoms` требует эталон по КАЖДОМУ
  элементу — блок 1 на Al2O3 в таком виде невозможен;
- найден и исправлен баг воркера: в `potential` задания уходит строка-
  описание «Al:GTH-PBE-q3, O:GTH-PBE-q6», а `_local_cfg` ждал одно имя из
  каталога → `unknown pseudopotential`, задача падала, lease висел до
  истечения. Теперь каждая часть строки проверяется по каталогу;
  регрессия — test_zero_trust (F2b);
- открытый вопрос (нужно решение владельца): мультиплетность изолированного
  атома. При `multiplicity=0` CP2K берёт чётность электронов (у O 6 e- →
  синглет), а основное состояние O — триплет; это вероятная причина плато.
  Таблица основных состояний по элементу меняет `E_iso` в блоке 1, т.е.
  данные протокола (возможен bump версии) — поэтому не правил.

Проба продолжается без участия агента (мастера и воркер работают дальше на
блоке 2); смотреть:

```
docker exec netA tail -20 /workspace/.netA2-master.log
docker exec netA tail -10 /workspace/.netA2-worker.log
docker exec netB tail -10 /workspace/.netB2-master.log
docker exec netA python3 /tmp/status.py    # /chain/height на A
```

Где менять (когда согласуем):
1. `dftnet/protocol/consensus.py` — `BLOCK_VERSION = 17`, `stage_for_height(seq, times)`
   вместо чистого `seq`, правила шага и клэмпы.
2. `dftnet/protocol/block.py` — семантическая проверка `created_at` (границы,
   медиана, «не из будущего»); приёмка `expected ≤ n ≤ expected+1`.
3. `dftnet/chain/blocks.py` — `created_at` от часов мастера с подъёмом до
   `prev + 1`; `E_iso` первого блока как проверяемое значение.
4. `dftnet/chain/verify.py`, `dftnet/master/sync.py` — ожидаемый n в
   `_precheck_branch`/`verify_chain` считается из времён ветки.
5. Тесты: границы времени, медленное/быстрое окно, осцилляция, реорг, E_iso
   первого блока, составные системы.
6. Доки: `FORMAT.md` (§Draft v17), `WHITEPAPER.md` (§5.5), `PROTOCOL_CHANGELOG.md`,
   `MEASUREMENTS.md` (фактическая скорость на этом железе).

Замер для решения: n=2 — воркер ~15 мин + мастер ~1.3 мин, то есть при одном узле
цель 10 минут недостижима даже на полу; 10 минут — про сеть из нескольких
воркеров (время блока ≈ время расчёта / число параллельных воркеров).

## 3. Поддержка кода агентом и человеком

Сделано (2026-12-02):
- [x] `AGENTS.md` — контракт репозитория: правила, команды, карта «где менять».
- [x] `make test|test-list|test-only|audit|ratchet|lint|types`.
- [x] `test_zero_trust.py --list / --only ok,peer` (58 групп, одна ~1 с).
- [x] `ruff` (F, E9, W291-293) в `pyproject.toml`; найдено и исправлено
      30 неопределённых имён — включая **отключённый лимит регистраций**
      и сломанный `sync_from_peer` (тесты их не ловили).
- [x] `mypy` как ratchet: `test/test_types.py` + `types_baseline.json` (67
      ошибок, только вниз), шаг в `check_project` (PASS=18).
- [x] CI `.github/workflows/ci.yml`: ruff, офлайн-набор, типы, attack suite,
      границы слоёв — без образа CP2K.
- [x] `doc/en|ru/THREAT_MODEL.md`: активы, границы доверия, инварианты,
      таблица «поверхность атаки → тест» + правило «находка → регрессионный check».
- [x] Регрессионные проверки на два найденных бага (`sync_smoke`,
      `registration_guard`), обе проверены внедрением ошибки обратно.

Осталось (по приоритету):
- [x] Закрепить зависимости: `requirements.txt` (мастер + офлайн-набор),
      `requirements-worker.txt` (MACE/ASE), `requirements-dev.txt` (ruff, mypy,
      pip-audit) — всё по `==`, torch — ARG `TORCH_VERSION` в Dockerfile
      (CUDA-колесо с другого индекса), pip/setuptools/wheel тоже пинованы
      (в apt-сборке были 59.6 и 0.37 с CVE). `pip-audit` в CI + `make audit-deps`;
      `make audit-deps-env` — полная картина окружения.
      В образ добавлен `python3-venv`: без ensurepip pip-audit не может
      разрешить requirements.txt.
- [x] Python 3.12 в образе: база CP2K (Ubuntu 22.04) даёт только 3.10 — она EOL
      (октябрь 2026), и на ней не встают исправленные `pillow`/`filelock` (+59 CVE
      в аудите). Deadsnakes недоступен, а копировать CP2K-бинарники в другой
      libc (python:3.12-slim) — риск для чисел. Выбран самостоятельный CPython:
      python-build-standalone через uv (`PYTHON_VERSION=3.12.16`,
      `UV_VERSION=0.13.12`), venv на `PATH`. `pillow==13.0.0` и
      `filelock==4.2.4` закреплены в `requirements-worker.txt`;
      `pip-audit` по окружению — 0 находок. Проверки: полный `check_project` с
      CP2K под 3.12 — PASS=26, E=-2612.8368 эВ и ΔE=0.0000 совпали с 3.10;
      образ `cp2k-mace-cpu:py312` собран, офлайн-набор в нём PASS=20.
      CI и `requires-python` переведены на 3.12.
- [x] Лок транзитивов (`uv pip compile --generate-hashes`): `requirements.lock`
      (мастер-рантайм) и `requirements-dev.lock` (CI) — полная резолюция под
      3.12, у каждого пакета sha256; образ и CI ставят их с `--require-hashes`,
      поэтому подменённое колесо или дрейф транзитива не проходит. Пересборка —
      `make lock-deps`; `test/test_locks.py` (25 проверок, офлайн) держит лок и
      пины согласованными.
- [ ] Воркерный лок: `requirements-worker.lock` в общем виде невозможен, пока
      torch ставится CUDA-колесом с `download.pytorch.org` (хэш PyPI описывает
      другое колесо). Числовой стек (torch/mace-torch/ase/numpy) уже закреплён
      точно в `requirements-worker.txt`, транзитивы закрывает
      `make audit-deps-env`. Вариант на будущее — `pip download` в артефакт
      per-arch вместо текстового лока.
- [x] Структурные логи: `dftnet/core/log.py` (`event(message, event=..., code=,
      worker=, peer=, ...)`); NDJSON по `CP2K_LOG_JSON=1`, порог по
      `CP2K_LOG_LEVEL`; человек по умолчанию видит ту же фразу.
      Переведены решающие модули: `master/{submit,acceptance,blocks,sync,tasks,
      mempool,blobs,policy,workers,taskqueue,states,config_load}` и роуты
      `{admin,chain,submit,task}_routes`. Заодно убраны 13 мёртвых параметров
      `log=print` (никто, кроме самого `blocks.py`, их не передавал).
      Ratchet: `test/test_logs.py` + `logs_baseline.json` (312 `print` в `src/`,
      только вниз; модуль с общим сливом не имеет права печатать).
- [x] Логи `main.py` закрыты. 44 рантайм-печати → `log.event` с именами
      (`submit.*`, `peer.*`, `sync.*`, `worker.*`, `master.*`, `server.*`);
      10 стартовых проверок/отчётов (заряд, химия, сборка CP2K, кошелёк, целостность
      цепи, очередь стадии) уехали в `src/master/startup.py` с `StartupContext`
      и остались UI-принтами — точка входа теперь ничего не печатает.
      `main.py` 2552 → 2400, prints в `src/` 312 → 264.
- [x] Немые `except`: ratchet в `test_logs.py` (`silent_except` 79, только вниз).
      Залогированы те, что меняют решение: `sync` (марки blob при откате/восстановлении),
      `frames` (нечитаемый блок/геометрия/мета). Остальные — уборка, это норма.
- [x] Немые `except` разобраны по одному (2026-12-03). `worker/cp2k.py` (9):
      парсеры (`float` на строке лога), fallback «боковой `.forces` → лог»,
      уборка `.cube`, кэш детерминированного отказа и его удаление —
      исключение здесь ожидаемо и решения не меняет. `wallet/*` (14): чтение
      доверенного локального каталога, пропуск нечитаемого блока/выхода
      меняет только показ, не цепь; `log` туда не добавлен намеренно — CLI
      пишет JSON в stdout, и строка лога его бы сломала. `chain/blobs.py`
      (4) и `main.py` (14) — уборка/best-effort shutdown, как и было
      записано. Ratchet `silent_except` 79 остаётся потолком.
- [x] Видимость пропусков в кошельке: `collect()` и `tx_details()` отдают
      `warnings` — запись на нечитаемый блок/выход и на сбой
      `chain.balances` (`{"what","seq","block","error"}`), повторы
      схлопываются. `wallet/core._scan` кэширует предупреждения вместе с
      данными, поэтому повторный запрос страницы их не теряет; строка в
      stdout не пишется (CLI отдаёт JSON). Тест: «an unreadable block is
      reported in warnings» в `test_zero_trust` (962 проверки).
- [x] HTTP-слой в пакете: `src/master/{app,guards,*_routes}.py` →
      `dftnet/master/http/`; импорты `from app import …` стали относительными,
      `main` и тесты берут модули из пакета. Пакет теперь импортируется без
      `src/master` в `sys.path`, и `fastapi` встречается только в этом каталоге.
- [x] HTTP-слой проверяется mypy без `exclude`. Первый проход давал 353 ошибки:
      почти все — `_CTX: "X | None"` как готовый объект. Контексты теперь `Any`
      осознанно (их собирает проводка на импорте и заменяют тесты), а остальное
      исправлено по делу: ветка mempool проверяет `cheapest_fee is not None`,
      тело запроса `data: dict | None`, `/admin/config` объявляет `value: Any`,
      11 обработчиков сохраняют `Request` (FastAPI инжектит по аннотации) с
      точечным ignore на дефолт.
- [x] `doc/en|ru/PROTOCOL_CHANGELOG.md`: версии блоков (1, 6, 8, 9, 11, 12, 16),
      транзакций (1-3) и геометрии (1-3) с формулировкой «что ломается»,
      правила (форк, не апгрейд; что требует смены версии) и честная пометка о
      версиях, не оставивших следа в коде (2-5, 7, 10, 13-15).
      Ссылки из `FORMAT.md` и индекса `doc/README.md`.
- [x] Импорт-сортировка `ruff --select I` — 36 файлов одним коммитом;
      `src/dftnet/chain/__init__.py` исключён (`I001`): порядок там смысловой
      (атрибуты → star-импорты → комментарии), а сортировка склеивала два
      `from .verify import …` в одну строку с двойным `noqa`. В конфиге
      прописаны `src = ["src"]` и `known-first-party = ["dftnet"]` (раньше там же
      был `app` из `src/master`, пока HTTP-слой не переехал в пакет),
      иначе `dftnet` и `app` попадали в блок сторонних пакетов. `make lint`
      теперь включает `I`; `main.py` вырос на 6 строк — baseline поднят
      отдельным коммитом.
- [x] Числовые лимиты узла — один объект `policy.NodeLimits` вместо 13 глобал
      `main`: 14 значений из `resolve_limits` (env → config.json → default),
      `main.LIMITS = policy.app_limits(CONFIG)`, админ-API меняет поля на месте
      (`LIMITS.update`). В тестах 71 ссылка `main.X` → `limits.x`, где
      `limits = policy.app_limits()` — тот же живой объект.
- [x] `verify_state_payload` вынесен в `dftnet/master/verification.py` вместе с
      `stale_reason`, `same_geometry`, `decode_inline` и таблицей `NAO_TOTAL`.
      Зависимости мастера приходят через `VerificationContext` (tr/trf, лимит
      inline, допуск, пара квот), который сам вызывается — то есть годится в
      `MasterContext.verify`. `main.py` −180 строк; 22 ссылки в тестах →
      `verification.*`, там же нашли две ошибки типов (`state_file` может
      вернуть `None`) — закрыты проверкой, а не assert.
- [x] Регистрация воркера: `main._register_worker` — тонкая проводка над
      `workers.register(registry, …, ctx=RegistrationContext)`: контекст собирается
      на каждый вызов (лок, живые лимиты, requeue/drop, переведённые причины), а
      реестр стал синглтоном `workers.app_workers(state)`. HTTP-маппинг
      `Overloaded → 503` остался в точке входа и проверяется отдельным чеком;
      22 ссылки в тестах → `register_worker()`.
- [ ] Остаток `main.*` в тестах: 109 имён / 291 ссылка. Первая партия
      переведена (i18n: `tr`/`trf`; `consensus` → `chain.consensus`).
      Дальше — чтение и настройка состояния: `BUSY` 12, `ADMIN_TOKEN` 11,
      `sync_from_peer` 10, `_admin_allowed` 10, `_write_chain_block` 8,
      `requests` 6. Часть — сценарии, которым нужен именно живой мастер,
      а не модуль; `BUSY`/`ADMIN_TOKEN` требуют переноса владения
      состоянием, а не импорта.
- [x] Лимиты в роутах читаются живыми: `guards` (`tx_per_min()`, `reg_limit()`)
      и `chain_routes` (`read_per_min()`) получают callable — раньше снимок на
      импорте означал, что `/admin/config` не менял их до рестарта. Регрессия —
      в `cluster_settings` (проверено возвратом старого кода: `'int' object is
      not callable`).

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
| `doc/*` | 0 | готово: `README` (en) + `README_RU`, `WHITEPAPER`, `AUDIT_PROMPT`, `AUDIT` (en summary + ru история), `MEASUREMENTS`, `PUBLISHING`, `FORMAT` (в `doc/en` и `doc/ru`) |

### 1.3. Коды причин вместо сравнения текста (главное ускорение)

Решение владельца (2026-12-03): **минимальными правками**.

- [x] Механизм: `core/reasons.py` — `Problem(str)` с `.code`, `problem(code,
      text)`, `codes_of`, `has_code`. Проблема ОСТАЁТСЯ строкой (`"; ".join`,
      старые проверки подстрок и JSON-выводы работают как раньше), а новый код
      спрашивает `p.code`. Поэтому миграция — пошаговая, без переделки сигнатур
      `list[str]` (и без роста mypy).
- [x] Группы кодов: 2xxx — транзакции/мемпул (значение, политика, chain,
      txid, неизвестный/потраченный вход, незрелость, сумма, подписи,
      дубль, слишком много входов); 4xxx — блок/история (версия, набор полей,
      seq, system, chain_id, расписание, состав, химия, заряд, мультиплетность,
      dim, диаметр, время, block_id, tx_root, coinbase, дубли tx, геометрия,
      state, dft: числа/энергия/виды/binding).
- [x] Аннотированы **все** основные пути: `tx_shape_problems`, `invalid_outputs`,
      `policy_problems` (все типы), `witness_problems`, `validate_header`
      (все поля), `chemistry_problems`, `_check_txs`/`_dft_problems`
      (через `_labelled`, код сохраняется при префиксе label), `validate_tx`,
      блочные/цепные проверки в `verify.py` (block_id, prev_id, tx_root,
      state, геометрия, история, цепные свойства).
- [x] Тесты начали переходить на коды: `attack_suite.expect_problem(...,
      code=...)` — все 6 денежных/подписных проверок; `test_zero_trust` —
      версия, расписание, dim, профиль, system, TXID, сумма, дубль tx,
      coinbase-потолок, chain, witness, слишком много входов.
- [x] Кодами закрыты и остальные пути правил: счётчики блока (coinbase,
      transfers), `state_path`, сбой проверки блока целиком (`BLOCK_CHECK`);
      поля заголовка `nonce`/`dft_sha256`/`geom_version` →
      `BLOCK_HEADER_FIELDS`; форма входа/выхода/witness (`branch`,
      `preimage`, лишние поля) → `TX_SHAPE`; структура `dft.json`
      (dipole/forces/e_isolated_atom) → `DFT_NUMBER`;
      `dft.json: atom_diameter` → `DFT_DIAMETER`; гейты чужого заголовка в
      `master/blocks.py` → `BLOCK_SCHEDULE/COMPOSITION/DIAMETER/CHARGE/`
      `MULTIPLICITY/CHEMISTRY`. Новые коды: 4025 `BLOCK_TX_COUNT`,
      4026 `BLOCK_CHECK`, 4027 `DFT_DIAMETER`; `test_reasons` — 27 проверок.
- [ ] Дальше (по мере правок): квоты узла оставлены текстом по решению
      владельца (`_ready_quota_reason` отдаёт `code=QUOTA` на уровне HTTP);
      длинный хвост «игл» в тестах переводить на `reasons.has_code`;
      сообщения загрузки блоков в `master/sync.py` — это отчёт, не вердикт.
- [x] `test/test_reasons.py` (19 проверок) — коды закреплены, текст можно менять;
      входит в `check_project`.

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
- `doc/en/AUDIT_PROMPT.md` §7 и §10 требуют: весь отчёт — по-русски, даже если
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

### 2.5. Дешёвая поддержка ИИ-агентом (главный критерий после S5)

Цель: агенту должно быть дёшево (а) найти место правки, (б) сделать правку в одном
месте, (в) понять, что он ничего не сломал. Приоритет — ИИ, человеку — за счёт
того же. Измеряем не «красоту», а число мест, куда надо посмотреть.

**Правила, которые не обсуждаются**
- Одна сущность — один способ её вызвать. Никаких «алиас + модуль».
- Никакой функции длиннее 150 строк; `main.py` — только роуты, модели и сборка
  приложения. Целевой размер ≤ 1500 строк **снят решением владельца
  (2026-12-03)**: оставшееся — проводка (декораторы держат `app`, контексты,
  лямбды лимитов), и гоняться за числом в ущерб читаемости не нужно. Действует
  ratchet «`main.py` не растёт» (baseline 2382) и «новая логика — сразу в модуле».
- Тесты проверяют поведение через публичный API/файлы/HTTP, а не приватные поля
  `main`. Приватные имена в тестах — только через модуль, который их определяет.
- Новая логика сразу пишется в модуле; `main` не получает новых обёрток.
- Каждая правка структуры сопровождается guardrail-тестом (ratchet): счётчики
  не могут расти.

**P0. Убрать двойную поверхность (сделать первым).**
- [x] Снять census: 181 имя `main.X` у тестов, 1052 обращения (скрипт по AST).
- [x] Удалить алиасы и обёртки, которые не используются ни в `src`, ни в тестах
      (13 имён, коммит 18d6cf9).
- [ ] Перевести тесты на импорт модулей партиями (по убыванию частоты):
      `main.pending_tasks` → `state.pending_tasks` (синглтон `AppState`),
      `main._issue_geometry` → `task_geometry.issue_geometry(...)` (сделано, P0-4),
      `main.stage_for_height` → `taskqueue.stage_for_height` (сделано, P0-4/2),
      `main.task_cfg_payload` + `main.schedule_enabled` → `taskqueue.*` (сделано,
      P0-4/3).
- [ ] После партии — удалить соответствующий алиас/обёртку в `main`.
- Критерий готовности: в `main` 0 алиасов `NAME = module.attr`, 0 обёрток
  «одна строка»; тесты импортируют модули.

**P1. Дорезать мастер.**
- [x] `submit_result` (245→27) → проверка → приёмка → запись → персист
      (**сделано**, коммит 96601e7, baseline 6cf1ddc): `MasterContext`
      (`dftnet/master/context.py`) + `submit.accept_normal`; ready-ветка —
      `_submit_ready` (115) в `main` (держит ready-квоты/dedup), диспетчер —
      `submit_result` (27). Критерий P1 выполнен: функций > 150 — 0, max 144.
- [x] `_accept_peer_block` (254→144) → проверки пира + применение блока
      (**сделано**, коммиты 5b2b4e2 (гейты заголовка в `blocks.peer_header_problems`)
      и 026737d (числа в `acceptance.recompute_mismatch` / `compare_numbers`),
      baseline 0d4b3dd). Под локом остались только запись блока и учёт blob.
- [x] `verify_state_payload` (222→139) → `master/acceptance.py`
      (**сделано**, коммит 1a66cd3, baseline 1a0a957): чистые части —
      `resolve_species`, `state_file`, `restart_consistency`, `verdict_payload`,
      `report_run`; функция теперь ≤ 150 строк, функций > 150 в `main` — 3. 
- [x] `_main_impl` (174→31) → фазовые шаги
      (**сделано**, коммит c3fdf5c, baseline 312ef63):
      `_bootstrap_config`, `_open_wallet`, `_check_chain_at_startup`,
      `_check_runtime`, `_start_background_threads`,
      `_compute_e_isolated_atom`, `_prepare_tasks`; чистые части —
      `blocks.check_chain_integrity` и `blocks.isolated_atom_energy`.
      Осталось из P1 здесь: перенос module-level FastAPI-приложения в `app.py`
      и аргументов в `cli.py` (без контекста не режется — роуты держат
      декораторы на `app`).
- [x] `load_config` (107→0, вынесен) → `dftnet/master/config_load.py`
      (**сделано**, коммит e719b4e, baseline 2703fe8): модуль получает уже
      прочитанный `Config` и заполняет производные значения/пути;
      `consensus.HARTREE_BOHR_TO_EV_ANG` добавлена к физическим константам.
- [x] `submit_state` (118→96) — остаток P1 (**сделано**, коммит d520102,
      baseline 6fe4730): стрим в `states.stream_to_incoming` (`.part` → sha →
      атомарный rename, откат при ошибке), ответы — `UploadTooLarge`/`UploadEmpty`.
      В маршруте остались билеты/loopback, арифметика квот и `_incoming_sweep`.
- Итог P1: все перечисленные функции ≤ 150. Цель `main.py ≤ 1500` снята
      (2026-12-03): остаток — проводка, ratchet держит «не растёт» (2382).
- Критерий: ни одна функция > 150 строк; `main.py` не растёт (ratchet).

**P2. Явный контекст вместо длинных подписей.**
- [x] `MasterContext` (cfg, state, chain, lock, busy + callbacks) —
      `dftnet/master/context.py`; его получают `submit.accept_normal` и
      `submit.accept_ready` (коммиты 96601e7, e4bdcda). В контекст добавились
      `quota_ok`, `quota_reason`, `ready_binding`, `http_error`.
- [x] Ready-ветка унесена в модуль (**сделано**, коммит e4bdcda, baseline edc2b55):
      `main._submit_ready` → `submit.accept_ready`; удалены `_ready_key_from`
      (обёртка) и 5 алиасов `state.ready_*` — `main` 4666 строк, обёрток 22,
      алиасов 18.
- [x] `_accept_peer_block` закрыт: тесты его больше не зовут (запись «11 раз»
      устарела), обёртка удалена — `sync_from_peer` передаёт
      `lambda p, s, h, b: _peer_wiring().accept(...)`. Проводка по-прежнему
      собирается на каждый блок, чтобы подмена `_fetch_blob`/`_bad_peer`
      в тестах действовала сразу. main 2382 → 2377, обёрток 19 → 18;
      baseline обновлён.

**P3. Дешёвые усилители для агента.**
- [x] `doc/en/ARCHITECTURE.md` + `doc/ru/ARCHITECTURE.md`: карта «где менять X»,
      слои, инварианты, ratchet, команды тестов (ссылка в `doc/README.md`).
- [x] Докстринги и аннотации у публичных функций `dftnet/master/*`
      (**сделано**, коммит 0f7165e): докстринги 66% → **100%**, аннотации
      56% → **60%**; новый ratchet `test/test_docs.py` + `test/docs_baseline.json`
      (шаг 4 в `check_project`, `PASS=17`).
- [x] Ratchet-тест `test/test_architecture.py`: `main.py` ≤ baseline, длина функций,
      число алиасов/обёрток ≤ baseline, `dftnet` не импортирует точку входа.
      Baseline: `test/architecture_baseline.json`; понижать — `--update` после
      успешного коммита (сейчас: 4553 строки, 15 алиасов, 22 обёртки, max 139,
      функций > 150 — 0).
      Запускается и внутри `check_project` (шаг 4), т.е. всегда в стандартном прогоне.
- [x] Убрать копирование модулей в `test/_test_env` (тесты против `src` + `PYTHONPATH`)
      (**сделано**, коммит 3d52759): в песочнице только стабы fastapi/uvicorn/
      pydantic/mace/ase/etc., проект импортируется из `src` (и `src/master` для
      `import main`); `config.json`, `elements.json`, `locales` читаются на месте.
      Выигрыш — один источник правды, а не скорость (17–18 с в обоих вариантах).
- [ ] Разбить крупные модули: `worker/cp2k.py` (1659, было 1958),
      `worker/runner.py` (993, было 1092), `chain/index.py` (660, было 794),
      `wallet/core.py` (672), `wallet/web.py` (656). Сделано: наблюдаемые
      (`PROPS_VERSION`, парсеры лога, `collect_physical_props`) →
      `worker/observables.py`; поиск живых мастеров и gossip →
      `worker/masters.py` (HTTP-клиент передаётся аргументом, глобальный
      `CLIENT` остался в runner); ленивый UTXO-вид → `chain/utxo.py`.
      `cp2k` и `chain.index` реэкспортируют публичные имена.
- [x] Кадровый конвейер в модуле (**сделано**, коммит 90ba3ac):
      `dftnet/master/frames.py` — `geometry_key`, `rebuild_aggregate`,
      `export_from_chain`; тесты зовут его напрямую; `main` 4557 строк.

**Baseline на 2026-12-02** (ratchet от этих чисел): `main.py` 3042 строки,
0 функций > 150 строк, 9 алиасов, 20 обёрток, докстринги 100%, аннотации 70%.
Тесты держат ~150 имён `main.X`, проверок — 898. Все роуты вынесены:
`admin_routes.py`, `chain_routes.py`, `worker_routes.py`, `session_routes.py`,
`task_routes.py`, `submit_routes.py` (+ `guards.py`); модели и app — в `app.py`;
логика — в `dftnet/master/*`, лимиты узла — в `master/policy.py`.
Дальше — только по мере правок (`ExpiryPolicy`, `limits.py`, `cli.py`), без
цели по числу строк: она снята решением владельца 2026-12-03.

**Порядок дальнейшего**:
1. квоты приёмки (`READY_QUOTA_*`, `_ready_quota_ok`, `_state_quota_ok`)
   → объекты `quotas`/`state_quota` (лимиты — аргументы);
2. затем крупные кластеры: `sync.py` (reorg/sync ~400 строк), `peer`-проверки.

**Следующая партия P0** (по убыванию выгоды):
- [x] `main._issue_geometry` (16 обращений в тестах) → `geometry.issue_geometry`
      (P0-4, коммит 5291a40): обёртка и два алиаса `GEOMETRY_*` удалены, тесты
      зовут модуль напрямую; baseline понижен (725aedc).
- [x] `main.stage_for_height` (5) → `taskqueue.stage_for_height` — **сделано**
      (коммит 34f42f3): алиас удалён, 4 внутренних вызова через модуль; baseline
      понижен (26b6145). Урок: длинные `taskqueue.stage_for_height(...)` в `main`
      пишутся одной строкой, иначе ratchet по `main_lines` растёт.
- [x] `main.task_cfg_payload` (2 теста) + `main.schedule_enabled` (3 вызова) →
      `taskqueue.*` (**сделано**, коммит d75bb7c, baseline 5263033): блок алиасов
      scheduling удалён целиком, комментарий к нему тоже; `main` 5349 строк.
- [x] `main._incoming_dir` (4 теста) → `states.incoming_dir(chain_dir)`
      (**сделано**, коммит c6e722d, baseline 66770e9): обёртка удалена,
      4 внутренних вызова через `state_files`; `main` 5346 строк, обёрток 27.
- [x] `main._incoming_state_path` (2 теста) → `states.incoming_path(chain_dir, sha)`
      (**сделано**, коммит 8e07bd7, baseline 2217152): обёртка удалена;
      `main` 5342 строки, обёрток 26.
- [x] `main._check_geometry` (1 тест) → `geometry.check_coords(coords, n, min_dist)`
      (**сделано**, коммит da40940, baseline 056e58c): обёртка и алиас
      `MIN_ATOM_DISTANCE_ANG` удалены, лимит берётся из `consensus`;
      `main` 5336 строк, обёрток 25, алиасов 29.
- [x] `main._blob_gc` (1 тест) + весь блок blobs → `blobs.app_blobs()`
      (**сделано**, коммит 5871866, baseline 1b8c27b): синглтон по образцу
      `mempool.app_mempool()`; удалены `_blob_gc`, `_blobs_size` и 6 алиасов
      (`_BLOB_USED/_BLOB_PENDING/_BLOB_LOCK` + три `_blob_mark_*`); лимиты
      `BLOBS_*` остаются политикой узла и передаются на каждом вызове;
      `main` 5322 строки, обёрток 23, алиасов 23.
- [x] `main._expire_tasks` (4 теста) — **сделано**: `tasks.ExpiryPolicy`
      (lease, timeout-вызываемый, failed_ids_file, max_attempts, max_soft, trf)
      + `main.EXPIRY`; `TaskPolicy.expire(now, policy=...)`, обёртка в main
      сводится к одной строке. Тесты по-прежнему зовут `main._expire_tasks(now=...)`
      (поверхность не менялась), но политика теперь одна на watchdog, роуты и
      тесты — половину параметров забыть нельзя.
- [x] Публичный вход к состоянию: `dftnet.master.state.app_state()` (коммит b8f0702).
- [x] Тесты: ленивый прокси `master_state` и замена 178 обращений (`pending_tasks`, `active_tasks`, `completed_tasks`, `failed_tasks`, `registered_workers`, `worker_by_pubkey`, `MEMPOOL`) — тесты больше не
      читают состояние через `main`. `MEMPOOL` — через `mempool.app_mempool()`.
- [x] Алиасы состояния удалены: внутренние обращения `main` переведены на
      `_STATE.X` / `_MEMPOOL.txs` (56 мест), дублирующих имён не осталось.

### 2.6. Как продолжить (для человека и агента)

Состояние на 2026-12-01: все проверки зелёные, дерево чистое.
`test_zero_trust` 889/889, `attack_suite` 21/21, `test_secure` 15/15,
`test_imports` 5/5, `check_project --no-cp2k` PASS=16 (включает ratchet).

Порядок первого захода в новой сессии:
1. Прочитать `doc/en/ARCHITECTURE.md` (или `ru`) — карта «где что менять».
2. Прогнать базовый набор в контейнере (`cp2k-mace-cpu`, `/workspace`):
   `test_zero_trust`, `attack_suite`, `test_secure`, `test_imports`,
   `check_project --no-cp2k`, `test_architecture`. Все должны быть зелёными
   ДО правок — это точка отсчёта.
3. Взять первую незакрытую галочку ниже (партия 4 P0), делать по одному имени:
   перевёл тесты на модуль → удалил обёртку → полный прогон → коммит.
4. Удачное уменьшение структуры фиксировать: `python3 test/test_architecture.py --update`.
5. Правила: не добавлять алиасов и обёрток в `main`; новая логика — сразу в модуле;
   лимиты и пути передавать аргументами; коммиты локальные, сообщения на английском,
   трейлер `Co-authored-by: Chatbox <chatbox@chatboxai.com>`.

Если что-то сломалось: `git status` → откатить рабочее дерево, baseline ratchet
не трогать вниз, пока тесты не зелёные.

### 2.8. Независимый аудит HEAD 6e0b05f: разбор находок

Репро-пакет: `audit_6e0b05f.zip` (10 скриптов + README), все находки
воспроизведены в контейнере.

- [x] **C-01 (critical)**: расписание v17 шагало на ±1 атом и для составных
      систем давало n, не кратное формуле (Al2O3: 19) — генератор и
      `validate_header` такой блок отвергали, мастер не мог выдать задачу.
      Исправлено: `decide_atoms(..., step=formula_size)` (шаг и нижняя граница
      кратны формуле). Регрессия: `test/test_audit_fixes.py`.
- [x] **H-01 (high)**: лёгкий клиент проверял n по лестнице v16 и отвергал
      легитимные блоки после bootstrap. Исправлено: клиент ведёт
      `consensus.Schedule` по уже проверенной части цепи и передаёт
      `expected_n_atoms` в `validate_header`; без него — прежний отказ.
- [x] **L-01 (low)**: смена composition mid-chain: гейт `verify_block`
      принимал блок, `verify_chain` потом отвергал. Исправлено: гейт сверяет
      composition с блоком 1.
- [x] **M-01 (medium)**: `chain` в транзакции — только имя элемента,
      поэтому coinbase двух независимых цепей одного элемента имеет один txid,
      и перевод с цепи A валиден на цепи B. Исправлено протокольным коммитом:
      идентичность цепи — `chain_id` (32 байта hex), в заголовке (значит, в
      `block_id`) и в теле транзакции (значит, в `txid` и подписи);
      `BLOCK_VERSION = 18`, `TX_VERSION = 4`, имя элемента `chain` удалено.
      Блок 1 задаёт id (мастер генерирует 32 байта или берёт
      `config.json: chain_id`), все следующие блоки обязаны его повторять —
      гейт одного блока и `verify_chain` это проверяют; мастер не соберёт блок
      с чужой транзакцией, кошелёк не сольёт mempool чужой цепи
      (`/chain/height` отдаёт `chain_id`). Регрессия:
      `test/test_audit_fixes.py::m01` (две цепи одного Cu, replay подписи,
      блок чужой цепи, id в `block_id` и `txid`).
- [x] Положительные проверки пакета: стенд HTLC, денежная батарея 20/20,
      стоимость генерации/`Schedule` — воспроизводятся.

### 2.9. Разбор пакета `audit_repro.zip` (16 скриптов, без README)

Все скрипты прогнаны в контейнере на текущем HEAD. Пакет смешанный: часть
скриптов написана под уже удалённые API (`chain=` в транзакции, плоские модули
`import chain, secure, consensus`), часть — под текущий код.

- [x] **P-01 (high): политика под обёрткой была неотратима.**
      `timelock{or{a,b}}` и `hashlock{or{a,b}}` проходили схему, но потратить их
      было нельзя: проверка отвергала `branch` у политики, чей верхний уровень —
      не `or`, а кошелёк терял индекс ветки, проходя через `hashlock`. Деньги,
      отправленные на такой выход, запирались навсегда (блок плательщика при
      этом валиден). Исправлено: индекс читается у `or` на пути выбранной ветки
      (`_policy_uses_or`), `_witness_for` пробрасывает ветку через `hashlock`.
      Репро: `audit_policies2.py` (4/4 продажи теперь валидны).
- [x] **P-02 (high): `or` внутри `or` — два индекса в одном witness.**
      `or{or{a,b},c}` принимался схемой, но у него нет валидного witness:
      кошелёк собирал транзакцию, которую этот же узел отвергал, т.е. выход
      неотратим. Исправлено отказом в схеме («flatten it»): такая политика —
      это `or{a,b,c}`. `BLOCK_VERSION = 19` (поменялось правило приёмки).
      Репро: `audit_nested_or.py`.
- [x] **P-03 (high): replay-guard заполнялся до аутентификации.**
      `ReplayGuard.check` вызывался в `open_request` ДО расшифровки: 60 тыс.
      мусорных конвертов за 0.16 с вытесняли легитимную запись, после чего
      перехваченный конверт проходил заново (подпись-то настоящая). Теперь кэш
      заполняется только после успешного `open_sealed`; `n` — nonce AES-GCM,
      тег его покрывает, так что слот получает только открывшийся конверт.
      Заодно `InvalidTag` стал `ValueError` (было 500 вместо 400).
      Репро: `audit_replay_dft.py`, `audit_replay.py` (адаптированный).
- [x] **P-04 (medium): нет предела длины адреса.**
      `netpolicy.url_allowed` пропускал хост на 1.4 МБ; вместе с gossip от
      воркера это давало `peers_candidates.json` в мегабайты. Исправлено:
      `MAX_URL_LEN = 512`, `MAX_HOST_LEN = 253` (DNS-предел).
      Репро: `audit_candidates.py`.
- [x] **P-05 (medium): список кандидатов рос без предела.**
      `_persist_candidates` сливал и писал файл без ограничения по размеру и
      количеству (200 КБ за запрос, 8 адресов на вызов, 60 вызовов в час).
      Вынесено в `dftnet/master/gossip.py`: дедуп, до 64 адресов, существующие
      записи не вытесняются потоком; `main.py` стал короче.
      Репро: `audit_candidates2.py`, `audit_candidates3.py`.
- [x] **P-06 (low→fixed): per-peer бюджет 6/час не давал проверять ветку
      глубже 6.** Сделано два изменения по предложению владельца:
      (1) бюджет ветки — ОДНА попытка для пира и `span` пересчётов для узла
      (`PeerBudget.allow(..., blocks, peer_units)`, `_charge_branch` = partial);
      (2) реорг в три прохода: **быстрый** (`reorg.precheck_branch` — хэши,
      связи, `tx_root`, `dft_sha256`, расписание, UTXO и подписи; без CP2K),
      **глубокий** (CP2K по каждому блоку через `PeerBlockWiring.check_branch_block`,
      без записи, БЕЗ chain lock и без BUSY — узел продолжает принимать блоки и
      выдавать задачи, свой дедлайн `REORG_DEEP_DEADLINE_SEC`) и **применение**
      (`sync.reorg_locked` — только откат и перемещение уже проверенных файлов под
      локом, без CP2K). Правило доверия не сдвинулось: в цепь попадает только
      блок с пересчитанными числами; сдвинулся только размер окна с локом.
      Если за время глубокой проверки своя цепь догнала ветку — `stale`, реорг
      отменяется, пир не виноват. Репро/тест: `test/test_audit_repro.py`
      (`P-06: a 10-block branch fits a 6/hour per-peer limit`, порядок проходов,
      BUSY снят на глубоком проходе, отказанный блок до цепи не доходит).
      `main.py` не вырос сверх ratchet (2382): обвязка переехала в
      `peer_blocks.PeerBlockWiring`.
- [x] **P-07 (low, принято): в `dft.json` нет списка разрешённых полей.**
      Лишний ключ (`physics_verified`, `source`, …) не ловится. Риска нет:
      `dft_sha256` покрывает весь объект, а E/F/геометрия пересчитываются из
      `.wfn`; поля, которые проверяются, сверяются отдельно. Вводить whitelist —
      это протокольный бамп на каждый новый наблюдаемый (PROPS_VERSION), поэтому
      оставлено как есть. Репро: `audit_replay_dft.py` (вторая часть).
- [x] **Без находок**: `audit_money.py` (потолок coinbase, двойная трата,
      зрелость, высота coinbase — всё отвергается как надо), `audit_mempool*.py`
      (ребёнок неподтверждённого родителя ведёт себя по правилу), `audit_nonce.py`
      (REG_NONCES ограничен 5000), `audit_sched_bench.py` (60 тыс. блоков —
      10.5 мс), `audit_stand_fixed.py` (HTLC claim/refund валидны).
- [x] **Устаревшие скрипты** (не протокол, а API): `audit_stand.py`
      (`make_coinbase_outputs(..., chain=)` до v18), `audit_probe.py` (AUDIT-17:
      плоские `import chain, consensus, wire`), `audit_replay.py` (`import secure`).
      Они не запускаются на текущем коде; адаптированные версии — в
      `test/test_audit_repro.py`.
- [x] Регрессия пакета: `test/test_audit_repro.py` (16 проверок, имя каждой — по
      скрипту репро), входит в `check_project` (PASS=22).

### 2.10. Независимый аудит HEAD 9237b29 (2026-12-03)

Репро-пакет `audit_20261203_repro.zip` (README + 7 скриптов), все находки
воспроизведены в контейнере; регрессия — `test/test_audit_repro.py`
(`audit_20261203()`, проверки `A-01..A-03`).

- [x] **A-01 (high): второй `or` на пути под обёрткой.** Мой же фикс P-02
      запрещал только ПРЯМОЙ `or` внутри `or`; `or[a, timelock{n, or[b,c]}]`
      (и форма с `hashlock`) держал два `or` на одном пути, и единственный
      `branch` читали оба: внешний выбирал timelock, внутренний тем же числом —
      другую ветку. Кошелёк b строил tx, которую тот же узел отвергал, а c
      тратил ветку b. Исправлено: `policy_problems(..., inside_or)` несёт флаг
      «`or` уже был на этом пути» через `timelock`/`hashlock`; второй `or` на
      любой глубине отвергается. `BLOCK_VERSION = 20` (правило приёмки).
      Репро: `repro_wrapped_or.py` (`chain accepts the block: False`).
- [x] **A-02 (low): 500 на `/tx/submit`.** `{"inputs": 5}` — `TypeError` в
      `tx_shape_problems`, на маршруте не пойман. Теперь `inputs`/`outputs`
      типизируются до итерации («inputs is not a list»), маршрут отвечает
      `rejected`. Репро: `repro_tx_shape.py` (`verdict: ['inputs is not a list']`).
- [x] **A-03 (low): `/submit-state` без таймаута чтения.** Поток писался без
      `wait_for` на чанк и без общего дедлайна: зависший upload держал `.part`,
      соединение, зарезервированную квоту и задачу. Добавлены
      `_timed_chunks` (chunk timeout = `BODY_READ_TIMEOUT`) и
      `STATE_UPLOAD_TOTAL_TIMEOUT = 600`; по таймауту — 408 и возврат квоты,
      `.part` удаляется. Тест: `A-03: a stalled upload is cut...` (asyncio).
- [x] **A-04 (info):** устаревший комментарий в `consensus.py` («v17 не
      подключён, BLOCK_VERSION остаётся 16») переписан: v17 подключён с версии 17,
      лестница выше — его bootstrap.
- [x] **A-05 (info):** история аудитов обновлена: `doc/en/AUDIT.md` (текущее
      состояние v20/tx4, таблица аудита 2026-12-03, прошлый — «earlier»),
      `doc/ru/AUDIT.md` — новый раздел с A-01..A-06 и актуальными числами.
- [x] **A-06 (info):** стенд в брифе использовал удалённый `chain=` (tx v3);
      в репро-пакете он уже переписан на `chain_id` — claim/refund проходят.
      `doc/*/AUDIT_PROMPT.md` обновлён на 20/4/3.
- [x] Замечание §7.5 аудита (не находка): общий CPU-бюджет узла на проверку
      подписей. Сделано по решению владельца: токен-бакет `sig_per_min`
      (`policy.NodeLimits`, env `MASTER_SIG_PER_MIN`, по умолчанию 20 000/мин)
      на **IP**, списывается по числу входов транзакции в `/tx/submit`
      (`rate.ip_ok(..., cost=n_inputs)`), отказ — `status=rejected` с `code=QUOTA`.
      Лимит запросов (`tx_submit_per_min`) остаётся отдельно.
- [x] **I-03 (аудит 20):** структурный precheck ветки не заряжался в peer-бюджет.
      Теперь `sync.reorg_from_peer` берёт ОДИН peer-юнит до `precheck_branch`
      (`charge_branch(peer, 0, peer_units=1)`) и node-юниты — перед глубоким
      проходом (`charge_branch(peer, span, peer_units=0)`): пир, присылающий
      битую ветку, больше не получает геометрию даром, а честная ветка стоит
      ровно один attempt на пира. Регрессия: `test_audit_repro.py`
      (порядок `attempt → precheck → charge → deep…`).

### 2.7. Лёгкий клиент для MACE (отдельная папка, не протокол)

Отдельный проект живёт в `mace_pipeline/light/`: тянет цепь одного элемента по
HTTP и проверяет её **без CP2K** (уровень доверия `hash`). Протокол не меняется.

- [x] `mace_pipeline/light/client.py`: `/chain/height` + `/chain/block/<seq>`,
      кэш `cache/blocks/*.zip`, манифест с фактами по блокам и
      `physics_verified=false`; проверки `validate_header`, `prev_id`,
      `block_id`, `dft_sha256`, `tx_root`, конечность чисел, геометрия и виды
      из `seed(prev_id, nonce)`; отбраковка в `cache/rejected/` с причиной.
- [x] `test/test_light_client.py` восстановлен (25 проверок, без сети и CP2K):
      синк и кэш, подмена `dft.json`, чужой элемент, `--verify-sample` и
      `physics_verified`, сравнение энергии/сил/наблюдаемых, реорг-прунинг;
      снова входит в `check_project`.
- [x] `--verify-sample`: скачать блоб выборочных блоков и пересчитать E/F.
      Сделано: `client.sync(..., verify=..., verify_sample=N)` качает блоб
      выбранных блоков и считает E/F через переданный `verify` (CP2K; CLI
      `--verify-sample N`, `--cp2k`), результаты — `physics_verified=true` в
      манифесте; тест — `test_light_client.py`.
- [x] Экспорт кадров из кэша: `mace_pipeline/light/cache_frames.py` + `run_mace.py --cache <dir>` (и `--require-verified`); отбракованные блоки в датасет не попадают; тест расширен до 10 проверок.
- [x] Учёт реорга: кадры берутся только из блоков со статусом `ok` манифеста,
      а реорг-прунинг в `client.sync` переводит блоки выше нового head в `stale`
      и удаляет файлы — то есть кадры ушедшей ветки в датасет не попадают
      (отдельного удаления не нужно).

### 2.4. README
- `README.md` в корне — **на английском** (основной для аудита/публикации).
- `README_RU.md` в корне — **на русском**, та же структура и команды.
- В начале каждого файла — ссылка на вторую языковую версию.
- Корень документации — `doc/` (`en/` + `ru/`); папки `docs/`-указателей больше нет.
