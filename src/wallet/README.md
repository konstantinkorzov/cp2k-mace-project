# src/wallet - wallet and wallet panel

- `wallet.py` - CLI: create/show a wallet, balance, unspent outputs, assemble
  and sign a transfer. `python3 src/wallet/wallet.py --help`.
- `wallet/file.py` - one encrypted file per wallet (`results/wallets/<name>.wallet.json`),
  Bitcoin-style: the password (Argon2id) wraps a random master key, and every
  seed is sealed with it (ChaCha20-Poly1305, the address is in the AAD). A
  wrong password fails on the AEAD tag; a password change re-seals 32 bytes.
- `wallet/hd.py` - HD addresses: one master seed, address `i` is
  `HMAC-SHA256(seed, "cp2k-hd-v1" || i)`; a transfer sends change to a fresh
  address (`add_key`).
- `wallet/store.py` - the API over the files (`open_db`, `create_wallet`,
  `open_wallet`, `unlock`, `list_wallets`, `rename_wallet`). The store is the
  `wallets/` directory: there is no database any more, and the path passed to
  `open_db` is only the directory anchor.
- `--password` on the command line is deprecated (it is visible in `ps`): use
  `--password-stdin`, `WALLET_PASSWORD` or the prompt. A new password is asked
  twice and must be at least 12 characters.
- `webwallet.py` - what the panel calls: JSON commands `info/list/chains/
  create/send/passwd/tx/newkey`.
- `src/wallet.json` - wallet-local settings: `results_dir`, the default
  `element`, `confirmations` for received transfers, `dft_finality`
  (`block` default / `warn` / `off`: local policy over `dft_status.json`;
  coins above the locally CP2K-verified prefix are shown as `awaiting_dft`
  and, under `block`, are neither credited nor spent), and `masters` used
  when none are passed. The panel and `webwallet.py` read it on every
  call; command-line flags override the file.
- `money.py` - money as integers: parsing and display of "1 DFT = 1 000 000 base units".

One wallet store per node, shared by all chains (Cu, Fe, ...). The transaction
body carries the chain identity (`forkid` = block 1's `block_id`) so a signed
transfer is valid only on its own chain.
