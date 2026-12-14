# src/master - master node

Entry point: `python3 src/master/main.py --reward-address dft1... [--port 8000]`.

The master needs only the address its coinbase share is paid to; it does not
open a wallet and never asks for a password. A wallet mode (`--wallet NAME` +
`MASTER_PASSWORD`) uses the wallet's latest address.

- `main.py` - HTTP node: template pool, result acceptance, block writing,
  peer sync, admin API.
- `master-cli.py` - manage a running master from the console.

Shared modules (chain, consensus, transport, template generator) live in
`src/dftnet/`; the entry points in `src/master`, `src/worker`, `src/wallet` add
`src/` to `sys.path` themselves.

The wallet (`results/keys.db`, files in `results/wallets/`) is a separate entity
for holding and spending coins; the master and the worker do not use it.
