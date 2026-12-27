# CP2K + MACE — распределённые DFT-расчёты

[English version](README.md)

Документация: **[Первый запуск (QUICKSTART)](doc/ru/QUICKSTART.md)** ·
**[Whitepaper — цепь и проверка](doc/ru/WHITEPAPER.md)** ·
[Измерения и производительность](doc/ru/MEASUREMENTS.md) ·
[Публикация (Docker, GitHub)](doc/ru/PUBLISHING.md) ·
[Модель угроз](doc/ru/THREAT_MODEL.md)

## Обзор

Молекулы и кластеры произвольного состава (Cu, Al₂O₃, NaCl, …) рассчитываются
CP2K в сети машин: **мастер** выдаёт задания, **воркеры** выполняют расчёты, а
мастер **независимо проверяет** каждый результат. Принятые расчёты записываются
в UTXO-блокчейн, а накопленный набор данных служит для обучения межатомного
потенциала **MACE**. Операторский интерфейс предоставляет веб-панель.

**Терминология:**

- **Мастер** — узел, который поддерживает цепь, выдаёт шаблоны, проверяет
  результаты с помощью CP2K, собирает блоки, выплачивает вознаграждение
  воркеру и обслуживает панель. Единственная роль с прослушиваемым портом.
- **Воркер** — вычислительный узел: получает шаблон у любого мастера, запускает
  CP2K и отправляет электронное состояние; вознаграждение направляется на адрес
  выплаты, зафиксированный в шаблоне. Собственного порта не имеет.
- **Кошелёк** — отдельная сущность, хранящая ключи (Ed25519 + ML-DSA-65) и
  адреса монет. Необходим для расходования монет; мастеру и воркеру требуется
  только адрес выплаты `dft1...`, без кошелька и пароля.
- **CP2K** — программа квантово-химических (DFT) расчётов, вычисляющая энергию и
  силы кластера.
- **MACE** — машинно-обучаемый межатомный потенциал, обученный на принятых
  расчётах; предсказывает те же величины существенно быстрее DFT.

---

## Оглавление

1. [Быстрый старт (параметры по умолчанию)](#быстрый-старт-параметры-по-умолчанию)
2. [Веб-панель](#веб-панель)
3. [Что происходит внутри](#что-происходит-внутри)
4. [Справочник параметров](#справочник-параметров)
   - [run.sh](#runsh) · [CLI мастера](#cli-мастера) · [CLI воркера](#cli-воркера)
   - [src/config.json](#srcconfigjson) · [src/worker.json](#srcworkerjson) · [src/wallet.json](#srcwalletjson)
   - [Переменные окружения](#переменные-окружения)
   - [master-cli.py / worker-cli.py](#master-clipy--worker-clipy)
   - [wallet.py / webwallet.py](#walletpy--webwalletpy)
   - [HTTP API мастера](#http-api-мастера) · [Порты](#порты)
5. [Правила протокола кратко](#правила-протокола-кратко)
6. [Структура проекта](#структура-проекта)
7. [Сценарии запуска](#сценарии-запуска)
8. [MACE pipeline](#mace-pipeline)
9. [Результаты, тесты, диагностика](#результаты-тесты-диагностика)
10. [Если что-то не работает](#если-что-то-не-работает)

---

## Быстрый старт (параметры по умолчанию)

> Пошаговый первый запуск с типичными ошибками первых 10 минут:
> **[doc/ru/QUICKSTART.md](doc/ru/QUICKSTART.md)**. Ниже — краткая версия.

**Требования:** Linux или Windows + WSL2, Docker, `git`, ~40 ГБ диска
(~15 ГБ образ CPU / ~24 ГБ GPU плюс данные расчётов).

- Windows: нужен WSL2 — <https://learn.microsoft.com/windows/wsl/install>.
  Docker Desktop не обязателен: `run.sh` внутри WSL2 сам ставит нативный Docker
  Engine для Linux, добавляет пользователя в группу `docker`, запускает демон
  и включает автозапуск через systemd (при необходимости добавляет
  `systemd=true` в `/etc/wsl.conf`; если systemd ещё не активен, достаточно
  один раз выполнить `wsl --shutdown` и заново открыть Ubuntu). На WSL1
  скрипт выводит предупреждение и команды перехода на WSL2
  (`wsl --set-version <дистрибутив> 2`); автоматически конвертировать
  запущенный WSL1 изнутри нельзя.
- Linux: `run.sh` автоматически устанавливает Docker, если его нет (нужны
  права root/`sudo` и доступ в интернет). В Debian, Ubuntu и производных
  используется официальный apt-репозиторий Docker (при недоступности — пакет
  дистрибутива `docker.io`); в Fedora и семействе RHEL — `dnf`; в Arch —
  `pacman`; в openSUSE — `zypper`. В минимальных образах без `git` установите
  его сначала (`apt install git`, `dnf install git`, `pacman -S git`). Ручная
  установка: <https://docs.docker.com/engine/install/>.

### Что именно вы запускаете

Сеть считает кластеры **одного вещества**. По умолчанию это медь — `Cu`:
каталог `results/Cu`, медные монеты и датасет Cu. Другой простой элемент
выбирается полем `Element` в карточке мастера **до старта мастера** (или после
его остановки); пока мастер работает, элемент не меняется.

Составную систему задают в `src/config.json`, объект `system`:

```json
"system": {
  "value": {
    "name": "Al2O3",
    "composition": {"Al": 2, "O": 3},
    "atom_diameter": 1.8
  }
}
```

Затем в списке `Element` выберите **`Config.json — custom composition`**. `name` —
имя цепи и каталог `results/Al2O3`; ключи и символы — ASCII. **Цепь начинается,
только если её ещё нет** в `results/<name>` — иначе мастер продолжает её. Смена
вещества означает переход на другую цепь со своими монетами.

Каждый принятый расчёт пишется в **цепь блоков**: новый блок ссылается на
предыдущий и несёт проверенный результат, поэтому историю нельзя тихо подменить.
В той же цепи — монеты и датасет MACE. Подробно: [whitepaper](doc/ru/WHITEPAPER.md);
для старта этого достаточно.

### Порядок запуска

1. Код и контейнер:

```bash
git clone https://github.com/konstantinkorzov/cp2k-mace-project.git
cd cp2k-mace-project
chmod +x run.sh

# одна команда: панель + мастер + локальный воркер; ролям нужны только адреса выплат
MASTER_REWARD_ADDRESS=dft1... WORKER_REWARD_ADDRESS=dft1... ./run.sh --cpu -d

# или только панель: кошельки/адреса создаются в браузере, роли стартуют там же
./run.sh --cpu -d
```

Остановить/перезапустить только панель: `./panel.sh stop`, `./panel.sh start`,
`./panel.sh restart` (см. QUICKSTART §5).

2. Откройте <https://127.0.0.1:8443> (сертификат самоподписанный: "Advanced →
   Proceed") и войдите. Пароль администратора создаётся при первом запуске в
   `results/webui_admin_password.txt` (режим 0600; в лог не печатается). Свой
   пароль можно задать при первом старте через `WEBUI_ADMIN_PASSWORD`.

3. **Адрес выплаты** (один раз): создайте кошелёк на вкладке **Wallet** →
   "Create" и скопируйте его адрес `dft1...`, либо используйте любой свой адрес.
   Роли кошелёк не открывают: при старте мастер и воркер спрашивают только этот
   адрес. Кошелёк нужен, чтобы потом тратить монеты; его имя и пароль (не короче
   12 символов) **восстановить нельзя**.

4. Вкладка **Master** → `Element` (по умолчанию Cu) → "Start the master" (порт и
   настройки — авто). Пока мастер работает, карточка блокирует Element, Port и
   Settings; **мастер одновременно один**. Первый старт занимает несколько минут:
   проверка цепи, энергия изолированного атома и пробный запуск CP2K; готовность —
   строка `The server is ready to accept registrations` в логе и высота цепи в
   карточке. Если в `peers` перечислены другие мастера, сразу после старта
   начинается **автоматическая синхронизация цепи**; пока она идёт, мастер не
   выдаёт шаблоны и отвечает на результат "busy" (работа в outbox воркера не
   теряется). На чистой машине без пиров синхронизировать нечего.

5. Вкладка **Worker** → "Start the worker": диалог спрашивает адрес выплаты
   воркера (можно тот же адрес мастера — тогда все монеты идут туда). Панель
   передаёт все известные адреса мастеров, и воркер сам их опрашивает; скрепка
   закрепляет предпочтительного мастера. Карточка показывает адрес выплаты,
   элемент и размер шаблона, который воркер считает сейчас, и живой лог.

6. Дальше всё идёт само: воркер берёт шаблон у мастера (вещество и число атомов
   задаёт цепь этого мастера — на свежей цепи Cu первый размер — кластер из двух
   атомов), считает draw шаблона до сходимости, проверяет состояние локально и
   загружает файл плотности (`-RESTART.wfn`) мастеру. Мастер проверяет его своим
   CP2K за 3 шага SCF (6 для SMEAR-профиля) и пишет блок; воркер на том же
   компьютере (запрос с loopback) считается своим: блок пишется из его полного
   DFT-результата без второго прогона CP2K. Монеты появляются на
   вкладке Wallet и становятся доступны после `confirmations` блоков из
   `src/wallet.json` (по умолчанию 5; coinbase-награда созревает за 30 блоков по
   консенсусу).

**Проверить здоровье окружения** (внутри контейнера):

```bash
docker exec -it cp2k-mace-cpu bash
python3 test/check_project.py      # ожидается FAIL=0
```

<details>
<summary>Запуск без веб-панели (чистый CLI)</summary>

```bash
docker exec -it cp2k-mace-cpu bash

# мастер (первый терминал): «The server is ready...» — можно подключать воркеров
python3 src/master/main.py --port 8000 --reward-address dft1...

# воркер (второй терминал)
python3 src/worker/template_worker.py \
    --name worker1 --reward-address dft1... --master http://127.0.0.1:8000
```

Воркер можно запустить и первым: он повторяет регистрацию, пока мастер не
поднимется, и ждёт с "busy", пока мастер синхронизирует цепь. Старый режим
кошелька (`--wallet NAME` + `MASTER_PASSWORD` / `WORKER_PASSWORD`) тоже
поддерживается; адрес последнего ключа становится адресом выплаты.
</details>

---

## Веб-панель

Одна страница, четыре вкладки; всё делается мышью, знание Linux не нужно.

| Вкладка | Что делает |
|---|---|
| **Master** | Старт/стоп; `Element` (по умолчанию Cu); `Port` — пусто значит авто (свободный порт от 8000); **мастер одновременно один** — пока он работает, Element, Port и Settings заблокированы (API тоже отказывает); **при старте спрашивает адрес выплаты (`dft1...`)** и передаёт его как `--reward-address`, без кошелька и пароля; очередь, высота цепи, пиры (добавить/удалить), полоса проверки блоков (доля цепи, проверенная CP2K на этом узле), карточка **Competing branches** (ветка-кандидат, живой прогресс `verifying`, `checked k / total`, копия отката), ключи узла (trust/rekey), "Settings" (`src/config.json`, пресеты железа: desktop / GPU / cluster), логи. |
| **Worker** | Старт/стоп; имя — метка процесса и идентичности узла; **при старте спрашивает адрес выплаты** (`--reward-address`); список мастеров со **скрепкой** (закреплённый мастер опрашивается первым, по умолчанию `127.0.0.1`); чекбокс "verbose CP2K log" (на этот запуск); живой лог SCF/CP2K; под логом воркера — строка оценки из последней SCF-проекции: ~сколько итераций осталось, обратный отсчёт времени до конца и сколько времени прошло от начала; кнопка **Reset task** сбрасывает незавершённую задачу (отменяет текущий CP2K и сохранитённую задачу), не останавливая воркер; карточка показывает адрес выплаты и **элемент/размер текущего шаблона** из `logs/workers/status/<pid>.json` (порта у воркера нет); пины ключей мастеров; "Settings" (`src/worker.json`: пресеты железа с автоопределением, CPU threads (OMP), MPI ranks, лаунчер и дамп состояния). |
| **MACE** | Запускает `mace_pipeline/run_mace.py` и показывает лог; кнопка **Stop MACE** останавливает пайплайн; **одновременно один MACE** — пока он работает, Start и поля формы заблокированы (API тоже отказывает); чекбокс финального DFT; "Open structures" отдаёт HTML-отчёт из настроенного каталога вывода. |
| **Wallet** | Отдельная сущность для хранения и траты монет; **мастер и воркер её не используют**. **Панель сама ничего не создаёт:** список по умолчанию пуст; кошелёк появляется через "Create" (имя + пароль не короче 12 символов). **Пароль может быть общим у нескольких кошельков.** "System (element)" выбирает отдельную цепь (у Cu и Fe свои монеты, UTXO и высота). Клик по tx — детали; отправка **всем известным мастерам**; "+ address"; **Import** из BIP39 recovery-фразы (12/15/18/21/24 слова); **Recovery phrase** показывает 24-словную резервную копию открытого кошелька (нужен пароль). **Кошельку не нужен мастер на своём хосте:** он спрашивает всех известных мастеров (`peers` из `src/config.json`, адресная книга панели и `/peers` + `/get_masters` у доступных мастеров), объединяет mempool (`results/.wallet/mempool.json`, тела по id через `/tx/by-id`) и держит цепь свежей в `results/.wallet/chain/<system>` (локальные блоки — hardlink, хвост — с доступного мастера). |

**Адресная книга панели.** Вкладка Worker перечисляет всех мастеров, которыми
может пользоваться воркер, а не только отвечающих сейчас: адрес, однажды
увиденный, хранится в `results/panel_masters.json` и показывается как
"remembered, not answering now" (с последней высотой), когда замолкает. Остановка
мастера не стирает чужие адреса, которые он сообщал; крестик в строке забывает
адрес. Предел: 64 адреса, забывание через месяц.

**Обновление из панели.** Панель сравнивает HEAD с git remote (`git fetch`,
кэш 10 минут) и показывает **New version** в заголовке, когда ветка отстаёт.
Диалог предупреждает, что роли будут остановлены, а панель перезапущена; после
подтверждения панель запускает `scripts/panel_update.sh` **отдельно** (detached)
и опрашивает `GET /api/update/status` (новые строки `logs/update.log`); при успехе
страница перезагружается, а при ошибке (например, `dirty tree` или неподписанный
тег) диалог показывает текст ошибки, страница не перезагружается и кнопка снова
активна. Скрипт забирает и проверяет **подписанный
тег** по read-only файлу доверия (явный `ALLOWED_SIGNERS_FILE`, затем
`~/.config/cp2k/allowed_signers`, иначе `allowed_signers` из репозитория —
монтируется в `/etc/cp2k/allowed_signers`) **до** остановки чего-либо; также он
отказывает для более старого тега или грязного дерева вне файлов настроек.
`UPDATE_REQUIRE_SIGNED=1` по умолчанию. Локальные правки `src/config.json` и
`src/worker.json` сохраняются, подписанный релиз переключается, а
`scripts/merge_local_settings.py` накатывает локальные значения поверх нового
файла релиза (новые ключи и help релиза сохраняются; каноническое
форматирование). Git запускается как владелец репозитория (`setpriv`), чтобы
новые файлы не стали root-owned. Лог: `logs/update.log`. Первое обновление на
хосте без этой кнопки — вручную (`git pull && ./panel.sh restart`); дальше кнопка
появляется сама. `WEBUI_ALLOW_UPDATE=0` отключает её. На самом узле `make update` обновляет
этот узел/контейнер локально (по умолчанию `SERVERS=local`, SSH-ключ не
нужен); с машины оператора передайте явный `SERVERS="root@... ..."`
(`UPDATE_TAG=v32.0.0`, `SSH_KEY=...`).

Процессы, запущенные из панели, запоминаются в `results/panel_processes.json`
(без паролей). Если панель перезапущена, пока мастер или воркер работают, они
восстанавливаются после следующего входа с бейджем `restored` и остаются
управляемыми; Settings заблокированы, пока работает хотя бы один из них.
**Stop убивает всё дерево процессов**: роль — лидер группы процессов, поэтому
Stop убивает и её CP2K. Контейнер должен создаваться с `--init` (как делает
`run.sh`), чтобы PID 1 убирал сирот.

Панель слушает **HTTPS :8443** и **HTTP :8080** (`WEBUI_PORT`; HTTP по умолчанию
только на `127.0.0.1`, `WEBUI_HTTP_BIND` меняет это осознанно; HTTPS слушает
`WEBUI_HTTPS_BIND`, по умолчанию `0.0.0.0` внутри контейнера и публикуется на
хосте по `PANEL_BIND`). `run.sh` публикует панель на `PANEL_BIND=0.0.0.0` по
умолчанию и предупреждает; для local-only задайте `PANEL_BIND=127.0.0.1` (SSH
туннель). Сертификат создаётся при первом старте (`src/webserver/*.pem`, не в
git) для `localhost`, `127.0.0.1` и `WEBUI_TLS_SAN`. Язык по умолчанию
английский; **EN | RU** в заголовке сохраняет выбор в cookie `lang`.

**Вход обязателен.** Пароль администратора хранится как scrypt-хеш в
`results/webui.db` (никогда в открытом виде). При первом старте он генерируется
в `results/webui_admin_password.txt` (режим 600) — намеренно не в лог; свой
пароль можно задать через `WEBUI_ADMIN_PASSWORD` до первого старта. Сменить —
на `/password` (ссылка в заголовке); после смены все сессии инвалидируются.
Сессия — HttpOnly + SameSite=Strict cookie на 12 часов; перебор ограничен 5
попытками в минуту на IP. Без входа API отвечает `401`, страницы ведут на
`/login`. Пароли кошельков — не короче 12 символов; файлы кошельков шифруются
Argon2id + ChaCha20-Poly1305.

---

## Что происходит внутри

```mermaid
flowchart LR
    W1["Worker 1"] -->|"-RESTART.wfn"| M["Master"]
    W2["Worker 2"] -->|"-RESTART.wfn"| M
    M -->|"own SCF from the foreign density"| B[("Chain block")]
    B -->|"blob: wfn"| S[("blobs/")]
    M <-->|"height, blocks, peers"| P["Another master"]
    W["Wallet"] <-->|"mempool, balances"| M
    B --> D["MACE dataset"]
```

Коротко: **мастер** выдаёт неподписанный шаблон, хеш которого определяет
структуру, base, адрес выплаты и численный профиль CP2K; воркер проверяет хеш
шаблона, адрес выплаты и свои локальные лимиты, считает draw до сходимости и
присылает файл плотности (`-RESTART.wfn`) вместо чисел. Мастер проверяет хеш
шаблона, окно base и draw (без DFT), затем запускает свой CP2K от этой плотности
с **точным профилем из шаблона** и требует сходимости SCF за **3 шага (OT)** или
**6 шагов (SMEAR)**. Только тогда состояние стационарно, и E/силы/gap/mag/диполь/
заряды берутся из прогона мастера. Перед загрузкой воркер повторяет локальную
проверку с тем же лимитом шагов: если состояние не стационарно, он продолжает
SCF с того же состояния (`eps_scf/10`, `max_scf` удвоен, одна повторная
попытка), и только потом сдаёт; состояние, не прошедшее проверку, сообщается как
SCF-ошибка, а не отклоняется после загрузки. Прогон, упёршийся в `max_scf`,
продолжается с того же состояния с удвоенным `max_scf`; плоский хвост SCF не
считается расходимостью (только растущий невязка). Локальная SCF-лестница
(baseline OT DIIS → OT DIIS FULL_ALL → SMEAR-подготовка → OT CG → consensus
polish, у каждой ступени своя доля дедлайна шаблона) никогда не меняет физику
блока: финальное состояние всегда проверяется точным профилем шаблона.

**Свой воркер на том же компьютере.** Воркер, обращающийся к мастеру по
loopback (127.0.0.1 / ::1 — тот же компьютер или контейнер), считается своим:
его запросы имеют приоритет (он не ждёт проверочный слот, не получает busy и его
результаты собираются в блоки первыми), а результат принимается сразу, БЕЗ
второго прогона CP2K — блок строится из полного DFT-результата воркера (энергия,
силы, gap, магнитный момент, физические наблюдаемые и загруженное состояние).
Блок по-прежнему проходит `verify_block` перед публикацией. Воркерам на других
машинах мастер не доверяет: их результат он перепроверяет своим CP2K. Старый
воркер без полного DFT-результата тоже идёт в обычную проверку CP2K.

Результаты с предупреждением CP2K WAVELET (`Density non-zero on the edges of the
unit cell`) отвергаются, хотя CP2K выходит с кодом 0 — при слишком маленькой
ячейке числа бессмысленны.

Подробно: [whitepaper](doc/ru/WHITEPAPER.md), [правила консенсуса](doc/ru/CONSENSUS.md).

---

## Справочник параметров

Всё, что настраивается: аргументы запуска, `config.json`, переменные окружения,
CLI и API. Если нужно поменять только элемент и политику размеров, достаточно
`config.json` или панели.

### run.sh

| Флаг | Значение |
|---|---|
| `--cpu` / `--gpu` | какой образ запускать (по умолчанию CPU) |
| `-d`, `--detach` | в фоне (иначе интерактивный shell) |
| `-w`, `--worker` | worker-узел: нужен `WORKER_REWARD_ADDRESS`; панель тоже стартует |
| `-n`, `--name NAME` | имя контейнера: `cp2k-mace-<cpu\|gpu>-NAME` (по умолчанию `cp2k-mace-cpu`) |
| `--port PORT1` | host-порт веб-панели (по умолчанию 8443) |
| `--port2 PORT2` | host-порт API мастера (по умолчанию 8000) |
| `--master-host HOST` | адрес мастера для воркера (по умолчанию `host.docker.internal`) |
| `--no-pull` | не тянуть образ перед запуском |
| `--prune` | удалить dangling-образы после старта |

С `-d` контейнер запускает панель и все роли, у которых есть **адрес выплаты**:
`MASTER_REWARD_ADDRESS` и `WORKER_REWARD_ADDRESS` (без кошелька и пароля). Старый
режим кошельков через `MASTER_WALLET`/`MASTER_PASSWORD` и
`WORKER_WALLET`/`WORKER_PASSWORD` тоже поддерживается; адрес последнего ключа
становится адресом выплаты. `WORKER_MASTERS` по умолчанию
`http://127.0.0.1:8000` внутри контейнера (или `http://$MASTER_HOST:$PORT2` из
`run.sh`); на отдельном worker-сервере передайте `--master-host HOST` или
`WORKER_MASTERS`. Учётные данные передаются через временный env-файл 0600, а не
`-e`; роли, запущенные так, подхватываются панелью с бейджем "started outside the
panel" и останавливаются там (Stop сигналит роли и её CP2K). Их пароли остаются
в окружении контейнера (`docker inspect`).

Хостовые переменные (`run.sh`): `PANEL_BIND` (по умолчанию `0.0.0.0`),
`MASTER_API_BIND` (`0.0.0.0`), `MASTER_BIND` (внутри контейнера, `0.0.0.0`;
`127.0.0.1` = только loopback), `SHM_SIZE` (`512m`), `WEBUI_ALLOW_UPDATE`,
`ALLOWED_SIGNERS_FILE`, `UPDATE_REQUIRE_SIGNED`, `RESTART_POLICY` (по умолчанию
`unless-stopped`; `no` — отключить).

### CLI мастера

```bash
python3 src/master/main.py --port 8000 --reward-address dft1... \
    --peer http://127.0.0.1:8001 --results-dir /workspace/results2
```

| Флаг / env | По умолчанию | Значение |
|---|---|---|
| `--port` | `port` из `config.json`, иначе 8000 | порт HTTP API |
| `--reward-address` / `MASTER_REWARD_ADDRESS` | — | **основной режим**: адрес `dft1...`, куда идёт доля мастера; без кошелька и пароля |
| `--wallet` / `MASTER_WALLET` | — | старый режим кошелька: имя; адрес последнего ключа становится адресом выплаты |
| `MASTER_PASSWORD` | запрос в консоли | пароль кошелька — только в старом режиме |
| `--peer URL` (повторяемый) / `MASTER_PEERS` | пусто | другие мастера для синхронизации |
| `--results-dir` / `MASTER_RESULTS_DIR` | `results` | цепь, кошельки, логи |
| `--wallet-dir` | `<results>/wallets` | файлы кошельков; второй CLI-мастер может указать хранилище первого |
| `MASTER_ADMIN_TOKEN` | пусто | токен для **удалённого** admin API; пусто = только localhost |
| `MASTER_BIND` | `0.0.0.0` | адрес привязки; `127.0.0.1` = только loopback (шифрование не нужно) |

Удалённое администрирование: `/admin/*` с заголовком `X-Admin-Token`; порт
мастера — обычный HTTP, поэтому для удалённого доступа используйте SSH-туннель
(`ssh -L 8000:127.0.0.1:8000 host`) или VPN — иначе токен идёт открытым текстом.
`master-cli.py --allow-plaintext` нужен для нелокального HTTP URL.

### CLI воркера

```bash
python3 src/worker/template_worker.py --name worker1 --reward-address dft1... \
    --master http://127.0.0.1:8000 --master http://127.0.0.1:8001
```

| Флаг / env | По умолчанию | Значение |
|---|---|---|
| `--name` | генерируется | метка процесса и идентичность узла (`node/worker-<name>.json`); панель назначает стабильное имя |
| `--reward-address` / `WORKER_REWARD_ADDRESS` | — | **основной режим**: адрес `dft1...`, куда идёт награда; без кошелька |
| `--wallet` / `WORKER_WALLET` | — | старый режим кошелька: адрес последнего ключа — выплата; регистрация доказывает владение |
| `WORKER_PASSWORD` | запрос в консоли | пароль кошелька — только в старом режиме |
| `--master URL` (повторяемый) | `http://127.0.0.1:8000` | мастера; первый — основной; также `WORKER_MASTERS` (через запятую) |
| `--retry-delay` | `10` | пауза между попытками регистрации, с |
| `WORKER_RESULTS_DIR` | `results_dir` из `worker.json` | корень результатов (кошелёк/outbox/статус) |

Настройки исполнения — из `src/worker.json` (env важнее: `CP2K_CMD`,
`WORKER_MPI_RANKS`, `WORKER_OMP_THREADS`, `WORKER_PRINT_LEVEL`,
`WORKER_CP2K_TIMEOUT`, `WORKER_TEMPLATE_DEADLINE`). Воркер
**не слушает порт**; он клиент. Регистрируется с одноразовым nonce-доказательством
(ключ узла, или ключ кошелька в старом режиме), получает сессию, шлёт
`GET /heartbeat` каждые 30 с и просит шаблоны у любого мастера из списка.
Готовый результат кладётся в постоянный локальный outbox; если мастер занят,
недоступен или временно отказал по причине цепи, воркер предлагает тот же
результат следующему мастеру без пересчёта CP2K (каждому мастеру — свой тикет и
сессия загрузки состояния). Воркер перечитывает `worker_trust.json` без
перезапуска. Доступные мастера узнаются через gossip; `worker-cli.py trust
list/rekey` управляет пинами; вкладка Worker показывает пины и позволяет
подтвердить новый ключ пересозданного мастера.

### src/config.json

Файл мастера, формат `{"key": {"value": ..., "help": "..."}}`; панель
показывает те же ключи с их `help`. Напечатать все help сразу:

```bash
python3 -c "import sys; sys.path.insert(0,'src'); import config_loader; \
  config_loader.Config.load('src/config.json').print_help()"
```

| Ключ | Значение |
|---|---|
| `enable_templates` | принимать и выдавать шаблоны v30.1; `true` — единственный путь приёма (оставлен для совместимости) |
| `auto_snapshot` | при старте строить UTXO-индекс из `/utxo/snapshot` пира вместо replay, только на блоке, CP2K-проверенном на этом узле; несовпадение → откат на replay; нужно 1000+ блоков |
| `dim_policy` | `auto` (чередовать 3D/2D по высоте, откат в 3D, если 2D не влезает в ячейку) / `3d` / `2d`. Настройка узла, не консенсус: `dim` в хеше шаблона |
| `template_geometry_version` | генератор для **новых** шаблонов: `8` (по умолчанию; компактный bounded sampler, ячейки ~12–15 Å) / `7` (scatter-сэмплер v30.1) / `9` (fragment-mode v9, opt-in: все узлы должны принимать 9). Пиры проверяют блоки с `geom_version` 7, 8 и 9 |
| `cp2k_profile` | численный профиль CP2K в шаблонах v32 и заголовке блока; должен пройти `consensus.profile_valid` (PBE-D3(BJ), cutoff 600..800, rel_cutoff 50..100, eps_default ≤ 1e-10, eps_scf ≤ 1e-5, box_padding 5..12, min_cell_size 12..24, белый список OT-ключей или валидированный SMEAR-решатель: `smear_temperature` ≤ 300 K; энергия SMEAR включает −T·S). По умолчанию — `CP2K_PROFILE` консенсуса |
| `system` | `{name, composition, atom_diameter}` — имя системы (`results/<name>` и `system` в заголовке), формульная единица, масштаб draw (`min_dist = diameter`, `max_dist = 2*diameter`; `atom_diameter` в заголовке — каноническое значение из нарисованной геометрии) |
| `language` | `en` или `ru` (также `CP2K_LANG`; панель хранит cookie) |
| `charge` | полный заряд системы, часть заголовка блока |
| `multiplicity` | legacy-поле, игнорируется для шаблонных блоков: консенсус выводит мультиплетность `2S+1` из состава, химии, заряда и `n` (`protocol/spin.py`) |
| `port` | HTTP-порт мастера, если `--port` не задан; панель использует как порт по умолчанию |
| `peers` | URL других мастеров, например `["http://127.0.0.1:8001"]`; по умолчанию: `http://94.249.197.247:8000`, `http://5.175.217.57:8000` (bootstrap-пиры действующей сети); также `--peer` и `MASTER_PEERS` |
| `verbose_cp2k` | печатать ключевые строки CP2K **мастера** в реальном времени (у воркера свой `verbose_cp2k`) |
| `cp2k_timeout_sec` | таймаут одного проверочного прогона мастера, с (не консенсус) |
| `task_timeout_sec` | жёсткий предел удержания задачи/шаблона воркером, с; должен превышать `cp2k_timeout_sec`; обычно задача возвращается через 3 минуты без heartbeat |
| `cluster` | политика узла, не консенсус: `preset` (`auto`/`desktop`/`gpu`/`cluster`, информативно — мастер читает только итоговые числа), `limits`, `execution`, `help` |
| `cluster.limits.*` | см. таблицу ниже |
| `cluster.execution.*` | `mpi_ranks` (>1 — через mpirun/srun), `omp_threads` (0 = авто cores/ranks), `print_level` (`LOW`/`DEBUG`) — локальное исполнение, никогда не в блоке |

`cluster.limits` (тексты совпадают с панелью/config):

| Ключ | По умолчанию | Значение |
|---|---|---|
| `max_registered_workers` | 200 | записей воркеров в памяти; для кластера поднять (1000+) |
| `max_workers_per_address` | 8 | сколько воркеров одного кошелька/адреса может работать на мастере (0 — без лимита на адрес; общий лимит узла остаётся) |
| `reg_limit_per_ip` | 60 | запросы регистрации (challenge + register) в минуту с IP; за NAT поднять |
| `verify_max_concurrent` | 0 | одновременные проверки CP2K; 0 = авто `min(cores/8, RAM_GB/7)` (один прогон при n=2 ≈ 6.5 ГБ) |
| `verify_quota_per_hour` | 40 | обычные принятия на воркера в час (свои задачи) |
| `ready_quota_per_hour` | 12 | ready-принятия на воркера в час (кадры, посчитанные для другого мастера) |
| `ready_quota_total_per_hour` | 60 | часовой бюджет принятий всего узла (оба пути) |
| `ready_quota_per_ip_per_hour` | 24 | часовое принятие на IP (0 = без лимита; доверенная сеть или один NAT) |
| `new_key_ready_per_hour` | 2 | ready-принятия/час для ключа без принятой истории (Sybil-бюджет) |
| `new_key_verify_per_hour` | 2 | обычные принятия/час для ключа без истории |
| `new_key_total_per_hour` | 15 | общий часовой бюджет новых ключей на узле |
| `new_key_ip_per_hour` | 4 | принятия новых ключей с одного IP в час |
| `tx_submit_per_min` | 60 | транзакций в минуту с одного IP |
| `sig_per_min` | 20000 | проверок подписей в минуту с одного IP (0 — отключить) |
| `chain_read_per_min` | 120 | запросов `/chain/block` и `/chain/blob` в минуту с IP |
| `peers_per_min` | 30 | запросов `/peers` в минуту с IP |

История принятий воркеров хранится в `results/workers_history.json`; если файл
отсутствует, она восстанавливается из заголовков цепи (`worker_address`),
поэтому перезапуск узла или старый шаблонный блок не превращает проверенного
воркера в «новый ключ».

> **Чего `config.json` содержать не должен.** Расписание размеров и цикл
> измерений — **константы протокола** в `src/dftnet/protocol/consensus.py`
> (`ATOM_SCHEDULE`, `DIM_CYCLE`). Разные значения у двух мастеров дадут разные
> размеры блоков на одной высоте — форк. Менять правило — только новая версия
> протокола и новый genesis. `dim_policy` выбирает лишь подпространство для
> шаблона; оба измерения допустимы в одной цепи.

Пресеты железа в панели (Master → Settings) заполняют `cluster.limits` и
`cluster.execution` значениями для desktop, GPU-машины или кластера; мастер не
смотрит на `preset`, а читает только числа. Авто-значение
`verify_max_concurrent` = `min(cores/8, RAM_GB/7)`. Поля `execution.mpi_ranks`,
`execution.omp_threads` (CPU threads) и `execution.print_level` видны и правятся
вручную. Автоопределение (`/api/hardware`) показывает доступные ядра (с учётом
affinity), RAM, GPU и планировщик (SLURM/PBS/LSF/Kubernetes).

### src/worker.json

Файл воркера: мастер его не читает, а воркер не читает `config.json`. Простой
JSON (значение или `{"value": ..., "help": ...}`). Редактируется на вкладке
Worker → Settings; там же блок «Оборудование» с автоопределением и пресетами
(desktop / GPU / cluster), которые заполняют лаунчер, `mpi_ranks`,
`omp_threads` и `restart_each_scf`. Воркер читает изменения при следующем запуске.

| Ключ | По умолчанию | Значение |
|---|---|---|
| `cp2k.command` | `cp2k` | исполняемый файл CP2K на этом узле (`CP2K_CMD` важнее) |
| `cp2k.launcher` | `auto` | как запускается CP2K: `auto` — напрямую (при `mpi_ranks` > 1 — `mpirun -np N`), `srun` — `srun -n N --cpus-per-task T`, `mpirun`/`mpiexec` — MPI, `aprun`/`jsrun` — PBS/LSF; команда, уже начинающаяся с лаунчера, не оборачивается повторно (`WORKER_LAUNCHER` важнее) |
| `cp2k.mpi_ranks` | 1 | MPI-ранги (>1 — через mpirun/srun) |
| `cp2k.omp_threads` | 0 | CPU threads (OMP) на ранг (0 = авто: доступные ядра / ранги) |
| `cp2k.print_level` | `LOW` | подробность лога CP2K (`LOW`/`DEBUG`) |
| `cp2k.restart_each_scf` | 10 | как часто CP2K пишет `-RESTART.wfn`, чтобы остановленный воркер продолжил с сохранённого состояния; 0 — значение CP2K по умолчанию (20); `WORKER_RESTART_EACH_SCF` важнее |
| `cp2k.preset` | `auto` | имя пресета железа из панели (`auto`/`desktop`/`gpu`/`cluster`, информативно — воркер читает только числа) |
| `cp2k.cp2k_timeout_sec` | 86400 | таймаут одного production-прогона CP2K, с; поднять для медленно сходящихся систем |
| `cp2k.template_deadline_sec` | 5400 | сколько может идти один шаблон (SCF-лестница + локальная проверка), с; после 5 шагов SCF воркер экстраполирует скорость и отменяет прогон раньше только если прогноз больше этого полного дедлайна (ранг, вышедший за фазовую долю, но укладывающийся в дедлайн, продолжается); локальная политика |
| `cp2k.data_dir` | `""` | каталог с `BASIS_MOLOPT`, `GTH_POTENTIALS`, `dftd3.dat` (пусто = авто: `CP2K_DATA_DIR`, `/opt/cp2k/data`) |
| `verbose_cp2k` | `true` | печатать шаги SCF по умолчанию (чекбокс Start переопределяет на один запуск) |
| `results_dir` | `results` | куда воркер пишет кадры, логи и состояния относительно корня проекта |

`max_scf` в профиле шаблона — устаревшие консенсусные данные для формата
блока; это не ограничитель воркера: production-прогон ограничен дедлайном
шаблона (проекцией), stall/divergence-защитой и больше ничем (CP2K получает
служебный неограничивающий MAX_SCF). После WFN-рестарта проекция не
применяется первые 15 шагов SCF, а stall-guard использует eps_scf текущей
попытки (1e-6 в retry, а не 1e-5 из профиля). У воркера есть локальные
лимиты профиля (`WORKER_ALLOWED_MINIMIZERS`, `WORKER_MAX_CUTOFF`,
`WORKER_MAX_BOX_PADDING`, `WORKER_MAX_MIN_CELL`): профиль шаблона вне их
отвергается локально до CP2K; профиль шаблона воркер никогда не меняет.
`WORKER_SCF_LADDER=0` отключает
ступени лестницы; `WORKER_ADAPTIVE_LADDER=0` отключает адаптивный первый ранг
(по умолчанию включён: воркер читает `results/scf_stats.jsonl` и для класса
начинает с `ot_diis_full` вместо `baseline`, если его собственная чистая
история явно показывает, что baseline там не сходится; системные сбои и строки
до исправления отмены по полному дедлайну не учитываются);
`WORKER_SCF_STATS_FILE` меняет путь JSONL-статистики (по умолчанию
`results/scf_stats.jsonl`).

### src/wallet.json

Файл кошелька: мастер и воркер его не читают. Простой JSON (значение или
`{"value": ..., "help": ...}`).

| Ключ | По умолчанию | Значение |
|---|---|---|
| `results_dir` | `results` | где лежат `wallets/`, `keys.db` и цепь, относительно корня проекта |
| `element` | `null` | система по умолчанию (`null` = `system.name` из `config.json`) |
| `confirmations` | 5 | сколько блоков ждёт полученный **перевод** до траты (coinbase-награды созревают за 30 блоков по консенсусу) |
| `masters` | `[]` | мастера по умолчанию, если не переданы (`--master`) |

`--element`, `--confirmations`, `--master` и `--db` переопределяют файл;
`--set-confirmations N` пишет `confirmations` в `src/wallet.json` (панель
редактирует его на вкладке Wallet).

### Переменные окружения

| Переменная | Где | Значение |
|---|---|---|
| `MASTER_REWARD_ADDRESS` | master, run.sh, panel | адрес доли мастера; без кошелька |
| `WORKER_REWARD_ADDRESS` | worker, run.sh, panel | адрес награды воркера; без кошелька |
| `MASTER_WALLET`, `MASTER_PASSWORD` | master (legacy), run.sh | старый режим кошелька |
| `WORKER_WALLET`, `WORKER_PASSWORD` | worker (legacy), run.sh | старый режим кошелька |
| `WORKER_NAME` | worker, run.sh | метка процесса/узла (по умолчанию `worker1`) |
| `WORKER_RESULTS_DIR` | worker, run.sh | корень результатов |
| `WORKER_MASTERS` | worker, run.sh | список мастеров через запятую |
| `MASTER_HOST`, `MASTER_PORT` | run.sh / container | основной адрес мастера для воркера |
| `WORKER_CP2K_TIMEOUT`, `WORKER_TEMPLATE_DEADLINE` | worker | локальные ограничители (с); не консенсус |
| `WORKER_LAUNCHER`, `WORKER_MPI_RANKS`, `WORKER_OMP_THREADS`, `WORKER_PRINT_LEVEL`, `WORKER_RESTART_EACH_SCF` | worker | локальное исполнение CP2K (важнее `worker.json`) |
| `WORKER_MASTER_QUARANTINE_FAILS`, `WORKER_MASTER_QUARANTINE_SEC` | worker | после стольких неудачных пингов мастер уходит в карантин на столько секунд (по умолчанию 3 и 300): воркер перестаёт спрашивать его, регистрироваться и грузить state |
| `CP2K_CMD`, `CP2K_DATA_DIR` | worker | исполняемый файл и данные CP2K |
| `MASTER_PEERS` | master | пиры через запятую |
| `MASTER_RESULTS_DIR` | master | каталог результатов |
| `MASTER_BIND` | master | адрес привязки в контейнере (`0.0.0.0`) |
| `MASTER_ADMIN_TOKEN` | master, master-cli | токен удалённого admin API |
| `MASTER_VERIFY_CONCURRENCY` | master | переопределяет `cluster.limits.verify_max_concurrent` |
| `MASTER_MAX_WORKERS`, `MASTER_MAX_WORKERS_PER_ADDRESS`, `MASTER_REG_LIMIT_PER_IP` | master | лимиты на воркеров/регистрацию |
| `MASTER_VERIFY_QUOTA_PER_HOUR`, `MASTER_READY_QUOTA_PER_HOUR`, `MASTER_READY_QUOTA_TOTAL_PER_HOUR`, `MASTER_READY_QUOTA_PER_IP` | master | квоты принятия |
| `MASTER_NEW_KEY_READY_PER_HOUR`, `MASTER_NEW_KEY_VERIFY_PER_HOUR`, `MASTER_NEW_KEY_TOTAL_PER_HOUR`, `MASTER_NEW_KEY_IP_PER_HOUR` | master | квоты новых ключей |
| `MASTER_TX_PER_MIN`, `MASTER_SIG_PER_MIN`, `MASTER_CHAIN_PER_MIN`, `MASTER_PEERS_PER_MIN` | master | лимиты частоты запросов |
| `MASTER_STATE_QUOTA_BYTES_HOUR`, `MASTER_STATE_QUOTA_PER_IP_HOUR`, `MASTER_STATE_QUOTA_TOTAL_HOUR`, `MASTER_INCOMING_MAX_BYTES` | master | квоты и размер загрузок состояния |
| `MASTER_MPI_RANKS`, `MASTER_OMP_THREADS`, `MASTER_PRINT_LEVEL` | master | локальное исполнение проверочных прогонов |
| `MASTER_PEER_VERIFY_PER_HOUR`, `MASTER_PEER_VERIFY_PER_PEER` | master | бюджеты пересчёта блоков пиров (по умолчанию `max(6000, REORG_MAX_BLOCKS)`, `600`) |
| `MASTER_REORG_DEADLINE_SEC`, `MASTER_REORG_DEEP_DEADLINE_SEC` | master | дедлайны применения/глубокой проверки реорга |
| `MASTER_PUSH_RETRY_SEC` | master | период повтора неудачного push |
| `MASTER_TX_GOSSIP`, `MASTER_TX_GOSSIP_FANOUT`, `MASTER_TX_PULL`, `MASTER_TX_PULL_INTERVAL`, `MASTER_TX_PULL_REFUSED_TTL` | master | синхронизация mempool (`0` отключает push/pull) |
| `MASTER_VERIFY_FULL=1` | master | принудительная полная проверка цепи при старте |
| `CP2K_ALLOW_BUILD` / `MASTER_ALLOW_BUILD` / `WORKER_ALLOW_BUILD` | все | разрешить digest сборки CP2K (или `*`); только отчёты/предупреждения |
| `CP2K_LANG` | master, worker, panel | язык сообщений `en`/`ru` (важнее `config.json`) |
| `MASTER_URL` | master-cli | адрес мастера (по умолчанию `http://127.0.0.1:8000`) |
| `WEBUI_PORT`, `WEBUI_HTTP_BIND`, `WEBUI_HTTPS_BIND` | panel | HTTP-порт (8080), адреса привязки |
| `WEBUI_ADMIN_PASSWORD` | panel, run.sh | пароль администратора при создании БД панели (первый старт) |
| `WEBUI_ALLOW_UPDATE`, `ALLOWED_SIGNERS_FILE`, `UPDATE_REQUIRE_SIGNED` | run.sh | управление обновлением по подписанному тегу |
| `PANEL_BIND`, `MASTER_API_BIND`, `RESTART_POLICY`, `SHM_SIZE` | run.sh | публикация на хосте и политика контейнера |

### master-cli.py / worker-cli.py

```bash
python3 src/master/master-cli.py status          # состояние, очередь, воркеры
python3 src/master/master-cli.py queue           # сырой /queue-status
python3 src/master/master-cli.py workers
python3 src/master/master-cli.py config list
python3 src/master/master-cli.py config set verbose_cp2k false
python3 src/master/master-cli.py pause | resume
python3 src/master/master-cli.py keys list | keys new
python3 src/master/master-cli.py balances
python3 src/master/master-cli.py chain --verify
python3 src/master/master-cli.py peers list | add URL | remove URL | rekey URL --confirm
python3 src/master/master-cli.py passwd
python3 src/master/master-cli.py sync
```

Опции `master-cli.py`: `--url` (`http://127.0.0.1:8000`), `--token`,
`--timeout`, `--allow-plaintext` (для нелокального HTTP). На лету меняется
`verbose_cp2k`. `atom_diameter`, химия, заряд и система — свойства цепи, менять
их можно только до первого блока (другая система/химия/заряд — другая цепь).
`confirmations` живёт в `src/wallet.json` (**настройка кошелька**, не
консенсус).

```bash
python3 src/worker/worker-cli.py --results-dir results trust list
python3 src/worker/worker-cli.py --results-dir results trust rekey \
    --url http://host:8000 --confirm
```

### wallet.py / webwallet.py

```bash
# список кошельков (только имена)
python3 src/wallet/wallet.py --list

# создать кошелёк: имя + пароль (12+ символов, спрашивается дважды)
python3 src/wallet/wallet.py --create master --password-stdin

# открыть кошелёк: адреса, балансы, транзакции с подтверждениями
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master

# сводка / числа / неистраченные / tx / адрес / новый адрес
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --info
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --balance
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --unspent
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --tx <txid>
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --address <address>
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --new-address

# копия стора (пароль не нужен), переименование, смена пароля
python3 src/wallet/wallet.py --backup ~/wallets-backup
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --rename main
python3 src/wallet/wallet.py --wallet master --change-password

# подписать / проверить текст ключом адреса (--address или последний)
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --sign-message "hello"
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --verify-message "hello" --signature <hex>

# другая цепь (система): results/<element>
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --element Fe

# confirmations для переводов -> src/wallet.json
python3 src/wallet/wallet.py --set-confirmations 5

# перевод в DFT одному или нескольким мастерам
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master \
  --send-to <address> --amount 5 --master http://127.0.0.1:8000

# политики: 2-из-3 мультисиг, вестинг (timelock), полный JSON политики, HTLC-claim
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master \
  --multisig 2:KEY1,KEY2,KEY3 --amount 10 --master http://127.0.0.1:8000
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master \
  --send-to <address> --lock-until 100000 --amount 5 --master http://127.0.0.1:8000
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master \
  --policy-json '{"type":"or","branches":[{"type":"hashlock","hash":"<SHA256(preimage)>","inner":{"type":"p2pkh","address":"<buyer>"}},{"type":"timelock","not_before":100000,"inner":{"type":"p2pkh","address":"<seller>"}}]}' \
  --amount 10 --master http://127.0.0.1:8000
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet buyer --amount 10 \
  --preimage <32 bytes hex> --spend <TXID>:<VOUT> --master http://127.0.0.1:8000

# JSON-адаптер, используемый панелью
python3 src/wallet/webwallet.py list
WEBUI_WALLET_PASSWORD='your-password' python3 src/wallet/webwallet.py info --name master --master http://127.0.0.1:8000
python3 src/wallet/webwallet.py tx --txid <txid> --master http://127.0.0.1:8000
```

Команды `webwallet.py`: `list`, `create`, `import` (BIP39-фраза), `recovery`,
`info`, `send`, `passwd`, `tx`, `newkey`, `chains`; `--results-root`
переопределяет каталог результатов; `--password`/`--phrase` в argv видны в `ps`,
поэтому панель использует варианты `--password-env`/`--phrase-env`.

### HTTP API мастера

| Метод и путь | Назначение |
|---|---|
| `POST /register-challenge` (GET/POST) | одноразовый nonce для доказательства ключа воркера |
| `POST /register-worker` | регистрация: подпись nonce → `worker_id`, `session` (`GET` — `410`) |
| `POST /get-template` | запросить шаблон у любого мастера (нужна сессия) |
| `POST /submit-state` | потоковая загрузка `-RESTART.wfn` по одноразовому тикету или с loopback; ответ — `sha256` |
| `POST /submit-template-result` | сдать шаблон + хеш состояния (нужна сессия) |
| `POST /template-status` | актуален ли ещё шаблон: устаревший base, floor, квота (нужна сессия, только чтение) |
| `GET /heartbeat` | heartbeat воркера (нужна сессия) |
| `POST /state-ticket` | одноразовый тикет загрузки состояния (шифрованный запрос) |
| `GET /queue-status` | сводка пула шаблонов: очередь результатов, живые офферы, воркеры |
| `GET /work/height` | публичный статус: элемент и высота цепи (без регистрации) |
| `GET /secure/hello` | публичный ключ узла с самоподписью |
| `GET /peers`, `GET /get_masters` | публичные списки адресов мастеров для gossip |
| `POST /tx/submit` | принять подписанную транзакцию в mempool |
| `GET /tx/mempool`, `GET /tx/by-id/{txid}` | txid; тела по id (`full=1` только с loopback) |
| `GET /chain/height`, `/chain/header/{seq}`, `/chain/block/{seq}`, `/chain/blob/{sha}` | синхронизация цепи |
| `GET /chain/forks` | конкурирующие ветки |
| `POST /chain/announce`, `POST /chain/push` | анонс нового блока; push блока с состоянием от пира (шифрованно) |
| `GET /utxo/snapshot`, `GET /utxo/proof` | непотраченное множество высоты и доказательства включения (проверка по `utxo_root`) |
| `GET /health`, `GET /metrics` | health JSON и метрики Prometheus (только loopback) |
| `GET /admin/status`, `GET/POST /admin/config`, `GET /admin/verified` | состояние, настройки, полоса проверки |
| `GET/POST/DELETE /admin/peers`, `GET /admin/trust`, `POST /admin/trust/rekey` | пиры и пины транспортных ключей |
| `POST /admin/pause`, `POST /admin/resume`, `POST /admin/sync` | выдача задач и синхронизация |
| `GET /admin/keys`, `POST /admin/keys/new`, `POST /admin/passwd` | ключи мастера и пароль |
| `GET /admin/balances`, `GET /admin/chain` | балансы и проверка цепи |

### Порты

| Что | Порт | Кто слушает |
|---|---|---|
| API мастера (очередь, блоки, транзакции) | 8000 | `src/master/main.py` |
| Веб-панель HTTPS / HTTP | 8443 / 8080 | `src/webserver/index.js` |
| Воркер | — | ничего не слушает, только исходящие |

---

## Правила протокола кратко

Полные правила — в [CONSENSUS.md](doc/ru/CONSENSUS.md) и
[FORMAT.md](doc/ru/FORMAT.md); константы живут в
`src/dftnet/protocol/consensus.py`:

- **Блок 1** — детерминированный консенсусный genesis (без DFT, состояния и
  coinbase, фиксированные `GENESIS_NONCE`/`GENESIS_TIME`, система/состав/химия/
  заряд/мультиплетность/диаметр из конфига). Каждый следующий блок — **шаблонный**
  с `template_hash`, `base` и `worker_address` в заголовке; у блока 1 — 23 поля
  заголовка, шаблонный блок добавляет три (26).
- **Шаблон** (неподписанный, выдать может кто угодно): `{version: 3, system,
  composition, dim, n_atoms, nonce, base_id, worker_address, geom_version,
  cp2k_params, template_hash}`.
  `template_hash = sha256("cp2k-template-v1\0" + Wire(body))`,
  `seed = int(sha256("cp2k-template-seed-v1\0" + template_hash bytes))`.
  `base` должен быть предком не старше `TEMPLATE_WINDOW_BLOCKS = 10` блоков.
- **Геометрия** — детерминированный draw шаблонного seed (`geom_version` 7 —
  scatter, 8 — компактный bounded по умолчанию, 9 — fragment-mode opt-in).
  Координаты усечены до 1e-3 Å; `atom_diameter` в заголовке — каноническая
  строка из нарисованной геометрии; `system.atom_diameter` в конфиге задаёт
  масштаб draw. Мастера и пиры проверяют WAVELET boundary warning и отвергают
  результат с ненулевой плотностью на границе ячейки.
- **Профиль CP2K** входит в хеш шаблона и заголовок, проверяется
  `consensus.profile_valid`: гамильтониан фиксирован (PBE-D3(BJ), базис/потенциал
  из химии), есть пол качества и разрешённые solver-ключи; допустим
  валидированный финальный SMEAR-решатель (`smear_temperature` ≤ 300 K, энергия
  включает −T·S). Проверка пересчитывает CP2K от сданного состояния:
  **3 шага SCF для OT, 6 для SMEAR**.
- **Деньги**: UTXO, целые базовые единицы (`1 DFT = 1 000 000`), гибридные
  Ed25519 + ML-DSA-65, bech32-адреса `dft1...`, `forkid = block_id(блока 1)` в
  каждой транзакции. `COINBASE_VALUE = 50 000 000` на блок: ровно
  `REWARD_VALUE = 25 000 000` как обычный `p2pkh` на `worker_address` и не более
  одного другого выхода с остатком плюс комиссии сборщику (если `worker_address`
  совпадает со сборщиком, блок несёт два выхода на этот адрес: награду и
  остаток). Зрелость coinbase — 30 блоков. Политики: `p2pkh`,
  `m_of_n` (≤15), `timelock`, `hashlock`, `or` (≤4 ветвей, не более одного `or`
  на путь). `utxo_root` — обязательство Patricia-trie по UTXO после каждого
  блока; снимки и доказательства проверяются по нему. `state_path` обязан быть
  ровно `blobs/<state_sha256>.wfn` (проверяется в схеме заголовка, чтобы push и
  структурный sync не могли записать блок, падающий на глубокой проверке).
- **Квоты принятия** — политика узла (см. `cluster.limits`): на воркера, IP и
  узел; у новых ключей маленький пул, пока нет истории принятий. Живые офферы
  нового ключа тоже ограничены (1 на воркера, 2 на адрес выплаты, 4 на IP, 16
  новых офферов на узле; старые вытесняются). История доверяется по публичному
  адресу только при доказанной выплате из кошелька; pool-заявка ключуется своей
  идентичностью узла. Шаблонные блоки записывают историю в
  `workers_history.json`, восстанавливаемую из цепи; привязка pool-узла к адресу
  выплаты и счётчик лежат в сайдкаре `results/workers_bindings.json`, поэтому
  потеря основного файла истории не превращает его в новый ключ.
- **Выбор ветки** идёт только по **проверенной CP2K работе** `sum n_atoms³` выше
  общего предка; равенство оставляет текущую ветку. Глубокой проход реорга
  проверяет **последние 30 блоков ветки первыми (по возрастанию)**, затем
  старые случайно, накапливая только проверенную CP2K работу; как только она
  строго превысила нашу проверенную работу — ветка применяется досрочно (verified
  помечаются только проверенные высоты), а проверка **не останавливается**:
  ленивый верификатор проверяет остаток хвоста (новейшими вниз) и случайные
  старые блоки до полного покрытия. Старая проверенная ветка сохраняется в
  `rollback.json` и восстанавливается, если позже вскрыта ложь. Reset
  newborn/stale (ветка длиннее 64 блоков или устаревшая голова) — отдельный
  путь: СНАЧАЛА структурно проверяется вся ветвь (заголовки, транзакции,
  правила coinbase, UTXO, utxo_root, новизна/окно base), затем структурное
  доказательство (1/8 блоков) и последние 30 блоков должны пройти CP2K до
  reset. CP2K-проход требует ровно те же байты хвоста, что прошли полный
  precheck: пир, подменивший ветку между запросами, отклоняется до CP2K.
- **Быстрая синхронизация** принимает структурно валидные блоки без `.wfn`;
  статус — в `results/<system>/dft_status.json`. Пул ленивого верификатора
  (`verify_max_concurrent`) проверяет хвостовое окно (новейшие первыми), затем
  случайные старые блоки; голова и последние 30 должны быть проверены до выдачи
  шаблонов. Доказанно непроверяемый блок откатывает непроверенный хвост.
- **Чекпоинты** (`dftnet/chain/checkpoints.py`) закрепляют пару
  `(высота, block_id)` в коде (локальная политика, не консенсус: не входит в
  блок и хэш). Новый мастер проверяет хэши всех блоков и связи `prev_id` от
  блока 1 до высоты чекпоинта и, если всё сошлось, доверяет префиксу без CP2K
  и без его `.wfn`-файлов. Блок на закреплённой высоте с другим id
  отклоняется.
- **Транспорт** шифруется вне loopback: ключ узла X25519 в `<results>/node/` (не
  из кошелька), X25519 → HKDF-SHA256 → AES-256-GCM с AAD и окном replay. Ключи
  пинятся при первом контакте (TOFU); пересозданные пиры перепиниваются явно.
  `/submit-state` — единственный потоковый путь без конверта, защищён
  одноразовым тикетом или loopback. Нужен пакет `cryptography`; вне loopback
  мастер не стартует без шифрования (fail-closed).

---

## Структура проекта

```text
cp2k-mace-project/
├── Dockerfile                 # CP2K + Python + Node + MACE (сборка закреплена)
├── Makefile                   # сборка/публикация образов, тесты, аудит, ratchets
├── run.sh                     # запуск контейнера (Docker)
├── panel.sh                   # start/stop/restart только панели
├── scripts/                   # container_start.sh, panel_update.sh, merge_local_settings.py, backup.sh, publish.sh
├── README.md / README_RU.md   # этот справочник, English / Русский
├── src/
│   ├── dftnet/                # слоистый пакет (импорты в одну сторону)
│   │   ├── core/              # деньги, коды причин, identity, netpolicy, логи
│   │   ├── protocol/          # wire, consensus, crypto, tx, block, template, geometry*, spin, genesis
│   │   ├── chain/             # блоки (zip), UTXO, комиссии, Patricia, SQLite index; -m dftnet.chain
│   │   ├── transport/         # secure-конверт, HTTP-клиент, ключ узла
│   │   ├── wallet/            # ключи, store, file, settings, операции, адаптер панели
│   │   ├── worker/            # CP2K input/verify/run, SCF-лестница, клиент, template runner/outbox
│   │   └── master/            # templates/service, verification, blocks, workers, sync/reorg/forks, push, lazy verify, http/
│   ├── master/                # main.py, startup.py, master-cli.py
│   ├── worker/                # template_worker.py, worker-cli.py
│   ├── wallet/                # wallet.py, webwallet.py
│   ├── webserver/             # веб-панель (Express + EJS), i18n, static pages
│   ├── locales/               # ru.json — UI-каталог
│   ├── config.json            # настройки мастера (с help)
│   ├── worker.json            # настройки воркера
│   └── wallet.json            # настройки кошелька
├── mace_pipeline/             # MACE: датасет, обучение, BFGS-поиск, HTML-отчёт
├── test/                      # test_zero_trust.py, attack_suite.py, check_project.py, ratchets
├── doc/                       # двуязычная документация (en/ и ru/)
├── results/                   # создаётся автоматически (не в git)
└── TODO.md
```

---

## Сценарии запуска

### Несколько воркеров на одной машине

Панель запускает сколько нужно воркеров (портов нет, каталог общий) с одним или
разными адресами выплаты. Из CLI:

```bash
WORKER_REWARD_ADDRESS=dft1... \
  ./run.sh -d --cpu --name worker1 --port 8444 --port2 8001 --worker
WORKER_REWARD_ADDRESS=dft1... \
  ./run.sh -d --cpu --name worker2 --port 8445 --port2 8002 --worker
```

Для воркера на другом сервере: `WORKER_REWARD_ADDRESS=... MASTER_HOST=10.0.0.5
./run.sh --gpu -d --worker`; панель на его хосте тоже может стартовать воркера с
адресом мастера в списке. Несколько воркеров могут делить адрес выплаты: каждый
определяется своим ключом узла (`node/worker-<name>.json`) и получает свои
`worker_id`, сессию и шаблон; число на адрес ограничено `max_workers_per_address`.

### Мастер на удалённом сервере

```bash
# на сервере: контейнер и панель; мастер стартует из панели :8443
sudo ufw allow 8000/tcp && sudo ufw allow 8443/tcp
./run.sh --cpu --name master --port 8443 --port2 8000 -d
```

Если порт закрыт, сделайте SSH-туннель:
`ssh -L 8000:127.0.0.1:8000 user@server`, затем `--master http://127.0.0.1:8000`.
Если сервер перечисляет других мастеров в `peers`, после старта он сначала
синхронизирует цепь; воркеров можно запускать сразу — они получат "busy" и
повторят попытку.

### Фон и остановка

```bash
docker logs -f cp2k-mace-cpu            # лог контейнера
docker exec -it cp2k-mace-cpu bash      # войти внутрь
./panel.sh status | stop | start | restart | logs 80
```

`panel.sh` останавливает только панель; мастера и воркеры, запущенные из
панели, переживают её перезапуск и снова подхватываются. `docker restart`
останавливает весь контейнер.

---

## MACE pipeline

Отдельно от мастера: читает цепь → `train.xyz` → обучение → BFGS → HTML.

```bash
python3 mace_pipeline/run_mace.py                      # всё
python3 mace_pipeline/run_mace.py --element Fe
python3 mace_pipeline/run_mace.py --skip-train --model path/to.model
```

Результаты в `mace_output/`: `*_train.xyz`, `*_best_n*.xyz` (лучшая структура
на размер), `*_best_minima.xyz` (эти структуры в одном файле — для страницы) и
`structures.html`. Вкладка MACE показывает ссылку **Open structures** и отдаёт
только настроенный `html_name` внутри проекта (за сессией панели); панель несёт
собственный three.js (r160, MIT), поэтому 3D-сцена работает без интернета.

**Датасет, поиск и отчёт.** Обучение хранит основное состояние каждого размера
(`multiplicity: "per_size"`). Поиск покрывает размеры цепи плюс
`search.extra_sizes` выше них (по умолчанию 3), помеченные **экстраполяция**.
Старты — собственные кластеры цепи плюс связанные случайные (генератор цепи:
равномерные точки разлетаются, и BFGS останавливается на шаге 0 с разделёнными
атомами). `search.count` — число стартов на размер. Страница показывает одну
лучшую структуру на размер и таблицу: E, E/n, d_min, fmax, старты, различные
минимумы, зазор до следующего изомера, Δ²E (пики = magic numbers), лучший
DFT-кадр того же размера и MACE−DFT на атом. «Минимум» — лучший из стартов, а не
доказательство глобального; строка, где BFGS упёрся в лимит шагов, помечена.

**Электронная структура финального минимума.** MACE предсказывает только
энергию и силы. При `final_dft.enabled` (включено по умолчанию; чекбокс на
вкладке MACE отмечен по умолчанию и передаёт `--final-dft` / `--no-final-dft`)
пайплайн считает один CP2K single point + gap pass в том же консенсусном
профиле для каждого BFGS-минимума: это даёт настоящие HOMO-LUMO gap, магнитный
момент, S² и энергию ФИНАЛЬНОЙ геометрии (атомарный кэш по хэшу геометрии в
`dft_final/<system>/`). Предел размера автоматический: `max_atoms` берётся из
датасета, финальный CP2K считается только для неэкстраполированных размеров
(`n <= максимального размера кадра цепи`); `--final-dft-max N` может только
уменьшить предел. Если CP2K не сошёлся на релаксированной структуре, отчёт
подставляет лучший DFT-кадр цепи до обучения MACE и помечает эту структуру
(предупреждение в инфо-панели и флаг строки `CP2K(min) failed - pre-MACE DFT
shown`).

**Остановка и один запуск.** Вкладка MACE показывает **Stop MACE**, пока пайплайн
жив (включая процесс, найденный в `/proc` после перезапуска панели); Start и
поля формы (`element/dir/model/out`) заблокированы, а `POST /api/mace/run`
отказывает, пока идёт другой MACE. Остановка обрывает текущий этап; следующий
запуск продолжает с последнего записанного чекпоинта.

**Чекпоинт и возобновление.** Пайплайн атомарно пишет
`mace_state_<system>.json` после каждого завершённого этапа: обученной модели,
каждого размера поиска, анализа и каждого финального CP2K. Предыдущее
исправное состояние сохраняется как `mace_state_<system>.json.bak`; если
основной файл повреждён, используется бэкап. Повторный запуск продолжает с
последнего завершённого этапа (поиск пропускает готовые размеры, финальный CP2K
— готовые размеры; прерванный CP2K пересчитывается). Запуск нового расчёта с
нуля (завершённый чекпоинт, изменённый датасет/настройки поиска/модель или
чистый каталог) стирает предыдущие результаты MACE; панель спрашивает
подтверждение с предупреждением, что операция долгая и сотрёт прошлые
результаты. Незавершённый чекпоинт возобновляется без стирания.

**По умолчанию работает без интернета.** В образе — предобученная **MACE-MP-0
(small)** (`/opt/mace-models/mace-mp-0-small.model`, 32.6 МБ);
`mace_pipeline/config.json` указывает на этот файл и `"E0s": "average"`. Имя
(`"small"`) заставило бы MACE считать модель foundation и скачивать модель и
10 000 структур Materials Project. Путь `.model` означает multiheads
finetuning, отсюда `--E0s "average"`. Датасет несёт и `energy`/`forces`, и
`REF_energy`/`REF_forces`. Свою модель можно передать в поле панели "Ready
model" — обучение пропускается, BFGS идёт на ней.

Если модели нет в образе, скачайте один раз:

```bash
docker run --rm -v "$PWD":/workspace <image> bash -lc \
  'mkdir -p /opt/mace-models && curl -fsSL -o /opt/mace-models/mace-mp-0-small.model \
   https://github.com/ACEsuit/mace-mp/releases/download/mace_mp_0/2023-12-10-mace-128-L0_energy_epoch-249.model'
```

---

## Результаты, тесты, диагностика

```
results/<element>/<element>_all_data.xyz   # все принятые кадры (энергия + силы)
results/<element>/frames/*.xyz|*.json      # кадры + метаданные проверки
results/<element>/blocks/*.zip             # блоки цепи
results/<element>/blobs/<sha>.wfn          # плотности (дедупликация по содержимому)
results/<element>/dft_status.json          # локальный статус CP2K-проверки
results/<element>/rollback.json            # сохранённая старая ветка (пока новая проверяется)
results/workers_history.json               # история принятий воркеров (восстанавливается из цепи)
results/.wallet/                           # кэши цепи/mempool (независимо от локального мастера)
logs/master.log                            # лог мастера
logs/workers/worker_N.log                  # логи воркеров
logs/workers/status/<pid>.json             # живой статус воркера (элемент/размер)
logs/panel.log                             # лог панели
logs/check_project.log                     # полный лог проверки
logs/processes/<id>.log                    # stdout/stderr процессов панели
```

```bash
python3 test/test_zero_trust.py        # офлайн-логика, CP2K не нужен
python3 test/attack_suite.py           # состязательные сценарии
python3 test/test_secure.py            # шифрованный транспорт
python3 test/test_reorg_window.py      # порядок хвоста, ранний switch, продолжение проверки
python3 test/test_scf_ladder.py        # SCF-лестница, SMEAR-профиль, boundary warning
python3 test/check_project.py --no-cp2k
python3 test/check_project.py          # полная проверка (модули + реальный Cu2)
```

Ожидается на текущем дереве: `test_zero_trust.py` — 551/551,
`attack_suite.py` — 89/89, `test_secure.py` — 20/20,
`test_v301_service.py` — 59/59, `test_reorg_window.py` — 97/97,
`test_branch_rollback.py` — 43/43, `test_newborn_sync.py` — 37/37,
`test_push_sync.py` — 20/20, `test_scf_ladder.py` — 92/92,
`test_docs.py` — 100%; `ruff check src test` чисто.
`python3 test/check_project.py --no-cp2k` — `PASS=95 WARN=0 FAIL=0`
(полный с CP2K: `PASS=101 WARN=0 FAIL=0`, ~5 мин в тестовом контейнере — основное время занимает реальный прогон Cu2 в CP2K).
Запускайте проверку с системой **Cu** по умолчанию в `src/config.json`:
офлайн-набор строит медные фикстуры, поэтому другой элемент ломает
`test_zero_trust.py` по построению. Всё запускайте **внутри контейнера** (там
CP2K, numpy, fastapi, cryptography).

Признаки здорового прогона в `logs/master.log`:
`1. state read: nao=..., columns=...` → `2. SCF converged in N steps` →
`3. E = ... eV (computed by the master)` → `PASS`.

---

## Если что-то не работает

| Симптом | Причина и что делать |
|---|---|
| Первый запуск не идёт | пошагово: [QUICKSTART §10](doc/ru/QUICKSTART.md#10-если-что-то-не-так-в-первые-10-минут) |
| Мастер падает на старте с `chain is damaged: … no state file blobs/….wfn` | В цепи есть блоки без `.wfn` (структурная синхронизация), а `dft_status.json` считает их verified, или GC удалил блобы. Проверка понижает именно их (`state file is missing - verification re-queued`), а ленивый верификатор скачивает состояние заново; узел стартует. Не удаляйте `dft_status.json`. |
| `libcuda.so.1: cannot open shared object file` | GPU-образ без GPU/драйверов: запустите с `--cpu` или поставьте NVIDIA Container Toolkit. |
| `Docker daemon not accessible` | `run.sh` добавляет пользователя в группу `docker`; перезайдите в сессию. |
| `port is already allocated` | host-порт занят: `--port2 8002` или `--port 8445`. |
| Панель не открывается | `./panel.sh status`; перезапуск `./panel.sh restart`; смотрите `logs/panel.log`. |
| Мастер не платит награду | адрес выплаты шаблона не прошёл проверку или у воркера ещё нет принятого результата — смотрите лог мастера и outbox воркера. |
| Воркер не находит работу | мастер синхронизируется или нет открытой квоты шаблонов (`busy`) — подождите или укажите другого мастера. |
| Панель пишет "started outside the panel" | роль запущена из терминала/контейнера; панель её видит и может остановить, но пароль остаётся в окружении контейнера. |
| `acceptance quota exhausted` | у ключа воркера ещё нет принятой истории (пул новых ключей 2/ч) или исчерпана квота узла; после первого принятого блока история записывается автоматически (`workers_history.json`, при потере восстанавливается из цепи). |
| Обновление отклонено: "not signed" / "dirty tree" | тег релиза должен быть подписан ключом из смонтированного `allowed_signers`, а грязными могут быть только `src/config.json`/`src/worker.json`; панель показывает текст ошибки в диалоге, страница не перезагружается; подробности в `logs/update.log`. |
| `chain_stalled` / `master_behind` в `/health` | проверьте пиров, лог мастера и `/admin/sync`; свежая цепь на высоте 1 не поднимает `chain_stalled`. |

---

## Лицензия

MIT — см. [LICENSE](LICENSE).
