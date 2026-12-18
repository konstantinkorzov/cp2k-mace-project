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

## 5. Updates on a node and signed releases

The panel's "a new version on GitHub" button is **on by default** and applies
only a **signed release tag**, not a branch: the tag is verified against the
`allowed_signers` key pinned on the node, and only then checked out, so a panel
session alone cannot push arbitrary code (production audit 2026-12-14, H-2).
`WEBUI_ALLOW_UPDATE=0` disables the button for a hand-maintained node. Manual
update:

```bash
git -C /path/to/repo fetch --tags
git -C /path/to/repo checkout <signed-tag>
# then restart the panel / master / worker from the panel or run.sh
```

On the node itself (host or container) the update runs locally, without SSH:

```bash
make update                                   # this node, SERVERS=local by default
make update UPDATE_TAG=v31.0.0                # explicit signed tag
```

From the operator machine several nodes update over SSH with explicit `SERVERS`:

```bash
make update SERVERS="root@213.189.217.111 root@94.249.197.247"
make update SERVERS=root@213.189.217.111 SSH_KEY=/mnt/c/Users/papa/.ssh/chatbox_vps
```

`scripts/update_remote.sh` (the `make update` target) copies the key to a
private temporary file (`/mnt/c` keys are otherwise refused by ssh), logs in
and runs `docker exec -w /workspace cp2k-mace-cpu bash scripts/panel_update.sh`
(the tag signature is verified before anything is stopped; `src/config.json`
and `src/worker.json` are preserved and merged). It then prints the tail of
`logs/update.log`, the version/commit and the running roles. The key defaults to
`~/.ssh/chatbox_vps`, `/mnt/c/Users/$USER/.ssh/chatbox_vps`,
`~/.ssh/id_ed25519`; pass `SSH_KEY=...` to override. `SERVERS=local` updates this
node without an SSH key: inside the container it runs `panel_update.sh`
directly, and on the node host it runs it through
`docker exec -w /workspace cp2k-mace-cpu`.

### The trust anchor

- `run.sh` mounts the trust file read-only as `/etc/cp2k/allowed_signers`.
  The order is: `ALLOWED_SIGNERS_FILE`, then
  `~/.config/cp2k/allowed_signers` on the host, then the `allowed_signers`
  shipped in the repository - so a fresh clone needs no extra commands. The
  repository copy is a bootstrap: verification reads it from the ALREADY
  checked-out tree before the switch, so a force-push cannot swap the anchor
  in time; the private key never leaves the operator.
- One line per key: `<label> ssh-ed25519 AAAA...`. The label is free-form:
  git 2.34 takes the principal from this file, and the pinned KEY is what is
  trusted; keep the tagger email there for readability.
- `UPDATE_REQUIRE_SIGNED=1` is the default. Without a trust file (or with a
  tag that does not verify) the update refuses - fail closed, not open.

### Signed releases

1. **A release key held only by the operator.** An Ed25519 key made with
   `ssh-keygen` is enough (git 2.34+ signs tags with it). The private half
   never goes to the node; the public half is pinned on the node in the
   `allowed_signers` file above.
2. **Signed annotated tags.**
   ```bash
   git config gpg.format ssh
   git config user.signingkey ~/.ssh/release_ed25519.pub
   git tag -s v1.0.1 -m "v1.0.1"
   git push origin v1.0.1
   ```
3. **Verify before running new code.** `scripts/panel_update.sh` fetches tags,
   verifies the target with
   `git -c gpg.ssh.allowedSignersFile=/etc/cp2k/allowed_signers verify-tag`, and
   refuses a tag that is not signed by a pinned key or that is older than the
   running version (a rollback to old code is an attack too). Only then does it
   check out the tag in detached HEAD and restart the roles. A dirty tree is a
   refusal and nothing is stopped. `UPDATE_TAG` pins the exact tag the panel
   verified; without it the newest `v*` tag is used.
4. **Images too, eventually.** `ghcr.io/...:latest-cpu` is mutable: pin an
   image digest and sign it with cosign when a node pulls from a registry
   instead of building locally.

### Publishing a release in one command

```bash
scripts/publish.sh            # next patch tag in the protocol series (v31.0.0 -> v31.0.1)
scripts/publish.sh v31.0.2    # an explicit tag (the v prefix is optional)
scripts/publish.sh --dry-run  # show what would be created and pushed
make publish ARGS="v31.0.2"  # the same through make
# series comes from PROTOCOL_VERSION (v31 -> v31.0.x); RELEASE_SERIES overrides it
```

`main` is the release branch: a plain `git clone` gets the current release
(`publish.sh` fast-forwards `main` together with the current branch, and never
overwrites a diverged `main`). The script refuses a dirty tree, a detached
HEAD, a missing SSH signing configuration and a branch that is behind the
remote; it creates the signed annotated tag and makes ONE atomic push of the
branch, `main` and the tag, then checks that the remote tag dereferences to
the pushed commit. A failed push removes a
locally created tag so the command can simply be rerun. An https remote needs
a token for the push (`git config --global credential.helper store`, then push
once with a PAT). After a successful push the nodes see a signed tag ahead of
them and the panel offers it.
