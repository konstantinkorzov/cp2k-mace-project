# src/master - master node

Entry point: `python3 src/master/main.py --reward-address dft1... [--port 8000]`.

The master needs only the address its coinbase share is paid to; it does not
open a wallet and never asks for a password. The legacy `--wallet NAME`
(+ `MASTER_PASSWORD`) is still accepted and uses the wallet's latest address.

- `main.py` - HTTP node: task queue, result acceptance, block writing,
  peer sync, admin API.
- `master-cli.py` - manage a running master from the console.

Shared modules (chain, consensus, transport, geometry generator) live in the
`src/` root; when a file is run its directory does not become `sys.path[0]` -
`main.py` adds `src/`, `src/master`, `src/worker`, `src/wallet` itself (see the
layout block at the top of the file). Therefore bare imports (`import chain`,
`import wallet_store`) work with any launch method.

The wallet (`results/keys.db`, files in `results/wallets/`) is a separate entity
for holding and spending coins; the master and the worker do not use it.
