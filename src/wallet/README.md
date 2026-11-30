# src/wallet - wallet and wallet panel

- `wallet.py` - CLI: create/show a wallet, balance, unspent outputs, assemble
  and sign a transfer. `python3 src/wallet/wallet.py --help`.
- `wallet_store.py` - SQLite key store (`results/keys.db`), stdlib-only
  cryptography (scrypt + Ed25519), private keys are encrypted.
- `webwallet.py` - what the panel calls: JSON commands `info/list/chains/
  create/send/passwd/tx/newkey`.
- `money.py` - money as integers: parsing and display of "1 DFT = 1 000 000 base units".

One wallet per node, shared by all chains (Cu, Fe, ...); the address is
therefore one. That is exactly why the transaction body carries the chain name
(`chain`) - otherwise one signed transfer would be valid on any chain with the
same UTXO (audit 19, C-01).
