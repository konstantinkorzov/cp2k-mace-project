# CP2K + MACE — distributed DFT calculations

[Russian version](README_RU.md)

Documentation: **[First run (QUICKSTART)](doc/en/QUICKSTART.md)** ·
**[Whitepaper](doc/en/WHITEPAPER.md)** ·
[Measurements and performance](doc/en/MEASUREMENTS.md) ·
[Publishing (Docker, GitHub)](doc/en/PUBLISHING.md) ·
[Threat model](doc/en/THREAT_MODEL.md)

## Overview

Molecules and clusters of arbitrary composition (Cu, Al₂O₃, NaCl, …) are
computed with CP2K across a network of machines: a **master** issues work,
**workers** perform calculations, and the master **independently verifies**
every result. Accepted calculations are committed to a UTXO blockchain, and a
**MACE** interatomic potential is trained on the accumulated dataset. A web
panel provides the operator interface.

**Terminology:**

- **Master** — the node that maintains the chain, issues templates, verifies
  results with CP2K, assembles blocks, pays the worker and serves the panel.
  It is the only role with a listening port.
- **Worker** — a computing node: it obtains a template from any master, runs
  CP2K and submits the electronic state; the reward is sent to the payout
  address bound to the template. The worker has no listening port.
- **Wallet** — a separate entity holding keys (Ed25519 + ML-DSA-65) and
  addresses for coins. It is required to spend coins; the master and the
  worker need only a `dft1...` reward address, not a wallet or password.
- **CP2K** — the quantum-chemistry (DFT) program that computes the energy and
  forces of a cluster.
- **MACE** — a machine-learned interatomic potential trained on accepted
  calculations; it predicts the same quantities much faster than DFT.

---

## Contents

1. [Quick start (defaults)](#quick-start-defaults)
2. [Web panel](#web-panel)
3. [What happens inside](#what-happens-inside)
4. [Parameter reference](#parameter-reference)
   - [run.sh](#runsh) · [Master CLI](#master-cli) · [Worker CLI](#worker-cli)
   - [src/config.json](#srcconfigjson) · [src/worker.json](#srcworkerjson) · [src/wallet.json](#srcwalletjson)
   - [Environment variables](#environment-variables)
   - [master-cli.py / worker-cli.py](#master-clipy--worker-clipy)
   - [wallet.py / webwallet.py](#walletpy--webwalletpy)
   - [Master HTTP API](#master-http-api) · [Ports](#ports)
5. [Protocol rules in brief](#protocol-rules-in-brief)
6. [Project layout](#project-layout)
7. [Run scenarios](#run-scenarios)
8. [MACE pipeline](#mace-pipeline)
9. [Results, tests, diagnostics](#results-tests-diagnostics)
10. [Troubleshooting](#troubleshooting)

---

## Quick start (defaults)

> A step-by-step first run with the usual mistakes of the first 10 minutes:
> **[doc/en/QUICKSTART.md](doc/en/QUICKSTART.md)**. Below is the condensed version.

**Requirements:** Linux or Windows + WSL2, Docker, `git`, ~40 GB of disk
(~15 GB CPU / ~24 GB GPU image plus calculation data).

- Windows: WSL2 is required — <https://learn.microsoft.com/windows/wsl/install>.
  Docker Desktop is optional: `run.sh` inside WSL2 installs the native Linux
  Docker Engine itself, adds the user to the `docker` group, starts the daemon
  and enables systemd autostart (adding `systemd=true` to `/etc/wsl.conf` when
  needed; one `wsl --shutdown` then reopening Ubuntu activates it if systemd
  was not running yet). On WSL1 the script prints an upgrade warning and the
  `wsl --set-version <distro> 2` commands; a running WSL1 cannot be converted
  from inside automatically.
- Linux: `run.sh` installs Docker automatically when it is missing (requires
  root/`sudo` and internet access). Debian, Ubuntu and their derivatives use the
  official Docker apt repository (falling back to the distribution package
  `docker.io`); Fedora and the RHEL family use `dnf`; Arch uses `pacman`;
  openSUSE uses `zypper`. On minimal images without `git`, install it first
  (`apt install git`, `dnf install git`, `pacman -S git`). Manual installation:
  <https://docs.docker.com/engine/install/>.

### What you are starting

The network computes clusters of **one substance**. By default it is copper —
`Cu`: the `results/Cu` directory, Cu coins and the Cu dataset. Another simple
element is chosen through the `Element` field in the master card **before the
master starts** (or after it is stopped); while the master runs, its element
does not change.

A composite system is set in `src/config.json`, object `system`:

```json
"system": {
  "value": {
    "name": "Al2O3",
    "composition": {"Al": 2, "O": 3},
    "atom_diameter": 1.8
  }
}
```

Then pick **`Config.json — custom composition`** in the `Element` list. `name`
is the chain name and the `results/Al2O3` directory; keys and symbols are ASCII.
**A chain starts only if it does not exist yet** in `results/<name>` — otherwise
the master continues it. Changing the substance means switching to another chain
with its own coins.

Every accepted calculation is written into a **chain of blocks**: a new block
links to the previous one and carries the verified result, so history cannot be
silently replaced. The same chain holds the coins and the MACE dataset. Details:
[whitepaper](doc/en/WHITEPAPER.md); this is enough to start.

### Order of start

1. Code and container:

```bash
git clone https://github.com/konstantinkorzov/cp2k-mace-project.git
cd cp2k-mace-project
chmod +x run.sh

# one command: panel + master + a local worker; roles need only reward addresses
MASTER_REWARD_ADDRESS=dft1... WORKER_REWARD_ADDRESS=dft1... ./run.sh --cpu -d

# or the panel only: create wallets/addresses in the browser, then start roles there
./run.sh --cpu -d
```

Stop/restart only the panel: `./panel.sh stop`, `./panel.sh start`,
`./panel.sh restart` (see QUICKSTART §5).

2. Open <https://127.0.0.1:8443> (the certificate is self-signed: "Advanced →
   Proceed") and sign in. The admin password is generated on the first run into
   `results/webui_admin_password.txt` (mode 0600; it is not printed to the log).
   You may set it on the first start with `WEBUI_ADMIN_PASSWORD`.

3. **Reward address** (once): create a wallet on the **Wallet** tab → "Create"
   and copy its `dft1...` address, or use any address you control. The roles do
   not open a wallet: on start the master and the worker ask only for this
   address. The wallet is for spending coins later — its name and password (at
   least 12 characters) **cannot be recovered**.

4. **Master** tab → `Element` (Cu by default) → "Start the master" (port and
   settings are auto). The master's card locks Element, Port and Settings while
   it runs; **one master at a time**. The first start takes a few minutes: it
   checks the chain, computes the isolated-atom reference energy and does a dry
   CP2K run; readiness is the `The server is ready to accept registrations`
   line in the log and the chain height in the master card. If `peers` lists
   other masters, an **automatic chain sync** starts right after the server is
   up; while it runs, the master offers no templates and answers a submitted
   result with "busy" (work in the worker outbox is not lost). On a clean
   machine with no peers there is nothing to sync.

5. **Worker** tab → "Start the worker": the dialog asks for the worker reward
   address (the master's address is fine; then all coins go to it). The panel
   passes every known master address and the worker pings them itself; a
   paperclip pins the preferred master. The widget shows the worker's reward
   address, the element and size of the job it computes right now, and live
   logs.

6. From there it runs by itself: the worker takes a template from a master (the
   substance and the number of atoms are set by that master's chain — on a
   fresh Cu chain the first size is a two-atom cluster), computes the draw of
   the template to convergence, checks the state locally and uploads the
   density file (`-RESTART.wfn`) to the master. The master verifies it with its
   own CP2K in 3 SCF steps (6 for a SMEAR profile) and writes the block; a
   worker of the SAME computer (loopback request) is trusted and its block is
   written from its complete DFT result without a second CP2K run. The
   coins appear on the Wallet tab and become available after `confirmations`
   blocks from `src/wallet.json` (5 by default; a coinbase reward matures in 30
   blocks by consensus).

**Check that the environment is healthy** (inside the container):

```bash
docker exec -it cp2k-mace-cpu bash
python3 test/check_project.py      # expect FAIL=0
```

<details>
<summary>Running without the web panel (pure CLI)</summary>

```bash
docker exec -it cp2k-mace-cpu bash

# master (first terminal): "The server is ready..." — workers can connect
python3 src/master/main.py --port 8000 --reward-address dft1...

# worker (second terminal)
python3 src/worker/template_worker.py \
    --name worker1 --reward-address dft1... --master http://127.0.0.1:8000
```

The worker may also be started first: it retries registration until the master
is up, and waits with "busy" while the master syncs the chain. Legacy wallet
mode (`--wallet NAME` + `MASTER_PASSWORD` / `WORKER_PASSWORD`) is still
supported; its latest key address becomes the payout address.
</details>

---

## Web panel

One page, four tabs; everything is done with the mouse, no Linux knowledge
needed.

| Tab | What it does |
|---|---|
| **Master** | Start/stop; the **Trusted client keys (secure_clients)** block — add/remove a panel/exchanger X25519 public key (64 hex, format and duplicate checks): with a running master the key applies at once via `/admin/secure-clients` and is saved in `results/config.local.json`, with a stopped master it is saved in the same overlay and applies at the next start; keys from `MASTER_SECURE_CLIENTS` are shown as env and cannot be removed; `Element` (Cu by default); `Port` — empty means auto (a free port from 8000), or explicit; **one master at a time** — while it runs, Element, Port and Settings are locked (the API refuses too); **asks for a reward address (`dft1...`) on start** and passes it as `--reward-address`, no wallet and no password; queue, chain height, peers (add/remove), block verification strip (share of the chain this node has checked with CP2K), **Competing branches** card (candidate branch, live `verifying` progress, `checked k / total`, rollback copy), node keys (trust/rekey), "Settings" (`src/config.json`, hardware presets: desktop / GPU / cluster); logs. |
| **Worker** | Start/stop; the name is a process and node identity label; **asks for a reward address on start** (`--reward-address`); the master list with a **paperclip** (the pinned master is asked first; default pin on `127.0.0.1`); "verbose CP2K log" checkbox (this run only); live SCF/CP2K log; under the worker log an estimate line from the latest SCF projection: ~how many SCF steps are left, a countdown to the estimated finish and the elapsed time since the start; a **Reset task** button drops the unfinished task (cancels the current CP2K and the saved pending job) without stopping the worker; the card shows the reward address and **the element/size of the current template** from `logs/workers/status/<pid>.json` (the worker has no port); master-key pins; "Settings" (`src/worker.json`: hardware presets with auto-detection, CPU threads (OMP), MPI ranks, launcher and restart dump). |
| **MACE** | Runs `mace_pipeline/run_mace.py` and shows its log; **Stop MACE** and **Pause MACE** / **Resume MACE** (stop/resume without losing state), plus the **Final CP2K runs** table (n, status, time, rung; failed rows get **Retry** through the solver ladder); **one MACE at a time** — while it runs, Start and the form fields are locked (the API refuses too); final DFT checkbox; "Open structures" serves the HTML report from the configured output directory. |
| **Wallet** | A separate entity for holding and spending coins; **the master and the worker do not use it**. **The panel creates nothing by itself:** the list is empty by default; a wallet appears via "Create" (name + password of at least 12 characters). **The password may be shared by several wallets.** "System (element)" selects a separate chain (Cu and Fe have their own coins, UTXO and height). Click a tx for details; send to **all known masters**; "+ address"; **Import** from a BIP39 recovery phrase (12/15/18/21/24 words); **Recovery phrase** shows the 24-word backup of an opened wallet (needs its password). **The wallet does not need the master on its own host:** it asks every master it knows (`peers` from `src/config.json`, the panel's address book, and `/peers` + `/get_masters` from reachable masters), merges mempools (`results/.wallet/mempool.json`, bodies fetched by id via `/tx/by-id`) and keeps the chain fresh in `results/.wallet/chain/<system>` (local blocks hardlinked, tail fetched from a reachable master). |

**The panel's address book.** The Worker tab lists every master the worker can
use, not only the ones answering this second: an address once seen is kept in
`results/panel_masters.json` and shown as "remembered, not answering now" (with
its last height) when it goes quiet. Stopping a master does not erase foreign
addresses it had reported; the cross on a row forgets it. Bound: 64 addresses,
forgotten after a month unseen.

**Updating from the panel.** The panel compares its HEAD with the git remote
(`git fetch`, cached 10 minutes) and shows **New version** in the header when
the branch is behind. The dialog warns that roles will be stopped and the panel
restarted; on confirmation the panel runs `scripts/panel_update.sh`
**detached** and polls `GET /api/update/status` (new lines of
`logs/update.log`); on success the page reloads, and on failure (for example,
`dirty tree` or an unsigned tag) the dialog shows the error text, the page does
not reload and the button is enabled again. The script fetches and verifies the
**signed tag** against the read-only trust file (explicit
`ALLOWED_SIGNERS_FILE`, then `~/.config/cp2k/allowed_signers`, else the repo's
`allowed_signers`, mounted at `/etc/cp2k/allowed_signers`) **before** stopping
anything; it also refuses an older tag or a dirty tree outside the settings
files. `UPDATE_REQUIRE_SIGNED=1` is the default. Local `src/config.json` and
`src/worker.json` edits are saved, the signed release is checked out, and
`scripts/merge_local_settings.py` merges the local values over the new release
file (new release keys and help texts are kept; canonical formatting). Git runs
as the repository owner (`setpriv`), so new files are not root-owned. Log:
`logs/update.log`. The FIRST update on a host without this feature is manual
(`git pull && ./panel.sh restart`); after that the button appears by itself.
`WEBUI_ALLOW_UPDATE=0` disables it. On the node itself `make update` updates
this node/container locally (`SERVERS=local` by default, no SSH key); from
the operator machine pass explicit `SERVERS="root@... ..."` (options
`UPDATE_TAG=v32.0.0`, `SSH_KEY=...`).

Processes started from the panel are remembered in
`results/panel_processes.json` (no passwords). If the panel is restarted while
a master or a worker runs, they are restored on the next login with a
`restored` badge and can still be stopped from the panel; Settings stay locked
while at least one of them runs. **Stop takes the whole process tree**: a role
is a process-group leader, so Stop also kills the CP2K it runs. The container
must be created with `--init` (as `run.sh` does) so PID 1 reaps orphans.

The panel listens on **HTTPS :8443** and **HTTP :8080** (`WEBUI_PORT`; HTTP is
bound to `127.0.0.1` by default, `WEBUI_HTTP_BIND` changes that deliberately;
HTTPS binds `WEBUI_HTTPS_BIND`, default `0.0.0.0` inside the container and
published on the host according to `PANEL_BIND`). `run.sh` publishes the panel
on `PANEL_BIND=0.0.0.0` by default and prints a warning; set
`PANEL_BIND=127.0.0.1` for local-only (SSH tunnel). The certificate is created
on first start (`src/webserver/*.pem`, not in git) for `localhost`, `127.0.0.1`
and `WEBUI_TLS_SAN`. The language is English by default; **EN | RU** in the
header stores the choice in the `lang` cookie.

**Signing in is mandatory.** The administrator password is stored as a scrypt
hash in `results/webui.db` (never in clear text). On the first start it is
generated and written to `results/webui_admin_password.txt` (mode 600) —
deliberately not to the log; you can set your own with `WEBUI_ADMIN_PASSWORD`
before the first start. Change it on `/password` (link in the header); after a
change all sessions are invalidated. The session is an HttpOnly +
SameSite=Strict cookie for 12 hours; brute force is limited to 5 attempts per
minute per IP. Without a sign-in the API answers `401` and pages redirect to
`/login`. Passwords for wallets are at least 12 characters; wallet files are
encrypted with Argon2id + ChaCha20-Poly1305.

---

## What happens inside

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

In short: the **master** issues an unsigned template whose hash determines the
structure, base, payout and numerical CP2K profile; the worker checks the
template hash, payout and local limits, computes the draw to convergence and
sends a density file (`-RESTART.wfn`) instead of numbers. The master checks the
template hash, base window and draw (no DFT), then runs its own CP2K from that
density with **the exact profile from the template** and requires the SCF to
converge within **3 steps (OT)** or **6 steps (SMEAR)**. Only then is the state
stationary, and E/forces/gap/mag/dipole/charges are taken from the master's
run. Before uploading, the worker repeats the local check with the same step
limit: if the state is not stationary it continues the SCF from the same state
(`eps_scf/10`, `max_scf` doubled, one retry) and only then submits; a state
that still fails is reported as an SCF failure instead of being rejected after
upload. A run that reaches `max_scf` without converging is continued from its
state with `max_scf` doubled; a flat SCF tail is not treated as divergence (only
a growing residual is). The local SCF ladder (baseline OT DIIS → OT DIIS
FULL_ALL → SMEAR preparation → OT CG → consensus polish, each with a share of
the template deadline) never changes the block physics: the final state is
always verified with the exact template profile.

**The own worker on the same computer.** A worker talking to a master over
loopback (127.0.0.1 / ::1 — the same computer or container) is the master's own
worker: its requests have priority (it does not wait for a verification slot,
is not refused as busy, and its queued results are assembled into blocks
first), and its result is accepted at once WITHOUT a second CP2K run — the
block is built from the worker's complete DFT result (energy, forces, gap,
magnetic moment, physical observables and the uploaded state). The block still
passes `verify_block` before it is published. Workers on other machines are
not trusted: the master re-runs CP2K from their state. An old worker that
sends no complete DFT result also goes through the regular CP2K verification.

Results with the CP2K WAVELET
boundary warning (`Density non-zero on the edges of the unit cell`) are
rejected even though CP2K exits with code 0 — with a too-small cell the numbers
are meaningless.

Details: [whitepaper](doc/en/WHITEPAPER.md), [consensus rules](doc/en/CONSENSUS.md).

---

## Parameter reference

Everything that can be configured: launch arguments, `config.json`, environment
variables, CLI and API. If you only change the element and the size policy,
`config.json` or the panel is enough.

### run.sh

| Flag | Meaning |
|---|---|
| `--cpu` / `--gpu` | which image to run (CPU by default) |
| `-d`, `--detach` | in the background (otherwise an interactive shell) |
| `-w`, `--worker` | worker node: needs `WORKER_REWARD_ADDRESS`; the panel also starts |
| `-n`, `--name NAME` | container name: `cp2k-mace-<cpu\|gpu>-NAME` (default `cp2k-mace-cpu`) |
| `--port PORT1` | host port for the web panel (default 8443) |
| `--port2 PORT2` | host port for the master API (default 8000) |
| `--master-host HOST` | master address for the worker (default `host.docker.internal`) |
| `--no-pull` | do not pull the image before starting |
| `--prune` | remove dangling images after start |

With `-d` the container starts the panel and every role that has a **reward
address**: `MASTER_REWARD_ADDRESS` and `WORKER_REWARD_ADDRESS` (no wallet, no
password). Legacy wallet mode via `MASTER_WALLET`/`MASTER_PASSWORD` and
`WORKER_WALLET`/`WORKER_PASSWORD` is still supported; its latest key address
becomes the payout address. `WORKER_MASTERS` defaults to
`http://127.0.0.1:8000` inside the container (or `http://$MASTER_HOST:$PORT2`
from `run.sh`); on a separate worker server pass `--master-host HOST` or
`WORKER_MASTERS`. Credentials are passed through a temporary 0600 env file, not
`-e`; roles started this way are adopted by the panel with the "started outside
the panel" badge and can be stopped there (Stop signals the role and its CP2K).
Their passwords stay in the container environment (`docker inspect`).

Host environment (read by `run.sh`): `PANEL_BIND` (default `0.0.0.0`),
`MASTER_API_BIND` (default `0.0.0.0`), `MASTER_BIND` (inside the container,
default `0.0.0.0`; `127.0.0.1` = loopback only), `SHM_SIZE` (default `512m`),
`WEBUI_ALLOW_UPDATE`, `ALLOWED_SIGNERS_FILE`, `UPDATE_REQUIRE_SIGNED`,
`RESTART_POLICY` (default `unless-stopped`; `no` to override).

### Master CLI

```bash
python3 src/master/main.py --port 8000 --reward-address dft1... \
    --peer http://127.0.0.1:8001 --results-dir /workspace/results2
```

| Flag / env | Default | Meaning |
|---|---|---|
| `--port` | `port` from `config.json`, else 8000 | HTTP API port |
| `--reward-address` / `MASTER_REWARD_ADDRESS` | — | **default mode**: a `dft1...` address that receives the master's block share; no wallet, no password |
| `--wallet` / `MASTER_WALLET` | — | legacy wallet mode: a wallet name; its latest address becomes the reward address |
| `MASTER_PASSWORD` | console prompt | wallet password — legacy wallet mode only |
| `--peer URL` (repeatable) / `MASTER_PEERS` | empty | other masters to sync with |
| `--results-dir` / `MASTER_RESULTS_DIR` | `results` | chain, wallets, logs |
| `--wallet-dir` | `<results>/wallets` | wallet files; a second CLI master may point it at the first one's store |
| `MASTER_ADMIN_TOKEN` | empty | token for the **remote** admin API; empty = localhost only |
| `MASTER_BIND` | `0.0.0.0` | bind address; `127.0.0.1` = loopback only (no encryption needed) |

Remote admin: `POST`/`GET /admin/*` with header `X-Admin-Token`; the master
port is plain HTTP, so for remote administration use an SSH tunnel
(`ssh -L 8000:127.0.0.1:8000 host`) or a VPN — otherwise the token travels in
clear text. `master-cli.py --allow-plaintext` is required for a non-local HTTP
URL.

### Worker CLI

```bash
python3 src/worker/template_worker.py --name worker1 --reward-address dft1... \
    --master http://127.0.0.1:8000 --master http://127.0.0.1:8001
```

| Flag / env | Default | Meaning |
|---|---|---|
| `--name` | generated | process label and node identity (`node/worker-<name>.json`); the panel assigns a stable name |
| `--reward-address` / `WORKER_REWARD_ADDRESS` | — | **default mode**: the `dft1...` address the block reward goes to; no wallet |
| `--wallet` / `WORKER_WALLET` | — | legacy wallet mode: its latest address is the payout address; registration proves ownership |
| `WORKER_PASSWORD` | console prompt | wallet password — legacy wallet mode only |
| `--master URL` (repeatable) | `http://127.0.0.1:8000` | masters; the first is primary; also `WORKER_MASTERS` (comma-separated) |
| `--retry-delay` | `10` | pause between registration attempts, seconds |
| `WORKER_RESULTS_DIR` | `results_dir` from `worker.json` | results root (its wallet/outbox/status) |

Execution settings come from `src/worker.json` (env wins: `CP2K_CMD`,
`WORKER_LAUNCHER`, `WORKER_MPI_RANKS`, `WORKER_OMP_THREADS`, `WORKER_PRINT_LEVEL`,
`WORKER_RESTART_EACH_SCF`, `WORKER_CP2K_TIMEOUT`,
`WORKER_TEMPLATE_DEADLINE`). The
worker **does not listen on a port**; it is a client. It registers with a
one-time nonce proof (node key, or the wallet key in wallet mode), gets a
session, sends `GET /heartbeat` every 30 s and asks for templates from any
master in its list. A finished result goes into a persistent local outbox; if
the answering master is busy, unreachable or refuses for a transient chain
reason, the worker offers the same result to the next master without
recomputing CP2K (each master gets its own state upload ticket/session). A
worker reloads `worker_trust.json` without a restart. Available masters are
gossiped through the masters and `worker-cli.py trust list/rekey`; the Worker
tab lists pins and lets the operator confirm a rebuilt master's new key.

### src/config.json

The master's file, format `{"key": {"value": ..., "help": "..."}}`; the panel
shows the same keys with their `help` texts. Print all help at once:

```bash
python3 -c "import sys; sys.path.insert(0,'src'); import config_loader; \
  config_loader.Config.load('src/config.json').print_help()"
```

| Key | Meaning |
|---|---|
| `enable_templates` | accept and issue v30.1 job templates; `true` is the only acceptance path (kept for compatibility) |
| `auto_snapshot` | at startup build the UTXO index from a peer `/utxo/snapshot` instead of replaying, only at a block CP2K-verified on this node; mismatch falls back to replay; needs 1000+ blocks |
| `dim_policy` | `auto` (alternate 3D/2D by height, fall back to 3D if 2D does not fit the cell) / `3d` / `2d`. Node setting, not consensus: `dim` is in the template hash |
| `template_geometry_version` | generator for **new** templates: `8` (default; compact bounded sampler, cells ~12–15 Å) / `7` (v30.1 scatter sampler) / `9` (fragment-mode v9, opt-in: all nodes must accept 9). Peers verify blocks with `geom_version` 7, 8 and 9 |
| `cp2k_profile` | numerical CP2K profile written into v32 templates and the block header; must pass `consensus.profile_valid` (PBE-D3(BJ), cutoff 600..800, rel_cutoff 50..100, eps_default ≤ 1e-10, eps_scf ≤ 1e-5, box_padding 5..12, min_cell_size 12..24, whitelisted OT keys, or validated SMEAR solver: `smear_temperature` ≤ 300 K; SMEAR energy includes −T·S). Default: consensus `CP2K_PROFILE` |
| `system` | `{name, composition, atom_diameter}` — system name (`results/<name>` and header `system`), formula unit, draw scale (`min_dist = diameter`, `max_dist = 2*diameter`; header `atom_diameter` is the canonical draw-derived value) |
| `language` | `en` or `ru` (also `CP2K_LANG`; panel stores the cookie) |
| `charge` | total system charge, part of the block header |
| `multiplicity` | legacy field, ignored for template blocks: consensus derives multiplicity `2S+1` from composition, chemistry, charge and `n` (`protocol/spin.py`) |
| `port` | master HTTP port when `--port` is not given; the panel uses it as the default port |
| `peers` | other master URLs, e.g. `["http://127.0.0.1:8001"]`; default: `http://94.249.197.247:8000`, `http://5.175.217.57:8000` (bootstrap peers of the live network); also `--peer` and `MASTER_PEERS` |
| `trusted_masters` | IP addresses (or host names) of masters whose CP2K verification claim is trusted: blocks they mark as CP2K-verified are marked verified here without a local CP2K run. Local policy, not consensus; empty by default; editable in the panel |
| `verbose_cp2k` | print key CP2K lines of the **master** in real time (the worker has its own `verbose_cp2k`) |
| `cp2k_timeout_sec` | timeout of one master verification run, seconds (not consensus) |
| `task_timeout_sec` | hard limit on holding a task/template by a worker, seconds; must exceed `cp2k_timeout_sec`; normally a task returns after 3 minutes without a heartbeat |
| `cluster` | node policy, not consensus: `preset` (`auto`/`desktop`/`gpu`/`cluster`, informational — the master reads only the resulting numbers), `limits`, `execution`, `help` |
| `cluster.limits.*` | see the table below |
| `cluster.execution.*` | `mpi_ranks` (>1 uses mpirun/srun), `omp_threads` (0 = auto cores/ranks), `print_level` (`LOW`/`DEBUG`) — local execution, never in a block |

`cluster.limits` (help texts match the panel/config):

| Key | Default | Meaning |
|---|---|---|
| `max_registered_workers` | 200 | worker records kept in memory; raise for a cluster (1000+) |
| `max_workers_per_address` | 8 | workers one wallet/address may run on this master (0 = no per-wallet cap; node cap still applies) |
| `reg_limit_per_ip` | 60 | registration requests (challenge + register) per minute per IP; raise behind NAT |
| `verify_max_concurrent` | 0 | simultaneous CP2K verifications; 0 = auto `min(cores/8, RAM_GB/7)` (one run at n=2 ≈ 6.5 GB) |
| `verify_quota_per_hour` | 40 | normal acceptances per worker per hour (its own tasks) |
| `ready_quota_per_hour` | 12 | ready acceptances per worker per hour (frames computed for another master) |
| `ready_quota_total_per_hour` | 60 | hourly acceptance budget of the whole node (both paths) |
| `ready_quota_per_ip_per_hour` | 24 | hourly acceptance quota per IP (0 = unlimited; trusted network or one NAT) |
| `new_key_ready_per_hour` | 2 | ready acceptances/hour for a key with no accepted history (Sybil budget) |
| `new_key_verify_per_hour` | 2 | normal acceptances/hour for a key with no history |
| `new_key_total_per_hour` | 15 | total hourly budget of new keys on the node |
| `new_key_ip_per_hour` | 4 | acceptances of new keys from one IP per hour |
| `tx_submit_per_min` | 60 | transactions accepted per minute per IP |
| `sig_per_min` | 20000 | signature checks per minute per IP (0 disables) |
| `chain_read_per_min` | 120 | `/chain/block` and `/chain/blob` requests per minute per IP |
| `peers_per_min` | 30 | `/peers` requests per minute per IP |

Worker acceptance history is kept in `results/workers_history.json`; if the
file is absent it is rebuilt from the chain headers (`worker_address`), so a
node restart or an old template block never turns an established worker into a
"new key".

> **What `config.json` must not contain.** The size schedule and dimension
> cycle are **protocol constants** in `src/dftnet/protocol/consensus.py`
> (`ATOM_SCHEDULE`, `DIM_CYCLE`). Two masters setting them differently would
> mint different block sizes at the same height — a fork. Changing the rule
> means a new protocol version and a new genesis. `dim_policy` only picks the
> subspace a template is drawn from; both dimensions are valid in one chain.

Hardware presets in the panel (Master → Settings) fill `cluster.limits` and
`cluster.execution` with values for a desktop, a GPU machine or a cluster; the
master ignores `preset` and reads only the numbers. `verify_max_concurrent`
auto means `min(cores/8, RAM_GB/7)`. `execution.mpi_ranks`,
`execution.omp_threads` (CPU threads) and `execution.print_level` are visible
and editable. Auto-detection (`/api/hardware`) shows the available cores
(affinity-aware), RAM, GPU and scheduler (SLURM/PBS/LSF/Kubernetes).

### src/worker.json

The worker's file: the master never reads it, and the worker never reads
`config.json`. Plain JSON (a value, or `{"value": ..., "help": ...}`). Edited
on the Worker tab → Settings; the same block has a Hardware section with
auto-detection and presets (desktop / GPU / cluster) that fill the launcher,
`mpi_ranks`, `omp_threads` and `restart_each_scf`. The worker reads changes on
its next start.

| Key | Default | Meaning |
|---|---|---|
| `cp2k.command` | `cp2k` | CP2K executable on this node (`CP2K_CMD` wins) |
| `cp2k.launcher` | `auto` | how CP2K is launched: `auto` directly (mpirun -np N when `mpi_ranks` > 1), `srun` (`srun -n N --cpus-per-task T`), `mpirun`/`mpiexec`, `aprun`/`jsrun`; a command that already starts with a launcher is not wrapped again (`WORKER_LAUNCHER` wins) |
| `cp2k.mpi_ranks` | 1 | MPI ranks (>1 means mpirun/srun) |
| `cp2k.omp_threads` | 0 | CPU threads (OMP) per rank (0 = auto: available cores / ranks) |
| `cp2k.print_level` | `LOW` | CP2K log verbosity (`LOW`/`DEBUG`) |
| `cp2k.restart_each_scf` | 10 | how often CP2K writes `-RESTART.wfn` so a stopped worker resumes from the saved state; 0 = CP2K default (20); `WORKER_RESTART_EACH_SCF` wins |
| `cp2k.preset` | `auto` | panel hardware preset name (`auto`/`desktop`/`gpu`/`cluster`, informational — the worker reads only the numbers) |
| `cp2k.cp2k_timeout_sec` | 86400 | timeout of one production CP2K run, seconds; raise for slowly converging systems |
| `cp2k.template_deadline_sec` | 5400 | how long one template run (SCF ladder + local check) may take, seconds; after 5 SCF steps the worker extrapolates the rate and cancels early only if the projected finish exceeds this full deadline (a rung past its phase share but within the deadline continues); local policy |
| `cp2k.data_dir` | `""` | directory with `BASIS_MOLOPT`, `GTH_POTENTIALS`, `dftd3.dat` (empty = auto: `CP2K_DATA_DIR`, `/opt/cp2k/data`) |
| `verbose_cp2k` | `true` | print SCF steps by default (Start checkbox overrides for one run) |
| `results_dir` | `results` | where this worker keeps frames, logs and state files, relative to the project root |

`max_scf` in a template profile is legacy consensus data kept for the block
format; it is not a worker stopping rule: a production run is limited by the
template deadline (projection), the stall/divergence guards and nothing else
(CP2K gets a non-binding internal MAX_SCF). Once the SCF has converged, the
fixed local restart check (and the eps/10 retry after a failed check) is the
tail of the run: the hard deadline moves out to 1.5x the deadline from the
template start so a converged state is not thrown away at the last moment; the
stall/rising guards and the relevance monitor stay active. After a WFN restart the projection
is skipped for the first 15 SCF steps, and the stall guard uses the eps_scf of
the current attempt (the 1e-6 retry, not the 1e-5 profile). The worker also
has local profile limits (`WORKER_ALLOWED_MINIMIZERS`, `WORKER_MAX_CUTOFF`,
`WORKER_MAX_BOX_PADDING`, `WORKER_MAX_MIN_CELL`): a template profile outside
them is refused locally before CP2K; the worker never changes the template
profile. `WORKER_SCF_LADDER=0`
disables the ladder fallbacks; `WORKER_ADAPTIVE_LADDER=0` disables the adaptive
first rung (default on: the worker reads `results/scf_stats.jsonl` and starts
a class with `ot_diis_full` instead of `baseline` when its own clean history
clearly shows baseline failing there; system failures and rows from before
the full-deadline cancel fix are ignored); `WORKER_SCF_STATS_FILE` changes the
JSONL stats path (default `results/scf_stats.jsonl`).

### src/wallet.json

The wallet's file: the master and the worker do not read it. Plain JSON (a
value, or `{"value": ..., "help": ...}`).

| Key | Default | Meaning |
|---|---|---|
| `results_dir` | `results` | where `wallets/`, `keys.db` and the chain live, relative to the project root |
| `element` | `null` | system opened by default (`null` = `system.name` from `config.json`) |
| `confirmations` | 5 | blocks a received **transfer** waits before the wallet spends it (coinbase mints mature in 30 blocks by consensus) |
| `masters` | `[]` | default master URLs when none are passed (`--master`) |

`--element`, `--confirmations`, `--master` and `--db` override the file;
`--set-confirmations N` writes `confirmations` to `src/wallet.json` (the panel
edits it on the Wallet tab).

### Environment variables

| Variable | Where | Meaning |
|---|---|---|
| `MASTER_REWARD_ADDRESS` | master, run.sh, panel | payout address for the master's block share; no wallet |
| `WORKER_REWARD_ADDRESS` | worker, run.sh, panel | payout address for the worker's block reward; no wallet |
| `MASTER_WALLET`, `MASTER_PASSWORD` | master (legacy), run.sh | wallet mode name and password |
| `WORKER_WALLET`, `WORKER_PASSWORD` | worker (legacy), run.sh | wallet mode name and password |
| `WORKER_NAME` | worker, run.sh | process/node label (default `worker1`) |
| `WORKER_RESULTS_DIR` | worker, run.sh | results root override |
| `WORKER_MASTERS` | worker, run.sh | comma-separated master list |
| `MASTER_HOST`, `MASTER_PORT` | run.sh / container | primary master address for the worker |
| `WORKER_CP2K_TIMEOUT`, `WORKER_TEMPLATE_DEADLINE` | worker | local stopping limits (seconds); not consensus |
| `WORKER_MPI_RANKS`, `WORKER_OMP_THREADS`, `WORKER_PRINT_LEVEL` | worker | local CP2K execution (override `worker.json`) |
| `WORKER_MASTER_QUARANTINE_FAILS`, `WORKER_MASTER_QUARANTINE_SEC` | worker | after this many failed pings a master is quarantined for this many seconds (default 3 and 300): the worker stops asking it, registering on it and uploading states |
| `CP2K_CMD`, `CP2K_DATA_DIR` | worker | CP2K executable and data directory |
| `MASTER_PEERS` | master | comma-separated peers |
| `MASTER_RESULTS_DIR` | master | results directory |
| `MASTER_BIND` | master | bind address inside the container (default `0.0.0.0`) |
| `MASTER_ADMIN_TOKEN` | master, master-cli | token for the remote admin API |
| `MASTER_VERIFY_CONCURRENCY` | master | overrides `cluster.limits.verify_max_concurrent` |
| `MASTER_MAX_WORKERS`, `MASTER_MAX_WORKERS_PER_ADDRESS`, `MASTER_REG_LIMIT_PER_IP` | master | limit overrides |
| `MASTER_VERIFY_QUOTA_PER_HOUR`, `MASTER_READY_QUOTA_PER_HOUR`, `MASTER_READY_QUOTA_TOTAL_PER_HOUR`, `MASTER_READY_QUOTA_PER_IP` | master | acceptance quota overrides |
| `MASTER_NEW_KEY_READY_PER_HOUR`, `MASTER_NEW_KEY_VERIFY_PER_HOUR`, `MASTER_NEW_KEY_TOTAL_PER_HOUR`, `MASTER_NEW_KEY_IP_PER_HOUR` | master | new-key quota overrides |
| `MASTER_TX_PER_MIN`, `MASTER_SIG_PER_MIN`, `MASTER_CHAIN_PER_MIN`, `MASTER_PEERS_PER_MIN` | master | request rate overrides |
| `MASTER_STATE_QUOTA_BYTES_HOUR`, `MASTER_STATE_QUOTA_PER_IP_HOUR`, `MASTER_STATE_QUOTA_TOTAL_HOUR`, `MASTER_INCOMING_MAX_BYTES` | master | state upload quotas/size |
| `MASTER_MPI_RANKS`, `MASTER_OMP_THREADS`, `MASTER_PRINT_LEVEL` | master | local CP2K execution of verification runs |
| `MASTER_PEER_VERIFY_PER_HOUR`, `MASTER_PEER_VERIFY_PER_PEER` | master | peer block recomputation budgets (defaults `max(6000, REORG_MAX_BLOCKS)`, `600`) |
| `MASTER_REORG_DEADLINE_SEC`, `MASTER_REORG_DEEP_DEADLINE_SEC` | master | reorg apply/deep-check deadlines |
| `MASTER_PUSH_RETRY_SEC` | master | retry period of a failed push round |
| `MASTER_TX_GOSSIP`, `MASTER_TX_GOSSIP_FANOUT`, `MASTER_TX_PULL`, `MASTER_TX_PULL_INTERVAL`, `MASTER_TX_PULL_REFUSED_TTL` | master | mempool sync (`0` disables push/pull) |
| `MASTER_VERIFY_FULL=1` | master | force a full chain check at startup |
| `CP2K_ALLOW_BUILD` / `MASTER_ALLOW_BUILD` / `WORKER_ALLOW_BUILD` | all | allow a CP2K build digest (or `*`); reports/warnings only |
| `CP2K_LANG` | master, worker, panel | message language `en`/`ru` (overrides `config.json`) |
| `MASTER_URL` | master-cli | master address (default `http://127.0.0.1:8000`) |
| `WEBUI_PORT`, `WEBUI_HTTP_BIND`, `WEBUI_HTTPS_BIND` | panel | HTTP port (8080), bind addresses |
| `WEBUI_ADMIN_PASSWORD` | panel, run.sh | admin password when the panel database is created (first start) |
| `WEBUI_ALLOW_UPDATE`, `ALLOWED_SIGNERS_FILE`, `UPDATE_REQUIRE_SIGNED` | run.sh | signed-tag update controls |
| `PANEL_BIND`, `MASTER_API_BIND`, `RESTART_POLICY`, `SHM_SIZE` | run.sh | host publishing and container policy |

### master-cli.py / worker-cli.py

```bash
python3 src/master/master-cli.py status          # state, queue, workers
python3 src/master/master-cli.py queue           # raw /queue-status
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

`master-cli.py` options: `--url` (default `http://127.0.0.1:8000`), `--token`,
`--timeout`, `--allow-plaintext` (required for a non-local HTTP URL).
Changeable at runtime: `verbose_cp2k`. `atom_diameter`, chemistry, charge and
the system are chain properties — change them only before the first block (a
different system/chemistry/charge is another chain). `confirmations` lives in
`src/wallet.json` (a **wallet** setting, not consensus).

```bash
python3 src/worker/worker-cli.py --results-dir results trust list
python3 src/worker/worker-cli.py --results-dir results trust rekey \
    --url http://host:8000 --confirm
```

**Sealed channel of the wallet (X25519 + TOFU).** The wallet reads masters
through the same sealed envelope as workers and peers: its own X25519 node key
lives in `results/node/wallet.json` (0600, not derived from a wallet seed) and
each master's key is remembered on first contact in `results/wallet_trust.json`
(TOFU, like `known_hosts`). A changed master key is refused (`SecureError`),
never downgraded to plaintext; to re-pin, delete the entry from
`wallet_trust.json` or put the master's key from `/admin/node-keys` (its
`x25519:...` fingerprint is shown on the panel's Node keys card). The very first
contact is TOFU: compare the master fingerprint out-of-band when first-use MITM
matters. A master without `/secure/hello` (old build, 404/405/501) is read in
plaintext until a pin exists; once pinned, no downgrade is possible.
`webwallet.py info` returns the `transport` block (`sealed`, `trust_file`,
`node_key_file`, `pins`).

### wallet.py / webwallet.py

```bash
# list wallets (names only)
python3 src/wallet/wallet.py --list

# create a wallet: name + password (12+ characters, asked twice)
python3 src/wallet/wallet.py --create master --password-stdin

# open a wallet: addresses, balances, transactions with confirmations
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master

# summary / numbers / unspent / tx / address / new address
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --info
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --balance
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --unspent
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --tx <txid>
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --address <address>
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --new-address

# wallet store backup (no password needed), rename, change password
python3 src/wallet/wallet.py --backup ~/wallets-backup
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --rename main
python3 src/wallet/wallet.py --wallet master --change-password

# sign / verify text with the key of an address (--address or the latest)
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --sign-message "hello"
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --verify-message "hello" --signature <hex>

# another chain (system): results/<element>
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --element Fe

# confirmations for transfers -> src/wallet.json
python3 src/wallet/wallet.py --set-confirmations 5

# transfer in DFT to one or several masters
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master \
  --send-to <address> --amount 5 --master http://127.0.0.1:8000

# policies: 2-of-3 multisig, vesting (timelock), full policy JSON, HTLC claim
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master \
  --multisig 2:KEY1,KEY2,KEY3 --amount 10 --master http://127.0.0.1:8000
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master \
  --send-to <address> --lock-until 100000 --amount 5 --master http://127.0.0.1:8000
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master \
  --policy-json '{"type":"or","branches":[{"type":"hashlock","hash":"<SHA256(preimage)>","inner":{"type":"p2pkh","address":"<buyer>"}},{"type":"timelock","not_before":100000,"inner":{"type":"p2pkh","address":"<seller>"}}]}' \
  --amount 10 --master http://127.0.0.1:8000
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet buyer --amount 10 \
  --preimage <32 bytes hex> --spend <TXID>:<VOUT> --master http://127.0.0.1:8000

# JSON adapter used by the panel
python3 src/wallet/webwallet.py list
WEBUI_WALLET_PASSWORD='your-password' python3 src/wallet/webwallet.py info --name master --master http://127.0.0.1:8000
python3 src/wallet/webwallet.py tx --txid <txid> --master http://127.0.0.1:8000
```

`webwallet.py` commands: `list`, `create`, `import` (BIP39 phrase), `recovery`,
`info`, `send`, `passwd`, `tx`, `newkey`, `chains`; `--results-root` overrides
the results directory; `--password`/`--phrase` on argv are visible in `ps`, so
the panel uses the environment-value options `--password-env`/`--phrase-env`.

### Master HTTP API

| Method and path | Purpose |
|---|---|
| `POST /register-challenge` (GET/POST) | one-time nonce to prove a worker key |
| `POST /register-worker` | register: nonce signature → `worker_id`, `session` (`GET` answers `410`) |
| `POST /get-template` | ask any master for a template (session required) |
| `POST /submit-state` | streaming upload of `-RESTART.wfn` with a one-time ticket or loopback; returns `sha256` |
| `POST /submit-template-result` | submit template + state hash (session required) |
| `POST /template-status` | is this template still worth computing: stale base, floor, quota (session required, read-only) |
| `GET /heartbeat` | worker heartbeat (session required) |
| `POST /state-ticket` | one-time state upload ticket (encrypted request) |
| `GET /queue-status` | template pool summary: queued results, live offers, workers |
| `GET /work/height` | public status: element and chain height (does not register) |
| `GET /secure/hello` | node public key with self-signature |
| `GET /peers`, `GET /get_masters` | public master address lists for gossip |
| `POST /tx/submit` | accept a signed transaction into the mempool |
| `GET /tx/mempool`, `GET /tx/by-id/{txid}` | txids; bodies by id (`full=1` only from loopback) |
| `GET /chain/height`, `/chain/header/{seq}`, `/chain/block/{seq}`, `/chain/blob/{sha}` | chain synchronisation |
| `GET /chain/forks` | competing branches view |
| `POST /chain/announce`, `POST /chain/push` | new-block announce; a peer pushes a block with its state (encrypted) |
| `GET /utxo/snapshot`, `GET /utxo/proof` | unspent set of a height and inclusion proofs (checked against `utxo_root`) |
| `GET /health`, `GET /metrics` | loopback-only health JSON and Prometheus metrics |
| `GET /admin/status`, `GET/POST /admin/config`, `GET /admin/verified` | state, settings, verification strip |
| `GET/POST/DELETE /admin/peers`, `GET /admin/trust`, `POST /admin/trust/rekey` | peers and pinned transport keys |
| `POST /admin/pause`, `POST /admin/resume`, `POST /admin/sync` | task issuing and sync control |
| `GET /admin/keys`, `POST /admin/keys/new`, `POST /admin/passwd` | master keys and password |
| `GET /admin/balances`, `GET /admin/chain` | balances and chain verification |

### Ports

| What | Port | Who listens |
|---|---|---|
| Master API (queue, blocks, transactions) | 8000 | `src/master/main.py` |
| Web panel HTTPS / HTTP | 8443 / 8080 | `src/webserver/index.js` |
| Worker | — | listens on nothing, outgoing only |

---

## Protocol rules in brief

The full rules are in [CONSENSUS.md](doc/en/CONSENSUS.md) and
[FORMAT.md](doc/en/FORMAT.md); the constants live in
`src/dftnet/protocol/consensus.py`:

- **Block 1** is the deterministic consensus genesis (no DFT, no state, no
  coinbase, fixed `GENESIS_NONCE`/`GENESIS_TIME`, config-derived system,
  composition, chemistry, charge, multiplicity, diameter). Every later block is
  a **template block** with `template_hash`, `base` and `worker_address` in the
  header; block 1 has 23 header fields, a template block adds those three (26).
- **Template** (unsigned, anyone may issue one): `{version: 3, system,
  composition, dim, n_atoms, nonce, base_id, worker_address, geom_version,
  cp2k_params, template_hash}`.
  `template_hash = sha256("cp2k-template-v1\0" + Wire(body))`,
  `seed = int(sha256("cp2k-template-seed-v1\0" + template_hash bytes))`.
  `base` must be an ancestor within `TEMPLATE_WINDOW_BLOCKS = 10`.
- **Geometry** is the deterministic draw of the template seed (`geom_version`
  7 scatter, 8 compact bounded — default, 9 fragment-mode opt-in). Coordinates
  are truncated to 1e-3 Å; the header `atom_diameter` is the canonical
  draw-derived string; the config `system.atom_diameter` sets the draw scale.
  Peers and masters check the WAVELET boundary warning and reject a result with
  non-zero density at the cell edge.
- **CP2K profile** is part of the template hash and header, validated by
  `consensus.profile_valid`: Hamiltonian fixed (PBE-D3(BJ), basis/potential
  from chemistry), quality floor and bounded solver keys; a validated final
  SMEAR solver is allowed (`smear_temperature` ≤ 300 K, finite-temperature
  energy includes −T·S). Verification re-runs CP2K from the submitted state:
  **3 SCF steps for OT, 6 for SMEAR**.
- **Money**: UTXO, integer base units (`1 DFT = 1 000 000` units), hybrid
  Ed25519 + ML-DSA-65, bech32 `dft1...` addresses, `forkid = block_id(block 1)`
  in every transaction. `COINBASE_VALUE = 50 000 000` per block: exactly
  `REWARD_VALUE = 25 000 000` as plain `p2pkh` to `worker_address`, and at most
  one other output with the rest plus fees to the assembler (if
  `worker_address` is also the assembler, the block carries two outputs to it:
  reward + remainder). Coinbase maturity is 30 blocks. Policies:
  `p2pkh`, `m_of_n` (≤15), `timelock`, `hashlock`, `or` (≤4 branches, at most
  one `or` per path). `utxo_root` is a Patricia-trie commitment of the UTXO set
  after each block; snapshots and proofs check against it. `state_path` must be
  exactly `blobs/<state_sha256>.wfn` (checked in the header schema, so push and
  structural sync cannot write a block that fails a deep verify).
- **Acceptance quotas** are node policy (see `cluster.limits`): per worker,
  per IP and per node; new keys have a small pool until they have accepted
  history. Live offers of a new key are bounded too (1 per worker, 2 per
  payout address, 4 per IP, 16 new-key offers on the node; oldest evicted).
  History is trusted by the published address only for a wallet-proven payout;
  a pool claim is keyed by its node identity. Template blocks feed
  `workers_history.json`, rebuilt from the chain if missing; a pool node's
  payout binding and count live in the sidecar `results/workers_bindings.json`,
  so losing the main history file does not turn it into a new key.
- **Fork choice** uses only **CP2K-verified work** `sum n_atoms³` above the
  common ancestor; a tie keeps the first-seen branch. A reorg deep pass checks
  the **last 30 branch blocks first (ascending)**, then older blocks at random,
  accumulating only CP2K-verified work; as soon as it strictly exceeds our
  verified work the branch is applied early (only the checked heights are
  marked verified) and verification **does not stop**: the lazy verifier
  continues with the rest of the tail (newest first) and random older blocks
  until every block is checked. The old verified branch is saved in
  `rollback.json` and restored if a later check proves the new branch fake;
  once the adopted chain is verified above the fork (or its verified prefix
  already carries at least the saved branch's work - the same rule the
  rollback uses), the saved copy is dropped: the active chain is the
  remembered verified one.
  Newborn/stale resets (long branch > 64 blocks, or a stale head) are a
  separate path: the WHOLE branch is structurally prechecked (headers,
  transactions, coinbase rules, UTXO, utxo_root, novelty/base window), then a
  structural proof (1/8 blocks) and the last 30 blocks must pass CP2K before
  the reset. The CP2K pass requires exactly the prechecked bytes for each tail
  block: a peer that swaps the branch between the precheck and the tail pass
  is rejected before CP2K.
- **Fast sync** accepts structurally valid blocks without `.wfn`; the status
  lives in `results/<system>/dft_status.json`. The lazy verifier pool
  (`verify_max_concurrent`) checks the tail window (newest first), then random
  older blocks; the head and the last 30 must be verified before templates are
  offered. A proven unverifiable block rolls the unverified tail back.
- **Checkpoints** (`dftnet/chain/checkpoints.py`) pin a `(height, block_id)`
  prefix shipped with the software (local policy, not consensus: it never
  enters a block or a hash). A new master checks every block hash and `prev_id`
  link from block 1 up to the checkpoint height and, when all match, trusts the
  prefix without CP2K and without its `.wfn` files. A block at a pinned height
  with another id is refused. The built-in rows pin the v32 Cu chain at blocks
  416 and 780.
- **Trusted masters** (`config.json -> trusted_masters`, editable in the panel):
  IPs of masters whose CP2K claim is trusted locally. A master stamps a block
  it verified with CP2K (`X-CP2K-Verified: <block_id>` on `/chain/block`,
  `verified=<block_id>` on push); a receiver that lists the source IP marks the
  block verified without running CP2K. The header is sent only for the exact
  `block_id` verified by CP2K here (not `checkpoint`/`trusted:*`); the genesis
  counts as verified and a legacy chain without `dft_status.json` claims its
  blocks. A reverse proxy in front of port 8000 must pass `X-CP2K-Verified`
  through. Empty by default; local policy, not consensus. When the claim
  arrives while this node is still recomputing the same `block_id` with CP2K
  (lazy verification), the local CP2K process is force-stopped (`verify_cancel`,
  the child is killed); a claim for another `block_id` at the same height does
  not touch the running verification.
- **Node health warnings**: `/admin/status -> warnings` feeds a red banner at the
  top of the panel. (1) Low RAM: the node's RAM (swap is not counted) is below
  the conservative need of one verification of the largest recent block (about
  `(3 + 0.35·n) GB · 1.2` at 600 Ry) - such a node kills 23-atom blocks with
  OOM/timeout forever. (2) Wait for trust: after 3 local system failures
  (SIGKILL/OOM, timeout) of the SAME block the lazy verifier never starts CP2K
  for it again (`wait_trust` in `dft_status.json`); the block waits for a CP2K
  claim of a trusted master, and the task gate stays closed until the claim
  arrives. The reorg deep pass accepts a trusted master's claim per exact
  block (`/chain/block-meta`), recorded as `trusted:*` (not as a local CP2K
  claim); `branch_backup.pending()` counts only heights above the fork, and a
  tail that fails only with system errors does not block a heavier reorg for
  ever.
- **Secure panel/exchange channel**: a wallet/exchange panel talks to the
  master with the same signed envelope (`X-Secure: 1`) and pins the master key
  from `/secure/hello` (TOFU, re-pin refusal as for peers). The master
  publishes its transport fingerprints on `/admin/node-keys` (and
  `master-cli.py node-keys`). The operator lists the panel's static X25519
  public key in `config.json -> secure_clients`; that key may call only the
  read-only routes (`/secure/hello`, `/chain/height`, `/chain/header/{seq}`,
  `/chain/block-meta/{seq}`, `/chain/block/{seq}`, `/chain/blob/{sha}`,
  `/tx/mempool`, `/tx/by-id/{txid}`, `/utxo/snapshot`, `/utxo/proof`,
  `/peers`) and gets its own byte budget instead of the per-IP limit.
  `/chain/block-meta/{seq}` returns `{seq, block_id, cp2k_verified, size,
  sha256}` without downloading the zip; `/chain/header/{seq}` also carries
  `cp2k_verified`. The encrypted response keeps an `h` header map, so
  `SecureResponse.headers` exposes `X-CP2K-Verified`. Blocks, their
  headers and the mempool are public: `/chain/header/N`, `/chain/block/N`,
  `/chain/block-meta/N`, `/tx/mempool` and `/tx/by-id/TXID` are readable in
  plaintext from any address — a wallet syncs the chain and sees pending
  transactions without encryption. Outside a sealed channel `X-CP2K-Verified`
  is stripped and `cp2k_verified` is false in JSON. `require_secure_reads`
  defaults to **false**; `true` is opt-in hardening: 426 from non-loopback
  clients for the mempool routes `/tx/mempool` and `/tx/by-id`.
- **Transport** is encrypted off loopback: per-node X25519 key in
  `<results>/node/` (not derived from a wallet), X25519 → HKDF-SHA256 →
  AES-256-GCM with AAD and replay window. Keys are pinned on first contact
  (TOFU); rebuilt peers are re-pinned explicitly. `/submit-state` is the only
  streamed path without an envelope and is protected by a one-time ticket or
  loopback. The `cryptography` package is required; off loopback the master
  fails closed if encryption is unavailable.

---

## Project layout

```text
cp2k-mace-project/
├── Dockerfile                 # CP2K + Python + Node + MACE (build pinned)
├── Makefile                   # build/publish images, tests, audit, ratchets
├── run.sh                     # container launcher (Docker)
├── panel.sh                   # start/stop/restart the panel only
├── scripts/                   # container_start.sh, panel_update.sh, merge_local_settings.py, backup.sh, publish.sh
├── README.md / README_RU.md   # this reference, English / Russian
├── src/
│   ├── dftnet/                # layered package (imports go one way)
│   │   ├── core/              # money, reason codes, identity, net policy, logs
│   │   ├── protocol/          # wire canon, consensus, crypto, tx, block, template, geometry*, spin, genesis
│   │   ├── chain/             # blocks (zip), UTXO, fees, Patricia commitment, SQLite index; -m dftnet.chain
│   │   ├── transport/         # secure envelope, HTTP client, node identity
│   │   ├── wallet/            # keys, store, file, settings, operations, panel adapter
│   │   ├── worker/            # CP2K input/verify/run, SCF ladder, client, template runner/outbox
│   │   └── master/            # templates/service, verification, blocks, workers, sync/reorg/forks, push, lazy verify, http/
│   ├── master/                # main.py, startup.py, master-cli.py
│   ├── worker/                # template_worker.py, worker-cli.py
│   ├── wallet/                # wallet.py, webwallet.py
│   ├── webserver/             # web panel (Express + EJS), i18n, static pages
│   ├── locales/               # ru.json UI catalogue
│   ├── config.json            # master settings (with help)
│   ├── worker.json            # worker settings
│   └── wallet.json            # wallet settings
├── mace_pipeline/             # MACE: dataset, training, BFGS search, HTML report
├── test/                      # test_zero_trust.py, attack_suite.py, check_project.py, ratchets
├── doc/                       # bilingual reference (en/ and ru/)
├── results/                   # created automatically (not in git)
└── TODO.md
```

---

## Run scenarios

### Several workers on one machine

The panel can start as many workers as needed (no ports; shared directory) with
the same or different reward addresses. From the CLI:

```bash
WORKER_REWARD_ADDRESS=dft1... \
  ./run.sh -d --cpu --name worker1 --port 8444 --port2 8001 --worker
WORKER_REWARD_ADDRESS=dft1... \
  ./run.sh -d --cpu --name worker2 --port 8445 --port2 8002 --worker
```

For a worker on another server, `WORKER_REWARD_ADDRESS=... MASTER_HOST=10.0.0.5
./run.sh --gpu -d --worker`; the panel on its host can also start the worker
with the master address in the master list. More than one worker may share a
reward address: each is identified by its node key (`node/worker-<name>.json`)
and gets its own `worker_id`, session and template; the number per address is
capped by `max_workers_per_address`.

### Master on a remote server

```bash
# on the server: container and panel; start the master in the panel :8443
sudo ufw allow 8000/tcp && sudo ufw allow 8443/tcp
./run.sh --cpu --name master --port 8443 --port2 8000 -d
```

If the port is closed, tunnel it over SSH:
`ssh -L 8000:127.0.0.1:8000 user@server`, then use
`--master http://127.0.0.1:8000`. If the server lists other masters in `peers`,
it syncs the chain first after start; workers may be started right away — they
get "busy" and retry.

### Background and stopping

```bash
docker logs -f cp2k-mace-cpu            # container log
docker exec -it cp2k-mace-cpu bash      # get inside
./panel.sh status | stop | start | restart | logs 80
```

`panel.sh` stops only the panel; masters and workers started from the panel
survive a panel restart and are adopted again. `docker restart` stops the whole
container.

---

## MACE pipeline

Separate from the master: reads the chain → `train.xyz` → training → BFGS →
HTML.

```bash
python3 mace_pipeline/run_mace.py                      # everything
python3 mace_pipeline/run_mace.py --element Fe
python3 mace_pipeline/run_mace.py --skip-train --model path/to.model
```

Results are in `mace_output/`: `*_train.xyz`, `*_best_n*.xyz` (one best
structure per size), `*_best_minima.xyz` (those structures in one file — what
the page shows) and `structures.html`. The MACE tab in the panel shows an
**Open structures** link and serves only the configured `html_name` inside the
project (behind the panel session); the panel ships its own three.js (r160,
MIT) so the 3D scene works without the internet.

**Dataset, search and the report.** Works for any system of the network, not
only one element: the composition, charge and formula size come from the block
headers, n_atoms stays a multiple of the formula unit, and random starts use
the chemistry-aware geometry sampler (`protocol/geometry*`) with the real
species (element, oxide, salt, molecule). Training keeps each size's own
ground state (`multiplicity: "per_size"`). The search covers the chain's
sizes plus `search.extra_sizes` above them (default 3): the extrapolation band
is the point of a machine-learning potential (DFT cannot reach large
nanoparticles), so `search.n_atoms` also accepts a list such as
`[13, 55, 147]` (raise `max_n`). The dataset fine-tuned model is valid only
inside the trained sizes (on the tiny Cu set it collapsed at n=8..10 to
0.01-1.49 A); the extrapolation band is relaxed with the pretrained foundation
model (`extrapolation_model: "foundation"`, its energy shifted to the
formation-energy scale with its own isolated atom) and its rows are marked
**extrapolation** / **MACE-MP-0**. A relaxed geometry is checked with a
chemical-bond window (0.8..1.5 of the covalent-radii sum): fragmented or
collapsed minima are flagged and a sane one is preferred. Starts are the
chain's own clusters plus unbiased random ones from the same sampler (no
hard-coded symmetry templates). `search.count` is starts per size. The page
shows one best structure per size and a table: E, E/n, d_min, fmax, starts,
distinct minima, gap to the next isomer, Δ²E (peaks = magic numbers), the best
chain DFT frame, MACE−DFT per atom, CP2K(min) E/n, and the HOMO-LUMO gap and
magnetic moment. A "minimum" is the best of the starts, not a proof of the
global one; a row where BFGS hit the step limit is marked.

**Search (`mace_pipeline/search.py`).** Starts are relaxed with BFGS to a tight
`search.fmax` (default 0.015 eV/A). Then `search.global_moves` unbiased moves
explore around each start without templates: basin hopping (rattle/isotropic
scale), Langevin NVT annealing `md_steps` at `md_temperature_min..max` K
(500-1500 K) followed by BFGS, configuration exchange with another found
isomer, and (for compounds only) a species swap preserving composition/charge.
Every relaxed candidate is kept in `<system>_best_all_optimized.xyz`, all
distinct isomers (consensus fingerprint, `NOVELTY_DELTA_ANG`) in
`<system>_best_isomers.xyz` and `<system>_best_n<N>_isomers.xyz`; the report
still shows the lowest-energy sane one. `search.workers > 1` runs starts in a
process pool from a picklable calculator spec (MACE or ASE test calculators).

**Structure and diversity analysis (`mace_pipeline/analysis.py`).** The report
adds a diagnostic table and per-structure info lines for any composition:
bonds/coordination numbers, surface fraction (CN < 12 for metals, else CN <
max CN), common-neighbor analysis with local labels ico/fcc/hcp/other (a
label appears only when the actual topology matches: fcc 4,2,1; hcp 4,2,2;
ico 5,5,*), centrosymmetry normalized by the mean bond length squared,
2D/3D/connected shape, nearest-fingerprint distances to the chain and to the
reference archive (`<=0.1 A` = same structure marked `*`), the number and
energy range of distinct relaxed isomers, plus a stacked local-environment
chart. These are descriptive diagnostics only, not search constraints or
templates.

**Validation.** `python3 mace_pipeline/validate.py --element <system>`
checks the chain dataset (composition consistency, geometry sanity, per-size
multiplicity/dims, distinct fingerprints), evaluates the fine-tuned model on
`<system>_valid.xyz` (RMSE E/F by size and config type), compares our frames
with the 2017 reference archive (`--reference`, compact cache per element;
binding/gap/magnetic moment/geometry) and optionally runs an FCC bulk
lattice/cohesive check (`--bulk`, with the Cu PBE-D3BJ/PBE benchmarks from
Yang et al., JCTC 2025). `--json-out path` saves the full report; model and
reference sections are skipped cleanly when unavailable.

**Electronic structure of the final minimum.** MACE predicts only energy and
forces. With `final_dft.enabled` (on by default; the MACE tab checkbox is
checked by default and sends `--final-dft` / `--no-final-dft`) the pipeline runs
one CP2K single point + gap pass of the same consensus profile on each MACE
minimum: that gives the true HOMO-LUMO gap, magnetic moment, S² and energy of
the FINAL BFGS geometry (cached atomically by geometry hash in
`dft_final/<system>/`). The size limit is automatic: `max_atoms` is derived
from the dataset and final CP2K runs only for non-extrapolated sizes
(`n <= largest chain frame size`); `--final-dft-max N` can only lower it. If
CP2K fails on a relaxed structure, the report falls back to the best chain DFT
frame from before MACE training and marks that structure (info panel warning
and a `CP2K(min) failed - pre-MACE DFT shown` row flag). For large
nanoparticles (hundreds to thousands of atoms) a full CP2K single point is not
feasible; there the report leaves electronic structure as n/a or chain data —
energy and forces are what MACE provides (see Yang et al., J. Chem. Theory
Comput. 2025, 21, 8601, which studies Cu/Ag nanoparticles of 100-10,000 atoms
with the same PBE-D3BJ / DZVP-MOLOPT / GTH / gamma-point setup).

**Stop and one run at a time.** The MACE tab shows **Stop MACE** while the pipeline
is alive (including a process adopted from `/proc` after a panel restart); Start
and the form fields (`element/dir/model/out`) are locked, and `POST /api/mace/run`
refuses while another MACE runs. Stopping aborts the current stage; the next run
continues from the last written checkpoint.


**Pause.** The **Pause MACE** button (while the pipeline is alive) creates the
`mace_pause_<system>.flag` file in the output directory (`POST /api/mace/pause`).
The pipeline waits at the next boundary (before a search size, a final CP2K run
or a retry rung), and the running CP2K process is stopped with `SIGSTOP` and
continued with `SIGCONT` when the flag goes away; the paused time is not counted
against the CP2K timeout. Nothing is lost and the checkpoint is untouched; the
flag survives a pipeline restart (a deliberate operator pause is not silently
dropped). **Resume MACE** removes the flag.

**Final CP2K table and Retry.** The MACE tab shows "Final CP2K runs"
(`GET /api/mace/final`): n, status (completed / error / running / retrying /
interrupted / pending), time, the current rung and - for unfinished rows - the
CP2K step from its `.out` (`step 50/200`), even when the checkpoint does not
know about the running size yet. Rows come from the
checkpoint (`results[n].final`, `final_progress`, `current`). A non-converged
SCF (MAX_SCF reached without "SCF run converged") is now a failure
(`ok=false`), not a result. The same rule applies to old records without
`scf_converged` (a previous code could write them): on checkpoint load and
in the panel table they are checked against the CP2K project JSON/log
(`SCF run NOT converged`) and become failed rows with **Retry**. A failed row has a **Retry** button
(`POST /api/mace/retry`): the retry walks `final_dft.RETRY_LADDER` - restart
from the left `-RESTART.wfn` with the `FULL_ALL` preconditioner, CG with
`2PNT`, a smearing preparation (3000 K, `DIRECT_P_MIXING`, a density guess
only), the consensus OT from it, CG with `3PNT`, the consensus OT again; every
rung is bounded in steps and time and changes only the path to a stationary
state, not the Hamiltonian. When a pipeline is already running the request is
queued in `mace_retry_<system>.json` and drained by the running pipeline in its
final CP2K stage (before the next size and after the loop); when nothing runs
the panel starts `run_mace.py --retry-final N` (retry only, checkpoint kept,
report rebuilt).
**Checkpoint and resume.** The pipeline writes `mace_state_<system>.json`
atomically after every finished stage: trained model, each relaxed size, the
analysis, and each final CP2K result. The previous good state is kept as
`mace_state_<system>.json.bak`; if the main file is damaged the backup is used.
Starting the same pipeline again continues from the last completed stage
(search skips finished sizes, final CP2K skips finished sizes; a killed CP2K
run is repeated). Starting a new calculation from scratch (completed checkpoint
or changed dataset/search/model settings, or a fresh output) erases the
previous MACE results; the panel asks for confirmation with a warning that the
operation is long and erases previous results. An unfinished checkpoint is
resumed without erasing.

**By default it works without the internet.** The image contains the pretrained
**MACE-MP-0 (small)** (`/opt/mace-models/mace-mp-0-small.model`, 32.6 MB);
`mace_pipeline/config.json` points to this file and `"E0s": "average"`. A name
(`"small"`) would make MACE treat it as a foundation model and download both
the model and 10 000 Materials Project structures. A `.model` path means
multiheads finetuning, hence `--E0s "average"`. The dataset carries both
`energy`/`forces` and `REF_energy`/`REF_forces`. Your own model can be passed
in the panel "Ready model" field — training is skipped and BFGS runs on it.

If the model is missing in the image, download it once:

```bash
docker run --rm -v "$PWD":/workspace <image> bash -lc \
  'mkdir -p /opt/mace-models && curl -fsSL -o /opt/mace-models/mace-mp-0-small.model \
   https://github.com/ACEsuit/mace-mp/releases/download/mace_mp_0/2023-12-10-mace-128-L0_energy_epoch-249.model'
```

---

## Results, tests, diagnostics

```
results/<element>/<element>_all_data.xyz   # all accepted frames (energy + forces)
results/<element>/frames/*.xyz|*.json      # per-frame files + verification metadata
results/<element>/blocks/*.zip             # chain blocks
results/<element>/blobs/<sha>.wfn          # densities (deduplicated by content)
results/<element>/dft_status.json          # local CP2K verification status
results/<element>/rollback.json            # saved old branch (while new one is checked)
results/workers_history.json               # worker acceptance history (rebuilt from chain)
results/.wallet/                           # wallet chain/mempool caches (independent of local master)
logs/master.log                            # master log
logs/workers/worker_N.log                  # worker logs
logs/workers/status/<pid>.json             # live worker status (element/size)
logs/panel.log                             # panel log
logs/check_project.log                     # full check log
logs/processes/<id>.log                    # stdout/stderr of panel processes
```

```bash
python3 test/test_zero_trust.py        # offline logic tests, CP2K not needed
python3 test/attack_suite.py           # attack scenarios
python3 test/test_secure.py            # encrypted transport
python3 test/test_reorg_window.py      # tail-window order, early switch, lazy continuation
python3 test/test_scf_ladder.py        # SCF ladder, SMEAR profile, boundary warning
python3 test/check_project.py --no-cp2k
python3 test/check_project.py          # full check (modules + a real Cu2 run)
```

Expected on the current tree: `test_zero_trust.py` — 551/551,
`attack_suite.py` — 89/89, `test_secure.py` — 20/20,
`test_v301_service.py` — 59/59, `test_reorg_window.py` — 97/97,
`test_branch_rollback.py` — 43/43, `test_newborn_sync.py` — 37/37,
`test_push_sync.py` — 20/20, `test_scf_ladder.py` — 92/92,
`test_docs.py` — 100%; `ruff check src test` clean.
`python3 test/check_project.py --no-cp2k` — `PASS=95 WARN=0 FAIL=0`
(full with CP2K: `PASS=101 WARN=0 FAIL=0`, ~5 min in the test container — the real Cu2 CP2K run dominates).
Run the check with the default **Cu** system in `src/config.json`: the offline
suite builds Cu fixtures, so another element makes `test_zero_trust.py` fail by
construction. Run everything **inside the container** (it has CP2K, numpy,
fastapi, cryptography).

Signs of a healthy run in `logs/master.log`:
`1. state read: nao=..., columns=...` → `2. SCF converged in N steps` →
`3. E = ... eV (computed by the master)` → `PASS`.

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| The first run does not work | step by step: [QUICKSTART §10](doc/en/QUICKSTART.md#10-if-something-is-wrong-in-the-first-10-minutes) |
| The master stops at start with `chain is damaged: … no state file blobs/….wfn` | The chain has blocks without `.wfn` (structural sync), while `dft_status.json` still calls them verified, or the GC deleted blobs. The check demotes exactly those blocks (`state file is missing - verification re-queued`) and the lazy verifier re-downloads the state; the node starts. Do not delete `dft_status.json`. |
| `libcuda.so.1: cannot open shared object file` | GPU image without GPU/drivers: run with `--cpu` or install the NVIDIA Container Toolkit. |
| `Docker daemon not accessible` | `run.sh` adds the user to the `docker` group; sign in again. |
| `port is already allocated` | the host port is taken: `--port2 8002` or `--port 8445`. |
| The panel does not open | `./panel.sh status`; restart with `./panel.sh restart`; check `logs/panel.log`. |
| The master pays no reward | the template payout address failed validation or the worker has no accepted result yet — check the master log and the worker's outbox. |
| The worker finds no work | the master is busy syncing or has no open template quota (`busy`) — wait, or point the worker at another master. |
| The panel says "started outside the panel" | the role was started from the terminal/container; the panel sees and can stop it, but the password lives in the container environment. |
| `acceptance quota exhausted` | the worker key has no accepted history yet (new-key pool 2/h) or the node quota is full; after the first accepted block the history is recorded automatically (`workers_history.json`, rebuilt from the chain if lost). |
| Update refused: "not signed" / "dirty tree" | the release tag must be signed by a key in the mounted `allowed_signers`, and only `src/config.json`/`src/worker.json` may be dirty; the panel shows the error in the dialog and does not reload, details in `logs/update.log`. |
| `chain_stalled` / `master_behind` in `/health` | check peers, the master log and `/admin/sync`; a fresh chain at height 1 does not fire `chain_stalled`. |

---

## License

MIT — see [LICENSE](LICENSE).
