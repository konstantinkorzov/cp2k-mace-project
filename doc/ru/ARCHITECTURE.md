# Обзор архитектуры

> [README](../../README_RU.md) · [Whitepaper](WHITEPAPER.md) · [Консенсус](CONSENSUS.md) ·
> [Модель угроз](THREAT_MODEL.md)

Настоящий документ представляет карту кодовой базы: расположение компонентов,
места внесения изменений и свойства, которые должны сохраняться. Английская
версия: [en/ARCHITECTURE.md](../en/ARCHITECTURE.md).

## 1. Структура слоёв (импорты направлены только вниз)

```
core(0) <- protocol(1) <- chain(2), transport(2) <- wallet(3) <- worker(4), master(4) <- точки входа
```

Структура слоёв проверяется `test/test_imports.py` (отсутствие циклов и фасадов
верхнего уровня). Граница FastAPI расположена внутри слоя мастера —
`dftnet/master/http/`: пакет импортируется без `src/master` в `sys.path`, и
только этот каталог импортирует `fastapi`.

## 2. Карта компонентов

| Задача | Файл |
|---|---|
| Бинарный формат, хеши, идентификаторы | `dftnet/protocol/{wire,hashing}.py` |
| Константы консенсуса, стадии, размеры, размер state | `dftnet/protocol/consensus.py` |
| Правила заголовка блока | `dftnet/protocol/block.py` |
| Транзакции, политики, комиссии, HTLC | `dftnet/protocol/tx.py` |
| Ed25519, гибридные адреса, id ключей | `dftnet/protocol/crypto.py` |
| Zip блоков, защищённое чтение, лимиты | `dftnet/chain/store.py` |
| Запись блока, откат, балансы | `dftnet/chain/blocks.py` |
| UTXO-вью и запросы | `dftnet/chain/{queries,files_views}.py` |
| Проверка цепочки | `dftnet/chain/verify.py` |
| Контрольные точки: закреплённый префикс по хэшам блоков | `dftnet/chain/checkpoints.py` |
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
| Рисование шаблона (геометрия, виды; диспетчер версий) | `dftnet/protocol/geometry.py` (`geometry_v301.py`, `geometry_v8.py`) |
| Загруженные state-файлы | `dftnet/master/states.py` |
| Сборка и запись блока | `dftnet/master/blocks.py` |
| Помощники приёмки (мультиплетность, виды, вердикт) | `dftnet/master/acceptance.py` |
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

## 3. Инварианты

- Денежные суммы являются исключительно целыми; значения с плавающей точкой не
  встречаются ни в суммах, ни в параметрах консенсуса.
- Мастер не доверяет численным результатам, сообщённым воркерами: он повторно
  запускает CP2K из присланного электронного состояния.
- Никакие данные не попадают в цепь до повторного вычисления их численных
  результатов. Реорганизация сохраняет это правило и изменяет только блокировку
  записи: проход 1 проверяет хеши, связи и правила; проход 2 пересчитывает CP2K
  блок за блоком без удержания блокировки цепи и без установки состояния
  занятости (узел продолжает принимать работу); проход 3 удерживает блокировку
  лишь в течение времени, необходимого для отката и перемещения проверенных
  файлов. Ветвь списывается один раз из бюджета пира и по одному разу на блок
  из бюджета узла.
- Файл состояния записывается в `blobs/` до того, как на него сошлётся блок;
  большой двоичный объект считается использованным только после того, как блок
  прошёл собственную проверку.
- Ограничения (квоты, размеры, счётчики) передаются модулям при каждом вызове;
  модули не читают `CONFIG` и переменные окружения. Числовые ограничения узла
  хранятся в одном объекте `policy.NodeLimits` (`policy.app_limits()`), который
  административный API изменяет на месте, поэтому тест или оператор не может
  изменить имя, которое код уже не читает.
- Выбор ветви относится к политике узла, а не к консенсусу: побеждает ветвь с
  большей верифицированной работой, где работа равна `sum(n_atoms^3)` выше
  общего предка. Работа учитывается только для блоков, пересчитанных CP2K на
  данном узле; структурно синхронизированный хвост является провизорным и не
  защищает локальную цепь и не обосновывает реорганизацию. Заявленная работа
  ветви оплачивает лишь глубокую проверку, а не переключение; то же правило
  применяется повторно под блокировкой после прохода 2. При равной работе
  сохраняется впервые увиденная вершина. Цепь с другим генезисом (другим
  `forkid`) является ветвью от высоты 0: она ранжируется так же и может
  заменить всю цепь, если она тяжелее. Конкурирующая ветвь хранится только в
  виде заголовков (не более 8 ветвей, 64 заголовков и 24 часов) и никогда не
  записывается и не отдаётся как данные цепи до повторного вычисления её
  численных результатов.
- Одна сущность — один способ доступа: алиасов между `main` и модулями нет.

## 4. Журналирование

Одна строка — одно событие, из `dftnet/core/log.py`:

```
log.event("[Master] template result queued ...", event="template.result",
          worker=w_id, template=template_hash)
```

По умолчанию печатается человекочитаемая фраза.
`CP2K_LOG_JSON=1` превращает каждую строку в один NDJSON-объект (`ts`, `level`,
`event`, `code`, поля, `msg`), так что длинный прогон грепают и считают, а не
читают; `CP2K_LOG_LEVEL=warn` убирает info-строки. Имена событий — стабильные
точечные идентификаторы (`template.result`, `block.written`, `reorg.switched`,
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

Решающие модули (templates, blocks, sync, mempool, blobs, frames, policy и роуты)
пишут события; отчётный вывод CLI (`wallet`, `master-cli`, баннеры `worker`)
остаётся `print()` сознательно — это UI, а не событие.

## 5. Ratchet архитектуры

`test/test_architecture.py` падает, если `src/master/main.py` вырос, функция стала
длиннее записанного максимума, выросло число алиасов/обёрток или `dftnet` начал
импортировать точку входа. После успешного рефакторинг-коммита baseline понижают:

```
python3 test/test_architecture.py --update
```

## 6. Тесты (в контейнере)

```
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_zero_trust.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/attack_suite.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_secure.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/check_project.py --no-cp2k'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_imports.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_architecture.py'
docker exec cp2k-mace-cpu bash -lc 'cd /workspace && python3 test/test_logs.py'
```
