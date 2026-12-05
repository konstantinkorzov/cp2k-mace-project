# Publishing: Docker images and the repository

> Back: [README](../../README.md) · [Whitepaper](WHITEPAPER.md) · [Measurements](MEASUREMENTS.md)

Two independent artefacts: the **image in GHCR** and the **code on GitHub**. They can be
published separately.

---

## 1. Docker image in GHCR

### What is published

| Tag | Base | Size (uncompressed) |
|---|---|---|
| `latest-cpu` | `cp2k/cp2k:2026.2_mpich_generic_psmp` | ~15.2 GB |
| `latest-gpu` | `cp2k/cp2k:2025.1_mpich_generic_cuda_P100_psmp` | ~22 GB |

The image contains the whole environment (CP2K, Python, PyTorch, MACE, Node) - **the
code is not copied into it**, it is mounted from the repository at run time.

### Registry sign-in

A classic PAT with the **`write:packages`** scope is required (the same token also works
for `git push` if `repo` is added):

```bash
docker login ghcr.io -u konstantinkorzov
# Password: ghp_...   (input is not echoed)
```

`Login Succeeded` does not yet mean you can push: permissions are checked on `push`.

### Build and push

```bash
make release-cpu     # build and push CPU
make release-gpu     # build and push GPU
make release         # both
```

Useful variants:

```bash
make build-cpu       # build locally only
make push-cpu        # push an already built image
make release-cpu TAG=v1.0.0   # tag v1.0.0-cpu
```

If `buildx` is not configured yet:

```bash
docker buildx create --name cp2k-builder --use
docker buildx inspect --bootstrap
```

### Make the package public

A private package counts against your quota (and the images are large), and
`docker pull` does not work without signing in.

<https://github.com/users/konstantinkorzov/packages/container/cp2k-mace/settings>
-> **Danger Zone** -> **Change visibility** -> **Public**.

Check without authorisation:

```bash
docker logout ghcr.io
docker pull ghcr.io/konstantinkorzov/cp2k-mace:latest-cpu
```

### Errors

| Error | Cause |
|---|---|
| `denied: requested access to the resource is denied` | the token lacks `write:packages` |
| `password is empty` | `$GHCR_TOKEN` is not set - enter the token interactively |
| `Cache export is not supported for the docker driver` | create a `docker-container` builder (see above) |
| `image not found` on `make push` | the build went through `docker-container` without `--load` (the Makefile already has `--load`) |

---

## 2. Code on GitHub

### First push

The repository is already initialised (`git init`, branch `main`); the login
`konstantinkorzov` is set in the `Makefile`, `run.sh`, `package.json` and README.

```bash
cd cp2k-mace-project
gh repo create konstantinkorzov/cp2k-mace-project --public --source=. --remote=origin --push
# or manually:
git remote add origin https://github.com/konstantinkorzov/cp2k-mace-project.git
git push -u origin main
```

GitHub does not accept an account password - a **PAT** is required (scope `repo`):

```
Username: konstantinkorzov
Password: ghp_...
```

To avoid typing it every time: `git config --global credential.helper store`.

### What does not go into the repository

| Path | Why |
|---|---|
| `results/`, `results2/`, `results-*/` | calculation results, blocks, `wallets/*.wallet.json` with (encrypted) keys |
| `.webui/` | panel process logs |
| `node_modules/`, `__pycache__/` | dependencies and cache |
| `*.wfn`, `*.out`, `*.xyz`, `*.zip` | CP2K artefacts and data |
| `src/webserver/*.pem` | the TLS private key; the panel creates the certificate itself |

### If the login or repository name changes

| Where | What to edit |
|---|---|
| `Makefile` | `GITHUB_USER`, `IMAGE_NAME` |
| `run.sh` | `IMAGE_CPU`, `IMAGE_GPU` |
| `package.json` | `repository`, `bugs`, `homepage` |
| `README.md`, `README_RU.md` | `git clone` and `docker pull` links |
| `Dockerfile` | `org.opencontainers.image.source` |

Quick replacement:

```bash
grep -rl 'konstantinkorzov' --exclude-dir=node_modules --exclude-dir=.git . \
  | xargs sed -i 's/konstantinkorzov/NEW_LOGIN/g'
```

### Useful commands

```bash
git status                       # what is not committed, how far ahead of origin
git log --oneline origin/main..HEAD   # what is not on GitHub yet
git add . && git commit -m "..."  # commit
git push                         # push
```

---

## 3. Updating images on user machines

```bash
docker pull ghcr.io/konstantinkorzov/cp2k-mace:latest-cpu
docker pull ghcr.io/konstantinkorzov/cp2k-mace:latest-gpu
./run.sh --cpu -d --no-pull      # restart on the local image
```

---

## 4. Docker cheat sheet

| Task | Command |
|---|---|
| active containers | `docker ps` |
| all, including stopped | `docker ps -a` |
| logs | `docker logs -f cp2k-mace-cpu` |
| get inside | `docker exec -it cp2k-mace-cpu bash` |
| stop | `docker stop cp2k-mace-cpu` |
| remove | `docker rm -f cp2k-mace-cpu` |
