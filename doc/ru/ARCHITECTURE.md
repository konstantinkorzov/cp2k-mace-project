# Карта архитектуры

Одна страница для человека и ИИ-агента: что где лежит, где это менять и что
ломать нельзя. Английская версия: [en/ARCHITECTURE.md](../en/ARCHITECTURE.md).

## Слои (импорты только вниз)

```
core(0) <- protocol(1) <- chain(2), transport(2) <- wallet(3) <- worker(4), master(4) <- точки входа
```

Проверяется `test/test_imports.py` (нет циклов, нет импортов старых
верхнеуровневых модулей). FastAPI-край живёт внутри мастер-слоя —
`dftnet/master/http/`: пакет импортируется без `src/master` в `sys.path`, и
только этот каталог импортирует `fastapi`.

## Где что менять

| Задача | Файл |
|---|---|
| Бинарный формат, хеши, идентификаторы | `dftnet/protocol/{wire,hashing}.py` |
| Константы консенсуса, стадии, размеры, размер state | `dftnet/protocol/consensus.py` |
| Правила заголовка блока | `dftnet/protocol/block.py` |
| Транзакции, политики, комиссии, HTLC | `dftnet/protocol/tx.py` |
| Геометрия по seed | `dftnet/protocol/geometry.py` |
| Ed25519, гибридные адреса, id ключей | `dftnet/protocol/crypto.py` |
| Zip блоков, защищённое чтение, лимиты | `dftnet/chain/store.py` |
| Запись блока, откат, балансы | `dftnet/chain/blocks.py` |
| UTXO-вью и запросы | `dftnet/chain/{queries,files_views}.py` |
| Проверка цепочки | `dftnet/chain/verify.py` |
| Времена блоков и расписание размера | `dftnet/chain/schedule.py` |
| SQLite-индекс: публичный API и кэш блоков | `dftnet/chain/index.py` |
| Соединение, схема, meta-счётчики | `dftnet/chain/index_db.py` |
| Применение транзакций к UTXO, пересборка | `dftnet/chain/index_utxo.py` |
| Обязательство UTXO: Patricia-дерево, снапшот и доказательства | `dftnet/chain/utxo_commit.py` |
| Узлы trie, ключи, инкрементальные обновления, пути доказательств | `dftnet/chain/utxo_trie.py` |
| Сборка и подпись транзакций | `dftnet/chain/txbuild.py` |
| Публичный API цепочки | `dftnet/chain/__init__.py` (`python3 -m dftnet.chain <dir>`) |
| Защищённый конверт, HTTP-клиент, ключ идентичности узла | `dftnet/transport/` |
| Ключи, операции кошелька, адаптер панели | `dftnet/wallet/` |
| Шаблон входа CP2K, ячейка и &KIND | `dftnet/worker/cp2k_input.py` |
| Запуск CP2K: argv/env, отпечаток сборки, цикл прогона | `dftnet/worker/cp2k_run.py` |
| Приёмочный прогон (state → E/силы) и эталон E_iso | `dftnet/worker/cp2k_verify.py` |
| Цикл структур, fail-cache, записи результата | `dftnet/worker/cp2k.py` |
| Разбор лога CP2K: энергия, силы, SCF | `dftnet/worker/cp2k_log.py` |
| Расчёт шаблона: run_task по draw | `dftnet/worker/runner.py`, `dftnet/worker/template_compute.py` |
| Клиент шаблонов: офферы, outbox, доставка | `dftnet/worker/template_client.py`, `dftnet/worker/template_runner.py` |
| Клиент воркера: регистрация, загрузка состояния, heartbeat | `dftnet/worker/client.py` |
| Состояние мастера (реестры, локи) | `dftnet/master/state.py` (`app_state()`) |
| Мемпул | `dftnet/master/mempool.py` (`app_mempool()`) |
| Блобы и GC | `dftnet/master/blobs.py` |
| Реестр воркеров и сессии | `dftnet/master/workers.py` |
| Шаблоны: офферы, приёмка, очередь | `dftnet/master/templates.py`, `dftnet/master/template_service.py` |
| Рисование шаблона (геометрия, виды) | `dftnet/protocol/geometry_v301.py` |
| Загруженные state-файлы | `dftnet/master/states.py` |
| Сборка и запись блока | `dftnet/master/blocks.py` |
| Правила приёмки (мультиплетность, ready-ключи) | `dftnet/master/acceptance.py` |
| Проверка state-файла: пересчёт мастером, привязка геометрии, nao, вердикт | `dftnet/master/verification.py` |
| HTTP-роуты, сборка | `src/master/main.py` (сокращается) |
| Стартовые проверки и отчёт (заряд, химия, сборка, кошелёк, цепь) | `src/master/startup.py` (`StartupContext`) |
| Живость пиров (последний ответ, ошибки) | `dftnet/master/peers.py` (`app_peers()`) |
| Приём блока пира: гейты, blob, пересчёт CP2K, запись | `dftnet/master/peer_blocks.py` |
| Реорг: поиск предка, precheck ветки, применение под локом | `dftnet/master/reorg.py` |
| Конкурирующие ветки: заголовки, работа, first-seen | `dftnet/master/forks.py` |
| Догон, форки и три прохода реорга | `dftnet/master/sync.py` |
| Gossip: адреса-кандидаты и их лимиты | `dftnet/master/gossip.py` |
| Синхронизация мемпула: push пирам и pull у пиров | `dftnet/master/tx_gossip.py`, `dftnet/master/tx_pull.py` (`Puller`) |
| HTTP к пирам и проверка подписи hello | `dftnet/master/peer_http.py` |
| Публичные роуты цепи (/chain/*, /utxo/*, /tx/mempool, /tx/by-id) | `dftnet/master/http/chain_routes.py` (`ChainContext`) |
| Admin API (/admin/*) | `dftnet/master/http/admin_routes.py` (`AdminContext`) |
| Объект FastAPI, тела запросов | `dftnet/master/http/app.py` |
| Панель | `src/webserver/` |

## Инварианты

- Деньги — только целые; никаких float в суммах и консенсусе.
- Мастер не верит числам воркера: он пересчитывает CP2K из присланного state.
- В цепь ничего не попадает до пересчёта чисел. Реорг сохраняет это правило и
  переносит только ЛОК: проход 1 проверяет хэши, связи и правила, проход 2
  пересчитывает CP2K блок за блоком БЕЗ chain lock и без BUSY (узел продолжает
  принимать работу), проход 3 держит лок ровно столько, сколько нужно на откат и
  перемещение уже проверенных файлов. Ветка заряжается один раз в per-peer бюджет
  и по разу на блок в бюджет узла.
- State-файл попадает в `blobs/` до того, как на него сошлётся блок; «used» блоб
  становится только после того, как блок прошёл собственную проверку.
- Лимиты (квоты, размеры, счётчики) передаются модулям на каждый вызов; модули
  не читают `CONFIG` и окружение. Числовые лимиты узла живут в одном объекте
  `policy.NodeLimits` (`policy.app_limits()`), который админ-API меняет на месте —
  тест или оператор не может править имя, которое код уже не читает.
- Выбор ветки — политика узла, не консенсус: побеждает ветка с большей
  ПРОВЕРЕННОЙ работой, работа — `sum(n_atoms^3)` над общим
  предком. Работа считается только у блоков, которые CP2K пересчитал на этом
  узле: структурно синхронизированный хвост — провизорный, он не защищает нашу
  цепь и не даёт ветке права на реорг. Заявленная работа ветки покупает только
  глубокую проверку, а не переключение — то же правило повторяется под локом
  после прохода 2. При равной работе остаётся впервые увиденная верхушка. Цепь
  с другим генезисом (другой `forkid`) — ветка от высоты 0: она ранжируется так
  же и может заменить всю цепь, если тяжелее. Конкурирующая ветка хранится
  только заголовками (8 веток, 64 заголовка, 24 ч) и никогда не пишется и не
  отдаётся как данные цепи до пересчёта её чисел.
- Одна сущность — один способ её достать: алиасов между `main` и модулями нет.

## Логи

Одна строка — одно событие, из `dftnet/core/log.py`:

```
log.event("[Master] OK ready result ...", event="submit.accept",
          worker=w_id, task=sid)
```

По умолчанию печатается человекочитаемая фраза.
`CP2K_LOG_JSON=1` превращает каждую строку в один NDJSON-объект (`ts`, `level`,
`event`, `code`, поля, `msg`), так что длинный прогон грепают и считают, а не
читают; `CP2K_LOG_LEVEL=warn` убирает info-строки. Имена событий — стабильные
точечные идентификаторы (`submit.accept`, `reorg.switched`, `task.issued`,
`mempool.trimmed`): поиск по логу — запрос, а не догадка. Лог не бросает
исключений: сбойное поле деградирует в `str()`, сбойный поток игнорируется.

`test/test_logs.py` не даёт вырасти числу `print()` в `src/` и падает на
модуле, где `print()` соседствует с общим сливом. Он же считает **немые
обработчики исключений** — `except`, в теле которого только `pass`, `continue`
или `return None`, — и это число может только уменьшаться: немой обработчик
уместен для уборки (удалить временный файл), но не там, где сбой меняет
решение, иначе узел продолжает работу на догадке. Два реальных бага пришли
именно отсюда: проглоченный `NameError` отключал лимит регистраций на IP, а
пропавший `getattr` ломал `sync.reorg_locked`.

Миграция идёт по частям: решающие модули (submit, blocks, sync, tasks, mempool,
blobs, frames, policy, роуты) переведены; отчётный вывод CLI (`wallet`,
`master-cli`, баннеры `worker`) остаётся `print()` сознательно — это UI, а не
событие.

## Ratchet архитектуры

`test/test_architecture.py` падает, если `src/master/main.py` вырос, функция стала
длиннее записанного максимума, выросло число алиасов/обёрток или `dftnet` начал
импортировать точку входа. После успешного рефакторинг-коммита baseline понижают:

```
python3 test/test_architecture.py --update
```

## Тесты (в контейнере)

```
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_zero_trust.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/attack_suite.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_secure.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/check_project.py --no-cp2k'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_imports.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_architecture.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_logs.py'
```
