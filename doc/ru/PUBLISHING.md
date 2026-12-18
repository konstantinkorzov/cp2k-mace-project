# Публикация: Docker-образы и репозиторий

> Назад: [README](../../README_RU.md) · [Whitepaper](../ru/WHITEPAPER.md) · [Измерения](MEASUREMENTS.md)

Два независимых артефакта: **образ в GHCR** и **код на GitHub**. Можно публиковать
их по отдельности.

---

## 1. Docker-образ в GHCR

### Что публикуется

| Тег | База | Размер (несжатый) |
|---|---|---|
| `latest-cpu` | `cp2k/cp2k:2026.2_mpich_generic_psmp` | ~15.2 ГБ |
| `latest-gpu` | `cp2k/cp2k:2025.1_mpich_generic_cuda_P100_psmp` | ~22 ГБ |

Образ содержит всё окружение (CP2K, Python, PyTorch, MACE, Node) — **код в него не
копируется**, он монтируется из репозитория при запуске.

### Вход в реестр

Нужен classic PAT с правом **`write:packages`** (тот же токен подойдёт для `git push`,
если добавить `repo`):

```bash
docker login ghcr.io -u konstantinkorzov
# Password: ghp_…   (ввод не отображается)
```

`Login Succeeded` ещё не значит, что можно пушить: права проверяются при `push`.

### Сборка и отправка

```bash
make release-cpu     # собрать и отправить CPU
make release-gpu     # собрать и отправить GPU
make release         # обе версии
```

Полезные варианты:

```bash
make build-cpu       # только собрать локально
make push-cpu        # только отправить уже собранное
make release-cpu TAG=v1.0.0   # тег v1.0.0-cpu
```

Если `buildx` ещё не настроен:

```bash
docker buildx create --name cp2k-builder --use
docker buildx inspect --bootstrap
```

### Сделать пакет публичным

Приватный пакет считается в вашу квоту (а образы большие), и `docker pull` без логина
не работает.

<https://github.com/users/konstantinkorzov/packages/container/cp2k-mace/settings>
→ **Danger Zone** → **Change visibility** → **Public**.

Проверка без авторизации:

```bash
docker logout ghcr.io
docker pull ghcr.io/konstantinkorzov/cp2k-mace:latest-cpu
```

### Ошибки

| Ошибка | Причина |
|---|---|
| `denied: requested access to the resource is denied` | у токена нет `write:packages` |
| `password is empty` | `$GHCR_TOKEN` не задан — вводите токен интерактивно |
| `Cache export is not supported for the docker driver` | создайте `docker-container` builder (см. выше) |
| `image not found` при `make push` | сборка шла через `docker-container` без `--load` (в Makefile уже есть `--load`) |

---

## 2. Код на GitHub

### Первый пуш

Репозиторий уже инициализирован (`git init`, ветка `main`), логин `konstantinkorzov`
прописан в `Makefile`, `run.sh`, `package.json`, README.

```bash
cd cp2k-mace-project
gh repo create konstantinkorzov/cp2k-mace-project --public --source=. --remote=origin --push
# или вручную:
git remote add origin https://github.com/konstantinkorzov/cp2k-mace-project.git
git push -u origin main
```

GitHub не принимает пароль аккаунта — нужен **PAT** (scope `repo`):

```
Username: konstantinkorzov
Password: ghp_…
```

Чтобы не вводить каждый раз: `git config --global credential.helper store`.

### Что не попадает в репозиторий

| Путь | Почему |
|---|---|
| `results/`, `results2/`, `results-*/` | результаты расчётов, блоки, `wallets/*.wallet.json` с (зашифрованными) ключами |
| `.webui/` | логи процессов панели |
| `node_modules/`, `__pycache__/` | зависимости и кэш |
| `*.wfn`, `*.out`, `*.xyz`, `*.zip` | артефакты CP2K и данные |
| `src/webserver/*.pem` | приватный ключ TLS; панель создаёт сертификат сама |

### Если логин или имя репозитория изменятся

| Где | Что править |
|---|---|
| `Makefile` | `GITHUB_USER`, `IMAGE_NAME` |
| `run.sh` | `IMAGE_CPU`, `IMAGE_GPU` |
| `package.json` | `repository`, `bugs`, `homepage` |
| `README.md` | ссылки `git clone` и `docker pull` |
| `Dockerfile` | `org.opencontainers.image.source` |

Быстрая замена:

```bash
grep -rl 'konstantinkorzov' --exclude-dir=node_modules --exclude-dir=.git . \
  | xargs sed -i 's/konstantinkorzov/НОВЫЙ_ЛОГИН/g'
```

### Полезные команды

```bash
git status                       # что не закоммичено, насколько впереди origin
git log --oneline origin/main..HEAD   # что ещё не на GitHub
git add . && git commit -m "…"   # закоммитить
git push                         # отправить
```

---

## 3. Обновление образов у пользователей

```bash
docker pull ghcr.io/konstantinkorzov/cp2k-mace:latest-cpu
docker pull ghcr.io/konstantinkorzov/cp2k-mace:latest-gpu
./run.sh --cpu -d --no-pull      # перезапуск на локальном образе
```

---

## 4. Шпаргалка Docker

| Задача | Команда |
|---|---|
| активные контейнеры | `docker ps` |
| все, включая остановленные | `docker ps -a` |
| логи | `docker logs -f cp2k-mace-cpu` |
| внутрь | `docker exec -it cp2k-mace-cpu bash` |
| остановить | `docker stop cp2k-mace-cpu` |
| удалить | `docker rm -f cp2k-mace-cpu` |

## 5. Обновление узла и подписанные релизы

Кнопка «новая версия на GitHub» в панели **включена по умолчанию** и
обновляет только **подписанный тег релиза**, не ветку: тег сверяется с
ключом в `allowed_signers`, закреплённым на узле, и только потом
переключается код, поэтому одна сессия панели не может запушить произвольный
код (аудит продакшена 2026-12-14, H-2). `WEBUI_ALLOW_UPDATE=0` выключает
кнопку для узла, обслуживаемого вручную. Обновление вручную:

```bash
git -C /path/to/repo fetch --tags
git -C /path/to/repo checkout <подписанный-тег>
# затем перезапустите панель / мастера / воркера из панели или run.sh
```

На самом узле (хост или контейнер) обновление запускается локально, без SSH:

```bash
make update                                   # этот узел, SERVERS=local по умолчанию
make update UPDATE_TAG=v31.0.0                # явный подписанный тег
```

С машины оператора несколько узлов обновляются по SSH явным `SERVERS`:

```bash
make update SERVERS="root@213.189.217.111 root@94.249.197.247"
make update SERVERS=root@213.189.217.111 SSH_KEY=/mnt/c/Users/papa/.ssh/chatbox_vps
```

`scripts/update_remote.sh` (цель `make update`) копирует ключ в приватный
временный файл (ключи на `/mnt/c` иначе отвергаются ssh), заходит на узел и
запускает `docker exec -w /workspace cp2k-mace-cpu bash scripts/panel_update.sh`
(подпись тега проверяется до остановки ролей, `src/config.json` и
`src/worker.json` сохраняются и сливаются); после этого печатаются хвост
`logs/update.log`, версия/коммит и запущенные роли. Ключ по умолчанию ищется в
`~/.ssh/chatbox_vps`, `/mnt/c/Users/$USER/.ssh/chatbox_vps`, `~/.ssh/id_ed25519`;
можно задать `SSH_KEY=...`. `SERVERS=local` обновляет этот узел без SSH-ключа:
внутри контейнера запускает `panel_update.sh` напрямую, а на хосте узла
выполняет его через `docker exec -w /workspace cp2k-mace-cpu`.

### Якорь доверия

- `run.sh` монтирует файл доверия read-only как
  `/etc/cp2k/allowed_signers`. Порядок: `ALLOWED_SIGNERS_FILE`, затем
  `~/.config/cp2k/allowed_signers` на хосте, затем `allowed_signers` из
  репозитория — поэтому свежему клону не нужны дополнительные команды.
  Файл в репозитории — начальный якорь: проверка читает его из УЖЕ
  выкачанного дерева до переключения, так что force-push не успеет подменить
  ключ; приватный ключ с машины оператора не уезжает.
- Одна строка на ключ: `<метка> ssh-ed25519 AAAA...`. Метка свободная: git
  2.34 берёт принципал из этого файла, а доверяется закреплённый КЛЮЧ; email
  подписанта оставьте для читаемости.
- `UPDATE_REQUIRE_SIGNED=1` — по умолчанию. Без файла доверия (или если тег
  не сходится) обновление отказывает: fail closed, а не fail open.

### Подписанные релизы

1. **Ключ релиза только у оператора.** Достаточно Ed25519 из `ssh-keygen`
   (git 2.34+ подписывает им теги). Приватная половина на узел не попадает;
   публичная закрепляется в `allowed_signers` выше.
2. **Подписанные аннотированные теги.**
   ```bash
   git config gpg.format ssh
   git config user.signingkey ~/.ssh/release_ed25519.pub
   git tag -s v1.0.1 -m "v1.0.1"
   git push origin v1.0.1
   ```
3. **Проверка до запуска нового кода.** `scripts/panel_update.sh` тянет теги,
   проверяет цель через
   `git -c gpg.ssh.allowedSignersFile=/etc/cp2k/allowed_signers verify-tag` и
   отказывает, если тег подписан не закреплённым ключом или старше текущей
   версии (откат на старый код — тоже атака). Только затем переключает дерево
   на тег в detached HEAD и перезапускает роли. Грязное дерево — отказ, ничего
   не останавливается. `UPDATE_TAG` фиксирует ровно тот тег, который проверила
   панель; без него берётся самый новый `v*`.
4. **Образы — тоже.** `ghcr.io/...:latest-cpu` — изменяемый тег: закрепляйте
   digest и подписывайте cosign, когда узел тянет образ из реестра, а не
   собирает локально.

### Публикация релиза одной командой

```bash
scripts/publish.sh            # следующий патч в серии протокола (v31.0.0 -> v31.0.1)
scripts/publish.sh v31.0.2    # явный тег (префикс v не обязателен)
scripts/publish.sh --dry-run  # показать, что будет создано и отправлено
make publish ARGS="v31.0.2"  # то же через make
# серия берётся из PROTOCOL_VERSION (v31 -> v31.0.x); RELEASE_SERIES переопределяет
```

`main` — релизная ветка: обычный `git clone` получает текущий релиз
(`publish.sh` вместе с текущей веткой двигает вперёд и `main`, но никогда не
перезаписывает разошедшийся `main`). Скрипт откажет на грязном дереве,
detached HEAD, без настроенной SSH-подписи и если ветка отстала от remote; он
создаёт подписанный аннотированный тег и делает ОДИН атомарный push ветки,
`main` и тега, затем сверяет, что тег на remote указывает на отправленный
коммит. Неудачный push удаляет локально созданный
тег, так что команду можно просто повторить. Для https-remote нужен токен
(`git config --global credential.helper store`, затем один push с PAT). После
успешного push узлы видят подписанный тег впереди и панель предлагает
обновление.
