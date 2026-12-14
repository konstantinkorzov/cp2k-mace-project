# Light client (hash trust level)

Fetches the chain of one element and verifies it **without CP2K**. This is the
data source for the MACE experiments; it is not part of the network protocol.

```
python3 mace_pipeline/light/client.py --element Cu \
    --master 127.0.0.1:8000 --cache mace_pipeline/light/cache
```

`--master` is the address of a master that serves this element (repeatable for
several masters; `http://` is added when the scheme is missing; the default is
`127.0.0.1:8000`). The client asks it for `/chain/height` and
`/chain/block/<seq>`.

What it downloads: `/chain/height` and `/chain/block/<seq>` (a zip of tens of
KB). The state blob is **not** downloaded - training needs `dft.json` only.

What it checks:

- `validate_header` (schedule, dim, chemistry, canonical diameter, ...);
- `prev_id` chain and `block_id` (canonical wire hash);
- `dft_sha256` of `dft.json` and `tx_root` of the transactions;
- finite numbers in `dft.json`;
- template hash, geometry and species re-derived from the block header
  (`template_hash` -> template seed -> draw).

**Trust level: hash.** These checks prove integrity and that the geometry is
the one the chain dictates. They do **not** prove that E/F came from CP2K: a
forged block with invented energies passes all of them. Frames are therefore
stored with `physics_verified: false`. `--verify-sample N` (with `--cp2k` and
`--cp2k-timeout`) downloads blobs for N frames and recomputes E/F locally; the
frame becomes `physics_verified: true` only when every number matches, and a
mismatch is recorded as `physics_problems` while the block stays `status: ok`.

Layout:

```
cache/blocks/000001.zip      verified blocks, one file per seq
cache/rejected/<seq>.zip     blocks that failed a check (with the reason)
cache/manifest.json          height, head, per-block facts, sources
```

A head change at the same height triggers a full re-verification of the cache.
If two masters disagree on the head, the client warns and continues with the
first - data may be stale, and that is visible in the manifest.

## Training on the cache

```
python3 mace_pipeline/run_mace.py --element Cu --cache mace_pipeline/light/cache
```

`cache_frames.load_cache_frames()` turns cache blocks into the same frames
`read_blocks` produces (geometry, energy, forces, species, multiplicity, seed,
plus what E_form needs); blocks with status != "ok" never reach the dataset.
`--require-verified` keeps only frames whose E/F were recomputed - at the hash
level there are none yet, so it refuses instead of silently training on
unverified numbers.

## Sampling the physics

```
python3 mace_pipeline/light/client.py --element Cu --master 127.0.0.1:8000 \
    --verify-sample 3
```

For N random blocks the state blob is downloaded (`/chain/blob/<sha>`, its
sha256 is checked) and E/F are recomputed by a local CP2K with the config
rebuilt from the header (composition, chemistry, charge, multiplicity, network
profile). A block whose energy disagrees (tolerance
`consensus.peer_tol_energy_ev`) is recorded with `physics_problems`, not
trusted; a match sets `physics_verified: true`. Compared: energy (tolerance
`consensus.peer_tol_energy_ev`), per-component forces (0.02 eV/A), and the
observables the master compares for peer blocks - gap and Koopmans/HOMO/LUMO
(0.01 eV), magnetic moment (0.05 μB), dipole (0.01 D), max/RMS force
(0.02 eV/A). A field missing in the block or in the recompute is skipped, not
a failure. Run this inside the CP2K image (`--cp2k` selects the command,
default `cp2k`), otherwise the client reports that the recompute failed.

## Reorgs

A full sync that confirms a shorter chain treats every cached block above the
new head as stale: the zip is deleted and the manifest entry becomes
`status: "stale"`. The dataset exporter uses only `status: "ok"` blocks, so
frames that left the chain cannot be trained on. A later full sync simply
re-downloads the missing blocks. A partial sync (`--max-blocks`) never prunes:
it is not a full view of the chain.

Head change at the same height triggers a full re-verification of the cache
before anything is trusted.
