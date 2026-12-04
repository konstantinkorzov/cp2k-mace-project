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
  `open_wallet`, `unlock`, `list_wallets`, `rename_wallet`). A wallet still in
  the legacy `results/keys.db` is imported into a file the first time it is
  opened with its password; the old database is left as a backup.
- `--password` on the command line is deprecated (it is visible in `ps`): use
  `--password-stdin`, `WALLET_PASSWORD` or the prompt. A new password is asked
  twice and must be at least 12 characters.
- `webwallet.py` - what the panel calls: JSON commands `info/list/chains/
  create/send/passwd/tx/newkey`.
- `money.py` - money as integers: parsing and display of "1 DFT = 1 000 000 base units".

One wallet per node, shared by all chains (Cu, Fe, ...); the address is
therefore one. That is exactly why the transaction body carries the chain name
(`chain`) - otherwise one signed transfer would be valid on any chain with the
same UTXO (audit 19, C-01).
