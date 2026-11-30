# src/master - master node

Entry point: `python3 src/master/main.py --wallet NAME [--port 8000]`.

- `main.py` - HTTP node: task queue, result acceptance, block writing,
  peer sync, admin API.
- `master-cli.py` - manage a running master from the console.

Shared modules (chain, consensus, transport, geometry generator) live in the
`src/` root; when a file is run its directory does not become `sys.path[0]` -
`main.py` adds `src/`, `src/master`, `src/worker`, `src/wallet` itself (see the
layout block at the top of the file). Therefore bare imports (`import chain`,
`import wallet_store`) work with any launch method.

The wallet (`results/keys.db`) is shared by the master, workers and the panel.
