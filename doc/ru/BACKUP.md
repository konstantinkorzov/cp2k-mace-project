# Резервное копирование и восстановление

> [README](../../README_RU.md) · [Runbook](RUNBOOK.md) · [Публикация](PUBLISHING.md)

Настоящий документ описывает данные, подлежащие резервному копированию,
процедуру создания снимка и порядок восстановления узла.

## 1. Резервируемые данные

Всё, что узел не может восстановить из git, лежит в `results/` (каталог в
`.gitignore`):

- `results/<system>/` — цепь: `blocks/` (zip-блоки), `blobs/` (файлы состояний
  WFN), `index.db` (производный индекс), `templates/`, `incoming/`,
  `rollback/`, `.verified.json`;
- `results/node/` — транспортные ключи узла (`<role>-<name>.json`, 0600);
- `results/wallets/`, `results/.wallet/` — зашифрованные кошельки и
  представление цепи кошелька;
- `results/*.json` — `main.status.json`, `master_trust.json`,
  `worker_trust.json`, `peers.json`, `peers_candidates.json`,
  `workers_history.json`, `panel_masters.json`;
- `results/templates/` — outbox и квота воркера;
- `results/webui.db` — база панели;
- `src/config.json` и `src/worker.json` — настройки системы, узла и воркера
  (id генезиса выводится из `config.json`, поэтому восстановление без него
  может дать другую идентичность цепи).

Логи (`logs/`) не бэкапятся — они пересоздаются.

## 2. Процедура создания снимка

```bash
scripts/backup.sh                 # -> backups/cp2k-mace-backup-<UTC>.tar.gz
scripts/backup.sh --out /mnt/usb  # другой каталог
scripts/backup.sh --results results   # явный корень results (внутри проекта)
```

Архив содержит `results/`, `src/config.json` и (если есть) `src/worker.json`;
временные файлы (`*.tmp`), `__pycache__` и `*.pyc` пропускаются. Рядом с
архивом скрипт пишет `<archive>.sha256`.

В архиве секреты (ключи узла, зашифрованные кошельки). Он создаётся с правами
`0600`; копировать с узла и не выкладывать в публичное место.

Хранение: минимум один архив перед каждым обновлением или форком, плюс
ежедневные архивы за последнюю неделю (цепь с блобами сегодня — единицы МБ на
узел, но при росте считать и блобы).

## 3. Восстановление

1. Остановить мастера, воркер и панель на узле.
2. Проверить контрольную сумму и состав архива:

   ```bash
   sha256sum -c backups/cp2k-mace-backup-<stamp>.tar.gz.sha256
   tar -tzf backups/cp2k-mace-backup-<stamp>.tar.gz | head
   ```

3. Распаковать над корнем проекта (пути в архиве относительные):

   ```bash
   tar -xzf backups/cp2k-mace-backup-<stamp>.tar.gz -C /workspace
   ```

   Если на узле есть более новый `results/`, сначала отложить его
   (`mv results results.before-restore`), не перезаписывать живую цепь на месте.

4. Проверить цепь:

   ```bash
   python3 - <<'PY'
   import sys
   sys.path.insert(0, "src")
   from config_loader import Config
   from i18n import tr
   from dftnet.master import config_load
   from dftnet import chain
   cfg = config_load.load(Config.load("src/config.json"), "results", tr=tr)
   blocks = chain.list_blocks(cfg["output_dir"])
   print("blocks:", len(blocks), "head:", blocks[-1]["seq"] if blocks else 0)
   print("forkid:", (chain.forkid(cfg["output_dir"]) or "")[:16])
   PY
   ```

   или запустить мастера и проверить `/admin/chain?verify=true`.
5. При необходимости восстановить владельца/права (цепь принадлежит
   пользователю узла; ключи `results/node/*.json` должны остаться `0600`),
   затем запустить мастера и воркер.
6. Проверить `/health`: `height` совпадает с бэкапом, для актуальной на момент
   бэкапа цепи нет алерта `chain_stalled`.

## 4. Примечания

- При форке/новом генезисе старый каталог цепи архивировать
  (`results/archive/<system>-<reason>-<date>`), а не удалять; то же для старого
  outbox `results/templates`.
- `index.db` производный: при устаревании пересобирается из `blocks/`. Битый
  индекс — не повод выбрасывать блоки.
- Пароли кошельков никогда не хранятся в бэкапе; без них зашифрованные файлы
  кошельков не открыть.
