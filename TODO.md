# TODO

## Current architecture

- The master and the worker are template-only: block 1 is the consensus genesis,
  every later block is a template block. The task queue, task worker and
  `submit-result` path are gone.
- The template worker keeps a local outbox and delivers a finished result to any
  master while its base is fresh; `/get-template`, `/submit-template-result` and
  streamed `/submit-state` are the worker API.
- Test suite is green on the offline and CP2K paths:
  `test_zero_trust` 551 checks, `attack_suite` 23, `check_project --no-cp2k`
  PASS=73, full `check_project` PASS=79.

## Next, in order

- [ ] **Compact structure sampler (GEOM_VERSION 8) - ACTIVE.** The v30.1
  scatter sampler draws atoms in a cube scaled by
  `BOND_RANGE[1] * longest_bond * n^(1/3) * BOX_MARGIN * SCATTER_SPREAD`:
  for Cu this gives cells 19-31 Å at n=4-5 (4-5x the grid volume and
  memory/time of the compact v30 grown clusters).  Physics goal: broad 2D/3D
  coverage (stretched/compressed bonds, coordination, shapes) while keeping
  the cell ~12-14 Å at n=2..5 with enough vacuum for the density to vanish at
  the cell boundary.  Do NOT shrink the cell padding blindly: vacuum is a
  physical condition of CP2K `PERIODIC NONE + WAVELET`.
  - [x] Vacuum convergence check with CP2K: representative compact and
    stretched Cu2..Cu5, 2D/3D, padding 3/4/5/6 Å; compare E/forces/gap;
    pick the minimal safe padding with margin.  **Done for 5 converged
    structures** (400 Ry production profile, CP2K 2024.3, single thread;
    cell = round_up_0.5(diameter + 2*pad), pad6 from atomic, pads 3/4/5
    restarted from the converged pad6 WFN; WFN is accepted across cells):
    Cu2 compact 3D (cells 8.5/10.5/12.5/14.5, pad8 18.5), Cu2 stretched 2D
    (9.5/11.5/13.5/15.5), Cu3 compact 2D (9/11/13/15), Cu4 stretched 2D
    (13/15/17/19), Cu5 compact 2D (11.5/13.5/15.5/17.5).
    Delta E vs pad6 (meV): pad3 max 5.6, pad4 max 9.8, pad5 max 8.4;
    max force component change ~0.16 eV/A, gap change <= 2.4 meV, Mulliken
    charge change <= 0.001 e. The spread is non-monotonic in padding (grid
    discretization floor of the 400 Ry cubic cell; Cu2 compact pad4 differs
    from pad8 by only 0.2 meV). **Decision: keep box_padding = 4.0 A and
    min_cell_size = 12.0 A unchanged**; 5-6 A gives no improvement and costs
    ~1.3-1.8x cell volume, shrinking below 4 A is not justified. A 200 Ry
    cross-check (Cu2 compact pad3 vs pad6) gave 55.7 meV vs 1.3 meV at
    400 Ry, so the cutoff must stay 400.
    **SCF convergence caveat (production profile, not v8-specific):**
    Cu4 compact 3D (pad6/pad4, MAX_SCF 60, residual plateau ~9e-5-2e-4,
    energy drift ~0.1-0.2 meV/step, gap negative -0.33 eV) and Cu3 stretched
    3D (residual plateau ~1.3e-3, energy jitter ~0.1 eV, stopped at step 28)
    did not converge with OT DIIS 0.08; Cu5 stretched 3D was not run (time).
    Existing v7 chain files show the same: Cu3 7/15 converged (median 77
    steps), Cu4 3/16, Cu5 0/6. Fix SCF robustness (or raise budgets) before
    the benchmark/dispatch; multiplicity variants are still open.
    Detailed T=400 results: work/vacuum/analyze_vacuum.py table in
    doc/en|ru/MEASUREMENTS.md section 7.
  - [x] New module `dftnet/protocol/geometry_v8.py`: bounded-domain sampler
    (3D ball R ~ 0.6-0.7 * b_pair * n^(1/3); 2D disk/ellipse
    R ~ 0.5-0.6 * b_pair * sqrt(n)); repair neighbours without leaving the
    domain; connected bond graph; keep 0.85..2.0 bond range and symmetry-
    breaking jitter; deterministic from the template seed.  **Prototype
    landed**: compact cells are 12-14.5 A for Cu n=2..5 2D/3D, 40 seeds per
    case pass.  Dispatched via `protocol/geometry.py` (commit 6dfa1a5);
    default issued version stays 7 until the chain decision.
  - [x] Coverage test: diameter/cell, Rg, bond-length histogram, coordination
    numbers, connectedness, 2D/3D split; no collapse to one minimum family
    (keep the Cu3 symmetric OT-crawl fix).  Extended in
    `test/test_geometry_v8.py` (47 checks): 24 seeds x 8 cases (n=2..5, 2D/3D),
    no failures / all connected / min_pair respected, p5/p95 bond lengths,
    >=8 coordination families, Rg spread, per-size span diversity, cell <= 17 A,
    3D Cu3 never a flat symmetric triangle and includes genuinely 3D shapes.
    Statistics for Cu n=2..5 (24-30 seeds): cells med 12.0-14.5 A (max 16.0),
    bond median 2.62-2.65 A, p5 2.30 / p95 3.10 A.
  - [ ] CP2K benchmark on n=2..5 2D/3D: cell, peak memory, SCF time, no new
    non-convergence; compare with v7 scatter and v30 grown.
  - [x] Protocol: `GEOM_VERSION_V8` dispatch (v7 blocks keep verifying with
    the old draw); header/profile unchanged or explicitly versioned; update
    FORMAT/consensus/threat docs; all nodes update together.  **Landed**:
    `protocol/geometry.py` dispatches by `geom_version` to `geometry_v301` (7)
    or `geometry_v8` (8); template version 2 (GEOM_VERSION 8) adds
    `geom_version: 8` to the body and the template hash (version 1/v7 bytes
    unchanged); template header validation accepts 7 and 8 (genesis stays 5);
    master/templates, master/blocks, chain/blocks, chain/verify and the worker
    template client all go through the dispatcher; master config key
    `template_geometry_version` defaults to 7 (so the current v7 chain keeps
    its draw; v8 for a new chain/fork is the owner decision); docs
    FORMAT/CONSENSUS/THREAT_MODEL/ARCHITECTURE/WHITEPAPER updated (en+ru);
    `test/test_geometry_v8_dispatch.py` 36 checks.  All nodes must update
    together for v8 blocks to be accepted.
  - [ ] Chain decision: the current 30-block v7 chain stays as is; a new
    chain/fork with geometry v8 only by owner/network decision.
  - [ ] Optional later: orthorhombic cell for 2D (smaller z vacuum) after
    checking CP2K wavelet support for non-cubic cells and convergence.
- [ ] **Monitoring:** `/health` + Prometheus-compatible `/metrics` on loopback and
  alerts (chain stalled, master behind peers, queue depth, free disk, block age).
- [ ] **Runbook and backup:** `doc/RUNBOOK.md` + `BACKUP.md`, snapshot script for
  chain + blobs + wallets + template queue + status + config, restore drill.
- [ ] **Blob retention/replication:** policy for recent state files, exchange
  "I do not have blob X" with peers, metric "blocks without a blob".
- [ ] **Durability:** `fsync` file and directory in the atomic writes (blocks,
  dft status, novelty index, wallet files); template queue backup on corrupt JSON.
- [ ] **CI on the production image:** run `check_project` on the pinned CP2K
  image (digest), include a cross-build acceptance check; `pip-audit` over hashed
  locks.
- [ ] **Typing ratchet:** widen mypy from `src/dftnet` to the whole `src/`.
- [ ] **Docker hygiene:** pin the image by digest; verify restart policy and log
  rotation on the live host.
- [ ] **Challenge/slashing:** parked design in `doc/en|ru/CHALLENGE.md`; not in the
  current protocol.

## Known operational notes

- A chain with another genesis is a different network: archive the old `results/<system>`
  directory before starting a node on a new genesis; wallets and node keys live
  outside the chain directory.
- The panel defaults to `0.0.0.0`; use `PANEL_BIND=127.0.0.1` or a firewall where
  appropriate.
- One master per node is enforced by the panel, not by consensus.
- The template worker supports both a reward address (default) and a wallet mode.
