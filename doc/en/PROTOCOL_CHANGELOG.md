# Protocol changelog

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
