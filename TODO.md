# TODO

## MACE roadmap: unbiased structure discovery for any composition (2026-12-22, corrected)

Goal: cover as many DIFFERENT structures as possible for ANY system of the
network (pure elements, oxides, salts, arbitrary `system.composition` — the
README starts with "molecules and clusters of arbitrary composition (Cu,
Al2O3, NaCl, ...)"), including structures nobody has studied yet; and grow
towards the scale of Yang et al., J. Chem. Theory Comput. 2025, 21, 8601
(Cu/Ag benchmark: CP2K PBE-D3BJ/DZVP-MOLOPT/GTH, gamma; global search of
100-10 000 atoms; icosahedral -> truncated-octahedral around 6000 Cu /
10 000 Ag). Our CP2K profile is in the same method class; the gap is
data/search/model scale, not the Hamiltonian.

Project constraints to respect (README, AGENTS.md, doc/en/CONSENSUS.md,
protocol/geometry_v8.py):
- the network computes clusters/molecules of arbitrary composition; chemistry
  (oxidation states, allowed bonds, coordination), charge and multiplicity
  come from `protocol/chemistry.py`, `protocol/spin.py` and consensus, not
  from a Cu-only table;
- the chain geometry is a deterministic UNBIASED draw of `(seed, n, dim,
  composition)` (`protocol/geometry*`, geom versions 7/8/9): NO templates, NO
  external structures, NO hard-coded symmetry seeds. Novelty is the consensus
  fingerprint (composition/species/charge/multiplicity + sorted pairwise
  distances per element pair, NOVELTY_DELTA_ANG = 0.1 A) and quotas are
  global over n; the dataset is valuable for structures nobody has covered,
  not for reproducing known motifs;
- known motifs (icosahedron, decahedron, FCC/HCP, truncated octahedron,
  cuboctahedron, bulk/slab) are allowed only as DIAGNOSTIC labels in the
  analysis, never as mandatory starts or hard-coded generators.

Current state (HEAD 63e86ec): 104 Cu DFT frames n=2..7 (n=7 only 3, n=4 45),
MACE fine-tune + BFGS 20 starts, foundation MACE-MP-0 for extrapolated sizes,
compact v8 random starts, optional final CP2K single point (n <= 8),
reference archive compared (n=3..55; 1285 Cu structures, no forces). Known
Cu-only assumptions to remove: `_random_starts` builds `{element: 1}` and
`Atoms([element] * n)` (element is a path/system slug, not a symbol);
`xyz_to_html` says "Cu-Cu distance"; `final_dft`/`build_starts` take a single
element instead of the composition/species of the block/header.

Order from simple to complex:

1. [x] **Remove element-specific assumptions; make the MACE pipeline
   composition-generic (first, simple, no new DFT).** DONE 2026-12-22:
   `selection.system_metadata` reads composition/charge/diameter from the
   block headers (fallback: species), `selection.species_for_size` keeps
   n_atoms a multiple of the formula unit (`search_sizes(..., step=formula_size)`),
   `build_starts`/`_random_starts` use the chemistry-aware v8 sampler with
   the real composition and the sampler's shuffled species order, per-species
   formation energies/isolated atoms, per-system `dft_final/` cache and
   charge in `final_dft`, generic pair labels in the HTML; tests cover
   Al2O3 n=10 (4 Al + 6 O), sizes 5/10/15 and cap, CuO fallback, starts for
   Al2O3/NaCl/CuO/H2O/Fe; Cu regression: 109 frames, 86/23 split, dataset
   written. `test_mace_selection` 38/38.
   - take composition/species/charge/multiplicity from the chain header/blocks
     (or `config.system`) instead of `config.element` as a symbol;
   - random starts: call the geometry dispatcher (`protocol/geometry.py`,
     v8/v301/v9 by the system's chemistry) with the real composition, not
     `[element] * n`; chemistry/spin rules from consensus;
   - isolated-atom references per species in the formation energy; report
     labels for arbitrary pairs (no "Cu-Cu"); final_dft species/potential
     per element;
   - test Cu, Fe, Al2O3, NaCl, CuO, H2O/CO2: same code path, no hard-coded
     element lists. These are O(1) fixes that unblock everything else.

2. [x] **Validation (`mace_pipeline/validate.py`), generic.** DONE 2026-12-22:
   chain dataset stats (composition mismatch/non-formula/no-species/missing
   forces/bad geometry issues; per-size multiplicity, dims, sane/fragmented/
   too_close, distinct fingerprints, E/binding/gap ranges); model RMSE E/F by
   size and config_type on train/valid extxyz (lazy mace/torch, skipped
   cleanly if absent); reference comparison with the 2017 archive for a pure
   element (compact per-symbol cache, binding diff range, gap, magnetic
   moment match, geometry dRMS); optional FCC bulk lattice/cohesive check
   with Cu benchmarks. CLI: `--element`, `--reference`, `--no-reference`,
   `--model`, `--xyz`, `--bulk`, `--bulk-a0`, `--json-out`. Tests
   `test_mace_validation.py` 17/17, added to `check_project`. Cu run: 109
   frames, 109 distinct fingerprints, 0 issues; valid RMSE E 31.4 meV/atom,
   F 122.1 meV/A; reference binding diff -0.785..-0.272 eV/atom, mag 5/5;
   bulk a=3.631 A, Ecoh=-4.468 eV/atom (vs PBE-D3BJ 3.597/-3.962).
   - RMSE E/F by system, size and config type; formation energy per species;
     geometry sanity (fragmented / too close / connectivity / 2D-3D);
     optional bulk lattice/cohesive checks (Cu benchmark from the paper:
     PBE-D3BJ 3.597 A / -3.962 eV, PBE 3.651 A / -3.44 eV); comparison with
     the 2017 archive for any element (relative energies, gap, magnetic
     moment, geometry; no forces in archive); diversity stats: distinct
     fingerprints, number of isomers kept per size/composition.

3. [x] **Unbiased, diversity-driven search instead of a single BFGS
   (`mace_pipeline/search.py`).** DONE 2026-12-22: BFGS tight fmax 0.015
   eV/A; `global_moves` per start: basin hopping (rattle/isotropic scale),
   Langevin NVT MD annealing (md_steps at 500-1500 K) then BFGS quench,
   configuration exchange with found isomers, species swap for compounds
   (composition/charge preserved), Metropolis walk; no symmetry/template
   starts; all relaxed candidates saved to `_all_optimized.xyz`, all distinct
   isomers by consensus fingerprint (`NOVELTY_DELTA_ANG`) to `_isomers.xyz`
   and `_n<N>_isomers.xyz`; sane minimum preferred; optional process-pool
   `workers > 1` from picklable calc spec (MACE/EMT/LJ); config keys fmax,
   global_moves, md_steps, md_temperature_min/max, md_friction, rattle_sigma,
   scale_min/max, species_swap_prob, exchange_prob, workers. Tests
   `test_mace_search.py` 17/17 (serial/parallel EMT deterministic, compound
   composition, dedupe) added to check_project; MACE integration smoke test
   n=2,3 serial and workers=2 passes. Not yet run at full count for n=2..10
   with the new default moves.
   - tight fmax 0.01-0.02 eV/A for geometry work (0.05 can leave bond-length
     error ~0.01-0.03 A);
   - many starts, all unbiased: the chain's own frames, fresh seed draws of
     the same sampler, rattled/scaled/perturbed structures, snapshots from
     MD/annealing; NO symmetry/template starts;
   - basin hopping / minima hopping / MD annealing (ASE + MACE): heat
     500-1500 K, NVT/NVE 100-200 steps, cool/optimize, exchange
     configurations, keep ALL distinct isomers, not only the lowest E;
   - for compounds: moves that preserve composition/charge and respect
     chemistry (species swaps/permutations, chemistry-aware random moves),
     never a Cu-like metal template;
   - dedupe/novelty using the consensus fingerprint (NOVELTY_DELTA_ANG);
     parallel many starts; test on n=2..13 and larger with MACE-MP-0 (CPU
     minutes-tens of minutes per start, GPU much faster).

4. [x] **Structure and diversity analysis in the report (diagnostic, not a
   constraint).** DONE 2026-12-22: `mace_pipeline/analysis.py` + report
   section + info lines: bonds/coordination, surface fraction (CN < 12 for
   metals, else < max CN), CNA signatures and local labels ico/fcc/hcp/other
   (verified on icosahedron/cuboctahedron/hcp 13-atom motifs), centrosymmetry
   (normalized local inversion residual), 2D/3D PCA thickness, connected
   components, nearest consensus-fingerprint distance to chain and cached
   reference archive (<=0.1 A = same, marked *), distinct-isomer count/energy
   range, stacked environment-fraction chart. run_mace computes it for every
   found minimum and puts it in summary rows; xyz_to_html renders the table,
   chart and info panel. Tests `test_mace_analysis.py` 19/19, added to
   check_project; report smoke on n=2,3 passes. Labels appear only when the
   actual local topology matches; no symmetry/template is imposed.
   - Bond count / coordination numbers, local environments
     (including ico/FCC/HCP labels only if the structure actually has them),
     surface fraction, common-neighbor analysis, centrosymmetry; **novelty /
     diversity metrics** (new fingerprints vs the chain and the reference
     archive, nearest-fingerprint distances, E/n distributions, 2D/3D and
     connectivity, chemical motifs for compounds), plots E/atom vs N and
     relative isomer energies, estimate of transition sizes where relevant.
     Extend `xyz_to_html.py` or a separate report; works for any composition
     and any size (existing n=2..10 plus larger generated structures).

5. [ ] **Model committee and active learning for small sizes
   (`mace_pipeline/committee.py`), generic.**
   - train 3-5 MACE models with different seeds (now one model, 50 epochs
     ~30 min on CPU; can run overnight); same for any system;
   - energy/force spread as uncertainty; select candidates by uncertainty AND
     novelty/diversity (avoid duplicates, favour undersampled sizes,
     compositions, connectivity, 2D/3D), not only max uncertainty;
   - apply to n <= 10-13 where DFT labeling is affordable on our hardware
     (several minutes per frame), and add missing frames such as Cu n=7
     (only 3 now; the model overbinds Cu7) — for whatever system is active;
   - improves small clusters immediately and builds the infrastructure for
     larger datasets.

6. [ ] **Dataset manager (`mace_pipeline/datasets.py`), generic.** External
   extxyz with `REF_energy`/`REF_forces` (not only chain blocks), metadata
   (system, composition, size, charge, multiplicity, geometry version,
   source/method), dedupe with the consensus fingerprint, train/valid split
   by seed/size/connectivity, accumulation of chain + external/HPC batches.

7. [ ] **Later (HPC/GPU, separate from the 2-vCPU chain nodes): scale-up at
   the paper's level, reusable for any composition.** For the Cu/Ag JCTC
   2025 benchmark: DFT data for 55/147/309/561 atoms + bulk + (100)/(111)
   slabs from minima hopping / MD (MD 150-200 steps at 1000-2000 K +
   geometry optimization, spin-unpolarized for large particles; such bulk/
   slab models are a validation set, not templates for the general cluster
   search), 10^4-10^5 structures with forces; train MACE or n2p2 committee
   to ~1-3 meV/atom and <=100 meV/A; validate held-out sizes/compositions
   and relative isomer energies; GPU global exploration of 100-10 000 atoms
   to compare transitions with the paper (Cu ~6000, Ag ~10 000) using the
   same unbiased search machinery for arbitrary systems.

## Audit 2026-12-20 (HEAD d595323): Go with caveats - findings fixed

Auditor verdict: `Go with caveats` (no Blocker/High; 2 Medium, 1 Low, 2 Info).
Report: `C:/papa/AI/audit_report_zerotrust_2026-12-20_d595323.md` (repros in
`audit_repros_2026-12-20_d595323/`).

- [x] A-1 (Medium) offer TTL vs worker deadline: `TemplateService.TTL_SEC` was
  3600 s < `DEADLINE_SEC = 5400` (v32), so a heavy honest run lost its slot.
  Now `TTL_SEC = 6000`; regression `test_v301_service` (59): TTL > deadline,
  age TTL-1 holds the slot, TTL+1 releases it.
- [x] A-2 (Medium) a foreign master could kill the worker with a shape-valid
  but undrawable template (Fe2O3 n=5 dim=2 gv=8 -> RuntimeError uncaught):
  `TemplateClient.run_once` returns `bad_template` (logged `template.draw_failed`),
  `TemplateRunner.run` turns a crashing cycle into an `error` answer and
  continues (`worker.cycle_failed`), `template_worker` has a last-resort catch;
  `RuntimeError` added to `template_geometry_problems` (v8/v9/v301),
  `templates.issue_check`/`result_geometry_problems` and `TemplateService.accept`;
  `/get-template` answers 503 instead of HTTP 500 on an issue crash. Regressions:
  `test_v301_client` (41), `test_v301_runner` (19), `test_v301_route` (19).
- [x] A-3 (Low) `test_pidstate.js` flake: the PY_GROUP SIGTERM handler called
  `print()` while the main thread could hold the stdout lock inside
  `print("READY")` -> `RuntimeError: reentrant call`, and the group test listened
  to `exit`. The handler now uses `os.write` + `os._exit`; tests listen to
  `close`. 30/30 clean runs.
- [x] B-1 (found live while fixing the audit; panel config writers): switching
  the panel language (`i18n.saveConfigLang`) and the element preset
  (`presets.applyElementPreset`) rewrote `src/config.json` with plain
  `JSON.stringify`, turning profile floats `5.0`/`1e-05` into `5`/`0.00001` and
  dropping the trailing newline (`test_config_text.js` failed on the tree,
  mtime 15:18). Both now use `configJsonText` (the preset writes tmp+rename);
  `test_config_text.js` covers both writers. The live file was restored.
- [x] A-5 (Info) `PROPS_VERSION = 2` moved to `protocol/consensus.py`
  (`worker/observables.py` re-exports it), as the brief states.
- [~] A-4 (Info, no code change) time-to-finality and reorg cost on the live
  v32 chain recorded in MEASUREMENTS section 22: verified work 136 atom^3 (above
  block 2: 72); one honest CP2K block n=5 (125) outweighs blocks 2-3, n=6 (216)
  the genesis branch; local blocks are final at once, peer blocks after the lazy
  3-step check (~97 s/step Cu2 under load); `dft_finality=block` is not a reorg
  protection.

## Physics follow-up: grid vs vacuum, v32 profile proposal (2026-12-20)

Continuation of MEASUREMENTS sections 19-20 from fully converged WFNs (all 3D
nonce-8 geometries, eps_scf 1e-5, production-profile polish 1 step, v31 gap
pass; MEASUREMENTS section 21, artifacts in `logs/vac6_artifacts/`):

- [x] Fully converged forces/gap at pad 4/5/6 (CUTOFF 400): section 21A. The
  energy shifts stay (+20.9/+6.1/-33.2 meV at pad5) and forces change by
  0.21-0.72 eV/A max / 0.09-0.37 rms.
- [x] Grid vs vacuum: at a fixed cell CUTOFF 400->600->800 changes the energy
  by 6-27 meV and forces by 0.17-0.47 max / 0.08-0.31 rms. REL_CUTOFF
  50->100: no effect (dE < 0.01 meV, maxdF <= 0.001). At CUTOFF 600 the
  pad 4/5/6 dependence drops to 1-6 meV / 0.03-0.07 rms (max 0.07-0.17);
  Fe2O3 pad5 vs pad6 = 1.4 meV / 0.012 rms (vacuum converged at pad 5);
  cut600 pad5 vs cut800 pad4 agree within 0.03-0.04 rms. Global gap <= 2.5 meV
  across all settings (<= 0.5 meV at CUTOFF >= 600). Section 21B-D,G.
  -> The earlier "padding 4 A is not vacuum-converged for Fe3/Fe2O3" was the
  400 Ry grid: changing the cell size changes the grid spacing.
- [x] v32 profile + fresh genesis (owner decision 2026-12-20, balanced option):
  CUTOFF 600, rel_cutoff 50, box_padding 5.0; GENESIS_NONCE 2083236895,
  GENESIS_TIME 2026-12-20T00:00:00Z, BLOCK_VERSION 32, PROTOCOL_VERSION
  "v32"; profile floor cutoff 600..800, box_padding 5..12 (block format
  unchanged). Code, config, tests (check_project --no-cp2k PASS=98) and docs
  (ru+en) updated. The old v31 chain is not supported: archive it when the
  nodes update.
- [x] geometry_v8 symmetry: a homonuclear trimer (n=3, one element) whose
  sides differ by less than 3 % is rejected and redrawn (the v7 rule).
  Census 120 nonces Cu/Fe/Au 2D/3D: before 1-3 % near-equilateral and
  20-27 % near-isosceles; after 0/720. Multiplicity rule unchanged: Fe3 13
  follows the high-spin d-shell rule (CCSD(T) 13A' ground state), and the 2D
  SCF plateau persisted on a scalene trimer, so multiplicity is not the
  demonstrated cause. test_geometry_v8 48 checks.
- [~] 2D CP2K ladder at the v32 profile: Fe3 2D done; Al2O3/Fe2O3 and the
  full canary still open. Fe3 2D
  (nonce-8 v32 draw: scalene 2.613/2.730/3.813 A, cell pad5 14.5 A, mult 13;
  solo 6 OMP): baseline cancelled by the projection after 5 steps;
  ot_diis_full (FULL_ALL) ran 89 steps in 1622 s of the 2700 s deadline,
  residual plateaued at ~1.79e-4 with the energy still drifting ~1.8e-5 Ha
  per step; the run was stopped at 1622 s without 1e-5 convergence.
  Al2O3 2D (cell 16.5 A, mult 1, 3 OMP beside Fe3): baseline cancelled after
  16 steps; FULL_ALL at step 27 (1664 s) had residual 6.45e-4; stopped.
  Fe2O3 2D and the 2D pad 5/6 vacuum are not run.
  Next (done 2026-12-20): worker deadline 2700 -> 5400 s (v32 grid 2.8x
  heavier); patient rungs capped (`patient_until`: ot_diis_full 0.65,
  smear_finalize 0.95), `smear_finalize` uses OT DIIS + FULL_ALL, phases
  rebalanced (baseline 0.45, FULL_ALL 0.60/0.65, smear_prepare 0.78,
  smear_finalize 0.93/0.95); test_scf_ladder 92. Live 2D Fe3 evidence:
  smear_prepare (3000 K DIRECT_P 0.05) + OT FULL_ALL reached 1.6e-5 by
  step 45 (energy -370.2680 Ha) from the stalled state; the direct
  FULL_ALL path had plateaued at ~1.8e-4 for 30+ steps. DONE 2026-12-20:
  2D Fe3 converged via smear_prepare + FULL_ALL OT: E = -370.26809205 Ha,
  gap = 0.424174 eV, residual 9.13e-6 (direct FULL_ALL sat in a 0.25 eV
  higher solution, gap 0.161 eV); consensus polish 4 steps, 3-step check
  1 step. pad5 vs pad6: dE = -3.16 meV, dgap = 0.003 meV, max|dF| = 0.074 /
  rms 0.031 eV/A. Still open: 2D Al2O3 n=10 and Fe2O3 n=10 on v32 (full
  ladder), the full 12-case canary at the 5400 s deadline.

## Production audit readiness (2026-12-20)

- [x] Commits: `eddddf1` (local work-gated branch + local money finality),
  `0010add` (v32 fork: 600 Ry / pad 5, scalene trimers, 5400 s ladder, docs);
  working tree clean.
- [x] Full CP2K suite on HEAD: `check_project` PASS=105, WARN=0, FAIL=0
  (360.5 s, CP2K 2024.3, test container); `--no-cp2k` PASS=98; `attack_suite`
  89; `test_secure` 20; `test_imports` 5; `test_genesis` 22; `test_dft_status`
  13; `test_scf_ladder` 92; ruff clean; mypy 47 <= 55; docs ratchet PASS.
  Audit snapshot numbers updated (AUDIT.md, AUDIT_PROMPT.md,
  PRODUCTION_AUDIT_PROMPT.md, ru+en).
- [x] Live node (cp2k-mace-cpu, CP2K 2026.2): old v30.2 chain archived to
  `results/archive/Cu-v30.2-2026-12-20`; fresh v32 genesis seeded (height 1,
  head `13c66b58...`); panel running; master + worker tpl1 started. E2E:
  template Cu4 2D computed by the worker in 436.3 s (local 3-step check passed
  in 1 step), master verified PASS (E -5230.781797 eV, gap 1.1705 eV), block
  `000002_Cu_4.zip` written, emission 50000000 (worker 25000000 ->
  `dft1qf07...`), `/admin/chain?verify=true` ok (2 blocks, blob `d6501a14...`).
- [x] Backup/restore drill: `scripts/backup.sh` on the v32 chain (119 entries),
  sha256 OK, extract + chain verify in a copy: 2 blocks, forkid `13c66b58...`
  matches live. Wallet tests: `test_wallet_mnemonic` 36/36, `test_payout_check`
  17/17, `test_wallet_mempool` PASS. Docker hygiene verified on the live node:
  `RestartPolicy=unless-stopped`, `LogDriver=local` max-size 50m / max-file 5;
  CP2K base image pinned by digest in `Makefile`/`Dockerfile`.
- [x] Signed release tag `v32.0.0` (owner, 2026-12-20): published at `8171d38`
  (local tag, origin tag, origin/v30.1, origin/main); the panel sees local v32.0.0
  = remote v32.0.0. The audit-fix commits after it need the next signed tag
  (`bash scripts/publish.sh` -> v32.0.1) before the production rollout.
- [x] Operational note (documented in RUNBOOK section 3): a fresh chain at
  height >= 2 shows the `chain_stalled`
  alert until the head time catches up (`BLOCK_TIME_CATCH_UP_SEC = 600 s` per
  block; the v32 genesis is ~8.4 h behind the clock) - expected, not a fault
  (RUNBOOK section 3).

## Fixed (local policy): practical double spend via huge unverified prefix (2026-12-19, owner finding)

Owner found an attack missed by all audits. No PoW; branch work is `sum
n_atoms^3` over CP2K-verified blocks. An attacker without 51% of the network
builds a branch with 30 correct last blocks and a huge fake-but-structurally-
valid prefix from a common ancestor or genesis. The node may accept it as main:
- newborn/stale reset (`local <= NEWBORN_MAX_BLOCKS=64`, or head older than
  `RESYNC_STALE_SEC=6h` with `span >= RESYNC_MIN_SPAN=64`):
  `_verify_tail_before_reset` structurally prechecks the WHOLE branch with
  `check_states=False`, then CP2K only the last 30; `_reset_to_ancestor`
  truncates to the ancestor and structural catch-up accepts the huge prefix;
  tail 30 marked verified, `window_verified` opens tasks/transactions, prefix
  unverified;
- normal early switch (`_reorg_from_peer_impl`): checks last 30 (ascending)
  and switches as soon as verified tail work exceeds `local_verified`; older
  blocks (up to `REORG_MAX_BLOCKS=64` or the whole tail) stay unverified;
- lazy verifier (`lazy_verify`) random-walks older blocks; if the peer withholds
  state blobs, `peer did not give blob` is transient: `backoff_sec=300` per seq,
  `MAX_TRANSIENT_TRIES=12` per seq (not per branch). For a huge window the
  random walk may never hit 12 tries on any block; `branch_backup` is restored
  only after a proven lie (`_recover`). During this (potentially years-long)
  window the fake chain is active: double spend is real and cheap.
Audit prompt updated (AUDIT_PROMPT §2.8/§5.9, invariant 13, production §§1/5.8/7);
all audits missed it because they checked the algorithm's eventual correctness
and existing invariants, not time-to-finality / practical attack cost /
unverified-prefix activation / blob-withholding DoS.

Agreed fix direction (owner decision 2026-12-19): LOCAL MASTER POLICY ONLY.
No consensus/protocol/genesis change: block format, the `base` anchor
(`TEMPLATE_WINDOW_BLOCKS=10`), the `n^3` work metric, deterministic gap and
the v31 genesis stay as they are; existing blocks remain valid.

- [x] Branch choice / switch: compare CP2K-VERIFIED work only, and only over
  the segment above the common ancestor (the common prefix cancels). The
  local side counts only its verified work (blocks this node verified when
  accepting/mining). Verify the peer branch from the tip downward (e.g.
  1030, 1029, ...) until its verified work exceeds ours above the ancestor,
  then switch. The branch is immediately usable (mining, new blocks, tasks);
  lazy verification continues to the end of the branch. `n^3` is a work
  metric, not length: a longer but lighter branch never wins.
- [x] Newborn/stale join: a chain with no finality (e.g. one own block after
  genesis) is replaceable unconditionally once the peer branch wins by
  verified work - no absolute reorg window. The reset path must compare work
  the same way (the current reset bypasses work comparison).
- [x] Proven lie during lazy verification: roll back to the saved old branch
  (`branch_backup`), return valid transactions of discarded blocks to the
  mempool (Bitcoin-like reorg), drop ones that are invalid on the restored
  chain.
- [x] Missing/unserved state blob = peer fault: count by branch, quarantine
  the peer with a deadline (not an endless per-seq transient); bound the
  unverified window per branch.
- [x] Local money finality (local master/wallet policy, NOT consensus; no
  global UTXO freeze): a UTXO is `final` only when its creating block and
  ancestry up to the last locally verified anchor are CP2K-verified on THIS
  node; until then it is "confirmed in a block, DFT not verified" and the
  wallet does not credit/spend it (configurable warning/block). Other masters
  decide for themselves; local `dft_status` is the local memory for this.
  DONE 2026-12-19: `src/dftnet/chain/finality.py` (contiguous verified prefix
  from `dft_status.json`), `wallet.json` `dft_finality=block|warn|off`
  (default block), `available_utxos(max_utxo_height=...)`, `web.collect/send`,
  CLI and `views` show `awaiting_dft`; `test/test_local_finality.py` (17).
- [x] Regression/repro tests: new `test/test_work_gated_branch.py` (37 checks)
  plus updated `test_reorg_window.py` (96) and `test_newborn_sync.py` (38):
  fake huge prefix + 30 valid tail (provisional switch, saved old branch,
  proven prefix lie -> rollback); newborn with one block joins only when the
  peer verified work beats it; work compared above the common ancestor and
  verified-only; longer-but-lighter branch loses with no CP2K; new node with
  no history syncs structurally and verifies the tail newest-first; missing
  blob = peer quarantine, counted by branch, tail dropped after the limit.
- [x] Update audit briefs (AUDIT_PROMPT 2.8/5.9 invariant 13, production
  1/5.8/7), WHITEPAPER/CONSENSUS and THREAT_MODEL.md after implementation
  (DONE 2026-12-19, ru+en).

## v31 fork: deterministic gap, 2D/3D vacuum, fresh genesis (2026-12-19, owner decision)

Owner priorities: physics first; the MACE dataset must cover 2D and 3D clusters;
CP2K WAVELET boundary warnings on small clusters are a design problem to solve,
not a reason to reject data; a HOMO-LUMO gap comparable with literature is
needed; block verification must be reliable and fast, with no random outcomes.
The old chain/blocks may be discarded: a new genesis/protocol is preferred when
it buys reliability.

Root cause (2026-12-19, blocks 114/120 on 213):
- Block 114 (Cu7, mult=2, 77 e): energy/occupied eigenvalues/forces are identical
  across runs (E = -336.3564267675 Ha, 1 SCF step), but CP2K `&MO_CUBES NLUMO`
  after OT calls `make_lumo_gpw` -> `cp_fm_init_random` + `ot_eigensolver`.
  Spin-2 virtual jumps between -0.12980 Ha (2nd virtual, gap 1.141 eV) and
  -0.14966 Ha (true LUMO, gap 0.601 eV). Full diagonalization reaches:
  spin1 LUMO -0.13637837, spin2 LUMO -0.14965773, next -0.12932474.
  `parse_homo_lumo` takes min of per-spin gaps; block has 0.669023 (spin1 gap),
  recompute sometimes returns 0.601107 -> false proven lie -> drop tail to 1 ->
  push -> loop. CP2K issue #3217 documents MO_CUBES/OT gap unreliability.
- Block 120 (Cu5, mult=2, 55 e): full diag spin1 LUMO -0.13031117, spin2 LUMO
  -0.16624093; true spin2 gap 0.233628 eV (the failed recompute value), block
  stored 1.302448 (spin1 gap).
- Current gap definition is wrong for open shell: min of per-spin gaps is not the
  global gap. Correct: `homo_ev = max(occ_a, occ_b)`, `lumo_ev =
  min(unocc_a, unocc_b)`, `gap = lumo - homo` (0.3077 eV for block 114, 0.2336 eV
  for block 120).

Plan (protocol v31, fresh genesis):
- [x] 1. Prototype deterministic gap pass in the test container: keep OT SCF
  for energy/forces/occupied eigenvalues; add a separate ENERGY-only
  diagonalization (`DIAGONALIZATION` + `ADDED_MOS`) from the converged WFN for
  the virtual spectrum. Measure cost and prove repeatability across runs,
  threads and nodes on fixtures 114/120 and 2D/3D clusters.
  DONE 2026-12-19: `RUN_TYPE ENERGY`, `DIAGONALIZATION`, `ADDED_MOS=8`,
  `MAX_SCF=1`, `WRITE_CUBE F`, `NLUMO 1`: 16.9 s for Cu7 and 18.7 s for Cu5
  (OT ~30 s); energy matches the block to the printed digit; the exact virtual
  spectrum gives block 114 global gap 0.307674 (alpha 0.669023, beta 0.601108)
  and block 120 0.233628; the old block values 0.669023 / 1.302448 were
  artifacts of the random virtual eigensolver. Integration through
  `verify_state_from_wfn(compute_gap=True)` on block 114 took 43.9 s
  (OT 26 s + gap 17.9 s).
- [x] 2. Gap semantics: store global gap plus spin-resolved gaps and IP/EA from
  occupied/virtual eigenvalues (`props_version = 2`); remove virtual-derived
  fields from the OT verdict in `PEER_TOL_PROP` / `recompute_mismatch`; keep
  energy, forces, magnetic moment, s2, dipole, Mulliken and occupied homo/ip.
  DONE: `observables.parse_eigenvalues` computes the global gap and spin gaps;
  the OT run has `print_mo_cubes=False` and no virtual orbitals; the gap pass
  supplies `homo_ev`, `lumo_ev`, `homo_lumo_gap_ev`, `gap_alpha_ev`,
  `gap_beta_ev`, IP/EA and the occupied spectrum; `PEER_TOL_PROP` compares the
  deterministic fields; SMEAR profiles keep no integer-occupation gap.
- [x] 3. Cell and 2D/3D: choose orthorhombic (or cubic if WAVELET requires it)
  cell from per-axis extents; calibrate a deterministic vacuum rule that
  removes the WAVELET boundary warning on the smallest 2D/3D, charged and
  open-shell draws; keep the dim=2/3 schedule and record dim in the template.
  DECISION: keep the measured cubic rule (`box_padding=4 A`, `min_cell_size=12 A`,
  `cell_padding_frac=0.2`); the vacuum-convergence measurements show 4 A is
  enough and 20 A is 4.6x slower; WAVELET boundary warning remains fail-closed;
  `DIM_CYCLE=(3,2)` already covers 2D/3D flat clusters; added min-vacuum tests.
- [x] 4. Protocol v31: bump `PROTOCOL_VERSION`/`BLOCK_VERSION`/
  `TEMPLATE_VERSION`, change the genesis nonce/config, start a fresh chain and
  archive the old `results/Cu`; update FORMAT/CONSENSUS/WHITEPAPER.
  DONE in code/docs: `PROTOCOL_VERSION="v31"`, `BLOCK_VERSION=31`,
  `GENESIS_NONCE=2083236894`, `GENESIS_TIME=2026-12-18T00:00:00Z`,
  `PROPS_VERSION=2`; TEMPLATE_VERSION stays 3 (template shape unchanged);
  FORMAT/CONSENSUS/WHITEPAPER/PROTOCOL_CHANGELOG updated. Fresh chain and old
  chain archive on nodes still pending step 6.
- [x] 5. Code and tests (closed 2026-12-20; superseded by the v32 fork):
  cp2k_input/observables/cp2k_log/cp2k_verify/
  acceptance/peer_blocks/template service/worker; regression fixtures for blocks
  114/120, global gap, repeatability and the WAVELET sweep; update docs and
  audit prompts; run `make test`.
  DONE: cp2k_input/observables/cp2k_verify/verification/peer_blocks/main +
  `test_v31_gap.py` (29 checks), `test_v301_protocol`/`test_genesis` expectations,
  `check_project --no-cp2k` PASS=96 (85.4 s), offline all green; full CP2K
  `check_project` PASS=103 (217.3 s), gap pass 11.6 s for Cu2; audit prompts and
  AUDIT.md updated to v31 (test_v31_gap 29 checks, mypy 46 <= 55, ruff clean).
  CLOSED 2026-12-20: superseded by the v32 fork; current snapshot: check_project
  with CP2K PASS=105 (360.5 s), --no-cp2k PASS=98, mypy 47 <= 55, ruff clean.
Measurements (2026-12-19, cp2k-mace-cpu-312, CP2K 2024.3, 4 OMP threads):
- block 114 OT run: 30-31 s; full diagonalization + ADDED_MOS 20
  (ENERGY_FORCE): 59.2 s; exact virtual spectrum above.
- block 120 OT run: 30.4 s; full diagonalization + ADDED_MOS 20: 68.4 s;
  virtual spectrum above.
- 2D vs 3D: geometry v8 already supports dim=2/3 and `DIM_CYCLE=(3,2)`; 2D
  means flat clusters in vacuum (not periodic sheets).

## Fork plan and Fe3/Fe2O3 matrix (2026-12-16, owner decision)

Owner decision: full protocol fork from the genesis, `eps_scf = 1e-5` in
consensus, old blocks/chains need no support. Order of work:

1. **Fe3/Fe2O3 validation matrix (DONE 2026-12-16, cp2k-mace-cpu-312).**
   Both Fe n=3 (mult 13) and Fe2O3 n=5 (mult 11) ran the full 2700 s with
   `eps_scf=1e-5` and the ladder; both ended `ok=false` by deadline.
   - Fe2O3: baseline 955 s -> conv 5.95e-4; `ot_diis_full` 967 s -> **conv
     1.29e-4, E = -294.49894 Ha** at step 50, cancelled by the 85% phase cap
     43 s before its projected 2338 s finish (full deadline 2700 s was not
     used). It was close; the phase budget was the blocker.
   - Fe3: baseline cancelled at 210 s by projection; `ot_diis_full` reached
     conv 4.52e-4 at step 40/1278 s (E = -370.1324 Ha), cancelled at the 85%
     phase cap; `smear_prepare` produced a density but `smear_finalize`
     started at conv 4e-2; CG/CG_full got no time. The high-spin metal
     trimer remains slow with integer OT.
   - The two jobs shared 3 OMP threads each (2x slower per step than a
     standalone 6-thread worker); owner decision: do NOT rerun 6-thread
     matrix ("it will not converge, waste of time"), move to SMEAR.
   - Owner decisions: the Hund multiplicity rule stays (Fe3 -> 13,
     Fe2O3 -> 11; if CP2K disagrees with theory, worse for CP2K); no trusted
     profile/master lists in the zero-trust design.
2. **Protocol fork from genesis (after the matrix result).**
   - [x] Core fork landed in `dc02e47` (2026-12-16): `eps_scf = 1e-5` in
     `CP2K_PROFILE` and `profile_valid`; `PROTOCOL_VERSION = "v30.2"`; one
     template format (v3 with profile+geom_version), old v1/v2 formats,
     `profile_legacy`/`profile_mismatch` and old-block rebuild branches
     removed; `write_block` requires the profile; docs/README/FORMAT/
     PROTOCOL_CHANGELOG updated; check_project --no-cp2k PASS=88.
   - [x] Step 1 ladder budget fixed (2026-12-17): `patient` rungs
     (`ot_diis_full`, `smear_finalize`) compare the convergence projection
     with the FULL deadline instead of their phase share, so a productive
     FULL_ALL rung is not killed at 85% while it fits 2700 s; non-patient
     rungs (baseline/preparation/fallbacks) keep the phase cap. Tests cover
     the patient watch (`test_scf_ladder.py`).
   - [x] SMEAR as a validated final solver in the profile (2026-12-17):
     `profile_valid` schema accepts `scf_solver: SMEAR` with
     `smear_temperature` 0..300 K, `mix_method` enum, `mix_alpha` 0..1,
     `mix_beta` (Kerker/Broyden/Pulay), `mix_nbroyden` (Broyden/Pulay),
     `added_mos` 1..64; OT and SMEAR key sets cannot mix; no trusted lists
     (public rule only; any admissible profile is valid; worker local
     rejection is local policy). Renderer emits `FIXED_MAGNETIC_MOMENT -1`
     (CP2K keeps the integer per-spin electron counts from MULTIPLICITY).
     Worker: exact template profile is used for the local 3-step check;
     SMEAR profile runs one `profile_smear` rung (no OT fallback that would
     silently change the solver); `cp2k_run` feeds diagonalisation/smearing
     SCF lines to the stall guard. Master/peers: `restart_consistency`
     accepts exactly `n_occ + added_mos` columns per spin for SMEAR and
     passes `added_mos` from the header profile; verification runs the exact
     SMEAR profile. CP2K validation: H2O n=3 SMEAR (Broyden, 300 K, 16 added
     MOs) converged in 14 steps at eps 1e-4, WFN 40 columns = 8 + 16*2,
     verify3 passed in 2 steps and the column check passed. Resolved
     2026-12-17: with the v30.2 floor eps_scf=1e-5 the integer OT does
     converge on CuO n=2 (v8 baseline 33 steps/188 s; stretched v7 dimer via
     smear_prepare -> smear_finalize in 60 steps/1238 s total of 1800 s), so
     no SMEAR convergence redefinition is needed. The SMEAR diagonalisation
     mixers still oscillate on the open-shell CuO (Broyden 300 K, v8:
     residual 0.01-0.05 after 47 steps), so SMEAR stays validated only on
     closed-shell H2O and the master default remains OT. Energy convention
     (verified: CP2K total energy with SMEAR includes the -T*S electronic
     entropic term, stretched H2 3000 K: -0.02616 Ha) is recorded in
     FORMAT/CONSENSUS; MEASUREMENTS section 11. Owner decisions
     2026-12-17: `smear_temperature` cap lowered to 300 K (the entropy term
     is part of CP2K's total energy); `template_geometry_version = 8`.
   - [x] SMEAR profile on open-shell CuO (2026-12-17, cp2k-mace-cpu-312):
     from the consensus OT guess the 300 K SMEAR state is reachable
     (BROYDEN 0.1/1.5: 2 steps; DIRECT_P 0.05: 4 steps; E = -63.972689 Ha);
     from the atomic guess all mixers stall/oscillate (DIRECT_P 0.05
     residual ~0.25 after 28 steps, KERKER 0.05/0.5 residual ~0.018 after
     26 steps), and a 3000 K direct-P preparation is not enough (residual
     0.134 after 20 steps -> 300 K residual 0.157 after 12 steps). A
     converged SMEAR WFN restarts at residual ~9e-5 because CP2K rebuilds
     the smeared occupations from MOs; direct-P 0.05 falls below 1e-5 in
     4 restart steps, Broyden/Kerker did not within 8. Worker now runs a
     local OT FULL_ALL preparation rung (`profile_smear_prep`, never
     submitted) then the exact SMEAR profile; consensus verification is
     profile-aware: `restart_verify_steps` = 3 for OT, 6 for SMEAR
     (`RESTART_VERIFY_SCF_SMEAR = 6`; master/peers/local check share it).
     End-to-end CuO n=2 SMEAR template (DIRECT_P 0.05, 300 K, added_mos 16,
     nonce 8, bond 1.934 A): prep OT baseline 92 steps/515.3 s (now FULL_ALL
     on that rung), exact profile 5 steps/74.7 s, residual 2.85e-6,
     E = -63.96582902 Ha, MagMom 1.0 uB, local 6-step check passed, total
     552.4 s (590 s wall, 6 OMP, deadline 2700 s). Tests: test_scf_ladder.py
     88/88 (prep rung, EXACT profile, 6 steps). The canary was drawing its
     cases with the v7 default geometry (`make_template(geom_version=None)`
     -> 7), not the production v8 sampler (cells 20-30 A, ~3-4x slower);
     fixed to `geom_version=8` and the test requires it. Canary quick
     (`--quick --deadline 900`, 5 cases, v8, 6 OMP): 4/5 ok (Cu3 baseline
     30 steps/221 s; Cu4 dim2 baseline 35/361 s; Au3 dim2 ot_diis_full
     16/347 s; MgO2 ot_cg_full 15/755 s after baseline missed the 60% phase
     cap by 5 s); Fe3 failed by the 900 s deadline (baseline 248 s,
     ot_diis_full projected 1053 s cancelled at 414 s, smear_finalize
     projected 944 s). Initially no rung change; later baseline phase
     0.60 -> 0.45 (below). 900 s quick is a stress view. All nodes must
     update together for SMEAR blocks verified with the 6-step limit.
   - [x] Large-system closures and WAVELET boundary guard (2026-12-17,
     cp2k-mace-cpu-312, nonce 8 dim3): Fe3 n=3 (mult 13) closed with
     FULL_ALL: 152 steps to residual 6.1e-5 + 49 steps after WFN restart,
     ~1500 s, E = -370.255681 Ha (-10075.17025 eV), gap 0.311 eV,
     MagMom 12 uB; default-profile 3-step check passed in 1 step.
     Al2O3 n=10 closed: baseline 660 s prefix (residual 2.55e-4) -> FULL_ALL
     27 steps/233 s, total ~893 s, E = -104.207820 Ha (-2835.639223 eV,
     -283.563922 eV/atom), gap 0.173 eV, MagMom 0; verified in 1 step.
     Fe2O3 n=10 (mult 21) closed with FULL_ALL: 110 steps + 41 steps after
     restart, ~1650 s, E = -589.923101 Ha (-16052.625221 eV,
     -1605.262522 eV/atom), gap 0.429 eV, MagMom 20 uB; verified in 1 step.
     Baseline phase lowered 0.60 -> 0.45 of the deadline so FULL_ALL gets
     enough time on these systems (quick canary results unchanged). Cell
     rule keeps padding >= 4 A (dim2/3 cells 12-14.5 A, pad 4.00-4.21 A);
     tiny-cell probe reproduced CP2K "Density non-zero on the edges of the
     unit cell: wrong results in WAVELET solver"; `wavelet_boundary_warning`
     now rejects it in cp2k_run and cp2k_verify; no production log had it.
     These are single-seed dim3 closures; a systematic 2D/3D seed sweep and
     vacuum check at cell + 2 A remain open.
   - [x] Owner decisions 2026-12-17: `template_geometry_version = 8` is the
     fork default (config.json, config_load, template_service; 7 stays
     accepted for v7 blocks) and `smear_temperature` is capped at 300 K.
   - [x] Local fork start (2026-12-17): old chain archived to
     `results/archive/Cu-v30.1-2026-12-17` (38 blocks, eps 1e-6, geom 7) and
     the old worker outbox to `results/archive/templates-v30.1-2026-12-17`;
     `cp2k_profile` entry added to `src/config.json` (the consensus default,
     `profile_valid` == []) with a panel label; new genesis seeded:
     `d506ac21530c7eae456d15f1840f134a7692ef569790d21bbdac550fed57071b`
     (eps 1e-5, PROTOCOL_VERSION v30.2, geom 8 for new templates), chain
     integrity ok (1 block).
   - Split stays: Hamiltonian/PBE-D3(BJ)/basis/potential/cell/WAVELET/
     charge/multiplicity = consensus; numerical profile (cutoff 400..800,
     rel_cutoff 50..100, eps_default <= 1e-10, eps_scf <= 1e-5,
     box_padding 4..12, min_cell_size 12..24, max_scf cap, OT keys or the
     validated SMEAR solver) chosen by the master and bound in the template;
     worker accepts or rejects locally before CP2K (local limits, deadline),
     never silently overrides; master verifies with the exact profile; peers
     validate `profile_valid(header.cp2k_params)` and recompute with it.
     Cost caps keep peer verification bounded (no cutoff 2000 / 50 A cell).
   - Bump `PROTOCOL_VERSION` and add a `PROTOCOL_CHANGELOG` entry; archive
     the old `results/<system>` chain; reset the chain from a new genesis;
     update `src/config.json` (cp2k_profile), docs en/ru, panel help, tests.
   - [x] Geometry generator for the fork (owner decision 2026-12-17):
     `template_geometry_version = 8` (compact v8 sampler), default in
     config.json, config_load and template_service; 7 stays accepted for v7
     blocks; recorded in FORMAT.
   - Tests for the fork must cover: new genesis id with eps 1e-5; old block
     with eps 1e-6 rejected / not supported; profile hash tamper; profile
     bounds incl. eps_scf 1e-5 accepted and 1e-4 rejected; worker local
     reject; master verification with a non-default profile; peer check of a
     non-default profile; SMEAR profile bounds/columns/verification if added.

## Priority plan (2026-12-16, active)

1. **Flexible CP2K profile v3 (ACTIVE).** The consensus keeps the physics
   floor; the master puts a complete CP2K profile into a v3 template (hash
   bound), the worker accepts or rejects locally, the master verifies and the
   block header carries the exact profile.
   - [x] `consensus.profile_valid(params)`: typed whitelist + quality floor and
     cost caps: fixed functional/basis/potential/D3/cell formula, cutoff >= 400
     (<= 800), rel_cutoff >= 50 (<= 100), eps_default <= 1e-10, eps_scf <= 1e-5,
     box_padding >= 4 (<= 12), min_cell_size >= 12 (<= 24), allowed OT
     minimizer/preconditioner/linesearch/energy_gap. (v30.2 fork: legacy
     exact profile / `profile_mismatch` removed.)
   - [x] Template v3 (the only format in v30.2): `cp2k_params` and `geom_version`
     (7/8) inside the template body and hash; `template_shape_problems`
     validates the profile; `template_from_header` rebuilds it from the header.
   - [x] Master: picks `cfg["cp2k_profile"]` (default legacy profile), issues v3
     templates, verifies results with the template profile and writes that
     exact `cp2k_params` into the block header; peers validate
     `profile_valid` and recompute with the header profile.
   - [x] Worker local rejection: reject a v3 template before CP2K when its
     profile is outside local limits (e.g. `WORKER_MAX_CUTOFF`,
     `WORKER_MAX_BOX_PADDING`, local `max_scf`, optional minimizer allowlist);
     the template profile always wins over the master's `task_cfg`, and a
     failed/deadline run is a local reject, not a protocol error.
   - [x] Tests: profile bounds/legacy compat, v3 hash/tamper, header rebuild,
     service issue/accept/block with a non-legacy profile, worker rejection and
     profile application, peer verification cfg.
2. **Multiplicity / open-shell policy.** [x] Implemented as a deterministic
   consensus rule (`protocol/spin.py`): ionic valence configurations from
   `elements.VALENCE_SHELLS`, oxidation states from `protocol/chemistry.py`,
   Hund's rule (high-spin 3d, low-spin 4d/5d). A partially filled d shell
   couples ferromagnetically: Fe n=3 -> 13, Fe2O3 n=5 -> 11, FeO -> 5,
   CuO n=2 -> 2, CuO n=4 -> 3, MnO2 -> 4, NiO -> 3, Cr2O3 -> 7. Everything
   else keeps the old electron-parity minimum spin (Cu2/Cu3/Cu4 = 1/2/1,
   H2O/CO2/CH4/NaCl/MgO/Al2O3 = 1), so the live Cu chain verifies unchanged.
   The template service sends the resolved value to the worker (`task_cfg`),
   the master verifies CP2K with it, `write_block` derives it, and
   `validate_header` checks it (and the electron-count bound; the old
   `n_atoms + 1` bound was wrong for open-shell atoms). The config
   `multiplicity` field is now legacy/ignored for template blocks; a master
   cannot choose a convenient excited state. Test: `test/test_multiplicity_policy.py`.
   CP2K 2024.3 smoke (120 s deadline, cp2k-mace-cpu-312): input renders
   `MULTIPLICITY 13` / `11`; Fe2O3 n=5 projects ~527 s from the first five
   steps (plausible within 2700 s), Fe n=3 projects ~12550 s (the SCF guard
   cancels the rung early - the high-spin trimer needs more tuning or a
   longer run; the CCSD(T) ground state of Fe3 is 13A'). Validation on the
   full 2700 s deadline is still open (item 4).
3. **Smearing finalization.** [x] Conversion defined and implemented; the
   re-test is recorded below and leaves a protocol decision.
   - `smear_prepare` is now a PREPARATION-ONLY rung: `mix_method` direct-P
     mixing (`DIRECT_P_MIXING`, alpha 0.05), Fermi-Dirac smearing at 3000 K,
     `FIXED_MAGNETIC_MOMENT = multiplicity - 1`, loose `eps_scf 1e-4`,
     `max_scf 20`. It is never prechecked with the consensus solver and never
     submitted, even when its SCF converges (`preparation: True` in
     `LADDER_STEPS`; stats record `outcome: "prepared"`). Its WFN has extra MO
     columns (CuO n=2: 49 = 25 + 24 with ADDED_MOS 16) and fractional
     occupations.
   - `smear_finalize` (consensus OT, `requires_wfn`) follows immediately:
     CP2K reads the smeared WFN, reports that the restart has more MOs than
     allocated, truncates them and recalculates integer occupations, runs the
     consensus OT profile and writes a consensus-valid WFN (17 columns for
     CuO n=2) that must pass the local 3-step check. The final accepted state
     is always from a non-preparation rung.
   - CP2K 2024.3 probes on CuO n=2 (cp2k-mace-cpu-312): BROYDEN/PULAY mixing
     at 300 K swings the total energy by several Ha; BROYDEN at 3000 K still
     does; DIRECT_P_MIXING alpha 0.05 is smooth (E = -63.844 Ha after 15
     steps); KERKER 3000 K moves smoothly but the 3000 K free energy is not
     the ground-state energy (entropic term). Consensus OT from the 3000 K
     smeared density converges to E = -63.869603 Ha with residual 8.9e-6 at
     step 30 (slow tail above eps_scf 1e-6, the same degenerate pi-shell
     floor as from the atomic guess). So the worker-local conversion is
     defined, but integer-occupation OT still cannot satisfy the consensus
     `eps_scf <= 1e-6` for this geometry; making smearing a final versioned
     profile would need a converging low-temperature mixer and a verification
     schema (columns/occupations check) - open decision for item 4.
     (Superseded 2026-12-17: the v30.2 floor eps_scf=1e-5 lets the integer
     OT converge on CuO n=2; see the fork plan above and MEASUREMENTS
     section 11.)
4. **Finish small-system CP2K validation** (no larger sizes before small ones
   converge): closed-shell small already converge with 2700 s (H2O, CO2, CH4,
   NaCl, MgO, Al2O3); CuO n=2 closed 2026-12-17 (v8 baseline 33 steps/188 s,
   E = -63.972689 Ha; stretched v7 dimer 1238 s of 1800 s via smear_finalize,
   E = -63.849626 Ha; MEASUREMENTS section 11). Fe2O3 n=5 closed 2026-12-17
   with the patient ladder: baseline cancelled at 1332.5 s -> ot_diis_full
   33 steps/194.5 s, E = -294.744408 Ha, gap 0.273 eV, MagMom 10.0 uB,
   1510.8 s total (4 OMP, 2700 s deadline; MEASUREMENTS section 12). Fe3
   n=3 closed 2026-12-17 on the full budget (FULL_ALL; see item 2 and
   MEASUREMENTS section 16). v8 geometry sanity check
   (2026-12-17, no CP2K): Fe3 is a triangle with Fe-Fe 2.65/2.65/2.92 A,
   Fe2O3 n=5 has Fe-O 2.17-2.30 A; MgO n=8 1.97-2.08 A, NaCl n=8 2.43-2.69 A,
   CuO n=4 1.86/2.12 A, Al2O3 n=10 1.83-2.30 A - all connected with sensible
   coordination. Larger v8 systems (2026-12-17, 1800 s deadline,
   MEASUREMENTS section 12): MgO n=8 converged (baseline cancelled at 984 s;
   ot_diis_full 9 steps/137 s, E = -317.089246 Ha, gap 0.059 eV) and NaCl n=8
   converged (baseline cancelled at 450 s; ot_diis_full 20 steps/336 s,
   E = -251.414274 Ha, gap 0.416 eV); CuO n=4 (mult 3) converged with the
   full 2700 s deadline: baseline cancelled at 1278.5 s -> ot_diis_full 31
   steps/214.3 s, E = -127.990268 Ha (-3482.792592 eV), gap 0.2613 eV,
   MagMom 2.0 uB, local 3-step check passed, 1492.8 s total. (A shorter
   1800 s run stopped in baseline at ~700 s, residual ~6.2e-5: the open-shell
   floor is passed by FULL_ALL when the production deadline is available.)
   Al2O3 n=10 and Fe2O3 n=10 closed 2026-12-17 (nonce 8, dim3; MEASUREMENTS
   section 16): Al2O3 baseline 660 s -> FULL_ALL 27 steps/233 s,
   E = -104.207820 Ha; Fe2O3 n=10 FULL_ALL 110+41 steps, E = -589.923101 Ha.
   2D/3D seed sweep (2026-12-19): 24 nonce x 2 dim per system, 144/144 draws
   valid (composition, connectivity, 2D planar, pad >= 4.00 A; cells: Fe3
   12.0-13.5, Al2O3 n=10 13.0-15.5, Fe2O3 n=10 13.0-15.5 A).
   Vacuum check (dim3 nonce 8, final WFNs): Al2O3 +6.1 meV (converged 5 steps);
   Fe3 +22.4 meV and Fe2O3 -32.7 meV at cell+2. Back-restart of the cell+2 WFN
   into the default cell returns to the original energy (0.06/0.16 meV), so
   the shift is cell/grid, not an SCF state; cell+4 gives Fe3 +20.6, Fe2O3
   -33.6, Al2O3 +3.5 meV. At box_padding=4 A the Fe total energies are offset
   by ~20-34 meV (already at the 0.02 eV tolerance): padding 4 A is not
   vacuum-converged for Fe3/Fe2O3. Open: choose a larger padding/cell rule
   if energy accuracy matters, and run the 2D CP2K vacuum check.
   Details: MEASUREMENTS section 19.
   Follow-up 2026-12-19 (section 20): deterministic gap is vacuum-robust
   (<=1 meV at +2 A: Fe3 0.3111, Al2O3 0.0668, Fe2O3 0.2029 eV; the old
   section 16 Al2O3/Fe2O3 gaps 0.173/0.429 are obsolete OT-MO_CUBES artifacts).
   Forces are NOT vacuum-converged at pad 4 A: max|dF| cell->+2 = 0.73/0.21/
   0.33 eV/A (Fe3/Al2O3/Fe2O3), +2->+4 still 0.23/0.11/0.17 eV/A (Fe +2/+4
   from partially converged WFN, Al2O3 +2 converged). Open: repeat forces from
   fully converged WFNs at padding 4/5/6 A and decide a larger cell rule
   (proposal: pad 5-6 A for Fe compounds) before changing consensus; 2D CP2K
   vacuum still open.
5. **Only then:** larger sizes, v8 chain decision, vdW/fragment mode,
   orthorhombic cell, monitoring/backups/CI/typing/Docker hygiene, challenge.

## Legacy notes and completed items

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

- [x] **Compact structure sampler (GEOM_VERSION 8; v9 fragment mode) - DONE.** The v30.1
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
  - [x] CP2K benchmark on n=2..5 2D/3D: cell, peak memory, SCF time, no new
    non-convergence; compare with v7 scatter and v30 grown.  **Done**
    (CP2K 2024.3, production profile, ENERGY, 4 SCF steps from atomic, one
    thread, default cell padding 4 A / min 12 A; 5 representative cases,
    peak memory from the CP2K end-of-run report):
    v8 cells 12.0-15.0 A vs v7 scatter 13.5-24.0 A (v8/v7 ratio 1.4-5.6x
    less volume); v30 grown 12.0-13.5 A.
    Steady SCF step: v8 6.3-13.8 s vs v7 11.7-74.0 s (v7/v8 1.86-5.97x);
    peak memory v8 1.6-3.0 GB vs v7 2.5-10.6 GB (1.54-4.28x);
    v30 grown 6.3-12.2 s / 1.6-2.5 GB. v8 matches v30 on n=2,3,5 compact
    and costs 1.66x more only on the stretched 2D Cu4 (15.0 vs 12.5 A).
    Cost is set by the cubic cell grid, not n (cell 12 A: ~6.4 s/step
    1.6 GB for n=2/3; 15 A: ~13.8 s/step 3.0 GB; 20 A: 32.8 s/5.8 GB;
    24 A: 74 s/10.6 GB).  Full converged v8 pad6 runs (vacuum set, includes
    forces/cubes): 17-26 min, 43-45 steps, 2.6-5.8 GB at cell 15-19 A.
    Residual after 4 steps is 0.004-0.012 for all three samplers: no new
    non-convergence introduced by v8 itself.  Table: doc/en|ru/MEASUREMENTS.md
    section 8.
- [~] **SCF convergence robustness (found during the vacuum check/benchmark).**
  REMAINING (2026-12-22): fix the three failing canary seeds (below). The full
  12-case `scf_canary` at the 5400 s deadline on the v32 profile and the Cu5 /
  multiplicity diagnostics are DONE (CP2K 2024.3, cp2k-mace-cpu-312,
  MEASUREMENTS section 23; artifacts in `C:/papa/AI/scf_canary_v32_5400_full/`
  and `C:/papa/AI/scf_diag_v32_5400/`): 9/12 ok. PASS: Cu3 dim3 (baseline 36
  steps, 561 s), Cu4 dim2 (baseline 49 steps failed the 3-step check;
  eps=1e-6 retry 8 steps; 1609 s), Au3 dim2 (71 steps, 1624 s), MgO n2
  (41 steps, 478 s), CuO n2 (baseline 48 steps + eps=1e-6 retry, 1009 s),
  NaCl n2 (41 steps), H2O n3 (19 steps), CO2 n3 (39 steps), CH4 n5 (16 steps).
  FAIL at 5400 s: Fe n=3 dim=3 mult=13, Al2O3 n=5 dim=3 mult=1, Fe2O3 n=5
  dim=3 mult=11.
  Diagnostics: Cu n=5 dim=3 (nonce 13, mult=2, cell 15 A) PASSED in 2051 s
  (baseline 85 steps to 9.6e-6 + eps=1e-6 retry 11 steps, E = -6537.912331 eV);
  multiplicity variants on the same canary geometries FAILED at 5400 s too:
  Fe3 mult=1 and Fe2O3 n=5 mult=1 -> high-spin multiplicity is not the cause.
  Observed bottlenecks for the next fix: (1) baseline often needs >200 SCF
  steps; `max_scf=200` cuts it near convergence (Fe2O3 n=5 reached conv
  1.2e-5 at step 200), and the max_scf=400 retry restarts from its WFN at
  residual ~1e-4 where the 5-step projection can cancel it (Fe2O3: 6841 s >
  5400 at 5123 s); (2) the Al2O3 eps=1e-6 retry ran 3699 s on a ~2e-6 plateau
  while `_StallWatch` still uses the profile eps=1e-5 (threshold 10*eps=1e-4),
  so the stall guard does not act on the retry floor; (3) the projection
  after 5 steps of a restart can kill a rung that needs only a few more steps;
  (4) the divergence detector stops legitimately divergent rungs (Fe3 FULL_ALL
  step 68, Al2O3 FULL_ALL/smear_finalize step 17, Fe2O3 mult=1 smear_prepare).
  History below.
  STATUS 2026-12-19: the old `eps_scf = 1e-6` blocker is closed by the v30.2
  `eps_scf = 1e-5` floor + the ladder. Re-checked Cu4 compact 3D (v8, nonce 12,
  dim 3): baseline OT DIIS/FULL_SINGLE_INVERSE converged in 59 steps / 374 s,
  residual 8.58e-6, E = -192.16930705 Ha; the stall guard did not cancel;
  1215 s baseline phase of the 2700 s deadline. CuO n=2, Fe3, Al2O3 n=10,
  Fe2O3 n=10 were closed earlier (MEASUREMENTS 11/14/16). Remaining: run the
  full 12-case canary at the 2700 s production deadline; check Cu5 and
  multiplicity variants if a seed fails.
  Production OT DIIS 0.08 + FULL_SINGLE_INVERSE converges very slowly or
  stalls on open-shell/near-degenerate Cu clusters: Cu4 compact 3D did not
  reach EPS_SCF 1e-6 in 60 steps (residual 9e-5, SD phase, gap negative
  -0.33 eV) and continuing from its WFN for 7 more steps still drifted
  ~0.26 meV/step at residual 1.7e-4; Cu3 stretched 3D plateaued ~1.3e-3 with
  ~0.1 eV energy jitter and was stopped at step 28; existing v7 chain:
  Cu3 7/15 converged (median 77 steps), Cu4 3/16, Cu5 0/6. Tried and did
  not fix it: ENERGY_GAP 0.01/0.02/0.3/0.5, STEPSIZE 0.15, FULL_ALL,
  BROYDEN, CG+2PNT, SAFER_DIIS .FALSE., SCALAPACK vs ELPA (identical
  trajectory; ELPA warning is harmless), diagonalization+Broyden+smearing
  (unstable energy swings). This is not v8-specific, but it blocks cheap
  worker runs and the full converged-time benchmark; needs a separate SCF
  strategy (e.g. smearing with a stable mixer, better preconditioner/restart
  policy, or acceptance of an energy-based criterion) before v8 dispatch.
  - [x] General worker-side SCF ladder (`src/dftnet/worker/scf_ladder.py`,
    `runner.py`, `template_compute.py`, `cp2k_input.py`): the consensus
    `CP2K_PROFILE` is unchanged and still validates the final WFN in the local
    3-step precheck and on the master. Inside the same template deadline the
    worker tries element-agnostic rungs: consensus OT DIIS -> OT CG 3PNT ->
    OT CG FULL_ALL 2PNT -> bounded diagonalization+Fermi-Dirac smearing density
    preparation (`ADDED_MOS`, Broyden mixer, max_scf 80) -> consensus OT
    polish. A solver stop (`estimate`, `scf_stall`, `scf_plateau`) is
    recoverable and resets the stall watch; an expired deadline or a system
    error stops the ladder. Each rung bypasses the geometry cache and can
    continue from the last WFN. `WORKER_SCF_LADDER=0` disables the ladder.
    Projection now compares against the remaining deadline, not the full one.
  - [x] Structured SCF failure statistics: every attempt and final verdict
    writes one JSON line to `results/scf_stats.jsonl`
    (`WORKER_SCF_STATS_FILE` overrides): system/composition, n_atoms, dim,
    charge, multiplicity, strategy, outcome, reason_kind, scf_steps, max_scf,
    eps_scf, elapsed. The canary set is `src/dftnet/worker/scf_canary.py`
    (`python3 -m dftnet.worker.scf_canary --quick --deadline 900`): Cu/Fe/Au,
    MgO/Al2O3/Fe2O3/CuO, NaCl, H2O/CO2/CH4 with fixed seeds and no chain
    access. Offline tests: `test/test_scf_ladder.py` (47 checks); real CP2K
    2024.3 smoke confirmed the SMEAR input runs (ADDED_MOS required), writes a
    WFN and the consensus OT can read it. Still open: measure the canary set on
    the production corpus and decide whether the ladder rungs/budgets need
    tuning or whether a consensus-level profile/multiplicity change is needed.
  - [x] First CP2K v8 compound validation (2026-12-16; closed 2026-12-20):
    H2O n=3, CO2 n=3,
    CH4 n=5, NaCl n=2, MgO n=2 and Al2O3 n=5 converged with cell 12.0 A
    (E = -467.1548, -1022.6947, -217.2570, -1709.3416, -2154.4385,
    -1416.3574 eV; 19/34/23/7/19/12 SCF steps; NaCl, MgO and Al2O3 needed the
    tighter 1e-7 retry after the local 3-step check). CuO n=2 (degenerate pi
    shell of the dimer) has a residual floor ~1e-5-5e-6 at stable energy even
    with FULL_ALL/smearing; this is not a v8 geometry problem. Fe n=3 and
    Fe2O3 n=5 only needed the full 2700 s deadline (baseline projections
    ~1060/1300 s); the first 50% baseline phase was too aggressive and was
    moved to 70%. Added ladder rung `ot_diis_full` (OT DIIS + FULL_ALL) and
    per-rung deadline phases. See MEASUREMENTS section 9; still open: CuO
    degenerate-case strategy (symmetry breaking or smearing finalization), Fe
    multiplicity check, and only then larger sizes and the chain decision.
    CLOSED 2026-12-20: CuO n=2 converges on the v30.2 eps_scf=1e-5 floor (and
    the validated SMEAR profile covers it); Fe multiplicity is the deterministic
    high-spin rule in protocol/spin.py (test_multiplicity_policy); larger sizes
    and the v8 chain decision were done in the v30.2/v31/v32 forks.
  - [x] Universal chemistry for the v8 sampler (Cu/Au/Fe + Al2O3, MgO,
    NaCl, Fe2O3, CuO, molecular monomers). New `protocol/chemistry.py`:
    integer oxidation states from the formula (neutral search over common
    states, e.g. Al+3/O-2, Mg+2/O-2, Na+1/Cl-1, Fe+3/O-2, Fe+2 in FeO,
    Cu+1/+2, H+1/O-2, C/H in CH4), allowed bond pairs (ionic compounds only
    opposite charges: no O-O, no Na-Na; metal-free compounds allow hetero
    pairs and catenating C/N/S/Si/B/P; elemental and metal alloys allow all
    pairs), required minimum coordination `min(|ox|, allowed partners)`
    (oxygen divalent whenever >=2 cations; Al3 in Al2O3; Mg2 in MgO),
    van der Waals separation for forbidden pairs (0.70 x vdW sum). Compounds
    are built by valence-aware growth around allowed partners + repair/
    connect/validity with 1.30 x covalent bond cutoff (metallic/elemental
    draws keep the old path byte-for-byte; Cu/Au/Fe hash tests). Verified
    10/10 seeds on Cu/Au/Fe n=2..5 2D/3D, Al2O3 n=5 3D and n=10 2D/3D,
    MgO/NaCl n=2..8 2D/3D, Fe2O3 n=5 3D and n=10 2D/3D, CuO n=2/4, H2O and
    CO2 monomers, CH4 3D: 0 valence violations, only allowed bonds (e.g. O-O
    absent in oxides, Na-Na absent in NaCl), all connected; cells stay
    12-15.5 A for n<=8 (NaCl n=8 up to 19 A) and bonds 0.9-1.3 x covalent
    sum. Al2O3/Fe2O3 at n=5 have no valid 2D draw (K2,3 cannot fit the
    two-cation lens without O-O contacts) and planar CH4 is refused; added
    `geometry_v8.can_draw` and a v8-only master `choose_dim` fallback to 3D
    (v7 unchanged). New `test/test_geometry_v8_chemistry.py` (61 checks).
    Known limit: multi-molecule covalent clusters (e.g. (H2O)2, (CO2)2) are
    not covalent-connected; a vdW/connected-fragment mode is a separate task.
  - [x] Protocol: `GEOM_VERSION_V8` dispatch (v7 blocks keep verifying with
    the old draw); header/profile unchanged or explicitly versioned; update
    FORMAT/consensus/threat docs; all nodes update together.  **Landed**:
    `protocol/geometry.py` dispatches by `geom_version` to `geometry_v301` (7)
    or `geometry_v8` (8); template version 2 (GEOM_VERSION 8) adds
    `geom_version: 8` to the body and the template hash (version 1/v7 bytes
    unchanged); template header validation accepts 7 and 8 (genesis stays 5);
    master/templates, master/blocks, chain/blocks, chain/verify and the worker
    template client all go through the dispatcher; master config key
    `template_geometry_version` defaults to 7 at that time (superseded by
    the owner decision 2026-12-17: the v30.2 fork default is 8); docs
    FORMAT/CONSENSUS/THREAT_MODEL/ARCHITECTURE/WHITEPAPER updated (en+ru);
    `test/test_geometry_v8_dispatch.py` 36 checks.  All nodes must update
    together for v8 blocks to be accepted.
  - [x] Chain decision (2026-12-17): the v30.2 fork started from a new
    genesis with `template_geometry_version = 8`; the old v30.1 chain was
    archived before the start.
  - [x] Orthorhombic cell for 2D: NOT POSSIBLE with the consensus Poisson
    solver. CP2K 2024.3 aborts in `ps_wavelet_create` with "Poisson solver
    for non cubic cells not yet implemented" (probe 2026-12-17: H2O n=3 in a
    12x12x9 cell, rc=1 after 4.4 s; the same geometry in 12x12x12 converged
    in 15 steps, E = -17.195493 Ha). The 2D cell stays cubic; shrinking z
    would need another Poisson solver, i.e. a consensus Hamiltonian change.
  - [x] vdW / connected-fragment mode (2026-12-17): `protocol/geometry_v9.py`
    (GEOM_VERSION 9). For a metal-free molecular composition with n_atoms =
    units * formula_size, units >= 2 ((H2O)2, (CO2)2, ...) it builds each unit
    with the v8 molecule draw (own seed) and places the units in the compact
    ellipsoid at a van der Waals separation (every inter-molecular pair >=
    0.70 x vdW sum, all atoms inside the domain); a single formula unit,
    metals and ionic compounds take the v8 path byte-for-byte at the same seed.
    Protocol: `TEMPLATE_GEOMETRY_VERSIONS = (7, 8, 9)`, dispatcher/header/
    template hash carry 9, `choose_dim` uses v9 can_draw; `config` default
    stays 8, 9 is opt-in (`template_geometry_version = 9`) - old v30.1.13
    peers accept only 7/8, so all nodes must update before issuing 9. Tests:
    `test/test_geometry_v9.py` 34 checks (two disconnected molecules, vdW
    separation, determinism, geometry check, fallbacks); docs FORMAT/CONSENSUS
    en/ru.
- [x] **Monitoring (2026-12-17):** `/health` (JSON snapshot) and `/metrics`
  (Prometheus text) in `dftnet/master/http/health_routes.py`, loopback-only
  (a proxied loopback request is external, 403). Values: chain height, head
  block age (from the head header), paused, peer heights from the last ping
  snapshot (`PeerLoop.last_peer_heights`, no network I/O), template queue
  pending/active/verifying, disk free/total. Alerts (gauges
  `cp2k_alert_*`): `chain_stalled` (height > 1 and head older than
  `HEALTH_STALL_SEC` = 3600 s), `master_behind` (peer height > local),
  `queue_depth` (pending >= `HEALTH_QUEUE_HIGH` = 20), `disk_free`
  (`HEALTH_LOW_DISK_BYTES` = 1 GiB). Doc: `doc/en|ru/RUNBOOK.md` section 3;
  test `test_health_metrics.py` (21 checks).
- [x] **Runbook and backup (2026-12-17):** `doc/en|ru/RUNBOOK.md`
  (processes, start/stop, monitoring, upgrade/rollback, fork/new genesis,
  incidents, security) and `doc/en|ru/BACKUP.md` (what to save, restore
  drill); `scripts/backup.sh` tars `results/` + `src/config.json` +
  `src/worker.json` (skips `*.tmp`, mode 0600, writes `.sha256`); test
  `test_backup.py` (6 checks).
- [x] **Blob retention/replication (2026-12-17):** referenced state files
  are never GC'd; unreferenced ones are deleted after `BLOB_PENDING_SEC` (60 s)
  / `BLOB_ORPHAN_SEC` (1800 s), `BLOBS_MAX_BYTES` (64 GiB) is a soft budget.
  `blobs.fetch_blob` now asks the next configured peer when the block's peer
  answers 404 ("I do not have blob X"); every download still matches the
  sha256 from the header. `/health` and `/metrics` expose `blocks_without_blob`
  / `cp2k_blocks_without_blob` (referenced state paths missing on disk; the
  lazy verifier re-queues them). Doc: RUNBOOK section 3; test
  `test_blob_ops.py` (7 checks).
- [x] **Durability (2026-12-17):** `dftnet/core/durable.py` (`atomic_replace`
  fsyncs the temp file, `os.replace`, fsyncs the destination directory) used
  instead of bare `os.replace` in 23 write sites: blocks, genesis, dft status,
  novelty index, verified marker, blobs, frames, mempool, forks, push,
  templates queue, branch backup, wallet files/sync/remote, worker status and
  outbox. Test `test_durable.py` (4 checks). A corrupt template queue is
  quarantined as `queue.json.broken-<ts>` (test_v301_audit) and
  `scripts/backup.sh` includes the whole `results/` (the worker outbox too).
- [x] **CI on the production image (2026-12-17):** `production-image` job in
  `.github/workflows/ci.yml` builds the Dockerfile (CP2K base
  pinned by digest) and runs the full `check_project` with CP2K inside;
  `scripts/cross_build_check.sh` computes the H2O n=3 v8 case on one build and
  runs the master 3-step acceptance on another, requiring |dE| <= 0.02 eV
  (checked locally 2024.3 <-> 2026.2; MEASUREMENTS section 13); `pip-audit`
  over hashed locks stays in the offline job.
- [x] **Typing ratchet (2026-12-17):** `test/test_types.py` and
  `[tool.mypy] files` now cover the whole `src/` (entry points included);
  11 top-level errors fixed (None password/key guards, typed `CLIENT` /
  `PAYOUT_SIGNER`, `Request`/`PUSH` annotations), count 51 <= 55 unchanged.
- [x] **Docker hygiene (verified 2026-12-20):** the CP2K base image is pinned
  by digest in Makefile/Dockerfile; the live node cp2k-mace-cpu runs with
  RestartPolicy=unless-stopped and LogDriver=local (max-size=50m,
  max-file=5). The test container cp2k-mace-cpu-312 stays restart=no.
- [~] **Challenge/slashing (parked by design, accepted risk; not a prerequisite
  for the production audit):** design in `doc/en|ru/CHALLENGE.md`; not in the
  current protocol (recorded in AUDIT/THREAT_MODEL).

## Known operational notes

- A chain with another genesis is a different network: archive the old `results/<system>`
  directory before starting a node on a new genesis; wallets and node keys live
  outside the chain directory.
- The panel defaults to `0.0.0.0`; use `PANEL_BIND=127.0.0.1` or a firewall where
  appropriate.
- One master per node is enforced by the panel, not by consensus.
- The template worker supports both a reward address (default) and a wallet mode.

## CP2K 2026.2: smearing WFN, empty restart, live Fe (2026-12-23)

Live nodes run CP2K 2026.2 (test container 312 is 2024.3). Found and fixed in
`58319b4` (details: MEASUREMENTS section 24):
- [x] `ADDED_MOS` auto was `max(16, 4n)` - Fe4 (104 basis functions, 40+24
  occupied) printed `the last MO => Add more MOs for proper smearing` every
  step and the density oscillated; auto is now -1 (all basis functions).
- [x] CP2K 2026.2 aborts an OT/diag restart WFN with extra MOs left by a
  smearing preparation (`Wrong ncol value`, qs_mo_methods.F:105) while 2024.3
  truncates them; smearing ladder rungs are skipped on CP2K >= 2026.2
  (`_smear_prep_supported`), 2024.3 keeps the old ladder.
- [x] Killed CP2K can leave a 0-byte main `-RESTART.wfn` with the good state
  in `.bak-1`; `wfn_usable()` + `.bak-1` fallback on resume/cancel/error,
  restart-read errors no longer write the `.failed.json` geometry cache, bad
  main is quarantined to `.bad`.
- Live Fe (2 CPU, 600 Ry): Fe2 n=2 baseline 266 steps/settled ~1.1e-4 in
  58 min; Fe4 n=4 baseline cancelled after 5 steps, ot_diis_full 85 steps to
  1.54e-4, cancelled at 4022 s, smear_prepare diverged (ADDED_MOS 16); Cu7
  n=7 cancelled at 4622 s (deadline).
- [~] Remaining canary cases on 2026.2 (Fe3 n=3 dim=3, Al2O3 n=5 dim=3,
  2D Al2O3 n=10, 2D Fe2O3 n=10): PASS Fe3 n=3 dim=3 (4127 s, ot_cg_full, 25 steps at eps=1e-6, E=-370.30000996 Ha),
PASS Al2O3 n=5 dim=3 (2912 s, ot_diis_full 1 step after baseline, E=-51.95961234 Ha),
PASS Al2O3 n=10 dim=2 (4966 s, ot_cg_full 8 steps, E=-104.21287373 Ha),
FAIL Fe2O3 n=10 dim=2 mult=21 (deadline 5400 s: baseline 175 steps residual
3.03e-5 / projection 5405 s, ot_diis_full projection 5805 s, ot_cg 7 steps;
E~-589.8494 Ha). Details: MEASUREMENTS section 24; artefacts
`C:/papa/AI/scf_canary_2026_2d/`.
- Fe2O3 n=5 dim=3 mult=11: repeat with policy `071246f` PASSED at 5341 s
  (earlier canary row in section 23 was with the old max_scf=200 policy).
