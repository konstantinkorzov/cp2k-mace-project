# CP2K-MACE: the first run

Step by step, from a clean computer to the first accepted calculation. Everything
here is done **once**; the full parameter reference is in
[README.md](../../README.md), the theory is in the [whitepaper](WHITEPAPER.md).

[Русская версия](../ru/QUICKSTART.md) · [README (full reference)](../../README.md)

---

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

**Nothing is created automatically.** A wallet is created by hand, and the master
does not start without one. A wallet password is at least 12 characters and cannot
be recovered.

## 2. What you need

Linux or Windows + WSL2, Docker, `git`, ~40 GB of disk (~13 GB CPU / ~21 GB GPU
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
./run.sh --cpu -d      # pulls the image, starts the container in the background

# web panel inside the container
# (if node_modules is missing - the container started without internet - prepend `npm install &&`)
docker exec -d cp2k-mace-cpu bash -c "cd /workspace && node src/webserver/index.js"
```

Open <https://127.0.0.1:8443> - the certificate is self-signed, "Advanced ->
Proceed". Signing in is mandatory: on its **first** run the panel generates the
administrator password and writes it to `results/webui_admin_password.txt` (mode
600; it is deliberately **not** printed to the log).

You may set your own password in advance by passing it as an environment variable to
the **first** panel start:

```bash
docker exec -d cp2k-mace-cpu bash -c \
  "WEBUI_ADMIN_PASSWORD='your-password' node src/webserver/index.js"
```

The variable is used only when the administrator is created: if `results/webui.db`
already exists, change the password on the `/password` page.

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

The wallet opens at once. **How the master learns its wallet:** the panel remembers
the opened wallet (name + password) and starts the master with `--wallet <name>` and
the password in `MASTER_PASSWORD`. It never creates a wallet or guesses one - so
before "Start the master" the wallet open on the Wallet tab must be `master`.
Without a wallet the master exits with `FAIL`.

## 5. The master: first start and sync

**Master** tab -> `Element` (copper - Cu - by default) -> "Start the master"
(port and directory are auto). The master wallet is already open (step 4) - the
panel passes it into the start.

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

**Wallet** tab -> "Create": name `worker` (in this guide; technically any), a
password of **your own**, at least 12 characters. The worker's rewards go to this
wallet. It becomes the opened one; when the worker starts, the panel passes it
the same way as to the master in step 4. If you restart the **master** later, open
the `master` wallet again first.

## 7. The worker

**Worker** tab -> tick the master -> "Start the worker". The panel passes the worker
the **opened** wallet (`--wallet` + `WORKER_PASSWORD`) - so the wallet open on the
Wallet tab before the start must be `worker`.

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

- in `results/main.log`: `1. state read: nao=...` -> `2. SCF converged in N steps`
  -> `3. E = ... eV (computed by the master)` -> `OK worker ... verification passed`;
- on the Wallet tab - the coins for the calculation become available after
  `coinbase_confirmations` blocks, **5** by default (how to change it -
  [README, src/config.json](../../README.md#srcconfigjson)).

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
| "open a wallet on the Wallet tab first" | the master needs an **opened** wallet: Wallet tab -> "Create"/open |
| "wallet password is shorter than 12 characters" | a new wallet password is at least 12 characters |
| The master exited with `FAIL ... wallet` | there is no wallet with that name: wallets are created only by hand (panel or `wallet.py --create`) |
| The master is silent for minutes | that is the first start: `E_iso` + a dry CP2K run; watch the master log |
| The worker logs `No work: busy` | the master is syncing the chain: wait or point the worker at another (already synced) master |
| `port is already allocated` | `./run.sh --port2 8002` (API) or `--port 8445` (panel) |
| The panel does not open | `node src/webserver/index.js` is not running - see step 3 |

## 11. Where to go next

- [README.md](../../README.md) - the [parameter reference](../../README.md#parameter-reference)
  for the master and the worker, the wallet and payments, HTLC, the HTTP API,
  [run scenarios](../../README.md#run-scenarios) (several workers, a remote master,
  background), [troubleshooting](../../README.md#troubleshooting).
- [whitepaper](WHITEPAPER.md) - why the chain exists, how a calculation is verified.
- [FORMAT](FORMAT.md) - block, transaction, hashes; [AUDIT](AUDIT.md) - audit history.
- A second master and peers: [run scenarios](../../README.md#run-scenarios) in the README.
- Slowly converging systems: `cluster.execution.cp2k_timeout_sec` / `max_scf` and
  `WORKER_CP2K_TIMEOUT` / `WORKER_MAX_SCF` - see the
  [parameter reference](../../README.md#parameter-reference).
