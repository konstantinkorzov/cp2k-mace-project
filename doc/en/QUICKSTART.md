# CP2K-MACE: the first run

Step by step, from a clean computer to the first accepted calculation. Everything
here is done **once**; the full parameter reference is in
[README.md](../../README.md), the theory is in the [whitepaper](WHITEPAPER.md).

[Русская версия](../ru/QUICKSTART.md) · [README (full reference)](../../README.md)

---

## 1. What you are starting (30 seconds)

- The network computes clusters of **one substance**. By default it is copper,
  `Cu`: the `results/Cu` chain, Cu coins, the Cu dataset. **Another substance** is
  chosen before the first block: the "Element" field in the master card
  (Au/Ag/Cu/Fe/Al) - the panel writes it into `src/config.json` -> `system`;
  composites (Al2O3, NaCl) are set in `src/config.json` by hand and started with
  the "Config.json - custom composition" item. Changing the element means another
  chain with its own coins; the old one stays on disk.
- Every accepted calculation becomes a block of the **chain**: a block links to
  the previous one and carries the verified result, so history cannot be silently
  replaced. The same chain holds the coins (they pay for calculations) and the
  MACE dataset. You do not need to know this to start.
- **Nothing is created automatically.** A wallet is created by hand, and the
  master does not start without one. A wallet password is **at least 12
  characters** and **cannot be recovered**.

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
Proceed". Signing in is mandatory: the administrator password is generated on the
first run into `results/webui_admin_password.txt` (mode 600; it is deliberately
**not** printed to the log). You may set your own in advance with
`WEBUI_ADMIN_PASSWORD`.

Optional check that the environment is healthy (inside the container):
`python3 test/check_project.py` -> `FAIL=0`.

## 4. The master wallet

**Wallet** tab -> "Create": name `master`, password `master2026!!` (any 12+
characters). The wallet opens at once. The master uses the **opened** wallet as
its payout address; without a wallet it exits with `FAIL`.

The password cannot be recovered - write it down. The name is just an identifier;
the password may be shared by several wallets.

## 5. The master: first start and sync

**Master** tab -> "Element" (copper - Cu - by default) -> "Start the master"
(port and directory are auto).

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

**Wallet** tab -> "Create": name `worker`, password `worker2026!!`. The worker's
rewards go to this wallet. It becomes the opened one - if you restart the
**master** later, open the `master` wallet again first.

## 7. The worker

**Worker** tab -> tick the master -> "Start the worker".

A worker is a client with no port of its own: it registers with the master and
asks for work every 3 seconds. If the master is still syncing, the worker gets
"busy" and waits - nothing is lost. It may be started before the master too:
the registration is retried until the master is up.

## 8. The first result

The worker takes a task (the first one is a 2-atom Cu cluster; for another
composition - its formula unit), computes it and sends the density file to the
master. The master verifies it with **its own** CP2K: the SCF must converge within
3 steps, otherwise the task returns to the queue. An accepted result becomes a block.

- in `results/main.log`: `1. state read: nao=...` -> `2. SCF converged in N steps`
  -> `3. E = ... eV (computed by the master)` -> `OK worker ... verification passed`;
- on the Wallet tab - the coins for the calculation (available after
  `coinbase_confirmations` blocks, 1 by default); the master gets its share of the
  emission;
- from there the cluster size grows by schedule; the dataset feeds `mace_pipeline`.

## 9. Without the panel (pure CLI)

```bash
docker exec -it cp2k-mace-cpu bash

# wallets (once): name + password of at least 12 characters
WALLET_PASSWORD=master2026!! python3 src/wallet/wallet.py --create master
WALLET_PASSWORD=worker2026!! python3 src/wallet/wallet.py --create worker

# master (first terminal): "The server is ready..." - workers can connect
MASTER_PASSWORD=master2026!! python3 src/master/main.py --port 8000 --wallet master

# worker (second terminal)
WORKER_PASSWORD=worker2026!! python3 src/worker/worker.py \
    --name worker1 --wallet worker --master http://127.0.0.1:8000
```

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
