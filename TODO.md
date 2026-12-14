# TODO

## 0. v30.1 templates: work survives a new block (branch `v30.1`)

Branch `v30.1` from `origin/main` (0527be9); commits are local, NOT pushed. The
design is in `doc/V30_1_CONSENSUS.md` (including an implementation-status
section); `enable_templates` is on by default and the template path is the
only acceptance path (the v30 task path was removed on branch
`chatbox/drop-v30-compat`).

Done:

- [x] Block layer: `template_hash`/`base`/`worker_address` in the v30 header,
      the template rebuilt from the header, `geom_version` 7, the base window,
      the derived diameter, the coinbase payout rule.
- [x] Novelty: `protocol/fingerprint.py`, used by issue/accept/re-check.
- [x] Master: quotas 50/25/25 with reservations, accept and
      re-check-before-block (`master/templates.py`, `master/template_service.py`),
      block assembly (`write_template_block`), a route for results and for
      offers behind `enable_templates`.
- [x] Worker client: template -> draw -> state -> result, a persistent outbox,
      delivery to another master on busy/unreachable without recomputation.
- [x] Offline stand: a new block does not lose the work; a duplicate and an
      11-block-old base are refused.

Next, in order:

- [x] `verify_chain` novelty: peers reject a repeated structure, and the
      prefix lives in a persisted novelty index extended by one block
      (chain/novelty.py; stage 4 + ef3d84a). The window stays 10: it is
      the reorg-reuse bound (2e865d6).
- [x] Wire shapes and the runner: `worker/template_http.py`,
      `worker/template_runner.py` (masters, backoff, injected transport and
      compute). Commits a6817fd, a9cf78b.
- [x] Real transport and state upload: `http_post` + `answer_from_http`
      (17a2364), `state_uploader` reusing `worker.client._upload_state`
      (e1e9f4f). The live worker is still untouched.
- [x] CP2K `compute` over `runner.run_task` (draw -> task -> state_path +
      energy; forces stay the master's claim), 4eff201.
- [x] Entry-point loop: `src/worker/template_worker.py` (node key,
      registration, sessions, heartbeat, http_post, streamed state
      upload, template compute, outbox). It ran live on a fresh chain
      (1f05492, b419724).
- [x] Live stand, part 1 (2026-12-13): a SECOND independent node (netB,
      its own results dir, `MASTER_PEERS` -> the live node) synced
      blocks 1-4 and re-verified the template blocks 2-4 with its own
      CP2K 2024.3 against the live node's 2026.2 (`[Verify] block N:
      DFT verified`), no rollback. A second worker in netB reached the
      live master over the docker bridge and computed an offered
      template. Live chain: height 4, head d3e8ba6c.
- [x] Live stand, part 2a (2026-12-13): cross-master delivery without
      recomputation. Worker tpl2 in netB registered with both masters
      (worker_3 on A, worker_1 on B), took a template from the live node A
      (base block 4), A was stopped for the run, the result was uploaded to
      B and B assembled block 5 (Verdict PASS, CP2K 2024.3); after the
      restart A synced block 5 and re-verified it with its own CP2K 2026.2
      ("[Verify] block 5: DFT verified"). Chain: height 5, head e922ed67,
      no rollback. The live tpl1 was restarted on the new code afterwards.
- [x] Live stand, part 2b (2026-12-13): duplicate refused live - block 6's
      structure resubmitted through a registered probe worker: `code 4034`,
      "n=2 is the structure already known", no CP2K run. A new block does
      not kill the work: tpl1's n=4 result, computed while the head was block
      6, was assembled as block 8 with `base` = block 6 after node B wrote
      block 7 from the same prefix (block 8: prev 99d5897b, base 48b5801c,
      template 8112b40b). `verify_chain` on 10 blocks: ok, no problems.
- [x] Live stand, part 2c (2026-12-13): sibling reorg of a template chain.
      A real fork at height 11 existed between the live node A (11 =
      9b28952a, then 12..13) and node F on a copy of B's chain (11 =
      77119a78), common prefix 10. F was peered to A: ancestor 10, the
      branch was heavier (work 81 vs 27), F rolled its block 11 back to
      `orphan/000011_Cu_3.zip`, adopted A's 11..13 and `verify_chain` is
      clean. The live node was only read; the same run also caught the two
      reorg defects fixed in 872fab5 (branch base window, busy slot blamed
      as a peer lie). The quota refusal stays the only stand item never seen
      live: at height 10 the floor moved to 3 with n=2 at 9/10, and the
      first size's quota (10) equals the epoch length (10 blocks).
      **Решено владельцем 2026-12-14: принять как факт, живьём не гонять.**
- [x] Drop v30 compatibility: the old task path, flat blocks, task worker
      and task routes are deleted; tests run on v30.1 fixtures
      (branch `chatbox/drop-v30-compat`; `test_zero_trust` 551 checks,
      `attack_suite` 23).
- [ ] Only after that: push the branch and merge.

Live stand findings (2026-12-13):

1. [x] Outbox delivery to another master (2026-12-13): the entry point
   registers with EVERY master (one worker_id/session per master), every
   master gets its own state upload (`state_uploader` per master), and the
   outbox record keeps the local state path, so a kept result is uploaded
   and delivered elsewhere without a second CP2K run. A refused session -
   a 401 from the template routes - keeps the result, and `ensure`/`on_auth`
   register again on the next cycle instead of dropping paid-for work.
   Tests: `test_v301_client` 25, `test_v301_runner` 13, `test_v301_http`
   19, `test_v301_route` 11. Live check: block 5 was built by node B from a
   template issued by the live node A while A was down (stand 2a above).
2. [x] Root cause found and fixed (943fbf4): `/heartbeat` answers 200 with
   `{"status": "unknown"}`, but the worker only treated 400/403 as a lost
   session, so after a master restart it kept a stale session forever and
   every state upload failed with 400. `session_lost()` now reads the body;
   the heartbeat drops the session and `ensure_sessions` registers again.
   Seen live: the kept result was delivered right after the fix.
   [x] A non-ok fetch answer is logged now (`template.fetch_refused` with the
   status, reason and code), so a silent cycle is diagnosable.
3. The cost of one size is draw-dependent: one stretched Cu4 draw ran
   at 62 s per step with no other CP2K on the node and was killed at
   `DEADLINE_SEC = 2700` with conv 6.4e-6 at step 35, while the next
   Cu4 draw runs at 19 s per step. With a second verifier on the node
   the same run stretched to 145-246 s per step. The deadline is
   wall-clock, so ``n=4`` (25% of the roll) can be cancelled even
   though the same size sometimes finishes in ten minutes. Decide:
   raise the deadline (an implementation constant, not consensus),
   make it size/step-aware, or accept the loss.
   **Решено владельцем 2026-12-14: принять потери, `DEADLINE_SEC` не
   менять.**
4. [x] Fixed (9e1b159): the template routes read the body with `await` and
   then ran the service (CP2K, minutes) on the event loop, so every other
   route froze - peers timed out and quarantined the node for 300 s. The
   service calls now run in an executor, and TemplateService has one lock
   over offers/reservations/queue; a test pins that the acceptance does not
   run on the event loop thread.

### 0.1. Длинный простой цепи: время блока подтягивать постепенно (фикс реализации, НЕ консенсуса)

Сделано 2026-12-13 (коммит 17732bc): `write_block` пишет
`max(prev+1, min(now, prev + BLOCK_TIME_CATCH_UP_SEC))`, шаг 600 с
(= `V17_TARGET_SEC`), событие `block.time_catchup`, тест
`test_block_time_catchup.py` (7 проверок).

Наблюдение 2026-12-13: цепь простояла более суток; мастер собрал и проверил
блок (`Verdict: PASS`), но `verify_block` отверг его:
`created_at: more than a day after the previous block`. Правило v17/v30
(строго после медианы последних 11 времен, не более суток после предыдущего
блока, не более 2 ч впереди локальных часов) остаётся консенсусом - менять
его НЕЛЬЗЯ. Меняется только значение, которое мастер выбирает для
`created_at` при сборке.

- [x] В `chain/blocks.py` (там, где раньше было `created = max(now, prev + 1)`)
      выбирать время так: `created = min(now, prev + CATCH_UP_STEP)`, но не
      меньше `prev + 1`. Пока цепь отстаёт от реального времени, каждый блок
      сдвигает её на `CATCH_UP_STEP`; когда догнала - пишется реальное время.
      Время всё равно строго растёт, блоки валидны для всех нынешних
      проверок, правила `block_id` не меняются.
- [x] `CATCH_UP_STEP` - константа реализации (не консенсус), разумно 10-60
      минут: меньше - дольше подтягиваемся, но ровнее для расписания.
- [x] Учесть расписание: шаг = `V17_TARGET_SEC` (600 с), рост не искажается; `Schedule` берёт "время блока" из заголовка. На
      подтягивании интервалы равны `CATCH_UP_STEP`; при шаге 10 мин это
      ровно `V17_TARGET_SEC` (600 с), при большем шаге планировщик увидит
      "медленные блоки" и может уменьшать размер. Варианты: шаг =
      `V17_TARGET_SEC`, либо рост считать по реальному времени, не записывая
      его в цепь.
- [x] Тесты: "простой" 3 суток -> следующий блок несёт `prev + STEP`,
      `verify_chain` зелёная; после K блоков время догнало реальное; пиры
      принимают (правило не менялось); медиана/реорг не затронуты.
- [x] В лог событие: `block.time_catchup` (behind N s, step X).

Важно: это НЕ новый консенсус - цепь и так допускает отставание времени от
реального (ограничено только "вперёд"). Фикс лишь убирает отказ мастера
продолжать цепь после долгого простоя.

### 0.2. Аудит 2026-12-14 (внешний, v30.1)

S1 нет; S2 - 4 находки, S3 - 5, S4 - 6. Исправлено в cd2576b:

- S2-1 чужой адрес выплаты: шаблон платит адрес из хеша, воркер мог считать
  чужую работу. `run_once` отказывает до CP2K (`bad_template`).
- S2-2 `ResultQueue._load` терял verdict: рестарт мастера выбрасывал уже
  проверенные результаты. Verdict сохраняется, `assemble_ready` пишет.
- S2-3 замок держался всё время CP2K: выдача/приём ждали до 45 минут.
  Замок берётся с таймаутом 0.5 с и отдаёт `busy` (полная развязка - ниже).
- S2-4 «rejected» от одного мастера удалял работу: контекстные коды
  (4031/1009/4023 и 429) ведут к следующему мастеру, финальные
  (4029/4030/4032/4033/4034 и DFT) отбрасывают результат.
- S3-5 квота: мастер считает только шаблонные блоки (`novelty.prefix_state`),
  как пиры; очередь держит слот при выдаче и приёме.
- S3-6 `_PREFIX_CACHE`: одна запись на цепь (head, mtime, count), не на голову.
- S3-7 повторная загрузка `.wfn`: кеш (master, template); отказ сбрасывает.
- S3-9 TTL оффера 3600 с > `DEADLINE_SEC` 2700 с.
- S4-10 coinbase (откат 2026-12-14): правило «ровно один выход воркеру»
  сломало живую цепь - когда воркер и сборщик это один адрес, блок законно
  несёт два выхода по REWARD (награда + доля сборщика), и мастер отказался
  загружать 1..18. Оставлены исходные проверки: воркеру платят REWARD хотя бы
  одним выходом, остаток - один выход, плюс лимит эмиссии. Двойная выплата
  в таком блоке = сборщик дарит свою долю, инфляции нет.
- S4-12 outbox на воркера (`outbox-<name>.json`), старый файл переносится.
- S4-13 429 = busy; 200 не-JSON = unreachable.
- S4-15 `ruff check src test` чистый (11 старых находок закрыты).

Открыто:

- [x] S3-8 (afb92f5): элемент очереди несёт `attempts`/`failed_at`; после 5
  попыток или 30 минут он отбрасывается с событием `template.queue_dropped`,
  а не гоняется через сборщик на каждом оффере. Тест: `test_v301_audit`.
- [x] S4-11: 2D-сэмплинг в v30.1. По дизайну (`doc/V30_1_CONSENSUS.md`,
  «2D and 3D») dim - режим сэмплирования в ОДНОЙ цепи (квоты и новизна
  глобальны по n), а не отдельная цепь. Поле `dim_policy` в `src/config.json`
  (`auto` по умолчанию / `3d` / `2d`); `templates.choose_dim` решает dim после
  выбора n с фолбэком `dim2_fits_cell`, политику пробрасывают
  `template_wiring.rules_for` и `TemplateService`; dim остаётся в шаблоне и его
  хеше, пиры принимают 2 и 3. `auto` чередует по высоте будущего блока, как
  `DIM_CYCLE` v30. Идея «привязать dim к генезису» отозвана. Тест:
  `test_v301_dim` (24).
- [x] S4-14 (afb92f5): `upload_state` обязателен; молчаливый JSON-путь
  `/submit-state` убран (entry point всегда передаёт streamed-загрузчики).
  Тест: `test_v301_runner`.
- [x] S2-3 (122c1e5): приём разбит на фазы - правила/новизна/pending под
  коротким замком, CP2K без замка (слот ограничивает параллелизм), очередь и
  сборка под коротким замком. Оффер во время расчёта обслуживается сразу,
  повторная отправка того же шаблона получает busy без второго CP2K; pending
  считается в квоте и снимается на любом вердикте. Тесты: `test_v301_service`
  28/28.

Замечание по тестам: `test_pidstate.js` под CP2K-нагрузкой живого узла падает
примерно 1 из 3 (гонка в самом тесте, `a stopped worker takes its CP2K with
it`); на свободной машине `check_project` - PASS=78 FAIL=0. Не связано с
логикой узла.

### 0.3. Аудит продакшена 2026-12-14 (внешний, вердикт No-Go)

Вердикт No-Go из-за B-1: консенсус считал воркера оплаченным по ЛЮБОЙ
политике, где встречается его адрес, поэтому сборщик мог отдать награду в
`or{воркер, сборщик}` (забрать своей веткой) или в `timelock{2**31, воркер}`
(заморозить). Исправлено:

- B-1: `protocol/tx.policy_pays_alone` — платит только `p2pkh{адрес}`; в
  `template_coinbase_problems` «оплачен» = выход REWARD ровно с такой
  политикой; воркер (`worker/client._check_reward_in_chain`) тоже считает
  только такой выход, вложенные политики остаются в списке плательщиков для
  предупреждения. Тест: `test_v301_audit` (12), `test_payout_check` (17);
  живая цепь проверена (19 блоков, `ok: true`), все выплаты — обычный p2pkh.
- H-1 (2026-12-14, решение владельца — вернуть прежний сценарий развёртывания):
  панель снова публикуется на `0.0.0.0` по умолчанию (`PANEL_BIND`), чтобы
  удалённый узел запускался как раньше `./run.sh --cpu -d` и панель открывалась
  по сети; `PANEL_BIND=127.0.0.1` оставляет loopback. HTTPS внутри контейнера
  слушает `WEBUI_HTTPS_BIND` и предупреждает при внешнем bind; README/RU
  описывают оба варианта. Принятый риск: самоподписанный HTTPS наружу.
- M-4: битый `queue.json` переименовывается в `queue.json.broken-<ts>`
  (событие `template.queue_quarantined`), а не затирается следующей записью.
- M-5: `run.sh` ставит `--restart unless-stopped` (`RESTART_POLICY`) и
  ограничивает лог контейнера (`50m` x `5`).
- L-1: цифры в README/RU (PASS=80 / `--no-cp2k` 74) и комментарий CI.

- H-2 (2026-12-14): обновление идёт на **подписанный тег**, а не на ветку.
  `update.check` предлагает только `v*`, прошедший `verify-tag` против
  `allowed_signers` (без файла — fail closed), `panel_update.sh` проверяет тег
  и отказ от отката (тег старше текущего и тег позади HEAD), только потом
  `checkout --detach` и рестарт. Кнопка снова включена по умолчанию (решение
  владельца: свежий clone + `./run.sh --cpu -d` без лишних команд), но
  применяются только подписанные теги; `WEBUI_ALLOW_UPDATE=0` выключает.
  Файл доверия `allowed_signers` лежит в репозитории (публичный ключ), `run.sh`
  монтирует его read-only в `/etc/cp2k/allowed_signers`; приоритет:
  `ALLOWED_SIGNERS_FILE`, `~/.config/cp2k/allowed_signers`, файл репозитория.
  Тест: `test_update.js` (подпись, неподписанный тег, отсутствие trust-файла,
  передача `UPDATE_TAG`, включено по умолчанию).

Открыто по аудиту:
M-1 (`/health`, `/metrics`, алерты), M-2 (runbook + BACKUP/восстановление),
M-3 (репликация/пиннинг блобов), M-6 (CI на прод-образе CP2K), L-2 (пуш
ветки -> CI на коммите), L-3 (`fsync` в атомарных записях), L-4 (mypy-ратчет
покрывает только `src/dftnet`).

## 9. Fast sync follow-ups (2026-12-08)

Fast sync сделан: structural sync без `.wfn`/CP2K, локальный
`results/<система>/dft_status.json`, гейт задач по проверенной голове и lazy
verifier (последние 30 блоков, затем случайные высоты без повторов; `.wfn`
берётся у любого мастера). Ниже — что осталось осознанно не сделанным.

### 9.1. Fork choice по проверенной работе, а не по заявленной `n³`

Сделано 2026-12-08. Раньше `forks.py`/`sync.py` сравнивали `n³` из
заголовков: fast-узел мог принять структурно валидную, но ещё не проверенную
ветку, а мошенник — заявить большие `n` без CP2K и выиграть выбор ветки.

- [x] `forks.segment_work()` отдаёт `(verified, provisional)`: `verified` —
      только блоки, у которых ИМЕННО этот `block_id` на этой высоте прошёл
      CP2K на узле (`DftStatus.is_verified`), остальное — `provisional`.
      Без карты статусов (тесты, CLI, старые цепи) вся локальная работа
      считается проверенной — правило эпохи до fast sync.
- [x] `forks.branch_is_better()` — единственное правило: переключение только
      при `branch_work > local_verified`. Провизорный хвост не защищает
      нашу цепь, но и прав на реорг не даёт. То же правило под локом
      (`reorg_locked(branch_verified=True)`), уже на проверенной работе.
- [x] Заявленная работа кандидата покупает только глубокую проверку:
      провал `check_branch_block` возвращает ветку до того, как что-либо
      тронуто, а `store_branch_block` отмечает блок проверенным только
      после записи в цепь. Поэтому до проверки ветка — provisional
      (задачи на её голове не выдаются: гейт `head_verified`), транзакции
      релеятся как обычно.
- [x] При равной проверенной работе — не переключаться (строгое `>`):
      остаётся впервые увиденная верхушка.
- [x] Тесты (`forks` группа): разделение verified/provisional по `block_id`,
      панель ранжирует ветку только против проверенной работы, гейт под
      локом не трогает цепь при равенстве, фейковая «тяжёлая» ветка
      останавливается глубокой проверкой.

Побочно закрыто: ленивая проверка существующего блока больше не идёт путём
записи (`write=False`), иначе `accept_peer_block` отказывал ей с «a block with
seq N already exists» и голова никогда не подтверждалась. Проверка чужой
ветки больше не пишет в `dft_status.json` (`mark_status=False`) — иначе
брошенный реорг оставлял наши блоки «непроверенными».

Это локальная политика выбора, не формат блока; протокол не менялся.

### 9.2. UTXO commitment и снапшоты (для больших цепей)

Сделано 2026-12-08, `BLOCK_VERSION` 29→30. Раньше UTXO пересчитывался из
транзакций, и быстрый узел не мог проверить чужое множество; теперь у каждой
высоты есть инкрементальное обязательство, снапшот доказуем и умеет
устанавливаться в индекс, а replay остался запасным путём.

- [x] `utxo_root` в заголовке — корень бинарного Patricia-дерева над
      множеством ПОСЛЕ блока (`dftnet/chain/utxo_trie.py`). Ключ
      `sha256("cp2k-utxo-key-v2"+txid:vout)`, значение — канонический хэш
      записи (value/address/owners/policy/height/coinbase). Узлы: leaf/ext/
      branch с доменами, пути сжаты, пустой корень — константа.
- [x] Инкрементальность: `set_entry`/`remove_key` копируют один путь
      (O(log N) хешей), полная пересборка — ~2N; проверка полной цепи ведёт
      trie по блокам, а не пересобирает его на каждом (было O(n·N)).
- [x] `/utxo/snapshot?seq=N` — корень + все листья; `/utxo/proof?seq=N&key=`
      — лист и шаги от корня (биты extension, соседи branch, суффикс листа).
      Верификатор пересобирает хэши снизу вверх и сверяет с `utxo_root`.
- [x] Снапшот берётся у любого мастера: `verify_snapshot` пересобирает
      корень и сверяет с `utxo_root` блока N; подмена листа/корня/пути и
      неканонические address/owners отвергаются. Перед отдачей узел сам
      проверяет множество по файлам.
- [x] Установка снапшота в индекс — сознательное действие:
      `python3 -m dftnet.chain <dir> --install-snapshot FILE [--trust]`.
      Без `--trust` нужна DFT-проверенная голова; применяются листья,
      applied_digest пересчитывается из блоков, хвост догоняется replay'ем.
- [x] Зрелость и policy зафиксированы в FORMAT (en/ru) и WHITEPAPER (en/ru):
      значение листа несёт `height` и `coinbase`, политика входит целиком.
- [x] Тесты (группа `utxo_commit`): инкрементальный корень == пересборка
      после вставок/удалений, каждый путь/доказательство сходится, подмена
      листа/пути отвергается, установка проверенного снапшота, отказ
      поддельного и гейт непроверенной головы.

Где проверяется: при записи своего блока (мастер передаёт свою view), на
пути приёма чужого блока (`verify_block`: предсостояние + транзакции) и в
полной проверке цепи (trie продвигается по блокам). Стартовая проверка по
маркеру сверяет только голову — история была проверена при приёме.

Осталось:
- [x] Автоматическое применение снапшота при синхронизации (2026-12-14).
      Стартовый гейт (`master/snapshot_sync.py`, вызов из `startup`) ставит
      снапшот пира в UTXO-индекс только на блок, который этот узел уже
      проверил своим CP2K (единственный якорь доверия), и только если каждый
      лист и корень сходятся с заголовком (`utxo_commit.apply_snapshot`);
      хвост после якоря догоняется replay'ем, а полная сверка индекса с
      файлами при старте в этом случае пропускается (это ровно тот replay,
      который снапшот заменил). Короткая цепь (< 1000 блоков),
      непроверенный якорь, расхождение, недоступный пир - обычный replay.
      Выключатель: `auto_snapshot` в config.json. Тест: `test_snapshot_sync`
      (19). Живая цепь в 18 блоков порог не проходит - путь прежний.

Живые цепи v29 после бампа не продолжаются: `BLOCK_VERSION` 30 меняет
определение `utxo_root` и генезис каждой системы, поэтому нужен сброс/новая
цепь (как при 28→29).

## 8. Медленно сходящиеся системы: пределы воркера вручную (2026-12-05)

## 8. Медленно сходящиеся системы: пределы воркера вручную (2026-12-05)

Причина — Al2O3 (§4): вживую он считался, и CP2K сходится на нём плохо (см.
§4, «Al2O3 проверен вживую»). Мешали жёсткие пределы, общие для всех
воркеров: `cp2k_timeout_sec` задавался только `WORKER_CP2K_TIMEOUT` (env,
дефолт 86400), а `max_scf`/`eps_scf` приходили из профиля консенсуса в
задании — своей ручки у воркера не было.

- [x] **Ручные пределы на каждом воркере (2026-12-05).** Сделано:
      `cluster.execution.cp2k_timeout_sec` (86400) и `cluster.execution.max_scf`
      (200) в `src/config.json` + env `WORKER_CP2K_TIMEOUT` / `WORKER_MAX_SCF`
      (env побеждает файл; невалидное значение пропускается с предупреждением);
      читаются в `runner._local_cfg` (`_local_limit`), `max_scf` ограничен
      `MAX_LOCAL_SCF = 10000` от опечатки.
      Границы соблюдены: таймаут и `max_scf` — правила остановки, они не меняют
      сошедшийся результат; заголовок блока остаётся каноническим (профиль — в
      блоке, а не в локальном конфиге); `eps_scf` не трогали — это физика, и
      приёмка всё равно судит по `1e-6` и `RESTART_VERIFY_SCF = 3`.
      Регрессия: `test_zero_trust` (5 проверок группы §8), README (en/ru),
      help в `config.json`.

## 6. Кошелёк: файлы под паролем, Argon2id, HD-адреса (2026-12-04)

Решение владельца: как в Bitcoin — отдельный зашифрованный файл на кошелёк,
пароль создаёт пользователь при создании, минимум 12; вторая подпись
ML-DSA-65 (per-tx по адресам, PQ-ключ на политику); PQ-транспорт не нужен.

- [x] Хранилище: `results/wallets/<name>.wallet.json`, схема «master key»:
      Argon2id (64 MiB, t=3, p=4) → KEK → случайный 32-байтный mkey;
      каждый seed — ChaCha20-Poly1305 под mkey, адрес в AAD (блоб нельзя
      переставить между ключами); неверный пароль = отказ по тегу; смена
      пароля перешифровывает 32 байта, а не все ключи. Запись атомарная
      (tmp+fsync+replace), `.bak` предыдущей версии, режим 0600.
- [x] Пароль: два ввода без эха, минимум 12, без дефолта; `--password`
      устарел (виден в `ps`) → `--password-stdin`, `WALLET_PASSWORD`, prompt.
- [x] HD-адреса (`wallet/hd.py`): один seed, адрес i =
      `HMAC-SHA256(seed, "cp2k-hd-v1"||i)`; `add_key()` выдаёт новый адрес,
      сдача уходит на него (больше не на `latest_key` повторно).
- [x] Миграция: кошелёк, который ещё только в `keys.db`, импортировался в
      файл при первом открытии с его паролем (старый пароль принимается
      как есть), `keys.db` оставался бэкапом. Публичный API `wallet_store`
      не менялся. **С 2026-12-05 миграция убрана вместе с мёртвой схемой:**
      хранилище — только `wallets/`, путь `open_db` — якорь каталога; старые
      строки `keys.db` удалены (пустой файл больше не нужен).
- [x] Вторая подпись: гибрид Ed25519 + ML-DSA-65 (block v23, tx v5).
      Адрес v2 = `0x02 || sha256("cp2k-addr-v2"|ed_pub|pq_pub)` (33 байта
      payload); трата требует обе подписи — Ed25519 в witness и одну запись
      ML-DSA-65 в поле `pq` (`{key, signature}` над txid). Одна запись на
      потраченный адрес, не на вход; список — witness-данные и не входит
      в `txid`; чужая PQ-ключ адрес не отвечает; лишняя запись — отказ;
      v1-адреса и их траты не изменились. Коды `TX_PQ_MISSING/KEY/SIGNATURE`.
      Кошелёк: PQ-seed выводится из Ed25519-seed каждого HD-адреса, так что
      в файле по-прежнему один seed на адрес; `pq_sign`/`pq_public_for`.
      Тесты: группа `pq` (11 проверок), 1020/1020. Живой прогон: старая цепь
      (v22/tx4) отказана `version 22 != 23`, свежая цепь собрала блок 1 и
      проходит `dftnet.chain` (ok, 1 блок). Цепь на v2-адресах с тратой —
      см. 6.1.
- [x] ru-доки: doc/ru/FORMAT.md — заголовок v23/tx v5, `pq` в формуле `txid`,
      адрес v2 (33 байта нагрузки, 63 символа) в разделе «Адрес», раздел
      «Гибридные подписи: `pq`», `pq_sha256` у m-of-n, строка совместимости
      v23. doc/ru/PROTOCOL_CHANGELOG.md — строки блока 23 и tx 5; у строки
      tx 4 была третья колонка при двух в шапке — исправлено. Заодно:
      битые якоря `#protocol-v18-*` и устаревшая метка «(current)» в
      en/ru FORMAT.md, формула адреса v2 в разделе «Адрес» обоих языков.
- [x] m-of-n + PQ (вариант владельца «a», независимость от участников):
      политика несёт `pq_sha256` — свой PQ-ключ политики, детерминированный
      из master seed кошелька-координатора и канонической политики
      (`hd.policy_seed`); трата требует m подписей Ed25519 и одну запись `pq`
      с этим ключом. Кошелёк: `attach_policy_pq`/`policy_pq_sign`, CLI
      прикрепляет ключ к каждой m-of-n внутри политики. Без поля — v1.
      7 новых проверок, 1027/1027.
- [x] Старые цепочки после бампа невалидны по замыслу (тестовые, миграции
      нет): каталоги удалены 2026-12-04, свежая цепь на v2-адресах собрана и
      прожита, см. 6.1.

### 6.1. Живая цепь на гибридных адресах (2026-12-04, block v23 / tx v5)

Стенд: netA (CP2K 2024.3), мастер и воркер в одном контейнере, свежий
`results/Cu`; удалены `resultsA`, `resultsA2`, `resultsAlA`, `resultsAlB`,
`resultsB`, `resultsB2`, `resultsC`, `resultsF1`, `resultsF2`, `resultsG`,
`resultsH`, `resultsPQ`. E_iso взята из файлового кеша
`Cu_isolated_atom_energy.txt` (тот же код v23) — 22 мин прогона не
повторялись; всё остальное считалось с нуля.

- Кошельки (файлы, пароль 14 символов): `pqmaster`, `pqworker`; оба выдают
  адреса v2 — 63 символа, payload 33 байта (`0x02 || sha256(...)`).
- Блок 1 `000001_Cu_2.zip`: `version 23`, tx `version 5`,
  `chain_id 22845dc2df5a796d…`. Coinbase платит воркеру и мастеру на v2
  (`dft1qtw5jqch…` — out0, `dft1qf4wkf3re…` — out1), по 25 DFT.
- Блок 2 собран из результата воркера, мастер пересчитал SCF сам, высота 2.
- Трата: `wallet.py --send-to <новый v2-адрес pqworker> --amount 5 --fee 1` →
  `txid 1c6351617a9db7b2…`, `accepted by masters: 1/1`. В мемпуле —
  `version 5`, одна запись `pq` (key 1952 Б, sig 3309 Б); блок 3 включил её
  (`tx-0001-transfer.json`).
- `python3 -m dftnet.chain results/Cu` — `ok: true, blocks: 3, problems: []`,
  голова `7ead59f4dc2c…`; балансы после: мастер 70 DFT (включая fee 1),
  воркер 80 DFT.
- Обе подписи на живой транзакции: как собрана — валидна; без `pq` —
  `TX_PQ_MISSING (2026)`; испорченная ML-DSA-подпись — `TX_PQ_SIGNATURE`
  (2028). UTXO-снимок в проверке — потраченный выход блока 1.
- **Найдено и исправлено пробой:** `POST /register-worker` отвечал `403` —
  мастер сверял адрес через `address_from_public` (v1), а кошелёк выдаёт v2,
  так что ни один воркер не мог зарегистрироваться. Теперь тело регистрации
  несёт `pq_public_key`, и v2-адрес доказывается обоими ключами
  (`RegistrationProof.verify`); v1-адреса идут старым путём. Тесты:
  `test_zero_trust` 1029/1029 (2 новые проверки).
- Мелочь из той же пробы: `wallet.py --list` падал на кошельке, который ещё
  только в `keys.db` (`keys` = None) — теперь печатает «-».

Проверено вживую 2026-12-04 (HEAD `aceb746`), после закрытия аудита:

- **Два узла на v2.** A отдавал `results/` (3 блока), B — свежий `resultsB2`
  с пином `chain_id` в `src/config.json` (документированный путь). B догнал:
  `[CatchUp] … height 3 > local 0`, затем `OK block 1/2/3 … DFT recomputation
  matched`; у обоих высота 3, голова `7ead59f4dc2c…`, `chain_id 22845dc2…`,
  `/chain/forks` пуст, `dftnet.chain resultsB2/Cu` — ok, 3 блока, `block_id`
  совпадают пофайлово.
- **m-of-n с `pq_sha256` вживую.** Блок 4: `wallet.py --multisig 1:<pub>
  --lock-until 4` (CLI требует ещё `--send-to`, иначе уходит в `show`) →
  `txid 2edbb1f2…`, выход `timelock{not_before 4, m_of_n(1,
  pq_sha256 5e31827d…)}`. Блок 5: трата `3cd00e9a…` (`--spend
  2edbb1f2…:0`), одна запись `pq` (1952/3309 Б), её коммитмент равен
  `pq_sha256` — фикс A-01 работает и на живой цепи. Балансы: мастер 120,
  воркер 130 DFT. `dftnet.chain` — ok, 5 блоков.
- **Найдено пробой:** узел с ПУСТОЙ цепью генерирует свой `chain_id` и
  отказывается от цепи пира (`sync.foreign_chain`), поэтому присоединиться
  по `--peer` нельзя — только пином в `config.json`.
- [x] **Присоединение пустого узла (сделано по решению владельца).** Пустая
      цепь без явного пина принимает id блока 1, который скачала и проверила
      (`sync.may_adopt_chain_id`, событие `sync.adopt_chain`); пин в
      `config.json` и любой блок на диске по-прежнему дают отказ
      (`sync.foreign_chain`). Проверено вживую: B без пина сгенерировал
      `26b781d7…`, увидел `height 5 > local 0`, принял `22845dc2…`, все
      5 блоков прошли пересчёт; у B `dftnet.chain` — ok, 5 блоков, голова
      `686ff4d6…` = у A. Тесты: группа `join` (3 проверки).

Не проверено на живой цепи: HTLC/своп на v2; равная работа (first-seen) и
короткая-но-тяжёлая ветка (см. §5.1); панель в браузере; масштаб n=2000;
вторая сборка/архитектура.

### 6.2. Инструкция аудита: v24 и файловый кошелёк (2026-12-04/05)

- [x] `doc/{en,ru}/AUDIT_PROMPT.md`: версии 23/5/4 вместо 21/4/3; модель
      угроз + атакующий на гибридную подпись и пир с ветками; инварианты
      7-10 (адрес v1/v2, tx v5 + `chain_id`, гибридные подписи, выбор
      ветки); §5.1 — сценарии `pq`/`pq_sha256`; §5.2 — tx v5 и блок v23;
      §5.4 — ветки по работе (`forks.py`, `/chain/forks`) и proof-of-key с
      `pq_public_key`; §5.5 — цена ML-DSA (8×5.26 КБ, 512 КиБ); §5.6 —
      `chain_id` в `txid`; §6.1 — стенд починен (пароль 12+, `chain=` убран,
      строка «claim без pq»); §8/§9 пополнены; ссылка на историю аудитов —
      `doc/ru/AUDIT.md` (en — её резюме).
- [x] Стенд из обоих файлов реально прогнан в контейнере
      (`claim: (True, [])`, `refund: (True, [])`, `claim without pq` —
      `TX_PQ_MISSING`).
- [x] 2026-12-05 (HEAD `2a0457b`), актуализация под v24 и файловый кошелёк:
      инвариант 8 — тело v6 несёт `chain_id`, любая другая версия отвергается
      как `TX_SHAPE` (2003), а не «v3 и новее»; §5.1 — правило «отказ без кода
      — не результат» (`core/reasons.py`, `code` в `/tx/submit`,
      `expect_problem(..., code=)`); §5.8 — новый раздел про файлы кошелька
      (Argon2id m=64 МиБ/t=3/p=4 -> KEK -> ChaCha20-Poly1305, AAD = адрес,
      `MIN_PASSWORD=12`, атомарная запись 0600 + `.bak`, `--password`
      отвергнут мастером/воркером, `--password-stdin` у кошелька, имена без
      выхода из `wallets/`); §2 — добавлен `test_audit_fixes.py`; §6.1 — стенд
      переведён на `wallet_store.open_at(tmp)` (базы `keys.db` больше нет) и
      снова прогнан: `claim: (True, [])`, `refund: (True, [])`,
      `claim without pq` — `TX_PQ_MISSING`; §8 — вместо «миграции старых
      ключей» сосуществование монет v1/v2. `test_docs` PASS, `check_project
      --no-cp2k` PASS=27.

### 6.3. Аудит 2026-12-04 (HEAD `68bafa9`): A-01…A-05 закрыты

Внешний проход по брифу v23/v5/geom 4; пакет
`audit-repro-cp2k-2026-12-04.zip`, воспроизведения в `cp2k-mace-cpu-312`.
Критических нет; A-01 — High; все воспроизведены и закрыты.

- [x] **A-01 (High):** `sign_transaction` подписывал всю политику, а не
      удовлетворённый путь: у `m_of_n` с `pq_sha256` под `timelock`/`hashlock`
      (и при выборе веткой `or`) не было ключа политики, а невыбранная ветка
      давала запись участника → `TX_PQ_MISSING`/`TX_PQ_KEY`. Теперь
      подпись идёт по `pq_needs` (тот же разбор, что у проверки);
      `pq_needs` отдаёт узел политики, `p2pkh` получает адресную запись.
      CLI `--multisig … --lock-until` больше не создаёт невыводимые деньги.
- [x] **A-02 (Low):** `_file` принимался с провода и писался в блок, хотя в
      `txid` не входит. Теперь `_file` — не поле схемы (ни с провода, ни с
      диска; `read_block_txs` его больше не добавляет), `write_block` его
      вырезает.
- [x] **A-03 (Low):** `pq` у coinbase проходил только проверку формы. Теперь
      `tx_shape_problems` его отвергает, блок с таким coinbase не проходит
      `verify_chain`.
- [x] **A-04 (Info):** `WHITEPAPER.md` (ru/en) — версии 23/5/4, раздел 5.1.1
      «Гибридные подписи», таблица policy (bech32, `pq_sha256`), приложение B;
      `doc/en/AUDIT.md` — актуальное `Current state`.
- [x] **A-05 (Info):** комментарии `TX_PQ_MISSING/KEY/SIGNATURE` в
      `core/reasons.py` приведены к фактической семантике.
- Регрессия: `test/test_audit_repro.py::audit_20261204` — 13 проверок
      (файл 46/46). `check_project --no-cp2k` PASS=27.

## 7. Идентичность цепи из данных: v24 / tx v6 (2026-12-04)

Решение владельца: «всё автоматически, как в Биткоине» — идентичность не задаётся
руками, а выводится из данных; защита от replay — forkid в транзакции.

- [x] **Идентичность = `block_id` блока 1.** Блок 1 несёт `ZERO_HASH` в поле
      `chain_id` (свой хэш он знать не может); `identity.chain_id()` читает
      `block_id` блока 1. Никакого `os.urandom` и никакого adoption:
      `resolve_chain_id` для пустой цепи возвращает `""`, а блок 1 определяет
      её сам.
- [x] **Forkid (tx v6).** Каждое тело несёт `chain_id` = идентичность, кроме
      genesis-coinbase; `BLOCK_VERSION = 24`. `tx_shape_problems` требует
      отсутствие тега у genesis-coinbase и 64 hex у остальных;
      `_check_txs`/`verify_block`/`verify_chain` сверяют его с идентичностью
      цепи (у ветки — с `block_id` её первого блока).
- [x] **Автоматический выбор по работе.** Цепь с другим генезисом — не отказ,
      а ветка от высоты 0: `sync_from_peer` сравнивает работу
      (`forks.observe_peer_tip(..., expected_chain_id=...)`) и при большей
      работе запускает обычный трёхпроходный реорг с `ancestor=0` (откат всей
      цепи, полная проверка чужой цепи, применение). Пин в `config.json` —
      единственный ручной режим (не даёт переключаться).
      Реорг ограничен окном `FORK_MAX_HEADERS`/`REORG_MAX_BLOCKS` (64) — более
      длинная чужая цепь автоматически не переключится.
- [x] **Память после переключения:** старые tx из орфан-блоков возвращаются в
      мемпул через `requeue_orphan` и там отбрасываются по `chain_id`.
- [x] Тесты: `test_zero_trust` 1034 (группа `join`: пустая цепь синкается без
      сравнения, лёгкая чужая — keep ours, тяжёлая — реорг с (0, remote),
      пин — отказ), `audit_fixes` M-01 переписан под v24 (блок 1 = нули,
      идентичность = block_id, гейт блока с `chain_id`).
- [x] **Живая проба v24 (2026-12-05, свежие цепи, CP2K).**
      1. Старые цепи удалены (v23 невалиден), E_iso — из кеша. A собрал блок 1:
         `version 24`, `chain_id` заголовка = нули, `block_id 87c4d2e9…`,
         genesis-coinbase v6 без тега, `/chain/height` отдаёт `chain_id =
         block_id`.
      2. B (пустой `resultsB2`, `--peer`) догнал блоки 1–2, идентичность
         `87c4d2e9…` совпала, пересчёт CP2K совпал.
      3. Перевод на 5 DFT ушёл в блок 2 (`txid fc894d90…`) с `chain_id =
         87c4d2e9…` (forkid); `dftnet.chain` — ok.
      4. Независимая цепь C (3 блока, свой генезис `47d5a8e4…`, работа 24 > 16)
         → B: «another chain … is heavier (24 > 16) — switching», реорг
         от предка 0: откат 2 блоков, CP2K-проверка трёх блоков C, применение;
         у B высота 3, идентичность `47d5a8e4…`, `dftnet.chain` — ok, голова = C.
         Обратный проход: A (16) теперь «not heavier» — цепь не качается.
      5. Проба вскрыла два бага в плумбинге: `pinned` брался из разрешённой
         идентичности вместо флага `chain_id_pinned` (любая непустая цепь
         считалась запиненной), и глубокий проход передавал ветке её identity
         для блока 1, где должен быть нулевой тег; третий — `observe_fork`
         не прокидывал `expected_chain_id`. Всё исправлено.
- [x] **HTLC/своп на живой цепи (2026-12-05).** Платёж 5 DFT в
      `or{hashlock{sha256(pre)|preimage -> worker}, timelock{not_before 5 -> master}}`
      (`txid 14dc4186…`) вошёл в блок 3; claim по preimage — блок 4
      (`txid 99d14734…`): вход несёт `preimage` (32 Б), `branch = 0`,
      witness 1 ключ, `chain.htlc_hash(pre)` совпадает с hashlock, forkid
      совпадает с идентичностью; `dftnet.chain` — ok, 4 блока; балансы
      мастер 91 / воркер 109 DFT. Негатив: до `not_before` и без preimage
      кошелёк не может собрать трату (нет доступной ветки). Refund-ветка
      вживую не гонялась — покрыта `htlc_tests`.
- [x] **Двухцепный атомарный своп вживую (2026-12-05).** Один preimage `P`,
      один хэш `H = cp2k-htlc-v1|P` на двух цепях:
      * нога A (id 87c4d2e9…): `pqmaster` платит 5 DFT в
        `or{hashlock(H)->pqworker, timelock{10}->pqmaster}` (блок 5,
        `txid 912005a3…`);
      * нога C (id 47d5a8e4…): `pqC` платит 5 DFT в
        `or{hashlock(H)->pqmaster, timelock{7}->pqC}` (блок 4, `txid 682f8ca5…`);
      * Alice (pqmaster на C) забирает ногу C по preimage (блок 5,
        `txid f47b5d46…`) — preimage раскрывается;
      * Bob (pqworker на A) забирает ногу A тем же preimage (блок 6,
        `txid 996a99fc…`).
      Проверка по диску: одинаковый `hash` в обеих политиках, одинаковый
      preimage (32 Б) в обеих тратах, `branch = 0` (hashlock), хэш сходится,
      `dftnet.chain` — ok, A 6 блоков / C 5 блоков. Таймлоки (10 на A, 7 на C)
      не понадобились: обе ноги закрыты по хэшу до истечения.
- Не проверено: автоматическое переключение на чужую цепь длиннее 64 блоков
  (ограничено окном reorg), живой пин (только юнит-тесты).
- [x] **Метрика работы — как в Bitcoin (2026-12-05).** `block_work` = `n_atoms^3`
  без интервала: время блока выбирает производитель и работы не даёт;
  `headers_work`/`local_segment_work`/`branch_work_from_blocks` считают сумму
  сложностей. Тест: `forks` (работа не зависит от интервала, `n=3` — 27).

## 5. Выбор конкурирующих веток по работе, а не по длине (2026-12-03/04)

Политика узла, а не правило валидности блока: консенсус не менялся, версия
блока не поднималась. Правило: ветка стоит столько работы, сколько в ней
физики и времени, а не сколько в ней блоков.

Сделано (HEAD 040f40f):
- [x] `dftnet/master/forks.py` (394): кандидаты хранятся только заголовками;
      работа блока = `n_atoms^3` (с v24; раньше `× clamp(интервал, 1, 1200)`);
      при равенстве работы остаётся first-seen; чужой `chain_id` — не ветка;
      лимиты 8 веток / 64 заголовка / 24 ч TTL / 1 МиБ файла.
- [x] `master/sync.py`: равновысотные форки сравниваются; лёгкая ветка не
      качается; `reorg_locked` принимает `branch_work` и может принять более
      короткую, но тяжёлую ветку; глубина форка ≤ 64.
- [x] `master/peer_http.fetch_header`, `GET /chain/header/{seq}` и
      `GET /chain/forks` (только заголовки, кандидат никогда не выдаётся как
      блок цепи); панель — Master → «Конкурирующие ветки» → «Показать ветки»
      (по умолчанию скрыто).
- [x] Живая двухузловая проба выбора веток — сделана 2026-12-04, см. 5.1.

## 5.1. Живая двухузловая проба (2026-12-04, HEAD 040f40f)

Стенд: netA (host 8100) и netB (host 8101), CP2K 2026.2; свежая цепь Cu2
(блок 1 `eaa7a34f0d00`, `chain_id 5a09ddcb517e…`), потому что цепи до v21/v22
(`resultsA2`, geom_version 3) текущий код отвергает: `geometry does not follow
from seed(prev_id, nonce)` — ожидаемо после смены генератора кластеров.
Каталоги проб: `resultsF1` (A), `resultsF2` (B), `resultsG` (ветка A из
орфана, отданная третьим мастером), `resultsH` (чужая цепь), все в `.gitignore`.

- **B: равновысотный форк, тяжёлая ветка → реорг.** A собрал свой блок 2
  `cf23f9e9ad7c` (04:28Z), B — свой `4339a1162e97` (04:33Z) от того же
  предка. Работа (n=2 → 8·интервал): A 1584 (198 с), B 4056 (507 с).
  `/chain/forks` на A до решения: `tip_seq 2`, `peer host.docker.internal:8101`,
  `work 4056`, `local_work 1584`, `heavier true`. Логи A:
  `[Reorg] branch of … is heavier: common ancestor 1, catching up to 2`;
  `[Reorg] …: branch 2..2 verified (1 block(s), 22 s) - applying`;
  `[Reorg] rolled back 1 block(s) of the short branch`;
  `[Reorg] block 2 … applied (verified before the lock)`;
  `[Reorg] removed frames of the discarded branch: 1`;
  `[Reorg] OK switched to branch … (height 2)`. После: голова A
  `4339a1162e97…` = голова B, `/chain/forks` → `branches: []` (drop_canonical),
  старый блок 2 — в `Cu/orphan/20261204T043725Z/`, `python3 -m dftnet.chain`
  → `ok: true, blocks: 2, problems: []`, `/chain/block/2` отдаёт zip
  канонического блока (2258 байт против 2244 у старого). Голова сменилась при
  РАВНОЙ высоте: решает работа, а не длина.
- **A: лёгкая ветка не принимается.** Третий мастер на 8002 отдавал старую
  ветку A (2 блока, восстановленные из орфана). `/chain/forks` на B:
  `work 1584 <= local_work 4056`, `heavier false`, `status seen`, высота и
  голова B (2, `4339a1162e97`) не изменились, пир не в карантине, блоки ветки
  не скачивались.
- **C: чужой `chain_id`.** Мастер со свежей цепью (`f80a9330c06c…`, height 0)
  на 8003: в логе B `[Sync] …: another chain_id (f80a9330c06c7898...) - not a
  branch`, высота/голова не изменились, карантина нет.
- **Не проверено вживую:**
  - **равная работа (first-seen)**: интервалы реальных блоков не совпадают
    (1584 ≠ 4056), ничья не воспроизводится; правило покрыто юнит-тестами
    (`forks.list`, `sync`);
  - **короткая, но тяжёлая ветка** (`n = expected+1`): нужен мастер-вариант с
    другим расписанием, вживую не строилась;
  - **длиннее, но легче**: при `n³` (v24) каждый блок даёт работу > 0, поэтому
    более длинная ветка всегда тяжелее — такая комбинация недостижима по
    построению.
- **Наблюдение (не дефект):** решение «оставить свою цепь» в равновысотной
  ветке не оставляет строки в логе — видно только по `/chain/forks`
  (`heavier false`) и неизменной голове; `sync.branch_lighter` пишется лишь в
  catch-up пути (`remote > local`). След решения для оператора — отдельная
  задача; поведение узла при этом не меняется.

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
- **решение владельца (2026-12-03): вариант A** — эталон `E_iso` это
  нейтральный атом в основном состоянии (таблица мультиплетностей), а не
  догадка по чётности; заряд прогона 0; `BLOCK_VERSION = 21`. См. раздел
  ниже.
- **Al2O3 проверен вживую; сходимость CP2K на нём плохая.** Кластерные прогоны
  не доходят до `EPS_SCF 1e-6` за разумные шаги и минуты; в пробе v20 не
  сошёлся даже изолированный O (остаток 2.18e-4 — из-за этого и появился
  v21). v21 исправил только эталон изолированного атома (`E_iso`, порог
  5e-4); критерий кластера остался 1e-6, поэтому медленные системы
  по-прежнему не досчитываются в жёсткие `cp2k_timeout_sec`/`max_scf`
  профиля. Решение владельца: оксиды не отключать и fail-closed не делать;
  дать оператору ручные пределы на воркере — см. §8.

- **Fail closed для оксидов не делаем** (решение владельца): медленная
  сходимость — свойство текущей сборки/модели CP2K; системы остаются
  включёнными, задачи по ним честно падают, пока рецепт не появится в
  новых версиях. Политикой ничего не блокируем.

### Базис (2026-12-03)

- SZV-MOLOPT-SR-GTH вместо DZVP на той же геометрии/ячейке 12 Å: шаг 20
  conv 2.2e-3 (DZVP 1.48e-3), шаг 25 1.27e-3 (DZVP ~0.9e-3) — **не лучше**,
  хотя шаг дешевле (5–6 с).
- Итог серии: исключены геометрия/координация, размер ячейки, базис (SZV и
  DZVP), алгоритм OT (DIIS/CG/IRAC/stepsize/energy_gap/OUTER_SCF), спин
  (RKS/LSD), библиотека (ELPA сломан отдельно). Медленная сходимость —
  свойство оксидных кластеров в этой модели, не одного элемента.
- Практический вывод: либо fail closed для систем, где OT не сходится
  (Al2O3, MgO), либо менять постановку (PBC/слой со смазыванием).
  Ячейка 12 Å — отдельное профильное решение (4.6x дешевле).

### Смазывание Al2O3 на 12 Å (2026-12-03)

- ScaLAPACK + `DIAGONALIZATION` + `SMEAR` 300 K, ADDED_MOS 6, ячейка 12 Å:
  - P_Mix (α=0.2): шаг 12 conv 0.36, энергия стабильна (−51.93 Ha), но
    плотность осциллирует — до 1e-6 не дойдёт за разумное время;
  - Kerker (α=0.3): энергия скачет −49.87 / −53.34 / −51.12 Ha — расходится.
- Вывод: диагонализация/смазывание для этих кластеров не работает ни с
  одним смешиванием; на 20 Å было то же. Требование «сходится на n=2..2000»
  для оксидов текущей моделью не выполняется.
- Остаётся: нормальная сборка CP2K (без ELPA, ScaLAPACK/LAPACK) либо смена
  постановки (PBC/слой), либо оксиды пока не поддерживаются.

### NaCl сходится (2026-12-03)

- NaCl, n=6 (3 формульные единицы), тот же профиль v22, ячейка 17 Å:
  **SCF сошёлся за 61 шаг** при `EPS_SCF 1e-6` (MAX_SCF 200),
  E = −188.5886717 Ha. Ход: шаг 20 — 4.0e-4, 29 — 9.9e-5, 42 — 2.3e-5,
  60 — 1.0e-6.
- Значит, метод и окружение рабочие; медленная сходимость — свойство
  именно оксидных кластеров (Al2O3, MgO), а не всех ионных систем.
  NaCl можно использовать как «дышащий» контроль при будущих правках.

### Контроль MgO (2026-12-03)

- MgO, n=6 (3 формульные единицы), тот же профиль, ячейка 13 Å: шаг 7
  conv 7.5e-3, шаг 20 2.18e-3, шаг 25 1.98e-3 — **так же медленно**, как
  Al2O3 (у того шаг 20 1.48e-3).
- Значит, проблема не в алюминии/его потенциале, а в оксидных кластерах
  этого профиля вообще (MOLOPT + OT + вакуум). Форумный контроль «MgO
  сходится» относится к bulk/PBC, не к нашим кластерам.
- Следующий дешёвый тест — базис: SZV/DZVP вместо MOLOPT на той же
  геометрии (ячейка 12 Å, ~5 с/шаг).

### Размер ячейки Al2O3 (2026-12-03)

- Та же геометрия n=5, но ячейка 12 Å (`box_padding 3`, `min_cell_size 12`)
  вместо 20 Å: ход сходимости тот же (шаг 20: 1.478e-3 против 1.477e-3;
  шаг 30: 6.31e-4 против 6.35e-4; энергии расходятся на ~0.16 мГа = 4 мэВ),
  но шаг **5.6 с против 25.8 с** — в 4.6 раза дешевле.
- Вывод: `min_cell_size = 20` для малых кластеров расточителен, но
  **не является причиной** медленной OT-сходимости.
- **Решение владельца (2026-12-03):** ячейка = `max(диаметр + 8 Å, 12 Å)` —
  12 Å для малых кластеров, дальше растёт, чтобы волновая функция затухала
  на границе. `box_padding 4`, `min_cell_size 12`, `BLOCK_VERSION = 22`;
  числа меняются на единицы мэВ, старые цепи невалидны (не опубликованы).

### Щель Al2O3: n=5 и n=10 (2026-12-03)

- `Al2O35_gap` (40 шагов): HOMO-LUMO **−0.405 эВ**, SCF не сошёлся (3.8e-4).
- `Al2O36_gap` (50 шагов): **−0.758 эВ**, SCF не сошёлся (3.4e-4).
- Отрицательная щель физически невозможна у сошедшейся закрытооболочечной
  системы: числа отражают несхождённую плотность, а не реальную щель.
  Замер не даёт ответа, пока SCF не сойдётся.
- Блокер — окружение: ELPA падает в обеих сборках, диагонализация с
  смазыванием недоступна, GPU-сборка требует libcuda. Дальше: прогон на
  GPU-сервере (нормальный CP2K), либо критерий по энергии/силам, либо
  иная модель (PBC вместо изолированных кластеров).

### Протокол v21 (2026-12-03): E_iso — основное состояние атома

- [x] `core/elements.ATOM_GROUND_MULTIPLICITY` (35 элементов) и
      `ground_state_multiplicity` (missing → ошибка, без догадки);
      `cp2k.isolated_atom_config` ставит `charge=0` и табличную
      мультиплетность.
- [x] Оба места вызова (мастер `blocks.isolated_atom_energy`, воркер
      `runner.compute_isolated_atoms`) берут правило из помощника;
      системный заряд в изолированный атом больше не протекает.
- [x] `BLOCK_VERSION = 21`; FORMAT (en/ru), PROTOCOL_CHANGELOG (en/ru),
      AUDIT_PROMPT и doc/README обновлены; регрессии: полнота таблицы,
      O=3, оба места вызова (test_zero_trust 965 → 970).
- [x] Критерий изолированного атома (решение владельца 2026-12-03, вариант 1):
      `EPS_SCF 5e-4` только для E_iso, кластеры остаются на 1e-6. Причина:
      пол OT ~2.6e-4 при стабильной энергии до ~1e-6 Ha/шаг; смазывание
      сходится, но в другое состояние (+18 mHa) — отклонено. Регрессии:
      input атома содержит 5.0E-04, кластер — 1.0E-06 (test_zero_trust 972).
- [x] Живой прогон Al2O3 после v21+5e-4: карта собрана (`Al −52.880541`,
      `O −431.593649` эВ; O сошёлся за 10 шагов), воркер получил то же
      значение Al (2e-5 эВ). **Блок 1 не собран: кластерный SCF не
      укладывается в консенсус.**
- [x] Генерация кластеров (GEOM_VERSION 4): рост по ковалентным радиусам
      (`core/elements.COVALENT_RADIUS`/`VDW_RADIUS`), гетероатомные связи,
      неbonded-расстояние для атома без партнёра; `assign_species` задаёт
      порядок до размещения, `expected_geometry` использует то же правило.
      Тесты: формула, отсутствие контактов ниже физ. минимума, Al-O 1.87,
      детерминизм, golden-векторы v4 (test_zero_trust 972→979). Пакетная
      `generate_random_cluster` осталась для панели; протокол ходит через
      `generate_for_seed`.
- [x] Оксидные кластеры (Al2O3, MgO): **решение 2026-12-03 — не
      поддерживаем, дальше не копаем.** Перебраны геометрия/координация,
      ячейка (v22), базис (SZV/DZVP), OT (DIIS/CG/IRAC/stepsize/
      energy_gap/OUTER_SCF), RKS/LSD, смазывание (P/Mix и Kerker) —
      сходимости нет; NaCl и Cu сходятся. Причина — безщелевое поведение
      таких кластеров плюс битый ELPA в сборках. Известное ограничение;
      вернёмся при новой сборке CP2K или смене постановки (PBC).
      Подробности — в разделах выше.

### Живая проба ветки/реорга (Cu, 2026-12-03 08:06–11:00Z)

- оба узла на высоте 1 с одинаковым genesis (sha256 блока
  `066de98e…`), цепочки проверены `python3 -m dftnet.chain` (ok);
- A и B посчитали каждый свой блок 2 с разными seed (A `7016…`, B `1518…`)
  — форк состоялся: A ушёл до высоты 10 (head `4462…`), B остался на 2
  (head `95f4…`);
- B с `--peer A` увидел длинную ветку (`common ancestor 1, catching up
  to 10`), но реорг **не прошёл**, и это две находки:
- [x] **L-01 (high): реорг не может заменить собственный блок** —
      исправлено (коммит 88849df): проверка «seq уже есть» осталась только
      на пути записи; веточный проход (`write=False`) проверяет именно тот
      блок, который заменит наш, а шаг применения по-прежнему сверяет seq
      под chain lock после отката. Регрессия: «a branch block may replace a
      seq we already have» (test_zero_trust).
- [x] **L-02 (medium): `IndexError` в `sync_all_peers`** — исправлено
      (коммит 88849df): `(res.get('errors') or ['no blocks'])[0]`;
      регрессия «an empty errors list does not raise». `main.py` остался
      на 2377 строк (ratchet).
- **Подтверждено вживую (2026-12-03 13:27Z, после фикса):** B с собственной
  ветвью (2 блока) подключился к C (ветка A из 3 блоков), прошёл `[Fork]`
  и `[Reorg]`, перепроверил блоки 2–3 и переключился: высота 3, head
  совпал с C (`fc2e7fab…`), `dftnet.chain` — ok, 3 блока. До фикса здесь
  был мгновенный отказ «a block with seq 2 already exists».
- цена: 2 CP2K на форк + 1 на удлинение + по одной перепроверке на блок
  ветки при реорге (три прохода reorg не отменяют пересчёт);
- полоса `expected..expected+1` вживую недостижима без мастера-варианта:
  обе стороны идут по одному расписанию и выдают одинаковый n; она
  покрыта офлайн-тестами (reorg/branch);

Логи прогона (история; процессы остановлены):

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
- [x] Алиасы и обёртки вычищены полностью (2026-12-04): в `main` **0 алиасов и 0
      обёрток**, `test_architecture` держит этот потолок. Что ушло:
      алиасы состояния/мемпула/консенсуса →
      `_STATE.*`/`_MEMPOOL.*`/`consensus.*` (5-й коммит серии); обвязка
      квот → `state_quota.NodeQuota` и `quotas.Bound` (+`quotas.reason_text`);
      мемпул → `mempool.path/for_block` (+ бюджет блока в модуле); задания →
      `tasks.app_policy()`/`EXPIRE` (политика попыток в объекте); пиры/гварды →
      `guards.client_ip`, `peers.normalize`, `workers.history_path`,
      `gossip.candidates_file`, `peer_budget.app_budget(...).allow_block`,
      `workers.app_workers(...).reg_rate_ok`; очередь → `taskqueue.app_queue()`;
      периодическая работа с пирами (liveness, gossip, один поток catch-up) →
      `dftnet/master/peerloop.py` (`PeerLoop`, константы ping/gossip там же);
      стартовый контекст собирается один раз в `_main_impl`.
      Тесты в этих местах зовут модуль-владелец, а не `main`.
- [x] Рефакторинг варианта A **завершён** (2026-12-04, HEAD 68bb277).
      Что ушло из `main` в этом финальном проходе: `submit.ready_binding`
      (80 строк ready-пути), `peerloop.collect_peers`, `blocks.quarantine_sweep`,
      `config_load.persist_value`, `rate.Window` (окно маршрутов, audit 11 F-10);
      `_requeue_or_fail` → `tasks.app_policy().requeue_or_fail`.
- [x] Остаток `main.*` в тестах: **44 имени / 79 ссылок** (было 100/232) —
      **закрыто решением владельца 2026-12-04**: остаток — проводка, HTTP-коды
      и константы политики; они остаются в `main` (константы — одним блоком).
      Дальнейшее дробление даёт только проводку без выигрыша.
      Это уже не логика, а **проводка и политика**, которые по решению
      владельца остаются в точке входа:
      * константы — весь блок в `main` (одно место, не разносим);
      * тонкие адаптеры, которым нужен живой `CONFIG` или HTTP-код:
        `_register_worker` (503), `_rate_limit` (429), `_mempool_commit`,
        `_prune_mempool`, `_peer_wiring`, `_drop_worker_locked`,
        `_forget_dead_workers`, `_apply_cluster_settings`, `_bad_peer`,
        `_block_max_bytes`, `_task_timeout`, `_peer_budget_error`;
      * `_STATE`/`EXPIRY`/`_REAL_BLOCK_WRITE` — живые объекты и ссылки тестов.
      Дальнейшее дробление даёт только проводку без выигрыша.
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
| `test/check_project.py` | 0 | готово: английские сообщения; `PASS=27` |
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
- [x] Хвост «игл» закрыт (2026-12-04): проверки-вердикты в тестах читают
      `reasons.has_code`, а не текст — мигрировано 22 проверки
      (`TX_VALUE_TYPE`, `BLOCK_CHEMISTRY`, `BLOCK_DIAMETER`, `DFT_NUMBER`,
      `BLOCK_COINBASE`, `TX_SIGNATURE_COUNT`, `BLOCK_TIME`, `TX_UNCONFIRMED`,
      `BLOCK_GEOMETRY`, `TX_CHAIN`, `BLOCK_CHAIN_ID`, `TX_SHAPE`).
      Текстом остались только отчёты и внешние сообщения: `ValueError`
      `write_block` про чужую цепь, «envelope does not open», сообщение
      лёгкого клиента, вывод `uv`/`mypy` и адреса пиров в списках — у них нет
      кода причины, и это не вердикт протокола. Квоты узла — по решению
      владельца: `QUOTA` отдаётся кодом на уровне HTTP, текст остаётся
      человеческим; сообщения загрузки блоков в `master/sync.py` — отчёт.
- [x] `test/test_reasons.py` (19 проверок) — коды закреплены, текст можно менять;
      входит в `check_project`.

### 1.4. Переключение языка
- Python: `CP2K_LANG`/`config.json → language` (уже).
- Панель: `src/webserver/i18n.js` — английский по умолчанию, переключатель
  `EN | RU` в шапке, выбор в cookie `lang` (HttpOnly, SameSite=Lax, год), на
  сервере — `res.locals.T`, в браузере — `t()` и встроенный каталог;
  строки динамики строятся через `t('...', {vars})`.
- Сделано: `check_project.py` и `attack_suite.py` переведены (0 кириллических
  строк, проверено на HEAD 040f40f); строки панели (`index.ejs`, `login.ejs`,
  `password.ejs`) в каталоге.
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
- S6. `master/`: blocks/acceptance → sync/peers/transport → routes → app/cli. **Сделано:** `states`, `blocks`, `acceptance`, `sync` (включая трёхпроходный реорг и выбор веток), `peers`, `forks`, `gossip`, все роуты (`dftnet/master/http/*_routes.py`), сборка приложения (`dftnet/master/http/app.py`) и — с 2026-12-05 — CLI/запуск: `startup.get_args()` и `startup.run_fastapi_server(app, bind, port)` в `src/master/startup.py`, `src/master/main.py` 1276 строк. **S6 закрыт.**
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
  ratchet «`main.py` не растёт» (baseline 1276, факт 1276) и «новая логика — сразу в модуле».
- Тесты проверяют поведение через публичный API/файлы/HTTP, а не приватные поля
  `main`. Приватные имена в тестах — только через модуль, который их определяет.
- Новая логика сразу пишется в модуле; `main` не получает новых обёрток.
- Каждая правка структуры сопровождается guardrail-тестом (ratchet): счётчики
  не могут расти.

**P0. Убрать двойную поверхность (сделать первым).**
- [x] Снять census: 181 имя `main.X` у тестов, 1052 обращения (скрипт по AST).
- [x] Удалить алиасы и обёртки, которые не используются ни в `src`, ни в тестах
      (13 имён, коммит 18d6cf9).
- [x] Перевести тесты на импорт модулей партиями (по убыванию частоты).
      Сделано: `pending_tasks`→`state`, `_issue_geometry`→`geometry`,
      `stage_for_height`/`task_cfg_payload`/`schedule_enabled`→`taskqueue`,
      квоты→`quotas`/`state_quota`, задания→`tasks`, мемпул→`mempool`,
      очередь→`taskqueue`, пиры/гварды→`peers`/`guards`/`workers`/`gossip`,
      цикл пиров→`peerloop`, сборка блока→`blocks`/`frames`,
      регистрация→`workers.RegistrationProof`, тикеты/слоты→`states.Tickets`
      и `verification.Slots`, блоб→`blobs.fetch_blob`, форма tx→`submit`,
      ready-путь→`submit.ready_binding`, история ключей→`workers.History`,
      loopback→`guards.is_loopback`, окно темпа→`rate.Window`.
      Остаток (44 имени / 79 ссылок) — только проводка, HTTP-коды и
      константы политики; они остаются в `main` по решению владельца.
- [x] После партии — удалить соответствующий алиас/обёртку в `main`:
      сделано целиком, в `main` больше нет ни одного из двух классов
      (baseline `aliases 0`, `wrappers 0`).
- Критерий готовности: в `main` 0 алиасов `NAME = module.attr`, 0 обёрток
  «одна строка» — **достигнуто** 2026-12-04; тесты импортируют модули
  (в работе: 47/83 до нуля).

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
      Осталось из P1 здесь (он же остаток S6): CLI/запуск. **Снято решением
      владельца 2026-12-04 (конец рефакторинга):** `main.py` и есть точка
      входа/CLI — 15 строк `get_args()` и `uvicorn.run(app, …)` в ней — это
      честная часть точки входа, а не логика. Module-level приложение живёт
      в `dftnet/master/http/app.py`; `src/master/master-cli.py` — не
      запускалка, а админ-консоль.
- [x] `load_config` (107→0, вынесен) → `dftnet/master/config_load.py`
      (**сделано**, коммит e719b4e, baseline 2703fe8): модуль получает уже
      прочитанный `Config` и заполняет производные значения/пути;
      `consensus.HARTREE_BOHR_TO_EV_ANG` добавлена к физическим константам.
- [x] `submit_state` (118→96) — остаток P1 (**сделано**, коммит d520102,
      baseline 6fe4730): стрим в `states.stream_to_incoming` (`.part` → sha →
      атомарный rename, откат при ошибке), ответы — `UploadTooLarge`/`UploadEmpty`.
      В маршруте остались билеты/loopback, арифметика квот и `_incoming_sweep`.
- Итог P1: все перечисленные функции ≤ 150. Цель `main.py ≤ 1500` снята
      (2026-12-03): остаток — проводка, ratchet держит «не растёт» (baseline
      1276, факт 1276).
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
- [x] Разбить крупные модули (**сделано**; числа — `wc -l` на HEAD 040f40f):
      `worker/cp2k.py` 430 (было 1739) + `cp2k_input.py` 492, `cp2k_run.py`
      337, `cp2k_log.py` 343, `cp2k_verify.py` 282, `observables.py` 321;
      `worker/runner.py` 671 (было 1006) + `client.py` 372;
      `chain/index.py` 330 (было 659) + `index_db.py` 163, `index_utxo.py` 205;
      `wallet/core.py` 453 (было 698) + `scan.py` 200, `views.py` 156;
      `wallet/web.py` 494 (было 673) + `remote.py` 131.
      `cp2k` и `chain.index` реэкспортируют публичные имена, поэтому старые
      вызовы живы; ни один файл этих кластеров больше не держит всё в себе.
- [x] Кадровый конвейер в модуле (**сделано**, коммит 90ba3ac):
      `dftnet/master/frames.py` — `geometry_key`, `rebuild_aggregate`,
      `export_from_chain`; тесты зовут его напрямую; `main` 4557 строк.

**Baseline на 2026-12-04** (ratchet от этих чисел, HEAD 68bb277, конец
варианта A): `main.py` 1306 строк (baseline 1306), 0 функций > 150 (max 53),
**0 алиасов, 0 обёрток**, докстринги 100%, аннотации 79%. Тестовая
поверхность — 44 имени `main.X` / 79 ссылок (было 100/232; остались проводка,
HTTP-коды и константы политики — одним блоком в `main` по решению владельца);
проверок в `test_zero_trust` — 1004/1004, `test_audit_repro` — 33/33,
`check_project --no-cp2k` — PASS=26. Все роуты вынесены:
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

Состояние на 2026-12-05 (HEAD `500cd0f`, после S6): все проверки зелёные, дерево чистое.
`test_zero_trust` 1035/1035, `test_audit_repro` 54/54, `attack_suite` 21/21,
`test_secure` 15/15, `test_imports` 5/5, `test_architecture` PASS
(`main_lines` 1276, 0 алиасов, 0 обёрток), `check_project --no-cp2k` PASS=27.

Порядок первого захода в новой сессии:
1. Прочитать `doc/en/ARCHITECTURE.md` (или `ru`) — карта «где что менять».
2. Прогнать базовый набор в контейнере (`cp2k-mace-cpu`, `/workspace`):
   `test_zero_trust`, `attack_suite`, `test_secure`, `test_imports`,
   `check_project --no-cp2k`, `test_architecture`. Все должны быть зелёными
   ДО правок — это точка отсчёта.
3. Взять первую незакрытую галочку (`TODO.md` §8; ниже — партия 4 P0), делать по одному имени:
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
