# CP2K-MACE: the first run

Step by step, from a clean computer to the first accepted calculation. Everything
here is done **once**; the full parameter reference is in
[README.md](../../README.md), the theory is in the [whitepaper](WHITEPAPER.md).

[Русская версия](../ru/QUICKSTART.md) · [README (full reference)](../../README.md)

---

## Overview and terminology

This is a network for distributed DFT calculations: the **master** issues work,
**workers** compute clusters in **CP2K**, the master independently verifies every
result, and accepted calculations are committed to a blockchain with its own
coins. The accumulated data is used to train a **MACE** potential — a model that
later predicts the same quantities without DFT. A web panel provides the
operator interface.

- **Master** — the node that maintains the chain, issues templates, verifies
  results with CP2K, assembles blocks, pays the worker and serves the panel. It
  is the only role with a listening port.
- **Worker** — a computing node: it obtains a template from any master, runs
  CP2K and submits the electronic state; the reward is sent to the payout
  address bound to the template. It has no listening port.
- **Wallet** — a separate entity holding keys (Ed25519 + ML-DSA-65) and
  addresses for coins. It is required to spend coins; a role needs only a
  `dft1...` reward address.
- **CP2K** — the quantum-chemistry (DFT) program that computes the energy and
  forces of a cluster.
- **MACE** — a machine-learned interatomic potential trained on accepted
  calculations; it predicts the same quantities much faster than DFT.

## 1. What you are starting (30 seconds)

**One substance — one chain.** By default it is copper: the chain in
`results/Cu`, Cu coins and the Cu dataset.

**Another substance** is chosen **before the master starts** (or after it is
stopped) — the `Element` field in the master card; while the master runs, its
element does not change. For simple elements (Au, Ag, Cu, Fe, Al, …) picking the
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
**`Config.json — custom composition`** in the `Element` list and start the
master — it reads this object.

**A chain starts only if it does not exist yet.** If blocks for that substance
already exist in `results/<name>`, the master continues them instead of starting
over. Changing the substance means switching to another chain with its own
coins; the old one stays on disk.

**The chain of blocks.** Every accepted calculation is a block: it links to the
previous one and carries the verified result, so history cannot be silently
replaced. The same chain holds the coins and the MACE dataset. You do not need
to know this to start.

**Wallets.** A wallet is a separate entity, created in the panel with a password
of your own (at least 12 characters); the password cannot be recovered. One
wallet may hold the coins of a master, a worker or several workers — the role
does not own the wallet, it only receives a reward address.

## 2. What you need

Linux or Windows + WSL2, Docker, `git`, ~40 GB of disk (~15 GB CPU / ~24 GB GPU
image plus calculation data).

- Windows: **WSL2** is required — <https://learn.microsoft.com/windows/wsl/install>.
  Docker Desktop is not required: when `./run.sh` runs inside WSL2, the script
  installs the native Linux Docker Engine itself (same path as on Linux), adds
  the user to the `docker` group (and immediately re-execs via `sg docker`),
  starts the daemon and enables autostart through `systemd` (writing
  `[boot] systemd=true` to `/etc/wsl.conf` when needed). If systemd was not
  active in the current WSL boot, Docker is started for this session and one
  `wsl --shutdown` in PowerShell (then reopen Ubuntu) activates the autostart.
- **WSL1 cannot run the native Docker Engine or systemd.** On WSL1 the script
  prints a warning and the upgrade commands: `wsl --set-default-version 2` and
  `wsl --set-version <distro> 2`. Converting a running WSL1 from inside is not
  possible: the distro must be stopped and the Windows Virtual Machine Platform
  feature may need administrator rights and a reboot.
- Linux: `run.sh` installs Docker automatically when it is missing (requires
  root/`sudo` and internet access): Debian, Ubuntu and derivatives via the
  official Docker apt repository (fallback: `docker.io`), Fedora/RHEL-family via
  `dnf`, Arch via `pacman`, openSUSE via `zypper`. WSL2 uses the same apt path,
  plus the systemd/group/autostart setup for WSL. If `git` is missing in a
  minimal image, install it first (`apt install git`, `dnf install git`,
  `pacman -S git`). Manual installation:
  <https://docs.docker.com/engine/install/>.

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
run; the generated file is then not used:

```bash
WEBUI_ADMIN_PASSWORD='your-password' ./run.sh --cpu -d
```

The variable is used only while the administrator is being created. If
`results/webui.db` already exists, the password is not regenerated: change it on
the `/password` page after signing in.

### 3.2. Sign in

Open <https://127.0.0.1:8443>. The certificate is self-signed: "Advanced →
Proceed". User `admin`, password from 3.1.

### 3.3. First run in the panel, step by step

1. **Reward address** (once): **Wallet** tab → name `master`, a password of
   your own (at least 12 characters) → "Create" → copy the `dft1...` address.
   Or use any address you control. The roles never open a wallet: they only
   need this address. The wallet is for spending the coins later.
2. **Master** tab → element `Cu` (default) → leave the port empty ("auto") →
   "Start the master". The dialog asks for the **reward address**: paste it. No
   wallet name and no password are asked. The first start takes **a few
   minutes** (isolated-atom energy and a dry CP2K run); wait for `The server is
   ready to accept registrations` in the card's log. The card then shows the
   height and the template pool. While the master runs, Element, Port and
   Settings are locked (one master at a time).
3. **Worker** tab → "Start the worker" → the dialog asks for the worker reward
   address (the same one is fine; then all coins go to it). A second worker can
   be started the same way — even with the same address: each one gets its own
   slot and template (up to `max_workers_per_address`, 8 by default), and both
   are paid to that address. The worker card shows the current element and size
   of its template, the reward address and the live log.
4. Watch the work: the master card (height, template pool, live offers), the
   Worker tab, and the **Log** button on any card. An accepted result grows the
   height; the coins become available on the Wallet tab after `confirmations`
   blocks (`src/wallet.json`, 5 by default; a coinbase reward matures in 30
   blocks by consensus).
5. Stop: the **Stop** button on a card stops that role **and the CP2K it runs**.
   Starting it again asks for the reward address again — no password.

The wallet does not have to be open on the Wallet tab to start a role: the start
dialog asks only for a `dft1...` address (the last one used is prefilled). A role
started outside the panel (for example by the container itself, see below)
appears in the same list with the "started outside the panel" badge and can be
stopped there.

**Advanced.** The container can also start the roles by itself: with
`MASTER_REWARD_ADDRESS`/`WORKER_REWARD_ADDRESS` in its environment (see the
README, section "run.sh") the master and one worker start immediately, without
wallets or passwords. The panel adopts them — they appear in the process list
with the "started outside the panel" badge and can be stopped there.

## 4. The reward address

The roles do not use a wallet: the master and the worker need only a **payable
address** `dft1...` that receives the block reward (like a mining pool). Take it
from a wallet you created (**Wallet** tab → "Create" → copy the address) or
from any address you control — creating a wallet is not required to start.

- **Address**: 63 characters starting with `dft1`; the panel checks the shape,
  the master and the worker check the bech32 checksum.
- **Wallet** is needed separately — to **spend** coins. Its password (at least
  12 characters) cannot be recovered; a role never asks for it.

On start the master and the worker ask only for the address and pass it as
`--reward-address`; the last used one is prefilled.

Wallets are per results directory (`results/wallets/`). The panel runs **one
master at a time**: Element, Port and Settings are locked while it runs — stop it
to change them. A second master on another port is a CLI scenario (it gets its
own `results-<port>` directory; a shared reward address is passed explicitly).

## 5. Stop and restart the panel

The panel is a Node process inside the container. `panel.sh` stops only it; it
does **not** stop the masters and workers started from the panel (they are
separate process groups and are adopted again after the panel restarts).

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
`python3 test/check_project.py` → `FAIL=0`.

## 6. The master: first start and sync

Start it as in **step 2** above (element, port "auto", reward address).

The first start takes **a few minutes**; the master, in order:

1. checks the chain (`results/<element>`; on a clean machine it is empty);
2. computes the isolated-atom reference energy (CP2K; cached in
   `results/<element>/<element>_isolated_atom_energy.txt`, instant on later starts);
3. does a dry CP2K run;
4. logs `The server is ready to accept registrations` — from then on workers may
   connect;
5. if `peers` lists other masters, **synchronises the chain automatically**:
   downloads and verifies the blocks it does not have. The height in the master
   card grows, no templates are offered, and a submitted result gets a transient refusal
   "busy": the work is not lost (the worker retries or carries it to another
   master), but it is credited only after the sync. The sync is over when the
   height stops moving.

Where to look: the master card (height, template pool), its log, or from a console —
`python3 src/master/master-cli.py status`.

## 7. The worker

**Worker** tab → "Start the worker" (the panel passes every known master
address; the worker pings them) → type the reward address. The same master
address as the master is fine: all coins then arrive there.

A worker is a client with no port of its own: it registers with a master
(one-time nonce proof of its node key) and asks for work. If the master is still
syncing, the worker gets "busy" and waits — nothing is lost; a finished result
stays in its local outbox and is offered to the next master without recomputing
CP2K. It may be started before the master too: registration is retried until
the master is up.

## 8. The first result

The worker gets a template from one of the masters in its list: the substance and
the number of atoms are set by that master's chain. On a freshly started Cu chain
it is a two-atom cluster, but that is not a rule — the master may compute another
substance, and the chain may already be grown.

The worker computes the geometry draw of the template and sends the density file
to the master. It runs the local SCF ladder (baseline OT DIIS → FULL_ALL →
SMEAR preparation → OT CG → consensus polish) inside the template deadline; the
final state is always checked with the exact template profile. The master
verifies it with **its own** CP2K: the SCF must converge within **3 steps for an
OT profile** or **6 steps for a SMEAR profile**, otherwise the result is refused
and the worker asks for a new template. Results with the CP2K WAVELET boundary
warning (too-small cell) are refused even if CP2K exits with code 0. An accepted
result becomes a block.

- in `logs/master.log`: `1. state read: nao=...` → `2. SCF converged in N steps`
  → `3. E = ... eV (computed by the master)` → `OK worker ... verification passed`;
- on the Wallet tab — the coins for the calculation become available after
  `confirmations` blocks from `src/wallet.json`, **5** by default (how to change
  it — [README, src/wallet.json](../../README.md#srcwalletjson)).

## 9. Without the panel (pure CLI)

```bash
docker exec -it cp2k-mace-cpu bash

# master (first terminal): "The server is ready..." — workers can connect
python3 src/master/main.py --port 8000 --reward-address dft1...

# worker (second terminal)
python3 src/worker/template_worker.py \
    --name worker1 --reward-address dft1... --master http://127.0.0.1:8000
```

`dft1...` is your address (63 characters). No wallet is needed to start; a legacy
wallet mode (`--wallet`/`MASTER_PASSWORD` or `--wallet`/`WORKER_PASSWORD`) is
also supported.

The worker may also be started first: it retries the registration until the
master is up, and waits with "busy" while the master syncs the chain.

## 10. If something is wrong in the first 10 minutes

| Symptom | Cause and what to do |
|---|---|
| The panel asks for a password and there is no file | `results/webui_admin_password.txt` is written by the panel on its first start; if you set `WEBUI_ADMIN_PASSWORD`, that is the password |
| In the start dialog: "the master exited right after the start ... FAIL reward address ..." | the address failed validation (a typo or the checksum); the dialog stays open — fix the address |
| "wallet password is shorter than 12 characters" | that is the wallet for spending (Wallet tab), not a role: a new wallet password needs 12+ characters |
| The master is silent for minutes | that is the first start: `E_iso` + a dry CP2K run; watch the master log |
| The worker logs `no template: busy` | the master is syncing or verifying: wait or point the worker at another (already synced) master |
| The worker log shows `acceptance quota exhausted` | a new key has a small pool (2 acceptances/h) until it has accepted history; after the first block the history is recorded automatically |
| `port is already allocated` | `./run.sh --port2 8002` (API) or `--port 8445` (panel) |
| The panel does not open | `./panel.sh status`; start/restart it with `./panel.sh start` / `./panel.sh restart` — see §5 |
| The master exits with `chain is damaged: ... no state file` | structural blocks without `.wfn` were previously marked verified; the node now demotes them and the lazy verifier re-downloads the state — just restart (do not delete `dft_status.json`) |

## 11. Where to go next

- [README.md](../../README.md) — the [parameter reference](../../README.md#parameter-reference)
  for the master and the worker, the wallet and payments, HTLC, the HTTP API,
  [run scenarios](../../README.md#run-scenarios) (several workers, a remote master,
  background), [troubleshooting](../../README.md#troubleshooting).
- [whitepaper](WHITEPAPER.md) — why the chain exists, how a calculation is verified.
- [FORMAT](FORMAT.md) — block, transaction, hashes; [CONSENSUS](CONSENSUS.md) — templates and rewards; [AUDIT](AUDIT.md) — current security posture.
- A second master and peers: [run scenarios](../../README.md#run-scenarios) in the README.
- Slowly converging systems: `cp2k.cp2k_timeout_sec`, `cp2k.max_scf` and
  `cp2k.template_deadline_sec` in `src/worker.json` and `WORKER_CP2K_TIMEOUT` /
  `WORKER_TEMPLATE_DEADLINE` — see the
  [parameter reference](../../README.md#parameter-reference).
