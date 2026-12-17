# Runbook: эксплуатация узла (мастер / воркер)

Чеклист оператора одного узла сети CP2K/MACE. Пути относительно корня проекта
(в контейнере: `/workspace`).

## 1. Процессы и роли

На узле до трёх процессов (панель запускает и подхватывает их; «один мастер на
узел» проверяет панель, а не консенсус):

- **мастер** — `python3 src/master/main.py` (`--port`, `--results-dir`,
  `--reward-address` или кошелёк). Отдаёт HTTP API, выдаёт шаблоны, проверяет
  результаты через CP2K и собирает блоки.
- **воркер** — `python3 src/worker/template_worker.py`, берёт шаблоны, считает
  CP2K и отправляет результаты; outbox — `results/templates`.
- **панель** — `node src/webserver/index.js` (HTTPS на 8443 по умолчанию):
  запуск/остановка процессов, кошелёк, настройки, статус.

Один процесс — одна роль; кошельки и ключи узла лежат вне каталога цепи
(`results/wallets`, `results/.wallet`, `results/node`). Цепь —
`results/<system>/` (`blocks/`, `blobs/`, `index.db`, `templates/`).

## 2. Старт, стоп, перезапуск

- Точка входа контейнера: `scripts/container_start.sh` (env:
  `MASTER_REWARD_ADDRESS` или старые `MASTER_WALLET`/`MASTER_PASSWORD`,
  `WORKER_REWARD_ADDRESS`/`WORKER_MASTERS`, `RESULTS_DIR`, `MASTER_PORT`,
  `START_PANEL`).
- Контейнер запускать с `--restart unless-stopped` и ротацией логов
  (`--log-opt max-size=50m --log-opt max-file=5`); лог панели и мастера также
  пишется в `logs/` (`master.log`, `master.stdout.log`, `panel.log`,
  `worker.log`).
- Стоп: кнопка панели или `kill <pid>`; остановленный мастер пишет
  `results/main.status.json` (`state: stopped`, `exit_code`).
- После правки `src/config.json` / `src/worker.json` мастер нужно перезапустить:
  панель (и API) блокируют настройки, пока мастер работает.

## 3. Мониторинг

Два endpoint'а только для loopback (то же правило, что у admin API; запрос
через прокси с `X-Forwarded-For` считается внешним и получает 403):

- `GET http://127.0.0.1:<port>/health` — JSON: `protocol`, `element`, `height`,
  `head_block_id`, `head_block_age_sec`, `paused`, `peers_total`,
  `peers_healthy`, `peer_max_height`, `template {pending,active,verifying}`,
  `blocks_without_blob`, `disk_free_bytes`, `disk_total_bytes`, `alerts`.
- `GET http://127.0.0.1:<port>/metrics` — текст Prometheus:
  `cp2k_chain_height`, `cp2k_head_block_age_seconds`, `cp2k_peers_total`,
  `cp2k_peers_healthy`, `cp2k_peer_max_height`, `cp2k_template_pending`,
  `cp2k_template_active`, `cp2k_template_verifying`, `cp2k_paused`,
  `cp2k_blocks_without_blob`, `cp2k_disk_free_bytes`, `cp2k_disk_total_bytes`,
  `cp2k_alert_*` и `cp2k_info{protocol,element}`.

Алерты (gauge на имя, 1 — сработал):

| алерт | когда | первое действие |
|---|---|---|
| `chain_stalled` | голова цепи старше `HEALTH_STALL_SEC` (по умолчанию 3600 с) и height > 1 | лог мастера, пиры, очередь шаблонов; нет пиров/воркеров |
| `master_behind` | высота пира из последнего ping выше локальной | `/admin/sync`, сеть; подождать синк или запустить его |
| `queue_depth` | `pending` результатов >= `HEALTH_QUEUE_HIGH` (по умолчанию 20) | проверка CP2K медленная/застряла; смотреть `logs/scf_stats.jsonl` |
| `disk_free` | свободно в каталоге результатов < `HEALTH_LOW_DISK_BYTES` (по умолчанию 1 GiB) | освободить место, проверить GC блобов и логи |

Пример scrape:

```yaml
scrape_configs:
  - job_name: cp2k-master
    static_configs:
      - targets: ["127.0.0.1:8000"]
```

Новая цепь на высоте 1 не даёт `chain_stalled` (время генезиса — консенсусная
константа, а не время добычи).

### Хранение и репликация блобов

- Файлы состояний лежат в `results/<system>/blobs/<sha>.wfn` (content
  addressed, опционально gzip). Файл, на который ссылается канонический блок,
  GC никогда не удаляет. Неиспользуемые файлы (отклонённый блок, откаченная
  ветка) удаляются через `BLOB_PENDING_SEC` (60 с) или `BLOB_ORPHAN_SEC`
  (1800 с); GC запускается каждые 120 с. `BLOBS_MAX_BYTES` (64 GiB) — мягкий
  бюджет: превышение пишет `blobs.over_budget`, но используемые блобы не
  удаляются.
- Если блоку, синхронизированному с пира, нужен файл состояния,
  `/chain/blob/<sha>` отвечает 404 («I do not have blob X»), и мастер
  спрашивает следующего пира из `cfg["peers"]`; каждая загрузка сверяется с
  sha256 из заголовка блока, поэтому лживый пир не может подсунуть другое
  состояние.
- `blocks_without_blob` (`cp2k_blocks_without_blob`) считает файлы состояний
  из ссылок цепи, которых нет на диске. Такие блоки ленивый верификатор
  ставит заново на скачивание и перепроверку CP2K; рост числа означает, что
  пиры потеряли/почистили блобы или загрузки постоянно падают.

## 4. Обновление и откат

1. Сначала бэкап (см. `BACKUP.md`): `scripts/backup.sh`.
2. Опубликовать подписанный тег из релизной ветки: `scripts/publish.sh v30.1.N`
   (подпись `~/.ssh/release_ed25519`; см. `doc/ru/PUBLISHING.md`).
3. Обновить все узлы одновременно через панель (подпись проверяется) или
   `scripts/panel_update.sh`; протокол на всех узлах одной версии. Локальные
   настройки панели (`src/config.json`, `src/worker.json`) сохраняются при
   обновлении: скрипт откладывает их, переключает checkout и накатывает
   сохранённые значения поверх новых файлов (новые ключи и help релиза
   остаются). Локальные правки других отслеживаемых файлов по-прежнему
   блокируют обновление.
4. Перезапустить мастера/воркер; панель показывает версию протокола.
5. Кросс-билд проверка: `scripts/cross_build_check.sh [IMAGE_A] [IMAGE_B]`
   считает крошечный случай H2O n=3 v8 на одной сборке CP2K, принимает WFN на
   другой и требует |dE| <= 0.02 эВ (допуск пиров); запускать при смене
   базового образа CP2K. В CI есть job `production-image`: собирает Dockerfile
   (база CP2K закреплена digest) и запускает полный `check_project` с CP2K
   внутри.
6. Откат: остановить процессы, восстановить прошлый архив бэкапа (и
   `src/config.json`), переключить код на прошлый тег, запустить. Блоки другой
   версии протокола — другая сеть.

## 5. Форк / новый генезис

Генезис выводится из `src/config.json` (`system`, `charge`,
`atom_diameter`/химия) и консенсусного профиля (`eps_scf`, гамильтониан).
Смена профиля или системы меняет id генезиса: пиры на старой цепи — другая сеть.

1. Остановить мастера и воркер на всех узлах.
2. Заархивировать старый каталог цепи (не удалять):
   `mv results/<system> results/archive/<system>-<reason>-<date>`, туда же
   перенести старый outbox воркера `results/templates`.
3. Обновить `src/config.json` на всех узлах (поля системы должны совпадать!).
4. Запустить мастера: на пустой цепи он пишет блок 1 (генезис) и печатает
   `Genesis: seeded block 1 <id>...`; проверка целостности должна пройти.
5. Проверить: `/health` height 1, `/admin/chain?verify=true`, затем рабочие и
   шаблоны дают блок 2.

## 6. Инциденты

- **Ошибка целостности цепи на старте** (`FAIL chain is damaged`): остановить и
  восстановить каталог цепи из последнего бэкапа; не удалять `index.db` вслепую
  (он производный, но битый файл блока — нет).
- **Мастер отстаёт от пиров**: `/admin/peers`, `/admin/sync`; таймаут пира
  временно карантинится; чужой генезис игнорируется.
- **CP2K-проверка постоянно падает**: `logs/scf_stats.jsonl` (strategy,
  outcome, reason) и последний `.out` в `results/<system>/`; убитый CP2K
  (OOM/SIGKILL) — не вердикт по блоку.
- **Кошельки/ключи**: файлы кошельков зашифрованы (Argon2id + AEAD) и привязаны
  к адресу; неверный пароль отвергается. Ключи узла — в
  `results/node/<role>-<name>.json` (0600). Пересозданный узел: перепинить новый
  ключ в панели после подтверждения пары старый/новый.
- **Воркеры не получают шаблоны** («[Worker] no template: rejected: cp2k
  profile is not valid ...»): в `src/config.json` мастера в `cp2k_profile`
  числа записаны неканонически (`4` вместо `4.0`); профиль сравнивается по
  точному типу, потому что входит в хеш. Текущий мастер нормализует такие
  целые и проверяет профиль на старте (действительно неверный профиль
  останавливает запуск с `cp2k_profile is not valid: ...`); на старом мастере
  остановить его и исправить float-числа в `src/config.json`.
- **Admin API**: только loopback, либо `MASTER_ADMIN_TOKEN` в `X-Admin-Token`
  (открытый HTTP — только доверенная сеть или TLS).

## 7. Чеклист безопасности

- `src/config.json` и `src/worker.json` — доверенные локальные файлы; следить за
  владельцем/правами (панель сохраняет владельца файла при записи).
- Не выставлять `/admin/*` и мониторинг наружу; панель по умолчанию слушает
  `0.0.0.0` (`PANEL_BIND=127.0.0.1` или firewall).
- В бэкапе ключи узла и зашифрованные кошельки: `0600`, копировать с узла.
