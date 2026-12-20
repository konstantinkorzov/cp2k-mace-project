# Protocol changelog

## v32 - grid floor 600 Ry, padding 5 A, fresh genesis (2026-12-20)

A clean fork: the v31 chain and old blocks are not supported.

* New genesis: `GENESIS_NONCE = 2083236895`, `GENESIS_TIME = 2026-12-20T00:00:00Z`,
  `BLOCK_VERSION = 32`, `PROTOCOL_VERSION = "v32"`.
* Profile floor raised to the measured values: `cutoff` 400..800 -> **600..800 Ry**,
  `box_padding` 4..12 -> **5..12 A**. Consensus default `CP2K_PROFILE`:
  `cutoff = 600`, `box_padding = 5.0` (everything else unchanged: rel_cutoff 50,
  eps_default 1e-10, eps_scf 1e-5, max_scf 200, OT DIIS + FULL_SINGLE_INVERSE,
  PBE-D3(BJ)). Reason: on fully converged WFNs the v31 CUTOFF 400 grid changed
  force components by 0.17-0.47 eV/A (rms 0.08-0.31) at a fixed cell; at 600 Ry
  the pad 4/5/6 dependence drops to 0.03-0.07 eV/A rms, Fe2O3 is vacuum-converged
  at pad 5, and the global HOMO-LUMO gap is stable to <= 0.5 meV at CUTOFF >= 600
  (MEASUREMENTS section 21). The block format and the v31 deterministic gap pass
  are unchanged.
* Geometry v8: a homonuclear trimer (n=3, one element) whose three sides
  differ by less than 3 % is rejected and redrawn with the next attempt seed,
  restoring the v7 scalene-trimer rule (a near-equilateral Fe3 trimer with
  mult 13 did not converge in OT). Other sizes and compounds keep their
  draws byte-for-byte.

## v31 - deterministic gap, fresh genesis (2026-12-19)

A clean fork: the old chain and old blocks are not supported.

* New genesis: `GENESIS_NONCE = 2083236894`, `GENESIS_TIME = 2026-12-18T00:00:00Z`,
  `BLOCK_VERSION = 31`, `PROTOCOL_VERSION = "v31"`.
* The HOMO-LUMO gap is no longer taken from CP2K OT's random-start
  `ot_eigensolver`: OT still computes energy/forces/density, and a separate
  deterministic ENERGY-only diagonalization pass (`DIAGONALIZATION`,
  `ADDED_MOS = 8`, `MAX_SCF = 1`, `WRITE_CUBE F`, `NLUMO 1`) from the same
  converged WFN supplies the occupied/unoccupied spectrum. `props_version = 2`:
  `homo_ev = max(occ_a, occ_b)`, `lumo_ev = min(unocc_a, unocc_b)`,
  `homo_lumo_gap_ev = lumo_ev - homo_ev`, plus `gap_alpha_ev`/`gap_beta_ev`.
  Peers compare these deterministic spectrum fields with the same tolerances;
  the OT run no longer requests `&MO_CUBES NLUMO`.
* The calibrated cell/vacuum rule stays (`box_padding = 4 A`,
  `min_cell_size = 12 A`, WAVELET boundary warning rejected) and the 2D/3D
  dimension cycle is unchanged (`DIM_CYCLE = (3, 2)`).

## v30.2 - fork from genesis (2026-12-16)

A clean fork: the old chain and old blocks are not supported.

* Consensus SCF floor `eps_scf` changed from 1e-6 to **1e-5** (the 1e-6 floor
  was unreachable for an open-shell degenerate cluster such as CuO n=2; the
  measured energy difference between 1e-6 and 1e-5 residuals is sub-meV and
  the peer tolerance is 0.02 eV). `consensus.CP2K_PROFILE` and
  `profile_valid` carry the new floor; the genesis carries the new profile, so
  the chain identity changes.
* One template format only: `version: 3` with `geom_version` (7 or 8) and the
  complete `cp2k_params` profile inside the template body/hash. Old v1/v2
  template formats, `profile_legacy`/`profile_mismatch` compatibility paths
  and old-block verification are removed.
* The consensus fixes the Hamiltonian (PBE-D3(BJ), basis/potential from the
  chain chemistry, WAVELET/PERIODIC NONE, cell/vacuum rule, charge, multiplicity
  rule); the master chooses the numerical profile inside `profile_valid`
  (cutoff 400..800, rel_cutoff 50..100, eps_default <= 1e-10, eps_scf <= 1e-5,
  box_padding 4..12, min_cell_size 12..24, bounded max_scf, whitelisted OT
  keys, later optionally a validated SMEAR solver). The profile is bound in
  the template hash and the block header; the worker may reject it locally
  before CP2K; the master verifies with the exact profile; peers validate
  `profile_valid(header.cp2k_params)` and recompute with it.
* Multiplicity: deterministic consensus rule from `protocol/spin.py` (high-spin
  for a partially filled d shell, electron parity otherwise); Fe3 -> 13,
  Fe2O3 -> 11, CuO n=2 -> 2.
* Smearing is both: the worker-local preparation rung remains, and a
  validated final SMEAR solver is now part of the template profile
  (`scf_solver: SMEAR`, `smear_temperature` 0..300 K, `mix_method`,
  `mix_alpha`, `mix_beta`, `mix_nbroyden`, `added_mos` 1..64; fixed magnetic
  moment keeps the integer per-spin electron counts from MULTIPLICITY).
  The profile is hashed into the template and written to the block; the
  master and peers verify the WFN with the exact profile in 3 restart steps
  for OT and 6 for SMEAR (`RESTART_VERIFY_SCF_SMEAR`: a 300 K SMEAR WFN
  rebuilds the smeared occupations on restart and direct-P 0.05 needs 4
  steps to fall below eps_scf=1e-5 on CuO n=2; the worker uses a local OT
  FULL_ALL preparation before the exact SMEAR profile), and the
  WFN column check expects `n_occ + added_mos` per spin. No trusted profile
  or master lists: any profile passing `profile_valid` is admissible; workers
  may reject locally by their own limits. Owner decisions (2026-12-17): the
  fork default geometry is `template_geometry_version = 8` (compact v8
  sampler; 7 stays accepted for v7 blocks) and the SMEAR temperature cap is
  300 K because CP2K's SMEAR total energy includes the `-T*S` electronic
  entropic term.
