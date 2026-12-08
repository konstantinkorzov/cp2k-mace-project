# CP2K-MACE: the first run

Step by step, from a clean computer to the first accepted calculation. Everything
here is done **once**; the full parameter reference is in
[README.md](../../README.md), the theory is in the [whitepaper](WHITEPAPER.md).

[Русская версия](../ru/QUICKSTART.md) · [README (full reference)](../../README.md)

---

## What this is

A network for distributed DFT calculations: the **master** hands out jobs,
**workers** compute clusters in **CP2K**, the master verifies every result
independently, and accepted calculations go into a blockchain chain with its own
coins. The accumulated data trains a **MACE** potential - a model that later
predicts the same quantities without DFT. A web panel in the browser drives all
of it.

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

## 1. What you are starting (30 seconds)

**One substance - one chain.** By default it is copper: the chain in `results/Cu`,
Cu coins and the Cu dataset.

**Another substance** is chosen **before the master starts** (or after it is
stopped) - the `Element` field in the master card; while the master runs, its
element does not change. For simple substances (Au, Ag, Cu, Fe, Al) picking the
element from the list is enough. A composite system is set in `src/config.json`,
object `system`:

```json
"system": {
  "value": {
    "name": "Al2O3",
    "composition": {"Al": 2, "O": 3},
    "atom_diameter": 1.8
  }
}
```

`name` is the chain name and the `results/Al2O3` directory; `composition` is the
formula unit; keys and element symbols are ASCII. After the edit pick
**`Config.json - custom composition`** in the `Element` list and start the master -
it reads this object.

**A chain starts only if it does not exist yet.** If blocks for that substance
already exist in `results/<name>`, the master continues them instead of starting
over. Changing the substance means switching to another chain with its own coins;
the old one stays on disk.

**The chain of blocks.** Every accepted calculation is a block: it links to the
previous one and carries the verified result, so history cannot be silently
replaced. The same chain holds the coins (they pay for calculations) and the MACE
dataset. You do not need to know this to start.

**Wallets.** A wallet is created in the panel, with a password of your own (at
least 12 characters); a password cannot be recovered. One wallet may run a
master, a worker, or several workers - the role does not own the wallet.

## 2. What you need

Linux or Windows + WSL2, Docker, `git`, ~40 GB of disk (~15 GB CPU / ~24 GB GPU
image plus calculation data).

- Windows: WSL2 - <https://learn.microsoft.com/windows/wsl/install>,
  Docker Desktop - <https://docs.docker.com/desktop/setup/install/windows-install/>
  (after installing, enable **Settings -> Resources -> WSL Integration** for Ubuntu).
- Linux: `run.sh` installs Docker itself (needs `sudo` and the internet); manually -
  <https://docs.docker.com/engine/install/ubuntu/>.

## 3. Code, container, panel

```bash
git clone https://github.com/konstantinkorzov/cp2k-mace-project.git
cd cp2k-mace-project
chmod +x run.sh
./run.sh --cpu -d
```

The image already contains CP2K, the Python runtime and the panel's Node
dependencies: no `npm install` and no network access are needed at start. The
container starts the **panel**; the master and the workers are started in the
browser. No password has to be put on the command line.

Logs: `logs/` inside the container (`./panel.sh logs`, `docker exec ... tail -f
logs/master.log`).

### 3.1. The administrator password

Signing in is mandatory. On its **first** start the panel creates the
administrator `admin` and writes the generated password to
`results/webui_admin_password.txt` (mode 600; it is deliberately **not** printed
to the log):

```bash
cat results/webui_admin_password.txt
# the same file, read from inside the container:
docker exec cp2k-mace-cpu cat /workspace/results/webui_admin_password.txt
```

Want a password of your own from the very beginning? Set it on the **first**
run and the file is not created:

```bash
WEBUI_ADMIN_PASSWORD='your-password' ./run.sh --cpu -d
```

The variable is used only while the administrator is being created. If
`results/webui.db` already exists, the password is not regenerated: change it on
the `/password` page after signing in.

### 3.2. Sign in

Open <https://127.0.0.1:8443>. The certificate is self-signed: "Advanced ->
Proceed". User `admin`, password from 3.1.

### 3.3. First run in the panel, step by step

1. **Wallet** tab -> name `master`, a password of your own (at least 12
   characters) -> "Create". This wallet receives the master's half of every
   block reward.
2. **Master** tab -> element `Cu` (default) -> leave the port empty ("auto") ->
   "Start the master". The dialog asks for the wallet: pick `master` and type its
   password. The first start takes **a few minutes** (isolated-atom energy and a
   dry CP2K run); wait for `The server is ready to accept registrations` in the
   card's log. The card then shows the height and the queue.
3. **Wallet** tab -> name `worker`, a password of your own -> "Create". The
   worker's rewards go to this wallet.
4. **Workers** tab -> "Start the worker" -> in the dialog pick `worker` and type
   its password. A second worker can be started the same way - even on the same
   wallet: each one gets its own slot and task, and both are paid to that address.
5. Watch the work: the master card (height, queue, active), the Workers tab, and
   the **Log** button on any card. An accepted result grows the height; the coins
   become available on the Wallet tab after `confirmations` blocks (`src/wallet.json`,
   5 by default).
6. Stop: the **Stop** button on a card stops that role **and the CP2K it runs**.
   Starting it again asks for the wallet name and password again - they are never
   stored on disk.

The wallet does not have to be open on the Wallet tab to start a role: the start
dialog lists the existing names and preselects one. A role started outside the
panel (for example by the container itself, see below) appears in the same list
with the "started outside the panel" badge and can be stopped there.

**Advanced.** The container can also start the roles by itself: with
`MASTER_PASSWORD`/`WORKER_PASSWORD` in its environment (see the README, section
"run.sh") the master and one worker start immediately, and missing wallets are
created. The panel adopts them - they appear in the process list with the
"started outside the panel" badge and can be stopped there - but the passwords
then stay in the container's environment (`docker inspect` shows them), so the
browser path above is the recommended one.

### Stop and restart the panel

The panel is a Node process inside the container. `panel.sh` stops only it; it does
**not** stop the masters and workers started from the panel.

```bash
chmod +x panel.sh          # once
./panel.sh stop
./panel.sh start
./panel.sh restart
./panel.sh status
./panel.sh logs 80
```

Without the helper (the same commands):

```bash
docker exec cp2k-mace-cpu pkill -f "src/webserver/index.js"
docker exec cp2k-mace-cpu bash -c \
  "cd /workspace && mkdir -p logs && (nohup node src/webserver/index.js >> logs/panel.log 2>&1 &)"
```

`docker stop cp2k-mace-cpu` or `docker restart cp2k-mace-cpu` stops the **whole
container**, including masters and workers; use it only when you want everything
down. After a panel restart the browser session is lost (sessions live in the panel
process): open <https://127.0.0.1:8443> and sign in again.

Optional check that the environment is healthy (inside the container):
`python3 test/check_project.py` -> `FAIL=0`.

## 4. The master wallet

**Wallet** tab -> "Create". You may create as many wallets as you like, with any
names: the name only tells wallets apart. In this guide the master wallet is called
`master` and the worker wallet `worker`, so it is clear whose coins are whose.

- **Name**: `master` (in this guide; technically any).
- **Password**: **make up your own**, at least 12 characters. Do not reuse a
  password from the documentation: it cannot be recovered, and a short one is
  refused.

The panel creates a wallet only here, with the "Create" button - starting a role
never creates one. **When you press "Start the master", the dialog asks for the
wallet name and its password** and passes the pair to the master (`--wallet` +
`MASTER_PASSWORD`). The dialog lists the existing names, preselects one (the
wallet open on the Wallet tab, otherwise the first) and hides the fields with a
note about the directory it searched when there are no wallets at all.

Wallets are per results directory (`results/wallets/`): a second master started
on another port gets its own `results-<port>` directory and shares the wallets of
the first one.

## 5. The master: first start and sync

Start it as in **step 2** above (element, port "auto", wallet `master` and its
password).

The first start takes **a few minutes**; the master, in order:

1. checks the chain (`results/<element>`; on a clean machine it is empty);
2. computes the isolated-atom reference energy (CP2K; cached in
   `results/<element>/<element>_isolated_atom_energy.txt`, instant on later starts);
3. does a dry CP2K run;
4. logs `The server is ready to accept registrations` - from then on workers may
   connect;
5. if `peers` lists other masters, **synchronises the chain automatically**:
   downloads and verifies the blocks it does not have. The height in the master
   card grows, no tasks are issued, and a submitted result is answered with
   "busy": the work is not lost (the worker retries or carries it to another
   master), but it is credited only after the sync. The sync is over when the
   height stops moving.

Where to look: the master card (height, queue), its log, or from a console -
`python3 src/master/master-cli.py status`.

## 6. The worker wallet

Create it in **step 3** above: name `worker` (in this guide; technically any), a
password of **your own**, at least 12 characters. The worker's rewards go to this
wallet; the start dialog asks for the same pair.

## 7. The worker

**Workers** tab -> "Start the worker" (the panel passes every known address; the
worker pings them) -> pick `worker` and type its password, as in **step 4** above.

A worker is a client with no port of its own: it registers with the master and
asks for work every 3 seconds. If the master is still syncing, the worker gets
"busy" and waits - nothing is lost. It may be started before the master too:
the registration is retried until the master is up.

## 8. The first result

The worker gets a task from one of the masters in its list: the substance and the
number of atoms are set by that master's chain. On a freshly started Cu chain it is
a two-atom cluster, but that is not a rule - the master may compute another
substance, and the chain may already be grown.

The worker computes the issued geometry and sends the density file to the master.
The master verifies it with **its own** CP2K: the SCF must converge within 3 steps,
otherwise the task returns to the queue. An accepted result becomes a block.

- in `logs/master.log`: `1. state read: nao=...` -> `2. SCF converged in N steps`
  -> `3. E = ... eV (computed by the master)` -> `OK worker ... verification passed`;
- on the Wallet tab - the coins for the calculation become available after
  `confirmations` blocks from `src/wallet.json`, **5** by default (how to change
  it - [README, src/wallet.json](../../README.md#srcwalletjson)).

## 9. Without the panel (pure CLI)

```bash
docker exec -it cp2k-mace-cpu bash

# wallets (once): any name, a password of your own, at least 12 characters
WALLET_PASSWORD='your-password-1' python3 src/wallet/wallet.py --create master
WALLET_PASSWORD='your-password-2' python3 src/wallet/wallet.py --create worker

# master (first terminal): "The server is ready..." - workers can connect
MASTER_PASSWORD='your-password-1' python3 src/master/main.py --port 8000 --wallet master

# worker (second terminal)
WORKER_PASSWORD='your-password-2' python3 src/worker/worker.py \
    --name worker1 --wallet worker --master http://127.0.0.1:8000
```

`your-password-1` and `your-password-2` are placeholders: replace them with your own
(at least 12 characters). Do not copy passwords from the documentation - they cannot
be recovered.

The worker may also be started first: it retries the registration until the
master is up, and waits with "busy" while the master syncs the chain.

## 10. If something is wrong in the first 10 minutes

| Symptom | Cause and what to do |
|---|---|
| The panel asks for a password and there is no file | `results/webui_admin_password.txt` is written by the panel on its first start; if you set `WEBUI_ADMIN_PASSWORD`, that is the password |
| "open a wallet on the Wallet tab first" | no longer appears: the start dialog asks for the wallet name and password |
| In the start dialog: "the master exited right after the start ... FAIL wallet ..." | no wallet with that name, or a wrong password; the dialog stays open - fix the name/password (names are suggested) |
| "wallet password is shorter than 12 characters" | a new wallet password is at least 12 characters |
| The master is silent for minutes | that is the first start: `E_iso` + a dry CP2K run; watch the master log |
| The worker logs `No work: busy` | the master is syncing the chain: wait or point the worker at another (already synced) master |
| `port is already allocated` | `./run.sh --port2 8002` (API) or `--port 8445` (panel) |
| The panel does not open | `./panel.sh status`; start/restart it with `./panel.sh start` / `./panel.sh restart` - see step 3 |

## 11. Where to go next

- [README.md](../../README.md) - the [parameter reference](../../README.md#parameter-reference)
  for the master and the worker, the wallet and payments, HTLC, the HTTP API,
  [run scenarios](../../README.md#run-scenarios) (several workers, a remote master,
  background), [troubleshooting](../../README.md#troubleshooting).
- [whitepaper](WHITEPAPER.md) - why the chain exists, how a calculation is verified.
- [FORMAT](FORMAT.md) - block, transaction, hashes; [AUDIT](AUDIT.md) - audit history.
- A second master and peers: [run scenarios](../../README.md#run-scenarios) in the README.
- Slowly converging systems: `cp2k.cp2k_timeout_sec` / `cp2k.max_scf` in `src/worker.json` and
  `WORKER_CP2K_TIMEOUT` / `WORKER_MAX_SCF` - see the
  [parameter reference](../../README.md#parameter-reference).
