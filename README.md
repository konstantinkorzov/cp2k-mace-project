# CP2K + MACE - distributed DFT calculations

[Russian version](README_RU.md)

Docs: **[First run (QUICKSTART)](doc/en/QUICKSTART.md)** ·
**[Whitepaper - chain and verification](doc/en/WHITEPAPER.md)** ·
[Measurements and performance](doc/en/MEASUREMENTS.md) ·
[Publishing (Docker, GitHub)](doc/en/PUBLISHING.md)

## What this is

Molecules and clusters of arbitrary composition (Cu, Al2O3, NaCl, ...) are computed
with CP2K across a network of machines: a **master** hands out jobs, **workers**
compute, the master **independently verifies** every result. Accepted calculations
go into a blockchain with a UTXO economy, and a **MACE** model is trained from the
accumulated data. A web panel in the browser drives all of it.

**Words you will meet:**

- **Master** - the node that keeps the chain, hands out jobs, verifies results,
  pays for them in coins and feeds the panel. It is the only one with a port.
- **Worker** - a computing machine: takes a job from the master, runs CP2K and
  returns the result; the reward goes to the worker wallet. It has no port of its
  own.
- **Wallet** - a file with keys (Ed25519 + ML-DSA-65) and an address for coins;
  created in the panel, or automatically by run.sh when its password is given;
  encrypted with a password that cannot be recovered.
- **CP2K** - the quantum-chemistry (DFT) program that computes the energy and
  forces of a cluster. This is what a worker runs.
- **MACE** - a machine-learned interatomic potential (MLIP): trained on accepted
  calculations, it predicts the same quantities much faster than DFT.

---

## Contents

1. [First run: QUICKSTART](doc/en/QUICKSTART.md) - step by step, with the usual mistakes
2. [Quick start (defaults)](#quick-start-defaults)
3. [Web panel](#web-panel)
4. [What happens inside](#what-happens-inside)
5. [Parameter reference](#parameter-reference)
   - [run.sh](#runsh) · [main.py](#master-mainpy) · [template_worker.py](#worker-template_workerpy)
   - [src/config.json](#srcconfigjson) · [Environment variables](#environment-variables)
   - [master-cli.py](#master-clipy) · [wallet.py / webwallet.py](#walletpy-and-webwalletpy)
   - [Master HTTP API](#master-http-api) · [Ports](#ports)
6. [Project layout](#project-layout)
7. [Run scenarios](#run-scenarios)
8. [MACE pipeline](#mace-pipeline)
9. [Results, tests, diagnostics](#results-tests-diagnostics)
10. [Troubleshooting](#troubleshooting)

---

## Quick start (defaults)

> A step-by-step guide with each step explained, the first run without the panel
> and the usual mistakes of the first 10 minutes:
> **[doc/en/QUICKSTART.md](doc/en/QUICKSTART.md)**. Below is the condensed version.

**Requirements:** Linux or Windows + WSL2, Docker, `git`, ~40 GB of disk
(~15 GB CPU / ~24 GB GPU image plus calculation data).

- Windows: WSL2 - <https://learn.microsoft.com/windows/wsl/install>,
  Docker Desktop - <https://docs.docker.com/desktop/setup/install/windows-install/>
  (after installing, enable **Settings -> Resources -> WSL Integration** for Ubuntu).
- Linux: `run.sh` installs Docker automatically (needs `sudo` and the internet);
  manually - <https://docs.docker.com/engine/install/ubuntu/>.

### What you are starting

The network computes clusters of **one substance**. By default it is copper -
`Cu`: the `results/Cu` directory, Cu coins and the Cu dataset. Another substance
is chosen **before the master starts** (or after it is stopped) - the `Element`
field in the master card; while the master runs, its element does not change. For
simple substances picking the element from the list is enough; a composite system
is set in `src/config.json`, object `system`:

```json
"system": {
  "value": {
    "name": "Al2O3",
    "composition": {"Al": 2, "O": 3},
    "atom_diameter": 1.8
  }
}
```

Then pick **`Config.json - custom composition`** in the `Element` list. `name` is
the chain name and the `results/Al2O3` directory; keys and symbols are ASCII.
**A chain starts only if it does not exist yet** in `results/<name>` - otherwise
the master continues it; changing the substance means switching to another chain
with its own coins.

Every accepted calculation is written into a **chain of blocks**: a new block
links to the previous one and carries the verified result, so history cannot be
silently replaced. The same chain holds the coins (they pay for calculations) and
the MACE dataset. Details: [whitepaper](doc/en/WHITEPAPER.md); this is enough to
start.

### Order of start

1. Code and container:

```bash
git clone https://github.com/konstantinkorzov/cp2k-mace-project.git
cd cp2k-mace-project
chmod +x run.sh

# one command: panel + master + a local worker; wallets are created if missing
MASTER_REWARD_ADDRESS=dft1... WORKER_REWARD_ADDRESS=dft1... ./run.sh --cpu -d

# or the panel only: create the wallets in the browser, then start the roles there
./run.sh --cpu -d
```

Stop/restart only the panel: `./panel.sh stop`, `./panel.sh start`,
`./panel.sh restart` (see QUICKSTART §3).

2. Open <https://127.0.0.1:8443> (the certificate is self-signed: "Advanced ->
   Proceed") and log in. The admin password is generated on the first run into
   `results/webui_admin_password.txt` (mode 0600; it is not printed to the log).

3. **Reward address** (once): create a wallet on the **Wallet** tab -> "Create" and
   copy its `dft1...` address, or use any address you control. The roles do not
   open a wallet: on start the master and the worker ask only for this address.
   The wallet is for spending coins later - its name and password (at least 12
   characters) **cannot be recovered**.

4. **Master** tab -> "Element" (copper - Cu - by default) -> "Start the master"
   (port and directory are auto). The element is chosen before the master starts
   (or after it is stopped); **a chain starts only if it does not exist yet** in
   `results/<name>`, otherwise the master continues it. The first start takes a
   few minutes: it checks the chain, computes the isolated-atom reference energy
   and does a dry CP2K run; readiness is the `The server is ready to accept
   registrations` line in the log and the chain height in the master card. If
   `peers` lists other masters, an **automatic chain sync** starts right after the
   server is up:
   the master downloads and verifies the blocks it does not have. While it runs,
   the master offers no templates and answers a submitted result with "busy": the
   work is not lost (the worker retries or carries it to another master), but
   it is credited only after the sync. On a clean machine with no peers there
   is nothing to sync - the chain starts with the first accepted calculation.

5. **Wallet** tab -> "Create": name `worker` (in this guide; any), a password of
   your own. The worker's rewards go to this wallet; when the worker starts, the
   panel asks for its name and password.

6. **Worker** tab -> "Start the worker": the panel passes every known master address and the worker pings them itself. If the master is
   still synchronising, the worker loses nothing: it retries and gets "busy",
   but templates start only on a ready master - wait for yours or point the worker
   at an already synced one.

7. From there it runs by itself: the worker takes a template from the master (the
   substance and the number of atoms are set by that master's chain - on a fresh
   Cu chain it is a two-atom cluster, but that is not a rule), computes it and
   sends the density file back; the master verifies it with its own CP2K in 3 SCF
   steps and writes the block. The coins appear on the Wallet tab and become
   available after `confirmations` blocks from `src/wallet.json` (5 by default).

**Check that the environment is healthy** (inside the container):

```bash
docker exec -it cp2k-mace-cpu bash
python3 test/check_project.py      # expect FAIL=0
```

<details>
<summary>Running without the web panel (pure CLI)</summary>

```bash
docker exec -it cp2k-mace-cpu bash

# wallets (once): name + password of at least 12 characters
WALLET_PASSWORD='your-password-1' python3 src/wallet/wallet.py --create master
WALLET_PASSWORD='your-password-2' python3 src/wallet/wallet.py --create worker

# master (first terminal): "The server is ready..." - workers can connect
MASTER_PASSWORD='your-password-1' python3 src/master/main.py --port 8000 --wallet master

# worker (second terminal)
WORKER_PASSWORD='your-password-2' python3 src/worker/template_worker.py \
    --name worker1 --wallet worker --master http://127.0.0.1:8000
```

The worker may also be started first: it retries the registration until the
master is up, and waits with "busy" while the master syncs the chain.
</details>

---

## Web panel

One page, four tabs; everything is done with the mouse, no Linux knowledge needed.

| Tab | What it does |
|---|---|
| **Master** | Start/stop; `Element` (copper - Cu - by default); `Port` - empty means auto (a free one from 8000), or explicit; the results directory is chosen by the code (`results`); **one master at a time** - while it runs, Element, Port and Settings are locked; stop the master to change them; **asks for a reward address (`dft1...`) on start** and passes it to the master (`--reward-address`); no wallet and no password; queue, chain height, peers (add/remove), the **reward address** this master pays itself to, "Settings" (`src/config.json`); **block verification strip** - the share of the chain this node has checked with CP2K, drawn in block order: one cell per slice, so a verified tip fills the last cell and an unchecked stretch stays empty. |
| **Worker** | Start/stop; the name is a process label; **asks for a reward address on start** and passes it to the worker (`--reward-address`); the master list (panel + peers) with a **paperclip**: the pinned master is asked for a template first and the others only when it has none - by default the pin sits on the master at `127.0.0.1` (the worker usually runs next to it); "verbose CP2K log" checkbox (this run only); live SCF log and CP2K log. The card shows the worker's reward address and **the element (system) it is computing right now** with the template id - the worker writes it in its own status file (`logs/workers/status/<pid>.json`), since a worker has no port to ask; while it waits for work the card says so and keeps the last element. |
| **MACE** | Runs `mace_pipeline/run_mace.py` and shows its log. |
| **Wallet** | A wallet is a separate entity for holding and spending coins; **the master and the worker do not use it** (they need only a reward address). **The panel creates nothing by itself:** the list is empty by default and a wallet appears via the "Create" button (name + password). The name identifies it, the password unlocks it; **the password may be shared by several wallets**. **"System (element)"** is a separate chain, like a separate metal: Cu and Fe have their own coins, UTXO and height; coins of one chain are not spent in another. Click a tx for details; send to **all known masters**; **"+ address"**. **Import a wallet** restores it on any server from a BIP39 recovery phrase (12/15/18/21/24 words, English wordlist); **Recovery phrase** shows the 24-word backup of an opened wallet (needs its password). The same phrase gives the same addresses and keys everywhere; the phrase is not stored in the file in clear. An address (or its copy icon) goes to the clipboard with a toast. **The wallet does not need the master on its own host:** it asks every master it knows (`peers` from `src/config.json`, the panel's address book, and the addresses any reachable master reports through the public `/peers` and `/get_masters`), merges their mempools - bodies are fetched by id (`/tx/by-id`, `full=1` is loopback-only) and cached in `results/.wallet/mempool.json` - and broadcasts a transfer to all of them. The chain itself is kept fresh in `results/.wallet/chain/<system>`: local blocks are hardlinked in, the tail is fetched from a reachable master, so balances and UTXO do not depend on the local master either. |

**The panel's address book.** The Worker tab lists every master the worker
can use, not only the ones that answer this second: an address once seen is kept
in `results/panel_masters.json` and shown as "remembered, not answering now" (with
its last height) when it goes quiet. Stopping a master no longer erases the
foreign addresses it had reported; the cross on such a row forgets it. Bound: 64
addresses, a month without being seen.

**Updating from the panel.** The panel compares its HEAD with the git remote
(`git fetch`, cached for 10 minutes) and shows a bright **New version** button in
the header when the branch is behind. The dialog warns that every master and
worker will be stopped and the panel restarted; on confirmation the panel starts
`scripts/panel_update.sh` **detached** and the page reloads in 15 s. The script
pulls **before** it stops anything: a dirty or diverged tree is a refusal and the
node keeps running. The pull is done as the repository owner (`setpriv`), so new
files are not left root-owned. Log: `logs/update.log`.

The button itself is part of the panel code: a build without this feature has
none, and the check only fills the header of a running build. So the FIRST
update is always manual on every host - `git pull && ./panel.sh restart` (the
panel's `logs/panel.log` then shows `[update] local ... remote ... behind N`, or
the reason it cannot check: no git, no remote, offline). After that the button
appears by itself when the branch on GitHub is ahead.

Processes started from the panel are remembered in `results/panel_processes.json` (no passwords). If the panel is restarted while a master or a worker runs, they are restored on the next login with a `restored` badge and can still be stopped from the panel; the Settings blocks stay locked while at least one of them runs (the file is shared by all processes of that role).

**Stop takes the whole process tree.** A master/worker started by the panel is a
process-group leader, and Stop signals the group: the CP2K it runs, including the
master's verification run, dies with it. Without that, CP2K kept burning CPU as an
orphan nobody tracked. The container itself must be created with `--init` (as
`run.sh` does): PID 1 then reaps orphans, so no `[cp2k] <defunct>` piles up in `ps`
after a hard kill or a panel restart.

The panel listens on **HTTPS :8443** and **HTTP :8080** (`WEBUI_PORT`; HTTP only on
`127.0.0.1`, `WEBUI_HTTP_BIND` changes that deliberately); the certificate is created
on the first start. The language is English by default; **EN | RU** in the header
switches it and stores the choice in the `lang` cookie.

There are no wallets initially: create one on the Wallet tab
(or `python3 src/wallet/wallet.py --create NAME`), or let run.sh create the
master/worker ones when their passwords are passed. The panel asks for the name
and password when a role starts; without that pair the master and the worker do
not start.

**Signing in is mandatory.** The administrator password is stored as a scrypt hash in
`results/webui.db` (never in clear text). On the first start it is generated and
written to `results/webui_admin_password.txt` (mode 600) - deliberately not to the
panel log, which only says where the file is; you can set your own with
`WEBUI_ADMIN_PASSWORD` before the first start (pass it to `run.sh`, which
forwards it). Change it on
`/password` (link in the header); after a change all sessions are invalidated.
The session is an HttpOnly + SameSite=Strict cookie for 12 hours; brute force is
limited to 5 attempts per minute per IP. Without a sign-in the API answers `401` and
pages redirect to `/login`.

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

In short: the **master** issues a template whose hash determines the structure; the
worker checks the template hash and payout, computes the draw to convergence and
sends a density file (`-RESTART.wfn`) instead of numbers. The master checks the
template hash, base window and draw (no DFT), then runs its own CP2K from that density
and the template geometry and requires the SCF to converge within 3 steps - only then
the state is stationary, and E/forces/gap/dipole are taken from the master's run.
Before uploading, the worker repeats that 3-step check locally: if the state is
not stationary, it continues the SCF **from the same state** with `eps_scf/10`
and `max_scf` doubled (one retry), and only then submits. A run that reaches
`max_scf` without converging is continued from its state with `max_scf` doubled;
a flat SCF tail is not treated as divergence (only a growing residual is). A
state that still fails is reported as an SCF failure instead of being rejected
after the upload.
Details: [whitepaper](doc/en/WHITEPAPER.md).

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
| `-w`, `--worker` | worker node: `WORKER_REWARD_ADDRESS` starts the worker; the panel also starts |
| `-n`, `--name NAME` | container name: `cp2k-mace-<cpu\|gpu>-NAME` (default `cp2k-mace-cpu`) |
| `--port 8443` | host port for the web panel |
| `--port2 8000` | host port for the master API |
| `--master-host HOST` | master address for the worker (default `host.docker.internal`) |
| `--no-pull` | do not pull the image before starting |
| `--prune` | remove dangling images after start |

With `-d` the container starts the panel and every role that has a **reward
address**: `MASTER_REWARD_ADDRESS` and `WORKER_REWARD_ADDRESS` (no wallet, no
password). A role may instead use a wallet through
`MASTER_WALLET`/`MASTER_PASSWORD` and `WORKER_WALLET`/`WORKER_PASSWORD`;
its latest key address becomes the payout address.
The panel's Node dependencies are baked into the image, so no `npm install` or
network is needed at start. `WORKER_MASTERS` defaults to
`http://127.0.0.1:8000` inside the container; on a separate worker server use
`--master-host HOST`.

Roles started this way are adopted by the panel: they appear in its process list
with the "started outside the panel" badge and can be stopped there (Stop signals
the role and its CP2K). Their passwords, however, stay in the container's
environment (`docker inspect` shows them) - starting the roles in the browser
keeps the password only in the process memory.

### Master: main.py

```bash
python3 src/master/main.py --port 8000 --reward-address dft1... \
    --peer http://127.0.0.1:8001 --results-dir /workspace/results2
```

| Flag / env | Default | Meaning |
|---|---|---|
| `--port` | `port` from `config.json`, else 8000 | HTTP API port |
| `--reward-address` / `MASTER_REWARD_ADDRESS` | - | **default mode**: a dft1... address that receives the master's coinbase share; no wallet is opened, no password is asked |
| `--wallet` / `MASTER_WALLET` | - | optional wallet mode: a wallet name; its latest address becomes the reward address |
| `MASTER_PASSWORD` | console prompt | wallet password - wallet mode only |
| `--peer URL` (repeatable) / `MASTER_PEERS` | empty | other masters to sync with |
| `--results-dir` / `MASTER_RESULTS_DIR` | `results` | chain, wallets and logs directory |
| `--wallet-dir` | `<results>/wallets` | wallet files; a second master started from the CLI in another directory points it at the first one's store, so both use the same wallets (the panel itself runs one master at a time) |
| `MASTER_ADMIN_TOKEN` | empty | token for the **remote** admin API; empty - localhost only |

### Remote master control

By default the admin API (`/admin/*`, used by `master-cli.py`) is available only from
localhost - enough for the panel and `master-cli` on the same machine. To control the
master from another machine, set a long random token:

```bash
MASTER_ADMIN_TOKEN="$(openssl rand -hex 32)" python3 src/master/main.py \
    --reward-address dft1...
```

and pass it to the client (header `X-Admin-Token`):

```bash
python3 src/master/master-cli.py --url http://203.0.113.10:8000 --token <same token> status
```

The token can also come from `MASTER_ADMIN_TOKEN` instead of argv.

NOTE: the master port is **HTTP** - the token and answers travel in clear text. For
remote administration use an SSH tunnel (`ssh -L 8000:127.0.0.1:8000 host`) or a VPN;
then `--url http://127.0.0.1:8000` works and no token is needed at all. The public
`GET /peers` (master address list) is open to everyone - workers need it for gossip
and there is no secret in it.

### Worker: template_worker.py

```bash
python3 src/worker/template_worker.py --name worker1 --reward-address dft1... \
    --master http://127.0.0.1:8000 --master http://127.0.0.1:8001
```

| Flag / env | Default | Meaning |
|---|---|---|
| `--name` | generated | process label for logs and the panel |
| `--reward-address` / `WORKER_REWARD_ADDRESS` | - | **default mode**: the dft1... address the block reward goes to; no wallet |
| `--wallet` / `WORKER_WALLET` | - | optional wallet mode: a wallet with the address keys; registration proves ownership of the address |
| `WORKER_PASSWORD` | console prompt | wallet password - wallet mode only |
| `--master URL` (repeatable) / `WORKER_MASTERS` | `http://<server>:<port>` | masters; the first one is primary |
| `--server` / `MASTER_HOST`, `--port` / `MASTER_PORT` | `host.docker.internal`, `8000` | primary master address when `--master` is not given |
| `--verbose` / `--no-verbose` | as passed by the master | print SCF steps for this worker run |

The worker **does not listen on a port**: it is a client. Once a minute it asks the
masters for the addresses of other masters (a fallback for a busy primary).

**What the worker takes from the master and what is its own.** The physics of the
template comes from the master: element, potential, composition, charge,
multiplicity and the whole CP2K profile (`cutoff`, `rel_cutoff`, `eps_scf`,
`eps_default`, `max_scf`, cell, solver) arrive with the template, and the worker
computes with exactly those numbers -
otherwise the submitted density would not be stationary on the master's grid and the
SCF would not converge within `RESTART_VERIFY_SCF` steps. The worker owns the
execution: `cp2k_cmd` (`CP2K_CMD`), the timeout and the SCF step limit
(`WORKER_CP2K_TIMEOUT`/`WORKER_MAX_SCF` or
`cp2k.cp2k_timeout_sec`/`cp2k.max_scf` in its `src/worker.json`), directories,
`omp_threads` and `print_level`. The timeout and `max_scf` are stopping rules: they
change no converged result and never enter a block (the header carries the consensus
profile), but they let a slowly converging system finish.

Profile values are not pasted into the `.inp` as text: numbers are parsed and printed
again, keywords are checked against `[A-Za-z0-9_]`. A line like `400\n&END MGRID ...`
sent by a master becomes a template error, not an extra CP2K section. Atom species
are checked against the potential catalogue, and a mismatch with `n_atoms` is
refused by the worker (otherwise a different system would be computed).

**The worker uses ANY master from the list.** `--master` (repeated) or
`WORKER_MASTERS` is a pool: the worker asks masters in order for a template and
each master has its own `worker_id`/`session`. A finished result goes into a
persistent local outbox; if the answering master is busy, unreachable or
refuses it for a transient chain reason, the worker offers the same result to
the next master without recomputing CP2K. The state file stays local and is
uploaded per master (each master has its own ticket and session), so a master
that never saw the file is never asked for a verdict. A heartbeat goes to every
master the worker has a session with.

**Heartbeat and worker record.** The worker sends `GET /heartbeat` every 30 s,
including while CP2K runs. Silent worker records are the first evicted when the
registry is full; after 30 minutes of silence the record is removed entirely
(`WORKER_FORGET_SEC = 1800`). If a master restarted and refused the session, the
worker gets `auth` on the next request and registers again automatically.

**Worker registration with key proof.** The master issues a one-time nonce
(`GET /register-challenge`); the worker signs `cp2k-mace-register:<nonce>` with
its key and sends the signature. Without it registration fails (`403`).

**Worker session.** Registration returns `session` - the only credential:
`worker_id` is public (`/queue-status`, blocks), so `/get-template`, `/heartbeat`
and `/submit-template-result` answer `403` without it. Only `sha256(session)` is
kept in the master memory. A worker may hold up to `WORKER_SESSION_MAX = 4`
live sessions - one per master it talks to.

**Registration limits.** A cap of `MAX_REGISTERED_WORKERS = 200` records and
`REG_LIMIT_PER_IP = 60` registration requests per minute per IP. Registration is
the right to receive templates and DFT work from the master, so it cannot be
filled for free.

**Several workers on one wallet.** A live worker is identified by the payout
address *and* the node key its encrypted envelope proves, so one wallet may run
several workers (a many-core machine, a small cluster): each gets its own
`worker_id`, session and template, while every reward still goes to that one
address. A restart of one worker keeps its node key and reconnects to its own
record instead of taking a second slot. The worker name *is* the node identity
(`node/worker-<name>.json`); the panel assigns and reuses a stable name, and a
CLI run wants an explicit `--name` - with a random name every start is a new
worker. The number of workers per wallet is capped by `max_workers_per_address = 8`
(`0` - no cap); `max_registered_workers` still bounds the whole node.

**`GET /work/height`** - a public status (element and chain height); it does not
register a worker.

**Templates and the draw.** A master hands out a job template: system,
composition, `dim`, `n_atoms`, `nonce`, `base_id`, `worker_address` and
`template_hash`. The template is unsigned; anyone may issue one and anyone may
submit its result. The geometry is the draw of the template seed, so the worker
does not choose or change the structure. A result is valid while its base is an
ancestor of the including block and `seq(block) - seq(base) <= 10`
(`TEMPLATE_WINDOW_BLOCKS`). The worker checks the template shape, hash and payout
address before spending CP2K; a template that pays another address is refused as
`bad_template`.

**Acceptance by any master.** A template result carries the template, geometry,
species and `state_sha256`; any master may accept it without a local assignment. The
master checks the template hash and payout, the base window, the draw, the size
quota and novelty (fingerprint), then runs CP2K from the submitted state and
takes E/forces/gap/mag only from its own run. Accepted results are queued and
assembled into the next block; the coinbase pays the template's `worker_address`
exactly `REWARD_VALUE` and the rest to the assembler.

**Element catalogue - `src/elements.json`.** One file for everything: symbol, name,
atom diameter (metallic bond length), GTH pseudopotential, valence and the **element
basis** (the `basis` field in an entry wins over the common `basis`; elements outside
the catalogue use the common one). This matters for multi-component clusters:
`DZVP-MOLOPT-SR-GTH` is not available for every element, and "one basis for everything"
would break such systems right at the CP2K input. Drop-down lists in the panel (master,
MACE, wallet) are built from it, and `cp2k_runner` takes potentials/basis from it. It
contains all 35 elements of the `GTH_PBE` table (H...Au), and every element is a
separate chain; composite systems (Al2O3, NaCl) are set in `src/config.json` by hand
via `composition`.

**Chemistry is in the header.** `chemistry` = `{element: {basis, potential,
valence}}` is part of `block_id`, and `verify_chain` requires one set for the whole
chain. The same element with another basis or potential is another chain, not "the
same block". At startup the master checks names against the CP2K data files
(`BASIS_MOLOPT`, `GTH_POTENTIALS`) and builds a trial `.inp` for the current system
**without running CP2K** (`results/<system>/dry_run/`): a missing basis is visible
immediately, not an hour into the calculation.

**Coordinates are canonicalised to 1e-3 A.** The generator is the only source of
geometry (the master, the worker and block verification use the same code), but its
float arithmetic (`sqrt`, `pow`, sums) may differ in the last bits across
architectures. `dft_sha256` includes `geometry`, so a ULP difference would give a
different `block_id` for "the same" geometry. This is handled like `atom_diameter`:
every coordinate is truncated to 3 decimals (no rounding), `GEOM_VERSION = 5`.
Trailing zeros are not needed for numbers - `2.5` and `2.500` are one `double` and one
canonical JSON entry.

**`atom_diameter` is a chain property.** The diameter defines the geometry
distribution, so a chain has exactly one (`verify_chain`), and the master refuses to
build a block if the config has another one. In the header it is always a **string with
exactly three decimals**: `"2.560"`. A JSON number does not keep the trailing zero, so
`2.56`, `2.560` and `2` would give three different `block_id`s for the same block - the
string keeps exactly one entry (the same strict-type logic as in `cp2k_params`: `400.0`
instead of `400` is also rejected). The geometry is derived from `seed(prev_id, nonce)`
with this diameter.

The precision is thousandths of an angstrom (`consensus.DIAMETER_DECIMALS = 3`): finer
is physically meaningless and the main role there is played by the ratio of
uncertainties. Extra digits are **truncated, not rounded**
(`consensus.canonical_diameter_text`): `2.5689 -> "2.568"`, not `"2.569"` - rounding
would silently shift the geometry distribution. Parsing uses the decimal
representation (`Decimal`), otherwise float arithmetic on the boundaries gives
`2568` or `2569`.

**Minimum diameter - 0.5 A** (`consensus.MIN_DIAMETER_ANG`), this is consensus:
`min_dist = diameter`, and a diameter below the physical bond limit makes the geometry
meaningless. Such blocks are rejected and the entry fails with an error.

**Cluster and supercomputer: the `cluster` block in `config.json`.** Everything the
node offers to the network is policy, not consensus, so it lives in one place:

```json
"cluster": {
  "limits": {
    "max_registered_workers": 200,      "max_workers_per_address": 8,
    "reg_limit_per_ip": 60,
    "verify_max_concurrent": 0,          // 0 - auto by CPU/RAM
    "verify_quota_per_hour": 40,         "ready_quota_per_hour": 12,
    "ready_quota_total_per_hour": 60,    "ready_quota_per_ip_per_hour": 24,
    "tx_submit_per_min": 60,             "chain_read_per_min": 120,
    "peers_per_min": 30
  },
  "execution": { "mpi_ranks": 1, "omp_threads": 0, "print_level": "LOW" }
}
```

**Hardware presets in the panel.** Master → Settings offers three presets - desktop
without GPU, computer with GPU, cluster/supercomputer. The panel detects the default
(an NVIDIA device, a scheduler environment such as SLURM/PBS, or 32+ cores) and
preselects it, but the operator can change it. A preset fills the limits and the
CP2K execution with values that fit the node; adjust them before Save. The master
ignores the preset name and reads only the resulting numbers.

`verify_max_concurrent = 0` means auto: `min(cores/8, RAM_GB/7)` - the node decides
how many CP2K verifications to keep running (each ~6.5 GB at n=2). For a cluster
behind one NAT set `ready_quota_per_ip_per_hour: 0` (per-IP quota disabled) and raise
`max_registered_workers`/`verify_quota_*`.

**Every parameter has a description in the JSON itself** - top-level ones in `"help"`,
nested ones in `cluster.value.help.<section>` (same JSON, no syntax comments). See them
all at once:

```bash
python3 -c "import sys; sys.path.insert(0,'src'); import config_loader; \
  config_loader.Config.load('src/config.json').print_help()"
```

env wins over the file: `MASTER_MAX_WORKERS`, `MASTER_MAX_WORKERS_PER_ADDRESS`,
`MASTER_REG_LIMIT_PER_IP`,
`MASTER_VERIFY_CONCURRENCY`, `MASTER_VERIFY_QUOTA_PER_HOUR`,
`MASTER_READY_QUOTA_TOTAL_PER_HOUR`, `MASTER_READY_QUOTA_PER_IP`,
`MASTER_TX_PER_MIN`, `MASTER_CHAIN_PER_MIN`, `MASTER_PEERS_PER_MIN`,
`MASTER_MPI_RANKS` / `MASTER_OMP_THREADS` / `MASTER_PRINT_LEVEL` (master),
`WORKER_MPI_RANKS` / `WORKER_OMP_THREADS` / `WORKER_PRINT_LEVEL` (worker),
`WORKER_CP2K_TIMEOUT` / `WORKER_MAX_SCF` (worker: the stopping limits of a
production run - raise them for a slowly converging system).

**Quarantine and addresses.** Invalid assembled blocks go to
`results/<system>/quarantine/<date>/` and are deleted after a week (forensics without
disk growth).

Masters find each other on their own: an address from gossip (`/peers`) passes two
filters - `netpolicy` (`http(s)://host:port` only, no link-local / cloud metadata
`169.254.0.0/16`) and a **signed `/secure/hello`** (this really is our master, not an
arbitrary internal service). A passing one is added to active peers and `peers.json`;
a failing one stays in `results/peers_candidates.json` and is not polled. Private
ranges (LAN/docker) are allowed - that is the deployment environment.
Our OWN address is refused in whatever form a peer hands it back (public IP, LAN
name, loopback, a trailing slash): the check is the transport key of the signed
hello, not the spelling. One sweep at start-up also removes it from `peers.json`;
the worker does the same with the masters it learns from gossip. The identity
is `<results>/node/*.json`, so a CLONE of `results/` is literally the same node:
delete `results/node/` in the copy if the clone must be a separate peer.

**Chain index (SQLite, `results/<system>/index.db`).** Blocks and UTXO are stored in
the index: `chain.list_blocks()` is a `SELECT`, not reading every zip and hashing it.
Block files remain the source of truth: the
index is deleted and rebuilt
(`python3 -c "import sys; sys.path.insert(0,'src'); import chain_index;
chain_index.rebuild('results/Cu')"`), and with a broken `index.db` the block list is
assembled from files. The independent `utxo_set_files()` counts UTXO from files only, so
an index error is visible.

**Acceptance quotas.** A template result is a full CP2K run at the master's
expense, so acceptance is quota-limited: `READY_QUOTA_PER_HOUR = 12` per worker,
`READY_QUOTA_TOTAL_PER_HOUR = 60` per node and `READY_QUOTA_PER_IP_PER_HOUR = 24`
per IP (the config keys keep the `READY_` prefix; the rule is the template
acceptance quota). Recreating the key (`worker_id`) does not help: the IP is
remembered at registration.

Gossip: `MASTER_PEER_PING_INTERVAL` (60 s), `MASTER_PEER_ALIVE_SEC` (180),
`MASTER_PEER_DEAD_AFTER` (3), `MASTER_PEER_MIN_ALIVE` (3),
`WORKER_MIN_ALIVE_MASTERS` (3), `WORKER_MASTER_ALIVE_SEC` (180).
Transaction sync: `MASTER_TX_GOSSIP_FANOUT` (8) and `MASTER_TX_PULL_INTERVAL` (20 s),
`MASTER_TX_PULL_REFUSED_TTL` (600 s); `MASTER_TX_GOSSIP=0` / `MASTER_TX_PULL=0`
disable push and pull.

New node limits: `MASTER_PEER_VERIFY_PER_HOUR` (6000) and `MASTER_PEER_VERIFY_PER_PEER`
(600) - peer block recomputation; `MASTER_REORG_DEADLINE_SEC` (900) - reorg ceiling;
`MASTER_PUSH_RETRY_SEC` (30) - how often a failed push round is retried;
`MASTER_VERIFY_FULL=1` - force a full chain check at startup.

### Multisig recipient and timelock

```bash
# 2 of 3: payment to a shared account (public keys, hex, 32 bytes each)
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master \
  --multisig 2:KEY1,KEY2,KEY3 --amount 10 --master http://127.0.0.1:8000

# vesting: the recipient can spend only from height 100000
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master \
  --send-to <address> --lock-until 100000 --amount 5 \
  --master http://127.0.0.1:8000
```

The panel and the API accept any policy: `POST /api/wallet/send` with a `policy` field
(same JSON shape) instead of `to`.

### How masters and workers find each other

1. Every `PEER_PING_INTERVAL` the master pings each known peer (`GET /chain/height`).
   Live ones (answered within `PEER_ALIVE_SEC`) move up the list and are synced first;
   dead ones move down.
2. If fewer than `PEER_MIN_ALIVE` are alive, the master asks them
   `GET /get_masters?element=...&limit=...` - each answers with its live peers.
   Addresses are checked by netpolicy and signed `/secure/hello`, then added (up to
   `MAX_PEERS`); unconfirmed ones stay in `peers_candidates.json`.
3. The worker has no port: once a minute it pings masters, moves live ones up and, if
   fewer than `MIN_ALIVE_MASTERS` are alive, asks `get_masters`.
4. With **every** result submission the worker passes the master the list of live
   masters it knows (field `masters`). The master keeps them as candidates - it does
   not query foreign addresses on every submission (the SSRF probe is deferred to the
   gossip cycle).
5. **Mutual discovery.** Every outgoing master request carries `X-Master-Port`, the
   port it serves on (the TCP source port is ephemeral and cannot be dialled back).
   The receiver remembers the caller's address and port as a candidate and dials
   nothing in the request handler. In the gossip cycle the candidate passes
   `netpolicy`, a `GET /chain/height` ping and a signed `/secure/hello`; if it is a
   master of the same element, it is added to `peers` and `peers.json` and appears in
   the panel. A node that was only polled learns the caller without manual setup. A
   new contact wakes gossip early (at most once per 10 s); the candidate book is
   bounded (64 entries, 3 tries, 6 h TTL).

### Push sync (a master behind NAT)

A master that has blocks also **pushes** them to every peer that reports a lower
height (`POST /chain/push`, inside the same encrypted envelope). The receiver
checks the block like a pulled one (schema, `tx_root`, `utxo_root`, `dft_sha256`,
geometry, transactions and UTXO) and applies it only if it extends its head; the
CP2K result is checked by the lazy verifier, and the head gate holds template offers until
then. The sender never writes on the peer.

- The block travels with its state (`block.zip` + `state.wfn` in one zip): the
  receiver may be unable to download the state from the sender - that is the
  point of push. One envelope is capped at 8 MB, so a large state needs pull or a
  chain copy.
- The genesis is shared by everyone: block 1 is built by one rule
  (`src/dftnet/protocol/genesis.py`) with hard-coded `GENESIS_NONCE` and
  `GENESIS_TIME`, no DFT, no state and no coinbase; composition/chemistry come
  from config. Cu and Al2O3 therefore get different `block_id`s under the same
  rule and protocol version - not a new consensus per element. An empty chain
  writes it at startup; a chain with another block 1 is refused. The sender's
  address gives no rights over the genesis, and `peers` is routing only. A
  non-empty chain accepts a verified next block from any address; the recompute
  budgets bound the cost.
- A catch-up is bounded by `MASTER_PEER_VERIFY_PER_PEER` (600 blocks/hour by
  default) and `MASTER_PEER_VERIFY_PER_HOUR` (6000). Raise the per-peer limit for
  a one-time sync of a longer chain, or copy the chain.

Across NAT: add the public address of the behind-NAT master to the public
peer's `peers` list (the peer cannot connect back, but the push comes from that
address); the behind-NAT master lists the public peer as usual and pushes.

### Fast sync

Catch-up has two levels. **Structural sync** downloads blocks without `.wfn` and
checks everything cheap: header, `block_id`/`prev_id`, `tx_root`, `dft_sha256`,
geometry from the seed, transactions, signatures and UTXO. No CP2K per block;
the status lives in `results/<system>/dft_status.json` and is local policy, not
consensus. UTXO is replayed from transactions, not taken from a random master.

Before offering templates the master requires the **last 30 blocks** to be
CP2K-verified: a background lazy verifier checks the newest `.wfn` first, then
the rest of the tail window (newest first), then older history at random, with
retry/rollback. A reorg also verifies the last 30 blocks of the peer branch by
DFT before touching the active chain; older branch blocks are applied
structurally and verified at random afterwards (optimistic trust, as in v30).
While a long reorg is being checked, the panel's **Competing branches** card shows
the candidate, its live `verifying` status and `checked k / 30`. Only one
unverified long branch is allowed at a time. After the last 30 blocks pass, the
active chain switches to the longer branch and the old fully verified branch is
saved (`rollback.json`); if a lazy check later proves the new branch false, the
fake branch is discarded and the saved verified branch is restored at once.
It is a **pool,
not a queue**: `cluster.limits.verify_max_concurrent` blocks are recomputed at
once (0 = auto: `min(cores/8, RAM_GB/7)` - one run on a desktop, several on a
cluster; env `MASTER_VERIFY_CONCURRENCY` wins). The same slots gate worker
acceptance, so a slot taken by an acceptance run is retried in seconds and is
not counted as a bad block. The pool size is logged once:
`[Verify] lazy verification: N CP2K run(s) at once`. A block without
`.wfn` is structurally accepted but not DFT-verified; its coinbase must not be
spent before verification (maturity 30 gives the window).

Every header also commits to the unspent set after the block (`utxo_root`):
`GET /utxo/snapshot?seq=N` and `GET /utxo/proof?seq=N&key=txid:vout` serve the
set and inclusion proofs, and a receiver rebuilds the root against the header
before using it. Replay from transactions stays the fallback (a snapshot is not
adopted automatically yet). A verified snapshot can be installed into the index
deliberately: `python3 -m dftnet.chain results/Cu --install-snapshot FILE`
(without `--trust-snapshot` the block must already be DFT-verified here).

Fork choice uses only **CP2K-verified** work: a structural tail is provisional,
it neither defends the chain nor earns a reorg, and a peer's claimed `n³` only
buys the deep check. Ties keep the first-seen branch.

**Joining a chain.** A master that mined a block or two on its own and only then
met the network has its divergence at the very bottom, so the peer's "branch" is
its whole chain - longer than the 64-block reorg window. Such a chain (at most 64
blocks) is rolled back to the block it shares with the peer and caught up block
by block, but only after the peer's first block above that ancestor passed the
structural check: a peer that merely claims a height cannot erase even a stub
chain.

**Coming back after a long silence.** A master that was partitioned, mined on its
own and went quiet is in the same position with a longer chain. If its head is
older than `resync_stale_sec` (6 h by default; `0` disables) and a peer of the
same genesis is longer by more than the 64-block window, the node rejoins
automatically: the peer proves a structural prefix (8 blocks), the old chain goes
to `orphan/`, its transactions return to the mempool, and the node catches up the
way a first sync does (structural blocks now, CP2K lazily - template issuing stays
gated until the head is verified). A LIVE chain is never abandoned this way: it
needs the ordinary reorg, which is paid for with verified work.

### HTLC (atomic swap)

```bash
# 1) the seller locks coins: the secret is with the buyer, refund after height 100000
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet seller --amount 10 \
  --policy-json '{"type":"or","branches":[
     {"type":"hashlock","hash":"<SHA256(preimage)>",
      "inner":{"type":"p2pkh","address":"<buyer address>"}},
     {"type":"timelock","not_before":100000,
      "inner":{"type":"p2pkh","address":"<seller address>"}}]}' \
  --master http://127.0.0.1:8000

# 2) the buyer claims by revealing the preimage; --spend selects the HTLC output
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet buyer --amount 10 \
  --preimage <32 bytes hex> --spend <TXID>:<VOUT> \
  --master http://127.0.0.1:8000
```

API: the same fields `policy`, `preimage`, `spend` (`["TXID:VOUT", ...]`).

**Block rules are one function.** `_check_txs` is used both on acceptance (mempool,
`verify_block`) and on history verification (`verify_chain`): outputs are added along
the way, so a block whose transaction spends an output of an earlier transaction of the
same block is valid in both paths: acceptance and history verification run through
one function.

**CP2K build in the block.** `cp2k_build` is a printable string up to 200 characters
("build not specified" - running outside the image). It is a reproducibility label, not
a gate: a foreign block is verified by recomputing from its `.wfn` (E/forces within
tolerances), so blocks of different builds may live in one chain.

**Money is integral only.** One unit = one coin, no fractions at all (float in
consensus produces summation drift and bypasses checks). Protocol constants in
`src/dftnet/protocol/consensus.py` (`chain.py` re-exports them): `COINBASE_VALUE = 50 000 000`,
`REWARD_VALUE = 25 000 000`.

**Fee is not consensus.** A transaction may pay **any** fee, including zero: consensus
checks only "inputs >= outputs" and that the coinbase does not exceed the subsidy plus
the block's actual fees. `DEFAULT_FEE = 100 000` in `dftnet.chain` is the wallet
default (`--fee`, the panel field), not a network rule. The mempool policy (evicting
the cheapest tx when full, replacing a conflict only with a more expensive one) is also
local: a node may change it and the block stays valid.

**Units: DFT.** Consensus counts in integer base units (like satoshi), but a human sees
the coin **DFT**: `1 DFT = 1 000 000 base units`. A block subsidy of 50 000 000 base =
**50 DFT** (25 to the worker + 25 to the master), the default fee 100 000 = **0.1 DFT**.

- In the panel and the CLI all balances, amounts and fees are in DFT, up to 6 decimals,
  trailing zeros removed (`25`, `0.1`, `0.000001`).
- Input is in DFT too: `--amount 12.5`, the "Amount (DFT)" field. Parsing is strictly
  string-based, no float: `1.2345678` is an error, not a rounding.
- Consensus and the API (`/tx/submit`, `dft.json`, blocks) use **integer base
  units**; DFT is only display and input.

**Emission is fixed per block.** `COINBASE_VALUE = 50 000 000` per block,
like the Bitcoin subsidy: 25 000 000 to the worker that computed, 25 000 000 to the
master that verified and assembled the block. It is split right in the coinbase, so the
reward does not depend on the master's balance: both shares arrive right in the
coinbase. The cluster size does not affect
emission: "pay per atom" would be inflation growing with the schedule; the rarity of
large blocks is regulated by fees. Transfers are whole amounts only; `0` and negative
values are rejected and amounts are checked as `int` in the mempool, in the block and
in full chain verification. Changing the units means a new genesis: blocks with
float amounts are incompatible.

**Hashes follow the strict binary canon.** `block_id`, `txid` and `dft_sha256`
are computed from a typed encoding (`src/dftnet/protocol/wire.py`, see [doc/en/FORMAT.md](doc/en/FORMAT.md)),
not from JSON text: map keys are sorted, floats go to nano-units by truncation, `-0.0`
equals `0.0`, NaN/Inf have separate tags. Whitespace, key order and the sign of zero do
not change the hash; `400` and `400.0` remain different values of different types.

**The block header is a strict schema.** `header.json` contains exactly 22 fields
(`version, seq, system, composition, chemistry, charge, multiplicity, n_atoms, dim,
atom_diameter, prev_id, created_at, state_sha256, state_path, cp2k_version, cp2k_build,
cp2k_params, tx_root, nonce, dft_sha256, geom_version, block_id`) with fixed types; an
extra or missing field means the block is not ours (in particular, the header has no
`template*` fields).

`system` is the chain slug (directory `results/<system>`,
`[A-Za-z][A-Za-z0-9._-]{0,63}`: `cu`, `cu3`, `al2o3`, `cu10-tpl`), `composition` is the
formula unit (`{"Al": 2, "O": 3}`); all blocks of a chain must have the same
composition. Per-atom species (`species`) live in `dft.json` and are derived from
`seed(prev_id, nonce)`. `block_id` is the canonical header hash; `prev_id` is the
`block_id` of the previous block (not a zip hash). Checked in `validate_header` (a
single block, the chain, peer acceptance).

**What the network checks (consensus).** All consensus numbers live in one place -
`src/dftnet/protocol/consensus.py`; both the master and chain verification import it, so "the master
computes one thing, a peer another" is impossible by construction.

| Rule | Value |
|---|---|
| Cluster size | bootstrap staircase `n = start + (s-1)*unit` (`blocks(s) = 10*s^1.5`), then adaptation per 10-block epoch: +- one formula step (1 atom for Cu), targeting 600 s per block; floor 2, cap 2000 |
| `dim` | set by height: 3D, 2D, 3D...; a flat cluster that does not fit the cell is computed in 3D |
| `n_atoms` | `1..10 000` (parser limit); chain verification accepts the schedule for the height up to one atom more (a "harder block") |
| Geometry | exactly `Generate(seed(prev_id, nonce))`, tolerance 1e-6 A |
| CP2K profile | v30.2 fork: the template hash and block header carry the exact profile; peers validate it with `consensus.profile_valid` (functional/basis/potential/cell/D3 fixed; cutoff 400..800, rel_cutoff 50..100, eps_default <= 1e-10, eps_scf <= 1e-5, box_padding 4..12, min_cell_size 12..24, whitelisted OT keys, or a validated final SMEAR solver with bounded temperature/mixer/alpha/beta/added_mos) and recompute with that header profile. **`mpi_ranks`, `omp_threads` and `print_level` are node execution**: not written to the block and not checked by consensus, so one chain can be computed on 1 rank or on 32 |
| Protocol fork | v30.2 (new genesis; old 1e-6 chains/v1-v2 templates are not supported) |
| Money | `int`, coinbase <= 50 000 000 + fees; 25 000 000 to the worker is **master policy** (consensus checks the cap only), <= 2000 transfers, coinbase maturity 30 |
| Block | <= 2003 entries (2000 transfers + coinbase + header + dft), <= 128 MB unpacked; the entry limit derives from `MAX_TXS_PER_BLOCK`, so a block is always readable by its own guard |
| Peer block numbers | DFT recomputation: E `max(0.02, 0.1 meV*n)` eV, forces +-0.02 eV/A per atom, gap +-0.01, mag +-0.05 |

`validate_header` checks `n_atoms` against the schedule for the height (one atom more
is allowed - a "harder block") and `dim` against `dim_for_height` - both on block
acceptance and on history verification.

**Work is bound to the chain.** The geometry of block N is computed from
`seed = H(prev_id(N-1) || nonce)`, and `block_id` includes `tx_root` (the Merkle root
of transactions), `state_sha256` (wfn) and `dft_sha256`. Therefore:

- editing any transaction or number in block N changes `block_id(N)`;
- block N+1 gets another `prev_id` -> the protocol requires another geometry -> the old
  `-RESTART.wfn` does not match it -> a new DFT run is needed;
- rewriting K blocks = **K DFT runs**, exactly like mining them again. A master
  signature does not change that - it is only attribution.

This is the Bitcoin model "rewrite K blocks = K works of work", but the work is useful
(dataset frames), not hashes. The newest block is not protected by a descendant's work
(0 confirmations), as in Bitcoin; protection grows with every height.

**Transport is encrypted without HTTPS.** There are no certificates or CAs: the
master and the worker agree on a key themselves. Each node has an X25519 key of its
own: generated once on first start and kept in `<results>/node/` (0600). It is **not**
derived from a wallet. The shared key is `X25519(own, peer key)` -> HKDF-SHA256, the cipher is
AES-256-GCM with a per-message nonce. The method, path, query and body of every request
travel **inside** the envelope (`POST /get-template` with `X-Secure: 1`), and so does the
answer. AAD binds "from, to, path, time", the time window is +-120 s, and a nonce
replay does not pass.

- The master key is pinned on first contact (TOFU, like `known_hosts`); on a change it
  is refused. When the peer was rebuilt (`results/node` recreated), the operator
  re-pins it explicitly: `master-cli.py peers rekey URL --confirm`, `POST
  /admin/trust/rekey`, or the panel (the master card lists the pinned peer keys
  with a Re-pin key button and confirms the old/new pair). The new key is taken
  from a verified `/secure/hello` and replaces the pin only after that explicit
  confirmation.
- Workers pin master keys the same way in `results/worker_trust.json`. The Worker tab
  lists the pins and lets the operator confirm a rebuilt master's new key; the CLI is
  `worker-cli.py trust list` / `worker-cli.py trust rekey --url URL --confirm`. A
  running worker reloads the file and drops a stale hello cache without a restart.
- A wallet is a separate entity: it is assigned to a role freely. The master may be
  restarted with another wallet, and a master and a worker may run on one wallet - the
  node key, and therefore the pin, does not move. `/secure/hello` publishes the node key,
  never a wallet key.
- Upgrading from a build that derived the transport key from the wallet seed: the node
  key changes once, so remove the stale `results/*_trust.json` records once.
- Unencrypted requests to the worker API **not from loopback** get `426`. The panel and
  the wallet on the same machine work unchanged (they are not on the network).
- Master<->master: heights, announcements and the peer list use the same envelope
  (`_peer_get`/`_peer_post` in `main.py`).
- Large binary data (blocks, `.wfn`) go in the clear: they are not secret and have
  their own integrity (`block_id`, `state_sha256`). The session is not exposed in the
  URL when uploading a `.wfn`: the master issues a one-time ticket
  (`POST /state-ticket`, encrypted) for 120 s.
- Therefore `POST /submit-state` is the **only** path without an envelope, and it is
  closed by a ticket: without a ticket, upload is allowed only from loopback. The ticket
  itself carries no session (it is one-time, 120 s) and is issued only over an encrypted
  request - there is nothing to intercept on the LAN.
- `GET /secure/hello` - the node public key with a self-signature.
- The `cryptography` package is required (present in the image). **Fail-closed:** if the
  module is missing or the middleware did not install, and the master listens not on
  loopback (`MASTER_BIND`, default `0.0.0.0`), it **does not start** and asks either to
  install `cryptography` or to run with `MASTER_BIND=127.0.0.1`. There is no
  silent clear-text mode.

**The state (wfn) does not travel through memory.** `-RESTART.wfn` is a density matrix
in the AO basis: its size grows as `n^2` (9.5 KB at n=2, ~7 MB at 55, ~0.6 GB at 500).
Therefore:

- the worker uploads the file with a separate request `POST /submit-state`
  (`application/octet-stream`); the master writes it to disk in chunks and hashes it on
  the fly; `/submit-template-result` carries only `state_sha256`;
- the limit is not a constant but `consensus.max_state_bytes(n)` (~8*(32n)^2 bytes, at
  least 64 MB): it does not bother small clusters and rejects a large request before it
  eats memory;
- on disk a blob may be gzip (magic `1f 8b`) - compression is used only if it saves
  >=5%; `state_sha256` is always over uncompressed bytes, so verification does not
  depend on the storage format;
- a peer downloads a blob as a stream into `.part` + `rename`, without
  `b"".join(...)` in memory;
- abandoned uploads in `incoming/` are cleaned by age.

**Panel exposure (HTTPS, self-signed certificate).** The panel listens on HTTPS 8443;
`run.sh` publishes it on all host interfaces by default (`PANEL_BIND`, default
`0.0.0.0`) and prints a warning: the panel runs as root and the certificate is
self-signed. To keep it local-only (SSH tunnel), start with
`PANEL_BIND=127.0.0.1 ./run.sh ...`. The master API is published separately
(`MASTER_API_BIND`, default `0.0.0.0` - peers must reach it). HTTP 8080 is not
published. `run.sh` also sets
`--restart unless-stopped` and caps the container log (`50m` x `5`); override the
policy with `RESTART_POLICY=no`. The panel's "a new version on GitHub" button is
on by default and applies only a **signed release tag** verified against
`allowed_signers` (shipped in the repository, or overridable in
`~/.config/cp2k/allowed_signers`; `run.sh` mounts it read-only). A fresh clone
needs no extra commands; `WEBUI_ALLOW_UPDATE=0` disables the button (see
`doc/en/PUBLISHING.md`, signed releases).

- The certificate is self-signed, created at startup (`src/webserver/*.pem`, not in
  git) and issued for `localhost`, `127.0.0.1`, `CN` and everything in `WEBUI_TLS_SAN` -
  put your external IP or domain there:
  `WEBUI_TLS_SAN="panel.example.com,203.0.113.7" ./run.sh`.
- HTTP port 8080 is not published (HTTPS 8443 only); the session cookie gets `Secure`
  only over HTTPS - so signing in over HTTP is possible only inside the container/machine.
- The browser shows a warning once (the certificate is not from a CA) - expected.
  Before accepting, compare the SHA-256 fingerprint:
  `openssl x509 -in src/webserver/fullchain.pem -noout -fingerprint -sha256`.
- The administrator password is in `results/webui_admin_password.txt` (0600) and is
  changed on `/password`. The password is **not written to the container log** (logs go
  to journald/CI and are copied with reports); if the file cannot be created, the panel
  asks for `WEBUI_ADMIN_PASSWORD`.
- For internet access: forward TCP 8443 on the router to the machine's LAN address and
  add a Windows firewall rule:
  `New-NetFirewallRule -DisplayName "CP2K panel 8443" -Direction Inbound -Protocol TCP -LocalPort 8443 -Action Allow -Profile Private`
  (PowerShell as administrator). If the ISP gives a "grey" IP (CGNAT), forwarding will
  not work - you need a public IP or a tunnel.
- **Port 8000 does not need to be exposed** if the workers are on the same network: it
  is the master API. The panel controls processes - keep the password strong and open
  the port only when needed.

**Mempool - like Bitcoin.** At most `MEMPOOL_MAX_TX = 2 000` transactions (tx body
<= `MAX_TX_BYTES = 512 KB`, blocks are assembled with a byte budget). When the mempool
is full the cheapest tx is evicted; a new one is accepted only if its fee is above the
minimum in the mempool. A conflict (the same input) is replaced only by a transaction
with a higher fee than the conflicting ones. Up to `MAX_TXS_PER_BLOCK = 2000` transfers
enter a block **in descending fee order**, the rest wait for the next block. Disk writes
are debounced by 2 s: the file is not rewritten on every submit.

**Transaction gossip between masters.** The mempool is node-local: a client gives a tx
to one master, and the others used to learn it only from a block. A NEWLY accepted tx is
now posted to the peers (`POST <peer>/tx/submit`), and the receiver validates it exactly
like a client submission (version, `forkid`, signatures, UTXO, fee, limits) - gossip
cannot carry anything that could not be submitted directly. Dedup by `txid` on every
node: A->B->A stops at the second hop. Bounded: one background worker, fan-out
`MASTER_TX_GOSSIP_FANOUT` (8), 3 s timeout, a 1000-item queue, retries (60 s, 10
attempts) for `busy`/`429`/unreachable; a `rejected` verdict is not retried. Disable
with `MASTER_TX_GOSSIP=0`.

**Transaction sync - push and pull.** Push needs the receiver to be reachable, and a
master behind NAT is reached by nobody. So the mempool also converges by pull: on every
ping a master reads the peer's txids (`GET <peer>/tx/mempool` - ids only, bodies are
never public) and fetches the ones it lacks (`GET <peer>/tx/by-id/<txid>`), one body per
request under the peer's read budget. Each body is recomputed to its txid and revalidated
by the same `/tx/submit` path, and that path pushes the new tx on to the remaining peers,
so one transaction reaches the whole mesh in both directions. Bounded: 8 peers and 64
bodies per cycle, 5 s timeout, 512 KB per body, one cycle at a time, a txid this node
refused is not asked for again for 10 min, a ping starts at most one pull every 5 s.
Period `MASTER_TX_PULL_INTERVAL` (20 s); disable with `MASTER_TX_PULL=0`.

**Request body limit.** JSON requests - 8 MB, `/submit-template-result` - 4 MB
(the route's own cap; the state is streamed via `/submit-state`), the transport
envelope - 8/12 MB respectively. Exceeding gives `413`; the body is buffered
only for paths that really read it.

**Master rate limit.** Template offers and result acceptance - at most once per 5 seconds
per worker (`RATE_LIMIT_SEC`), otherwise `429` with `Retry-After`. An honest worker does
not notice: a template run takes minutes.

**CP2K build is a reproducibility label, not a gate.** The `Dockerfile` sets
`CP2K_BUILD` (`image@sha256:...`); the string goes into every `header.json`
(`cp2k_build`) and is part of `block_id`: it lets you reproduce a block byte for byte.
But the chain does not pin the build.

* blocks of different builds may live in one chain - a foreign block is verified by its
  own run from its `.wfn`: SCF within 3 steps, E/forces/gap/magnetic moment within
  tolerances (E - 0.02 eV). Numbers agree - the block is accepted;
* a PC and a cluster with different CP2K can run one chain (the divergence of converged
  values due to the build is ~1e-8 Ha - orders of magnitude below the tolerance);
* at startup the master only reports which build started the chain;
* the standard network builds are `CP2K_BUILD_EXPECTED` in `src/dftnet/worker/cp2k.py`; your
  own (cluster image, local CP2K) - `CP2K_ALLOW_BUILD=<digest>[,<digest>]` or
  `CP2K_ALLOW_BUILD=*`; this affects reports/warnings only;
* `CP2K_BUILD` unset -> the block says `build not specified`, the standard mode of
  running outside the image;
* the worker does not check the build at all: the master still repeats the SCF with its
  own build and takes E/forces only from its own run.

### src/config.json

The master's file (the worker has its own, `src/worker.json`), format
`{"key": {"value": ..., "help": "..."}}`.

| Key | Meaning |
|---|---|
| `system` | what we compute: `{"name": "Cu", "composition": {"Cu": 1}, "atom_diameter": 2.0}` - system name (directory `results/<name>`, header field), formula unit and atom diameter (the box size and a fallback for elements without tabulated radii; bond lengths come from covalent radii, `GEOM_VERSION = 5`) |
| `charge` / `multiplicity` | system charge and multiplicity (`multiplicity: 0` - by electron parity, i.e. 1 or 2); the actual value is written to the block `dft.json` - for one element it depends on `n` |
| `port` | master port when `--port` is not passed (the panel uses it for "auto") |
| `peers` | addresses of other masters: `host:port` (`http://` is added) or a full URL |
| `verbose_cp2k` | print SCF steps to the log (the worker may override with `--verbose/--no-verbose` or the checkbox) |
| `cp2k_timeout_sec` | timeout of one CP2K run, seconds (default 1 h; enough for a dimer, raise it for tens of atoms) |
| `dim_policy` | `auto` (default) / `3d` / `2d`: which subspace templates draw from. `auto` alternates 3D/2D by the block height and falls back to 3D when a flat cluster does not fit the CP2K cell; `2d` falls back the same way. A node setting, not consensus: peers accept both dimensions in one chain, and `dim` is inside the template hash |
| `auto_snapshot` | at startup build the UTXO index from a peer `/utxo/snapshot` instead of replaying, but only at a block this node verified with its own CP2K; any mismatch falls back to the replay. Needs 1000+ blocks before it is worth a peer round trip |

> WARNING: **what config.json does not and must not contain.** The size schedule
> (`start_atoms`, `base_blocks`, `exponent`, `max_atoms`) and the dimension cycle are
> **protocol constants** in `src/dftnet/protocol/consensus.py` (`ATOM_SCHEDULE`, `DIM_CYCLE`). If two
> masters set them differently, they will mint blocks of different sizes at the same
> height - an uncontrolled fork. Changing the rule means releasing a new protocol
> version and starting a chain with a new genesis. `dim_policy` does not change the
> cycle: it only picks the subspace (3D or 2D) a template is drawn from, and
> both dimensions are valid in one chain.

### src/worker.json

The worker's file: the master never reads it, and the worker never reads
`config.json`. Plain JSON (a value, or `{"value": ..., "help": ...}`).

| Key | Meaning |
|---|---|
| `cp2k.command` | CP2K executable on this node (`CP2K_CMD` wins) |
| `cp2k.mpi_ranks`, `cp2k.omp_threads`, `cp2k.print_level` | how CP2K runs on this node |
| `cp2k.cp2k_timeout_sec`, `cp2k.max_scf` | timeout and SCF step limit of a production run |
| `cp2k.data_dir` | CP2K data directory with BASIS_MOLOPT/GTH_POTENTIALS/dftd3.dat (empty = auto) |
| `verbose_cp2k` | print SCF steps by default (the Start checkbox overrides it) |
| `results_dir` | worker results directory (default `results`); `WORKER_RESULTS_DIR` overrides it (the container entry uses this) |

`WORKER_*` and `CP2K_CMD` win over the file. The panel edits it on the Worker tab
→ Settings; this is the only place where worker settings are changed (the shared
`config.json` no longer takes part).

### src/wallet.json

The wallet's file: the master and the worker do not read it. Plain JSON (a value,
or `{"value": ..., "help": ...}`).

| Key | Meaning |
|---|---|
| `results_dir` | where `wallets/` and the chains live, relative to the project root (default `results`) |
| `element` | system to open by default (`null` = `system.name` from `config.json`) |
| `confirmations` | blocks a received transfer waits before the wallet spends it (5 by default); a coinbase reward matures in 1 block by consensus |
| `masters` | default master URLs when none are passed on the command line (`--master`) |

`webwallet.py --results-root` (the panel adapter) and the
`--element`/`--confirmations`/`--master` flags override the file; `wallet.py` takes
the store path with `--db <results>/keys.db` (the `wallets/` directory is next to it).
The panel reads it for every wallet operation and edits `confirmations` on the
Wallet tab; everything else can be typed by hand.

### Environment variables

| Variable | Where | Meaning |
|---|---|---|
| `MASTER_REWARD_ADDRESS` | master, run.sh, panel | dft1... address for the master's block share; no wallet |
| `WORKER_REWARD_ADDRESS` | worker, run.sh, panel | dft1... address for the worker's block reward; no wallet |
| `MASTER_WALLET` | master (wallet mode), run.sh | master wallet name (default `master`) |
| `MASTER_PASSWORD` | master (wallet mode), panel | master wallet password |
| `WORKER_WALLET` | worker (wallet mode), run.sh | wallet name (same as `--wallet`); run.sh can create it |
| `WORKER_PASSWORD` | worker (wallet mode) | worker wallet password |
| `WORKER_NAME` | worker, run.sh | process label (default `worker1`) |
| `WORKER_RESULTS_DIR` | worker | results root override (its wallet store), default `results_dir` |
| `WORKER_MASTERS` | worker | comma-separated master list |
| `WORKER_CP2K_TIMEOUT`, `WORKER_MAX_SCF` | worker | stopping limits of a production run (seconds, SCF steps); not consensus |
| `MASTER_PEERS` | master | comma-separated peers |
| `MASTER_HOST`, `MASTER_PORT` | worker | primary master address |
| `MASTER_RESULTS_DIR` | master | results directory |
| `MASTER_URL` | master-cli | master address |
| `MASTER_ADMIN_TOKEN` | master, master-cli | token for the remote admin API |
| `WEBUI_PORT`, `WEBUI_SSL_PORT` | panel | HTTP port (8080) and HTTPS port (8443) |
| `WEBUI_HTTP_BIND` | panel | HTTP bind address (default `127.0.0.1`) |
| `WEBUI_ADMIN_PASSWORD` | panel, run.sh | admin password when the panel database is created (first start) |
| `CP2K_LANG` | master, worker, panel | message language: `en` (default) or `ru` |

### master-cli.py

Control a running master through its admin API:

```bash
python3 src/master/master-cli.py status          # state, queue, workers
python3 src/master/master-cli.py queue           # what is queued
python3 src/master/master-cli.py workers
python3 src/master/master-cli.py config list
python3 src/master/master-cli.py config set verbose_cp2k false
python3 src/master/master-cli.py pause | resume
python3 src/master/master-cli.py keys list | keys new
python3 src/master/master-cli.py balances
python3 src/master/master-cli.py chain --verify
python3 src/master/master-cli.py peers list | add URL | remove URL
python3 src/master/master-cli.py passwd
python3 src/master/master-cli.py sync
```

Changeable at runtime: `verbose_cp2k`. `atom_diameter` - only before the first block:
it is a chain property and the master will refuse to assemble a block with another
diameter. `print_level`/`omp_threads` are read when the worker starts.
`confirmations` lives in `src/wallet.json` (a **wallet** setting, not a master
one): 5 blocks by default, `python3 src/wallet/wallet.py --set-confirmations N`.
The wallet applies it immediately; the master's own balance view picks it up on
the next start, and the master's mempool/block assembly ignore it (consensus
only). Everything else applies on the next start.

### wallet.py and webwallet.py

```bash
# list wallets (names only)
python3 src/wallet/wallet.py --list

# create a wallet: name + password (the only way; the master and the worker create nothing)
python3 src/wallet/wallet.py --create master --password-stdin   # 12+ characters, asked twice without --password-stdin

# a wallet by name and password: addresses, balances, transactions with confirmations
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master

# addresses and wallet contents
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --new-address   # new address
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --info          # summary
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --balance       # available=/pending=/total=
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --unspent       # unspent outputs
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --tx <txid>     # transaction details
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --address <address>

# wallet store backup (no password needed) and rename
python3 src/wallet/wallet.py --backup ~/wallets-backup
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --rename main

# sign and verify text with the wallet key (--address selects the address, last by default)
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --sign-message "hello"
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --verify-message "hello" --signature <hex>

# the same for a specific chain (element): results/<element>
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --element Fe

# wallet setting: how many blocks to wait until coins are available
python3 src/wallet/wallet.py --set-confirmations 2

# a new address (key) in a wallet (password from WEBUI_WALLET_PASSWORD, not argv)
WEBUI_WALLET_PASSWORD='your-worker-password' \
    python3 src/wallet/webwallet.py newkey --name worker1

# JSON version (same logic; used by the web panel)
python3 src/wallet/webwallet.py list
WEBUI_WALLET_PASSWORD='your-worker-password' \
    python3 src/wallet/webwallet.py create --name worker1
WEBUI_WALLET_PASSWORD='your-password-1' \
    python3 src/wallet/webwallet.py info --name master --master http://127.0.0.1:8000
WEBUI_WALLET_PASSWORD='your-password-1' \
    python3 src/wallet/webwallet.py info --name master --element Fe
python3 src/wallet/webwallet.py tx --txid <txid> --master http://127.0.0.1:8000

# transfer (goes to all listed masters)
WALLET_PASSWORD='your-password' python3 src/wallet/wallet.py --wallet master --send-to <address> --amount 5 \
    --master http://127.0.0.1:8000 --master http://127.0.0.1:8001

# change the password of one wallet (others are unaffected): the old one is
# asked once, the new one twice
python3 src/wallet/wallet.py --wallet master --change-password
```

### Master HTTP API

| Method and path | Purpose |
|---|---|
| `POST /register-worker`, `POST /get-template`, `POST /submit-template-result` | template worker protocol (offer -> result -> verification); `session` is mandatory |
| `POST /submit-state` | streaming upload of `-RESTART.wfn` (binary body), answer `sha256` |
| `GET /register-worker` | closed (`410`): registration only with a nonce signature |
| `GET /queue-status` | template pool summary: queued results, live offers, workers |
| `GET /work/height` | public status: element and chain height (does not register a worker) |
| `POST /tx/submit` | accept a signed transaction into the mempool |
| `GET /tx/mempool` | `{count, txids}` (bodies only with `full=1` from loopback) |
| `GET /chain/height`, `GET /chain/block/{seq}`, `GET /chain/blob/{sha}` | chain synchronisation |
| `GET /utxo/snapshot`, `GET /utxo/proof` | the unspent set of a height and inclusion proofs (checked against `utxo_root`) |
| `POST /chain/announce` | "I have a new block" from a peer |
| `POST /chain/push` | a peer pushes one block together with its state (encrypted) |
| `GET/POST/DELETE /admin/peers` | peer list |
| `GET /admin/status`, `GET/POST /admin/config` | state and settings |
| `GET /register-challenge` | one-time nonce to prove the worker key |
| `GET/DELETE /admin/keys`, `POST /admin/passwd` | master keys and password |
| `GET /admin/balances` | master and worker balances |
| `GET /admin/chain` | chain verification |

### Ports

| What | Port | Who listens |
|---|---|---|
| Master API (queue, blocks, transactions) | 8000 | `src/master/main.py` |
| Web panel HTTPS / HTTP | 8443 / 8080 | `src/webserver/index.js` |
| Worker | - | listens on nothing, outgoing only |

---

## Project layout

```text
cp2k-mace-project/
├── Dockerfile                 # CP2K 2026.2 + Python + Node + MACE
├── Makefile                   # build/publish images to GHCR
├── run.sh                     # container launcher (Docker)
├── scripts/container_start.sh # container entry: panel, master, worker
├── README.md                  # this file (English)
├── README_RU.md               # Russian version
├── pyproject.toml             # package metadata (pip install -e .)
├── src/
│   ├── dftnet/                # layered package (no other src module imports up)
│   │   ├── core/              # money, reason codes, identity, net policy
│   │   ├── protocol/          # wire canon, consensus, crypto, tx, block, geometry
│   │   ├── chain/             # blocks (zip), UTXO, fees, SQLite index; -m dftnet.chain
│   │   ├── transport/         # secure envelope, HTTP client
│   │   ├── wallet/            # keys, operations, panel adapter
│   │   ├── worker/            # CP2K input/parsing, runner, stub
│   │   └── master/            # state, queue, mempool, workers, blobs, API
│   ├── i18n.py                # translation helper (en/ru catalogues)
│   ├── config_loader.py       # config.json loader
│   ├── webadmin.py            # admin helper
│   ├── master/                # main.py entry point
│   ├── worker/                # template_worker.py, worker_stub.py entry points
│   ├── wallet/                # wallet.py, webwallet.py entry points
│   ├── webserver/             # web panel (Express + EJS), i18n
│   ├── config.json          # master settings
│   ├── worker.json          # worker settings (never read by the master)
│   └── wallet.json          # wallet settings (results dir, confirmations)
├── mace_pipeline/             # MACE: training, BFGS, HTML
├── test/                      # test_zero_trust.py, check_project.py, probe_wfn.py
├── doc/                       # bilingual format/architecture docs
├── results/                   # created automatically (not in git)
└── TODO.md                    # roadmap (translation, refactoring)
```

---

## Run scenarios

Three typical setups: several workers on one machine, a master on a remote server,
and background operation.

### Several workers on one machine

A worker never creates a wallet - it opens an existing one by name. Create it
once in the project container:

```bash
docker exec -it cp2k-mace-cpu bash -c \
  'WALLET_PASSWORD=your-worker-password python3 src/wallet/wallet.py --create worker'
```

Then start as many as needed (ports 8444/8001 belong to the worker's own panel):

```bash
WORKER_WALLET=worker WORKER_PASSWORD=your-worker-password \
  ./run.sh -d --cpu --name worker1 --port 8444 --port2 8001 --worker
WORKER_WALLET=worker WORKER_PASSWORD=your-worker-password \
  ./run.sh -d --cpu --name worker2 --port 8445 --port2 8002 --worker
```

`run.sh` passes these variables into the container through a temporary 0600
env-file, so the password does not appear in `ps` or `docker inspect`.

Or use the panel: Worker tab -> start as many as needed, no ports required
(a worker has none), the directory is shared.

### Master on a remote server

```bash
# on the server: the container and its panel; start the master in the panel :8443
sudo ufw allow 8000/tcp && sudo ufw allow 8443/tcp
./run.sh --cpu --name master --port 8443 --port2 8000 -d

# on the worker machine - the easiest is its panel :8444:
#   Wallet -> create worker; Worker -> add the master address, start
./run.sh --cpu --name worker1 --port 8444 --port2 8001 -d
```

The same worker from the CLI, once its wallet exists (created by the panel, for
example):

```bash
WORKER_WALLET=worker WORKER_PASSWORD=your-worker-password \
  ./run.sh --cpu --name worker1 --master-host 203.0.113.10 --worker -d
```

If the port is closed, tunnel it over SSH: `ssh -L 8000:127.0.0.1:8000 user@server`,
then `--master http://127.0.0.1:8000`.

If the server lists other masters in `peers`, it syncs the chain first after the
start (the height grows, no templates are offered). Workers may be started right away:
they retry the request and get work once the height stops moving.

### Background and stopping

```bash
docker logs -f cp2k-mace-cpu            # container log
docker exec -it cp2k-mace-cpu bash      # get inside
nohup python3 src/worker/template_worker.py > /workspace/results/worker_nohup.log 2>&1 &
ps aux | grep template_worker.py; kill <PID>     # find and stop
```

---

## MACE pipeline

Separate from the master: reads the chain -> `train.xyz` -> training -> BFGS -> HTML.

```bash
python3 mace_pipeline/run_mace.py                      # everything
python3 mace_pipeline/run_mace.py --element Fe
python3 mace_pipeline/run_mace.py --skip-train --model path/to.model
```

Results are in `mace_output/`: `*_train.xyz`, `*_best_n*.xyz` (one best
structure per size), `*_best_minima.xyz` (those structures in one file - what
the page shows) and `structures.html`.

**Dataset, search and the report.** Training keeps each size's own ground state
(`multiplicity: "per_size"`: Cu2/Cu4 singlet, Cu3/Cu5 doublet). The search covers the
chain's sizes plus `search.extra_sizes` above them (default 3); those are marked
**экстраполяция**. Starts are the chain's own clusters plus bonded random ones
(the chain's generator - uniform points fall apart, and BFGS then stops at step
0 with a "minimum" of separated atoms). `search.count` is starts per size. The
page shows ONE best structure per size and a table: E, E/n, d_min, fmax,
starts, distinct minima, gap to the next isomer, Δ²E (peaks = "magic numbers"),
the best DFT frame of the same size and MACE−DFT per atom. A "minimum" is the
best of the starts, not a proof of the global one; a row where BFGS hit the step
limit is marked.

The same report opens from the panel: the **MACE** tab shows an **Open
structures** link as soon as the file exists (`GET /mace/report?dir=...`, behind
the panel session, directory taken from the "Output directory" field). The panel
serves only the `html_name` file from `mace_pipeline/config.json` and only
inside the project: an arbitrary path from the browser is not read. The panel
ships its own three.js (`src/webserver/static_pages/vendor/three.module.js`,
r160, MIT), so the 3D scene **works without the internet** and the page CSP is
narrowed to `self`. `mace_output/structures.html` stays on disk as before and,
opened directly, still imports three.js from unpkg (no scene offline).

**By default it works without the internet.** The image contains the pretrained
**MACE-MP-0 (small)** - `/opt/mace-models/mace-mp-0-small.model`, 32.6 MB, a universal
model for all elements (Materials Project, ~89 elements; a separate "copper" model is
not needed). `mace_pipeline/config.json` points to this file and `"E0s": "average"`.

- A name (`"small"`) rather than a path makes MACE treat it as a foundation model and
  **download** both the model and 10 000 Materials Project structures for replay -
  without the internet that does not work, hence the file path by default.
- The dataset carries both `energy`/`forces` and `REF_energy`/`REF_forces` (the MACE
  standard): training uses explicit `--energy_key/--forces_key`, and `REF_*` makes the
  file immediately usable by default MACE tools.
- A `.model` path means multiheads finetuning, hence `--E0s` is needed ("average"
  computes atomic energies from our dataset).
- Your own model can be passed in the panel "Ready model" field - then training is
  skipped and BFGS runs on it.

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
logs/master.log                            # master log
logs/workers/worker_N.log                  # worker logs
logs/panel.log                             # panel log
logs/check_project.log                     # full check log
logs/processes/<id>.log                    # stdout/stderr of panel processes
```

```bash
python3 test/test_zero_trust.py        # offline logic tests, CP2K not needed
python3 test/attack_suite.py           # attack scenarios
python3 test/test_secure.py            # encrypted transport
python3 test/check_project.py          # full check (modules + a real Cu2 run)
python3 test/check_project.py --no-cp2k
```

Expected: `test_zero_trust.py` - 551/551, `attack_suite.py` - 23/23,
`test_secure.py` - 17/17, `check_project.py --no-cp2k` - `PASS=73 WARN=0 FAIL=0`
(full run with CP2K: `PASS=79 WARN=0 FAIL=0`, ~185 s in the test container). Run the check with
the default **Cu** system in `src/config.json`: the offline suite builds Cu
fixtures, so another element makes `test_zero_trust.py` fail by construction.
Run them **inside the container** (it has CP2K, numpy, fastapi).

Signs of a healthy run in `logs/master.log`:
`1. state read: nao=..., columns=...` -> `2. SCF converged in N steps` ->
`3. E = ... eV (computed by the master)` -> `PASS`.

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| The first run does not work | step by step: [QUICKSTART §10](doc/en/QUICKSTART.md#10-if-something-is-wrong-in-the-first-10-minutes) |
| The master stops at start with `chain is damaged: … no state file blobs/….wfn` | The chain has blocks without `.wfn` (structural sync), while `dft_status.json` still calls them verified: `migrate()` marks the prefix verified when the status file is missing, and the GC deletes blobs of rolled-back blocks. The check now demotes exactly those blocks (`state file is missing - verification re-queued`) and the lazy verifier fetches the state again; the node starts. Do not "repair" it by deleting `dft_status.json` - that repeats the migration. |
| `libcuda.so.1: cannot open shared object file` | GPU image without a GPU/drivers: run with `--cpu` or install the NVIDIA Container Toolkit. |
| `Docker daemon not accessible` | `run.sh` adds the user to the `docker` group; sign in again. |
| `port is already allocated` | the host port is taken: `--port2 8002` or `--port 8445`. |
| The panel does not open | check that the web server is running: `docker exec -it cp2k-mace-cpu bash -c "ps aux | grep node"`. |
| The master pays no reward | the worker has no confirmed coins or the address does not look like one (bech32) - see the master log. |
| The worker finds no work | the master is busy syncing (`busy`) - wait, or point to another master. |
| The panel says "started outside the panel" | the master was started from a terminal: the panel sees it but only the terminal can stop it. |

---

## License

MIT - see [LICENSE](LICENSE).
