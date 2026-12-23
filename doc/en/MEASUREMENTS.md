# Measurements and performance

> Back: [README](../../README.md) · [Whitepaper](WHITEPAPER.md) · [Publishing](PUBLISHING.md)

This document records the measurements underlying the project constants. Unless
stated otherwise, all measurements were performed with live CP2K 2024.3/2026.2
in the `cp2k-mace-cpu` container (6 cores, `mpi_ranks = 1`) on Cu₂.
`mpi_ranks`/`omp_threads` are local node settings
(`config.json -> cluster.execution`) and are not part of a block or consensus.

Sections 1–6 document the original calibration and are retained as a historical
record; sections 7–21 trace the subsequent validation of geometry versions,
CP2K profiles and the v32 grid floor. The current v32 profile is summarised in
section 20 and in `PROTOCOL_CHANGELOG.md`.

---

## 1. CP2K parameters: why these values

The constants live in `src/dftnet/worker/cp2k.py -> CP2K_PARAMS`. They are deliberately absent
from `config.json`: these are "hardware" settings that must match on the master and the
worker, otherwise the certificate would compare different templates.

| Parameter | Value | Why not less |
|---|---|---|
| cell | 20 A (`min_cell_size`) | 14 A gives **+8.6 meV** (periodic images), 18 A gives +3.8 meV |
| `CUTOFF` | 400 Ry | 350 Ry gives **-27.9 meV** |
| `REL_CUTOFF` | 50 Ry | the MOLOPT standard |
| `EPS_DEFAULT` | `1e-10` | `1e-8` breaks OT convergence around `EPS_SCF 1e-6` |
| `EPS_SCF` | `1e-6` | for Fe it is `1e-5` (see below) |
| `MAX_SCF` | 200 | for Fe it is 400 |
| `OT MINIMIZER` | DIIS | CG/Broyden diverge on Fe |

> Cell: `box = diameter + 2*box_padding` (6 A), but no less than 20 A and no more than
> 30 A.

**The step time is set by the FFT over the cube**, not by printing - so
`PRINT_LEVEL LOW` barely affects speed.

---

## 2. Cu2: time and the master/worker ratio

| What | Time | Comment |
|---|---|---|
| worker: SCF to `1e-6` | **924-960 s** | 28-29 s/step, 33 steps |
| master: acceptance | **75-89 s** | 1 SCF step from the submitted density + grid initialisation |

Verification is therefore about **12 times cheaper** than the calculation - this is what
the whole distributed-computing idea rests on: the master pays 80 seconds for every 15
minutes of worker time.

---

## 3. How many steps acceptance needs

`RESTART_VERIFY_SCF` is how many SCF steps the master is allowed. Measured on Cu2,
d = 2.56 A:

| Step | OT residual |
|---|---|
| 1 | `1.34e-6` |
| 2 | `1.14e-6` |
| 3 | `3.0e-7` - convergence declared |

Why: the worker stops when **CP2K itself** declares convergence, and its printed
residual may be slightly above `EPS_SCF`. With a 2-step limit the master rejected an
honest result. With a limit of 3 it accepts, while a forged/foreign density still does
not converge within 3 steps (it needs dozens).

---

## 4. Fe2: why it does not converge in half an hour

- at d ~ 4 A the SCF does not converge within **85 steps**; the gradient drops by about
  2.7 % per step;
- `smearing` + Broyden diverge;
- `ENERGY_GAP 0.01`, `MINIMIZER CG`, `PRECONDITIONER FULL_ALL` do not help;
- a working compromise: `EPS_SCF 1e-5`, `MAX_SCF 400`.

That is why Fe is not part of the quick health check: `check_project.py` by default
computes only the element from `config.json`; Fe is enabled with `--elements Cu,Fe` and
takes tens of minutes.

---

## 5. What we did not do

| Attempt | Result |
|---|---|
| `mpirun -np 2` (`mpi_ranks = 2`) | ~1.25x on the FFT, but the process sometimes does not exit after CP2K |
| `OT_PRECONDITIONER = FULL_ALL` | ~25 % fewer steps, but a step is more expensive - no gain |
| forces from the `&FORCES` file | CP2K adds the project prefix and a step suffix, the name is unpredictable -> forces are read from the `ATOMIC FORCES` block in `.out` |

---

## 5a. Scaling of the structure generator

The generation cube grows as `max_dist*n^(1/3)*1.5` - the cluster grows like the
radius of a sphere.

| n (Cu) | cluster diameter | CP2K cell | generation time |
|---|---|---|---|
| 2 | 3.6 A | 20 A (minimum) | <0.01 s |
| 10 | 10.0 A | 22 A | <0.01 s |
| 30 | 19.4 A | 31.5 A | 0.01 s |
| **55** | **22.9 A** | **35 A** | **0.03 s** |
| 80 | 33.5 A | 46 A | 0.05 s |

The cell is dynamic: `diameter + 2*padding`, where `padding >= 0.2*diameter` (at least
`box_padding` = 6 A), and the upper bound is `cell_max_factor` = 4x the required size,
i.e. protection against garbage.

---

## 6. Other numbers
- the size of `-RESTART.wfn` for Cu2: **9516 bytes**, `nao = 50`, `nspin = 2`,
  22 columns;
- `E_iso(Cu) = -1306.140389 eV` (cached; a repeated run takes 0 s);
- Cu2 at d = 3.986 A: `E = -2612.535538 eV`, gap `0.641375 eV`,
  `E_binding/atom = 0.127379 eV`;
- a block with the full observable set: `dft.json` ~2.2 KB, zip ~2.3 KB.

---

## 7. GEOM_VERSION 8 compact sampler: vacuum convergence (2026-12-16)

Setup: CP2K 2024.3, production profile (`cutoff 400 Ry`, `rel_cutoff 50`,
`eps_scf 1e-6`, PBE-D3(BJ), WAVELET / `PERIODIC NONE`), one thread. The cell is
`round_up_0.5(diameter + 2*pad)` with the 12 A floor disabled so the padding is
exact; pad6 starts from the atomic guess and pads 3/4/5 restart from the pad6
WFN (same geometry; CP2K accepts the WFN across cell sizes, 4-10 steps).

| structure | cell pad3/4/5/6 (A) | dE vs pad6: pad3 / pad4 / pad5 (meV) | max |dF| (eV/A) pad3/4/5 | gap spread |
|---|---|---|---|---|---|
| Cu2 compact 3D | 8.5 / 10.5 / 12.5 / 14.5 | +1.33 / -4.80 / +1.08 | 0.08 / 0.15 / 0.06 | <= 2.4 meV |
| Cu2 stretched 2D | 9.5 / 11.5 / 13.5 / 15.5 | +3.52 / +1.80 / +8.40 | 0.06 / 0.08 / 0.15 | <= 2.2 meV |
| Cu3 compact 2D | 9.0 / 11.0 / 13.0 / 15.0 | +5.62 / -9.20 / -3.92 | 0.15 / 0.16 / 0.14 | <= 1.5 meV |
| Cu4 stretched 2D | 13.0 / 15.0 / 17.0 / 19.0 | -4.58 / +1.08 / +0.61 | 0.07 / 0.09 / 0.04 | <= 1.1 meV |
| Cu5 compact 2D | 11.5 / 13.5 / 15.5 / 17.5 | +2.65 / +9.75 / +1.72 | 0.08 / 0.09 / 0.04 | <= 2.2 meV |

Pad8 reference on Cu2 compact (cell 18.5 A) gives dE(pad4 - pad8) = -0.2 meV;
pad3/5/6 differ from pad8 by +5.9/+5.7/+4.6 meV. The spread over 3-8 A is
non-monotonic and of the same order as the grid/collocation discretization
floor of the 400 Ry cubic cell (~5-10 meV, ~0.1-0.17 eV/A); increasing the
padding does not systematically improve it. Mulliken charges change by
<= 0.001 e. At 200 Ry the Cu2 compact pad3-pad6 difference is 55.7 meV (vs
1.3 meV at 400 Ry): the cutoff must stay at 400 Ry.

Decision: keep `box_padding = 4.0` and `min_cell_size = 12.0`; the cell formula
and CP2K profile are unchanged for v8.

SCF caveat: Cu4 compact 3D (pads 6/4, MAX_SCF 60) stalled at residual
~9e-5-2e-4 with ~0.1-0.2 meV/step drift and a negative gap (-0.33 eV);
Cu3 stretched 3D plateaued around 1.3e-3 with ~0.1 eV energy jitter and was
stopped at step 28; Cu5 stretched 3D was not run. These are production OT
DIIS convergence limits (the v7 chain shows the same: Cu3 7/15 converged
median 77 steps, Cu4 3/16, Cu5 0/6), not a v8 geometry effect. Memory at
cell 15-19 A is ~2.6-5.8 GB per CP2K process; the converged pad6 runs took
17-26 min single-thread (43-45 steps), pads 3/4/5 from WFN 25-190 s.

---

## 8. GEOM_VERSION 8 vs v7 scatter vs v30 grown: CP2K benchmark (2026-12-16)

Setup: CP2K 2024.3, production profile (400 Ry, PBE-D3(BJ), WAVELET/NONE),
`RUN_TYPE ENERGY`, `MAX_SCF 4` from the atomic guess, one thread, default
cell (padding 4 A, min 12 A), default ELPA. Time is the median of SCF steps
2-4 (steady state); memory is the CP2K end-of-run "Estimated peak process
memory"; residual is after step 4.

| case | version | cell (A) | diam (A) | step (s) | peak mem (MB) | 4-step wall (s) | residual-4 |
|---|---|---|---|---|---|---|---|
| 3d n=2 compact | v8 | 12.0 | 2.26 | 6.30 | 1607 | 29.7 | 0.00660 |
| | v7 | 13.5 | 5.01 | 11.70 | 2478 | 53.7 | 0.00735 |
| | v30 | 12.0 | 2.05 | 6.40 | 1606 | 29.5 | 0.00489 |
| 2d n=2 stretched | v8 | 12.0 | 3.16 | 6.40 | 1606 | 29.8 | 0.0107 |
| | v7 | 13.5 | 5.01 | 12.00 | 2478 | 55.2 | 0.00666 |
| | v30 | 12.0 | 2.08 | 6.30 | 1607 | 30.4 | 0.0120 |
| 2d n=3 compact | v8 | 12.0 | 2.96 | 6.50 | 1608 | 30.1 | 0.00864 |
| | v7 | 15.5 | 7.27 | 14.20 | 2976 | 65.2 | 0.00475 |
| | v30 | 12.0 | 2.46 | 6.50 | 1608 | 30.3 | 0.0128 |
| 2d n=4 stretched | v8 | 15.0 | 6.85 | 13.80 | 2976 | 64.4 | 0.00744 |
| | v7 | 20.0 | 11.50 | 32.80 | 5759 | 149.9 | 0.00572 |
| | v30 | 12.5 | 4.07 | 8.30 | 1881 | 39.0 | 0.00819 |
| 2d n=5 compact | v8 | 13.5 | 5.31 | 12.40 | 2481 | 55.9 | 0.00682 |
| | v7 | 24.0 | 15.85 | 74.00 | 10609 | 334.5 | 0.00374 |
| | v30 | 13.5 | 5.35 | 12.20 | 2481 | 59.9 | 0.00986 |

v7/v8 ratios: cell volume 1.42x (n=2), 2.16x (n=3), 2.37x (n=4 stretched),
5.62x (n=5); steady step 1.86-5.97x; peak memory 1.54-4.28x. The step cost
is set by the cubic cell grid, not by n: cell 12 A ~6.4 s/step / 1.6 GB for
n=2/3; 15 A ~13.8 s / 3.0 GB; 20 A 32.8 s / 5.8 GB; 24 A 74 s / 10.6 GB.
v8 matches v30 grown on n=2,3,5 compact (same cells) and costs 1.66x more
only on the stretched 2D Cu4 (15.0 vs 12.5 A). Full converged v8 pad6 runs
from the vacuum set (ENERGY_FORCE, includes forces/cubes): 17-26 min, 43-45
steps, 2.6-5.8 GB at cell 15-19 A. Residual after four steps is similar
for all three samplers (0.004-0.012), so v8 introduces no new SCF
non-convergence; the slow OT convergence on open-shell Cu clusters is the
same production issue seen in the v7 chain (see TODO).

---

## 9. GEOM_VERSION 8: CP2K validation of compounds (2026-12-16, in progress)

Setup: CP2K 2024.3, production profile (`cutoff 400 Ry`, `rel_cutoff 50`,
`eps_scf 1e-6`, PBE-D3(BJ), WAVELET / `PERIODIC NONE`, 2 OMP threads),
`ENERGY_FORCE`, `GEOM_VERSION 8` template draws (`geom_version: 8`), fixed
nonce 4242, default cell (padding 4 A, min 12 A). The worker SCF ladder is
active; `ok` means converged, passed the local 3-step check and was accepted
by the runner.

| system | n_atoms | dim | cell (A) | E (eV) | SCF steps | wall (s) |
|---|---|---|---|---|---|---|
| H2O | 3 | 3 | 12.0 | -467.154839 | 19 | 244 |
| CO2 | 3 | 3 | 12.0 | -1022.694666 | 34 | 447 |
| CH4 | 5 | 3 | 12.0 | -217.256972 | 23 | 316 |
| NaCl | 2 | 2 | 12.0 | -1709.341643 | 7 (retry from WFN) | 951 |
| MgO | 2 | 3 | 12.0 | -2154.438526 | 19 (retry from WFN) | 1205 |
| Al2O3 | 5 | 3 | 12.0 | -1416.357418 | 12 (retry from WFN) | 717 |

Notes from the same runs (see `results/scf_stats.jsonl` on the worker):

- All geometries drew correctly and had cell 12.0 A and the expected atom
  counts/species; no atom/cell problems.
- `NaCl n=2` converged its first SCF to `eps_scf=1e-6` in ~59 steps, failed
  the local 3-step check at residual 1.71e-6, then passed from the state with
  a tighter retry (`eps_scf=1e-7`, 7 steps); the master-style 3-step check on
  the final state passed.
- `MgO n=2` (E = -79.17415623 Ha in the first SCF) and `Al2O3 n=5`
  (E = -52.05017552 Ha at step 61) both needed the tighter `eps_scf=1e-7`
  retry after the local 3-step check failed at residual 1.48-1.71e-6; with
  2700 s they finished in 1205 s and 717 s respectively.
- `CuO n=2` (multiplicity 2: Cu2+ d9 open shell, the consensus rule and
  electron parity agree here) is the difficult small
  case: baseline OT DIIS reaches residual ~4.8e-6 (E = -63.9632459 Ha,
  gap ~0.89 eV, mag 1.0) after ~60 steps and then only reaches ~6.6e-6 at
  step 280 (2248 s); the FULL_ALL preconditioner reaches ~1.4e-5 faster but
  also plateaus. The dimer has a degenerate pi shell, so a single-determinant
  integer-occupation OT has a residual floor. `Fe n=3` and `Fe2O3 n=5`
  did not fail SCF in 900 s because of physics: their baseline projections
  were ~1060 s and ~1300 s, i.e. they need the production 2700 s deadline;
  the first ladder attempt with a 50% baseline phase cut them at 1350 s
  (baseline phase moved to 70%).
- Ladder update after these probes: early `ot_diis_full` (OT DIIS +
  `FULL_ALL`) rung and cumulative deadline phases (baseline 70%, full 92%,
  smear 96%, CG 98-99%, polish 100%) so a stalled baseline leaves time for
  the fallbacks.

## 10. Smearing finalization (2026-12-16, CP2K 2024.3, CuO n=2)

The SMEAR rung is preparation only: diagonalisation + Fermi-Dirac smearing
(3000 K, `FIXED_MAGNETIC_MOMENT = multiplicity - 1`, `DIRECT_P_MIXING`
alpha 0.05, `eps_scf 1e-4`, `max_scf 20`). Its WFN carries the occupied plus
added MOs (CuO n=2: 49 columns = 25 + 24) and is never submitted or
prechecked; the next rung `smear_finalize` runs the consensus OT profile from
it. CP2K truncates the extra MO columns to the allocated occupied MOs (17),
recalculates integer occupations and writes a 17-column WFN.

Probe findings on the canary CuO n=2 geometry:
- `BROYDEN_MIXING` and `PULAY_MIXING` at 300 K swing the total energy by up to
  several Ha between steps (non-periodic WAVELET; fixed magnetic moment alone
  does not cure it); `DIRECT_P_MIXING` alpha 0.05 is smooth
  (E = -63.844 Ha after 15 steps); `KERKER_MIXING` at 3000 K is smooth and
  reaches the Fermi-Dirac free energy -63.99 Ha (a 3000 K entropy term, not a
  ground-state total energy).
- Consensus OT from the 3000 K smeared density (DIIS, FULL_SINGLE_INVERSE)
  starts at residual 2.35e-2 and reaches E = -63.869603 Ha, residual 8.9e-6
  at step 30 (still decaying slowly, above the consensus `eps_scf = 1e-6`).
  The atomic-guess baseline and FULL_ALL rungs hit the same ~4e-6 floor: the
  stretched CuO doublet has a degenerate pi shell where an integer-occupation
  single determinant is not stationary to 1e-6.

Ladder after this change: baseline 60%, ot_diis_full 85%, smear_prepare 90%,
smear_finalize 97%, ot_cg 98.5%, ot_cg_full 99.5%, consensus_polish 100%.

## 11. CuO n=2 closed: v7 stretched vs v8 compact (2026-12-17, CP2K 2024.3, eps_scf 1e-5)

With the v30.2 floor `eps_scf = 1e-5` the CuO n=2 convergence blocker is
closed and no consensus convergence redefinition is needed: the integer-OT
floor reported in section 10 (~4-9e-6) is below the new floor. Geometry is
the real difference: the v7 scatter sampler gives the same stretched dimer
(Cu-O = 3.76 A) for every nonce 1..12; the v8 valence-aware sampler gives
bonds 1.73-2.31 A (nonce 8: 1.846 A).

- v7 CuO n=2, canary template `b99037b9547a...`, 1800 s deadline, full
  ladder: baseline OT DIIS cancelled at 579 s by the projection (residual
  4.6e-4, energy -63.8377 Ha and still sliding); `ot_diis_full` was stopped
  at 222 s by the divergence guard (residual rose 1.1e-3 -> 2.2e-3 while
  the energy kept falling; recorded as failed/cp2k); `smear_prepare`
  (DIRECT_P 3000 K, 20 steps) 83 s; `smear_finalize` (consensus OT DIIS
  FULL_SINGLE_INVERSE from the smeared WFN) converged in 60 steps / 353 s,
  residual 9.49e-6, E = -63.849626 Ha (-1736.36 eV), 3-step local check
  passed, Mulliken spin Cu 0.76 / O 0.24. Total 1238 s of 1800 s (the
  production 2700 s deadline leaves ~1460 s).
- v8 CuO n=2 (bond 1.846 A), same profile: baseline OT DIIS converged in 33
  steps / 188 s, E = -63.972689 Ha (-1740.7855 eV), gap 0.804 eV, mag 1.0;
  3-step local check passed. 205.7 s total.
- Caveat: on the stretched v7 dimer a different smeared starting WFN reaches
  another integer-OT stationary point at E = -63.869603 Ha (0.020 Ha /
  0.54 eV lower, section 10). Near-degenerate stretched dimers have several
  SCF stationary points; the consensus accepts any converged stationary WFN
  (master and peers re-verify it in 3 steps), not the lowest one. The v8
  geometry does not produce this artifact.
- SMEAR as a final solver: on v8 CuO n=2 (mult 2) BROYDEN_MIXING at 300 K
  from the atomic guess still oscillates (residual 0.01-0.05 after 47 steps,
  energy swings ~0.01 Ha). Section 14 closes this: the 300 K SMEAR state is
  reachable from the consensus OT guess (5 steps with direct-P 0.05) and the
  worker now runs an OT FULL_ALL preparation rung before the exact SMEAR
  profile; SMEAR verification allows 6 restart steps (OT keeps 3). The
  master default profile stays OT.
- SMEAR energy convention (verified on stretched H2 at 3000 K, converged in
  8 steps): CP2K prints `Electronic entropic energy: -0.02616 Ha` and the
  final `ENERGY| Total FORCE_EVAL (QS) energy` equals the SCF `Total energy`
  (-0.84254371 Ha), i.e. it includes the -T*S term. A SMEAR block's
  `energy_ha` is therefore the finite-temperature free energy at
  `smear_temperature`, not the T=0 internal energy; the consensus bounds the
  temperature at <= 300 K (owner decision 2026-12-17: kT*ln2 is ~18 meV per
  half-filled orbital at 300 K versus ~60 meV at 1000 K) and the profile hash
  records it exactly.

## 12. Larger v8 systems (2026-12-17, CP2K 2024.3, eps_scf 1e-5, 4-6 OMP)

First larger-size runs on v8 geometries (geom_version 8, nonce 8, dim 3) with
the full worker ladder and a 1800 s template deadline (production is 2700 s);
container `cp2k-mace-cpu-312`. Geometry sanity on the same draws: MgO n=8
Mg-O 1.97-2.08 A, NaCl n=8 Na-Cl 2.43-2.69 A, CuO n=4 Cu-O 1.86/2.12 A,
Al2O3 n=10 Al-O 1.83-2.30 A (all connected).

| system | n | cell, A | mult | final rung | SCF steps | E, Ha | E/atom, eV | gap, eV | wall, s |
|---|---|---|---|---|---|---|---|---|---|
| MgO | 8 | 13.5 | 1 | ot_diis_full | 9 | -317.089246 | -1078.554737 | 0.059 | 1121.8 |
| NaCl | 8 | 16.0 | 1 | ot_diis_full | 20 | -251.414274 | -855.166357 | 0.416 | 785.5 |
| CuO | 4 | 12.0 | 3 | ot_diis_full | 31 | -127.990268 | -870.698148 | 0.261 | 1492.8 |
| Fe2O3 | 5 | 12.0 | 11 | ot_diis_full | 33 | -294.744408 | -1604.080775 | 0.273 | 1510.8 |

- **MgO n=8**: baseline OT DIIS was projected to miss the 1800 s deadline and
  cancelled at 984 s; `ot_diis_full` (FULL_ALL) converged in 9 steps / 137 s
  (residual below 1e-5), the local 3-step check passed. Energy in eV
  -8628.437898, gap 0.059 eV.
- **NaCl n=8**: baseline cancelled at 450 s; `ot_diis_full` converged in 20
  steps / 336 s, the local 3-step check passed. Energy in eV -6841.330857,
  gap 0.416 eV.
- **CuO n=4** (mult 3, two CuO units): with the full 2700 s production
  deadline the ladder converges. Baseline OT DIIS stalls at residual ~6-7e-5
  with a slow energy drift (a 1800 s run was stopped there at ~700 s), is
  cancelled by the projection at 1278.5 s, and `ot_diis_full` (FULL_ALL)
  converges in 31 steps / 214.3 s: E = -127.990268 Ha (-3482.792592 eV,
  -870.698148 eV/atom), gap 0.2613 eV, MagMom 2.0 uB; the local 3-step check
  passed. Total 1492.8 s. This is the same open-shell integer-OT floor as
  CuO n=2 (section 11), passed by the FULL_ALL rung when the deadline allows.
- **Fe2O3 n=5** (mult 11, 4 OMP threads, full 2700 s deadline): the patient
  ladder closes it. Baseline OT DIIS was cancelled at 1332.5 s by the
  projection (it was already at residual ~2.7e-5, the projected total
  1442 s was too close to the 1620 s phase cap); `ot_diis_full` then
  converged in 33 steps / 194.5 s, residual below 1e-5, the local 3-step
  check passed. E = -294.744408 Ha (-8020.403875 eV, -1604.080775 eV/atom),
  gap 0.2729 eV, MagMom 10.0 uB, total 1510.8 s. The patient rule (compare
  the projection with the full deadline) is what let FULL_ALL finish.
- **Al2O3 n=10** (mult 1, nonce 8, 6 OMP, production profile): an
  exploratory 2026-12-17 run did not close. Baseline OT DIIS reached step 79
  / 660 s at residual 2.55e-4, E = -104.202588 Ha (projection 1002 s total;
  the probe was stopped manually to try FULL_ALL). FULL_ALL from the atomic
  guess diverged at step 56 / 474 s (residual 3.50e-4 -> 6.27e-3, energy
  +4.9e-3 Ha above its best; the worker divergence guard killed it). The
  system remains open: it needs the full baseline on the 2700 s deadline or
  a SMEAR profile. Fe2O3 n=10 was not run yet (Fe3 n=3 remains parked by the
  owner's decision, TODO item 3).

## 13. Cross-build acceptance: CP2K 2024.3 -> 2026.2 (2026-12-17)

`scripts/cross_build_check.sh` computes the H2O n=3 v8 template (dim 3,
nonce 8) with the consensus profile on one build and runs the master 3-step
state acceptance from its WFN on another build:

- build A `cp2k-mace-cpu:py312` (CP2K 2024.3): worker path
  `run_dft_for_single_structure`, 15 SCF steps, E = -467.913187 eV
  (402 s on 6 OMP threads);
- build B `cp2k-mace-cpu:cp2k2026` (CP2K 2026.2): `verify_state_from_wfn`
  ok, 1 SCF step, E = -467.913187 eV, |dE| = 0.000000 eV (tolerance
  0.02 eV = the peer tolerance), 129.7 s.

This is the cross-build acceptance check: a WFN produced by one CP2K build is
accepted as stationary by the other with the same energy inside the peer
tolerance. Run it when the CP2K base image changes; the Dockerfile pins that
base image by digest.

## 14. SMEAR final solver on open-shell CuO: OT guess + 6-step restart check
(2026-12-17, CP2K 2024.3, CuO n=2 v8, eps_scf 1e-5)

Problem: at 300 K every diagonalisation mixer oscillated or crawled from the
atomic guess on the open-shell CuO dimer (`mult 2`), while the consensus
floor `eps_scf=1e-5` was already satisfied by integer OT. Probes on the v8
CuO n=2 geometry (OT geometry, E_OT = -63.972689 Ha):

| start | method | result |
|---|---|---|
| atomic | DIRECT_P_MIXING alpha 0.05, 300 K | residual ~0.25 after 28 steps, energy still drifting (stopped) |
| atomic | KERKER alpha 0.05 beta 0.5, 300 K | residual 0.018-0.020 after 26 steps, energy swings ~0.004 Ha |
| 3000 K direct-P 20-step prep (residual 0.134) | DIRECT_P alpha 0.05, 300 K | residual 0.157 after 12 steps, not converging |
| OT-converged WFN | BROYDEN alpha 0.1 beta 1.5, 300 K | converged in 2 steps, residual 5.57e-6, E = -63.972689004 Ha |
| OT-converged WFN | DIRECT_P alpha 0.05, 300 K | converged in 4 steps, residual 5.51e-6, E = -63.972689006 Ha |
| OT-converged WFN | DIRECT_P alpha 0.1 / BROYDEN 0.2, 0.3 / KERKER 0.2 | 4.3e-6 in 5 steps (direct 0.1); the others did not reach 1e-5 in 8 steps |
| OT-converged WFN (T = 50 K) | DIRECT_P alpha 0.05 | converged in 4 steps, E = -63.972689007 Ha (temperature is not the issue) |

Restart verification (master runs from the submitted WFN): a converged 300 K
SMEAR WFN read back starts at residual ~9e-5 (CP2K rebuilds the smeared
density/occupations from the MOs), then direct-P 0.05 decreases it
8.2e-5 -> 7.4e-5 -> 4.2e-6: **4 steps** to fall below 1e-5. The old 3-step
limit failed; Broyden/Kerker did not reliably fall below 1e-5 within 8
restart steps. Therefore the consensus verification limit is profile-aware:
`restart_verify_steps` returns 3 for OT and 6 for SMEAR
(`RESTART_VERIFY_SCF_SMEAR = 6`); master, peers and the worker local check
use the same helper.

Worker strategy: `LADDER_STEPS` for a SMEAR template profile is a LOCAL
OT FULL_ALL preparation rung (`profile_smear_prep`, never submitted; skipped
with `WORKER_SCF_LADDER=0`) followed by the exact template SMEAR profile
(`profile_smear`, patient, full deadline); the final WFN is checked with the
same SMEAR profile and the 6-step limit. End-to-end on CuO n=2 v8 with a
SMEAR template profile (`DIRECT_P_MIXING`, alpha 0.05, 300 K, `added_mos=16`,
nonce 8, bond 1.934 A; the profile changes the template geometry seed):
`profile_smear_prep` OT baseline converged in 92 steps / 515.3 s (old draft;
the code now uses FULL_ALL for this rung), `profile_smear` converged in 5
steps / 74.7 s, residual 2.85e-6, E = -63.96582902 Ha (-1740.598864 eV),
MagMom 1.0 uB; the local 6-step check passed; total 552.4 s / 590 s wall
(6 OMP threads, 2700 s deadline). The earlier 2-thread / 1500 s attempt
failed only because the preparation phase (0.70 * 1500 = 1050 s) cancelled
the partial OT guess at 367 s (residual 3.3e-3); from that partial density
the SMEAR rung started at residual 0.57. A converged OT guess is required.

## 15. SCF canary on the production v8 path (quick set, 900 s deadline)
(2026-12-17, CP2K 2024.3, cp2k-mace-cpu-312, 6 OMP)

`python3 -m dftnet.worker.scf_canary --quick --deadline 900` (5 fixed cases).
The canary was also fixed to draw `geom_version = 8`; it used the
`make_template` legacy default 7 (20-30 A scatter cells, ~3-4x slower per
step) and therefore was not measuring the production sampler.

| case | result | final rung | SCF steps | E, eV | gap, eV | wall, s |
|---|---|---|---|---|---|---|
| Cu n=3 dim3 | ok | baseline | 30 | -3921.300562 | 0.833 | 221.3 |
| Cu n=4 dim2 | ok | baseline | 35 | -5229.178092 | 0.628 | 361.5 |
| Fe n=3 dim3 | FAIL (900 s deadline) | ot_cg | - | - | - | 900 |
| Au n=3 dim2 | ok | ot_diis_full | 16 | -2708.302820 | 0.353 | 346.5 |
| MgO n=2 dim3 | ok | ot_cg_full | 15 | -2154.203017 | -0.048 | 754.7 |

- **Fe n=3**: baseline cancelled at 248 s (projected 604 s > 540 s phase);
  `ot_diis_full` cancelled at 414 s (projected 1053 s > 900 s, residual
  1.94e-3); `smear_prepare` produced a density; `smear_finalize` cancelled
  (projected 944 s > 900 s at residual 5.06e-4); `ot_cg` ran to the deadline.
  The projection says FULL_ALL would need ~1053 s, but the residual was still
  ~1.3e-3 at step 30 of ot_cg; Fe3 remains open and was not rerun at 2700 s
  (owner decision, TODO item 4).
- **MgO n=2**: baseline missed the 60% phase cap by 5 s (projected 545 s >
  540 s at step 20, residual 4.13e-3) and was cancelled; `ot_diis_full`
  projected 914 s > 900 s; `smear_prepare` prepared a density;
  `smear_finalize` projected 953 s > 900 s; `ot_cg` projected 899 s > 886 s;
  `ot_cg_full` converged in 15 steps (residual below 1e-5), local 3-step
  check passed. This is a 900 s deadline artifact, not a v8 failure: the
  production 2700 s deadline has phase caps 1620/2295 s and patient rungs
  use the full deadline (Fe2O3 n=5 and CuO n=4 converged this way).
- Initially no rung change; later 2026-12-17 the baseline phase was
  lowered 0.60 -> 0.45 (section 16) for the large-system closures. The quick
  canary results above stay valid: Cu4 baseline (361 s) fits the new 405 s
  phase, and the other cancellations happen earlier. 900 s quick is a stress
  view (two cases are close to the phase caps). Canary quick: 4/5 ok; Fe3
  later closed on the production 2700 s deadline (section 16).

## 16. Closing Fe3 n=3, Al2O3 n=10 and Fe2O3 n=10; WAVELET boundary guard
(2026-12-17, CP2K 2024.3, cp2k-mace-cpu-312, 6 OMP, geom v8, nonce 8, dim 3)

All three systems now converge under the consensus profile and pass the
3-step master-style verification with the default profile (1 SCF step), with
no `Density non-zero on the edges of the unit cell` warning:

| system | n | mult | final path | SCF steps | E, Ha | E/atom, eV | gap, eV | MagMom, uB | wall |
|---|---|---|---|---|---|---|---|---|---|
| Fe3 | 3 | 13 | FULL_ALL | 152 + 49 restart | -370.255681 | -3358.390083 | 0.311 | 12 | ~1500 s |
| Al2O3 | 10 | 1 | baseline prefix + FULL_ALL | 79 + 27 | -104.207820 | -283.563922 | 0.173 | 0 | ~893 s |
| Fe2O3 | 10 | 21 | FULL_ALL | 110 + 41 restart | -589.923101 | -1605.262522 | 0.429 | 20 | ~1650 s |

- **Fe3** (E = -10075.170250 eV): the earlier 900 s canary failed only by
  deadline; on the production budget FULL_ALL from the atomic guess reaches
  residual 6.1e-5 at step 152 (~1080 s) and converges after 49 more steps
  from the saved WFN (restart of DIIS history; energy lowers by ~0.9 mHa to
  -370.25568084 Ha). The WFN passes the default-profile 3-step check in
  1 step (last residual 8.8e-6).
- **Al2O3 n=10**: the baseline prefix reached step 79 / 660 s at residual
  2.55e-4, E = -104.202588 Ha (projection 1002 s); FULL_ALL from that WFN
  converged in 27 steps / 233 s to -104.20782032 Ha (verified in 1 step,
  last residual 7.3e-6, gap 0.1728 eV, MagMom 0). The earlier FULL_ALL from
  the atomic guess diverged at step 56 (divergence guard) - the baseline
  WFN is the useful starting density.
- **Fe2O3 n=10** (E = -16052.625221 eV): FULL_ALL from the atomic guess
  reached residual 4.8e-5 at step 110 (~1200 s); after a WFN restart it
  converged in 41 more steps to -589.92310133 Ha (verified in 1 step, last
  residual 9.45e-6, gap 0.4287 eV, MagMom 20.0 uB, WFN 100 columns =
  60 alpha + 40 beta). The production worker needs FULL_ALL to start early
  enough: the baseline phase was lowered from 0.60 to 0.45 of the deadline
  so FULL_ALL gets ~1485 s of the 2700 s budget; the baseline cannot close
  this system and the old 60% share would leave too little.
- **Cell/vacuum boundary**: `resolve_cell_size` keeps `box_padding >= 4 A`
  and `min_cell_size >= 12 A` (padding grows with 0.2 * diameter). For the
  dim2/3 nonce 1/8 draws of these systems the cell is 12.0-14.5 A with
  4.00-4.21 A padding; dim2 draws are exactly planar (`zspan = 0`) and keep
  the same ~4 A padding. A deliberately tiny H2O cell (4 A) reproduces
  CP2K's warning `Density non-zero on the edges of the unit cell: wrong
  results in WAVELET solver` even though CP2K exits 0. The new
  `cp2k_log.wavelet_boundary_warning` detects it; `cp2k_run` and
  `cp2k_verify` reject such a state (worker and master/peers), and the test
  suite covers it. None of the production/canary/SMEAR logs has the warning
  (scanned all `.out` files).
- The closures above are one seed each (nonce 8, dim3). Systematic 2D/3D
  seed sweeps for these systems and a vacuum-convergence check at cell + 2 A
  remain the next physics validation steps.



## 17. Re-check of the Cu4 compact 3D SCF blocker at eps_scf = 1e-5
(2026-12-19, CP2K 2024.3, cp2k-mace-cpu-312, 6 OMP)

The old non-convergence note for compact Cu4 3D was at the `eps_scf = 1e-6`
floor before the ladder. On the v31 production profile (`eps_scf = 1e-5`,
OT DIIS + FULL_SINGLE_INVERSE, geom v8, nonce 12, dim 3, diameter 3.64 A,
12 A cell) the baseline converged in **59 steps / 374 s** (6 OMP, ~6 s/step),
last residual **8.58e-6**, E = **-192.16930705 Ha**, S**2 = 0, integrated spin
0. The `_StallWatch` guard (the same one as in
`template_compute.compute_with_runner`) did not fire on this trajectory:
`conv` improved by more than 2% per step until the end. The 0.45 * 2700 =
1215 s baseline phase of the production deadline covers 374 s with a wide
margin; the ladder never reaches the fallback rungs.

Conclusion: no consensus/profile change is needed for this class; the old TODO
SCF-robustness item is closed for compact Cu4 3D. Still to do: run the full
12-case canary at the 2700 s production deadline and check Cu5/multiplicity
variants if any seed still fails.


## 18. 2D/3D seed sweep Fe3/Al2O3 n=10/Fe2O3 n=10 and vacuum check (2026-12-19)

**Structural sweep (no CP2K), 24 nonces x 2 dims per system.**
All 144 draws passed: correct composition, one connected component (with v8
chemistry), 2D strictly planar (`max|z| = 0`), effective vacuum
`(cell - diameter)/2 >= 4.00 A`. Cells and spread:

| system | dim | ok | cell med (min..max), A | pad min..max, A | zspan min..max, A | nearest neighbour, A |
|---|---|---|---|---|---|---|
| Fe3 | 2 | 24/24 | 12.0 (12.0..13.5) | 4.01..4.51 | 0 | 2.31..3.12 |
| Fe3 | 3 | 24/24 | 12.0 (12.0..13.0) | 4.04..4.55 | 0.64..3.98 | 2.26..2.87 |
| Al2O3 n=10 | 2 | 24/24 | 14.5 (14.0..15.5) | 4.00..4.24 | 0 | 1.63..1.64 |
| Al2O3 n=10 | 3 | 24/24 | 13.5 (13.0..14.5) | 4.00..4.25 | 2.32..4.88 | 1.60..1.94 |
| Fe2O3 n=10 | 2 | 24/24 | 14.5 (14.5..15.5) | 4.01..4.25 | 0 | 1.72..1.75 |
| Fe2O3 n=10 | 3 | 24/24 | 13.5 (13.0..14.5) | 4.01..4.24 | 2.48..5.39 | 1.70..1.85 |

Note: Fe3 dim=2 has `can_draw=True`; Al2O3/Fe2O3 n=10 dim=2 gave a connected 2D
shape for all 24 seeds (unlike Al2O3 n=5, which is refused in 2D). Al2O3 n=10
dim=2 generation is the most expensive (~2.3 s/seed), the rest are fractions of
a second.

**Vacuum check (dim3, nonce 8, production profile, final WFNs of the closed
dim3 runs, 6 OMP).** Cell formula vs cell +2 A (same geometry, restarted from
the final WFN):

| system | cell, A | E(cell), Ha | E(cell+2), Ha | dE, meV | cell+2 convergence |
|---|---|---|---|---|---|
| Al2O3 n=10 | 13.0 -> 15.0 | -104.207820205 | -104.207595973 | +6.1 | 5 steps, converged |
| Fe3 | 13.0 -> 15.0 | -370.255680034 | -370.2548584 | +22.4 | residual ~1.2e-5, energy stable ~0.03 meV |
| Fe2O3 n=10 | 13.5 -> 15.5 | -589.923099992 | -589.9243006 | -32.7 | residual ~1.1e-5, energy stable ~0.03 meV |

Al2O3 at +2 A is within ~6 meV. For Fe3 and Fe2O3 the 22-33 meV difference is
much larger; it may combine a vacuum/grid correction with landing on a
different SCF stationary solution (starting from a WFN in another cell).
Still to do: restart from the cell+2 WFN back in the original cell (check
whether E returns), a cell+4 A check and, for completeness, the 2D vacuum check
at nonce 8; only then decide whether `box_padding=4 A` is enough for these
systems.


**Fe3/Fe2O3 follow-up (2026-12-19).**
- Back-restart of `WFN(cell+2)` into the default cell: Fe3 converged to
  `E = -370.25568216 Ha` (original `-370.25568003`, difference 0.06 meV),
  Fe2O3 to `E = -589.92310590 Ha` (original `-589.92309999`, 0.16 meV). The
  table difference above is therefore a cell/grid dependence of the energy,
  not a different SCF stationary solution.
- `cell + 4 A` (energy of the same converged WFN in the larger cell, 1 SCF
  step; the +2 runs show re-optimisation changes it by <0.2 meV): Fe3
  `-370.25492468 Ha` (+20.6 meV vs the formula cell), Fe2O3 `-589.92433652 Ha`
  (-33.6 meV), Al2O3 `-104.20769083 Ha` (+3.5 meV). The sign and order match
  the +2 A results (Fe3 +22.4, Fe2O3 -32.7, Al2O3 +6.1 meV).
- Conclusion: at `box_padding = 4 A` the total energy of Fe3/Fe2O3 is offset
  by ~20-34 meV from the larger cell (Al2O3 ~3.5-6 meV), which is already at
  the 0.02 eV comparison tolerance; padding 4 A cannot be considered vacuum-
  converged for the Fe systems. The 2D CP2K vacuum check for these systems has
  not been run yet.


## 19. Cell/vacuum effect on forces and HOMO-LUMO gap (2026-12-19)

v31 deterministic gap pass (`DIAGONALIZATION`, `ADDED_MOS=8`, from the final
default WFN) and forces after one SCF step from the same state at the formula
cell (pad 4 A), `cell+2 A` (pad 5 A) and `cell+4 A` (pad 6 A), dim3 nonce 8:

| system | gap(cell), eV | gap(+2), eV | d gap, meV | max abs(dF), eV/A: cell->+2 / +2->+4 |
|---|---|---|---|---|
| Fe3 | 0.3111 | 0.3108 | -0.31 | 0.727 / 0.232 |
| Al2O3 n=10 | 0.0668 | 0.0670 | +0.16 | 0.208 / 0.111 |
| Fe2O3 n=10 | 0.2029 | 0.2039 | +1.03 | 0.334 / 0.169 |

- The gap is robust to vacuum: the +2 A change is <= 1 meV.
- Forces depend noticeably on the cell: pad4 -> pad5 already changes components
  by up to 0.2-0.7 eV/A; pad5 -> pad6 by another 0.11-0.23 eV/A (+2/+4 forces
  for Fe came from a WFN not fully converged to 1e-5, but Al2O3 +2 was
  converged). This cannot be ignored for training MACE on forces.
- **Note:** the v31 deterministic gap for Al2O3 n=10 and Fe2O3 n=10
  (0.0668 and 0.2029 eV) differs strongly from the old section 16 values
  (0.173 and 0.429 eV), which were obtained with the old OT MO_CUBES /
  parse_homo_lumo before v31. Literature comparison and dataset labels must use
  the v31 values.
- Limitation: the +2/+4 forces for Fe3/Fe2O3 were taken after one SCF step
  from a WFN not fully converged to 1e-5; before any consensus change the same
  measurement must be repeated from fully converged WFNs in each cell.

**Updated (2026-12-20):** fully converged WFNs and the vacuum/grid separation are in section 20: the main contribution is the CUTOFF 400 Ry grid; at CUTOFF >= 600 the cell dependence drops to 1-6 meV / 0.03-0.07 eV/A rms.


## 20. Vacuum vs grid: fully converged WFNs, CUTOFF 400/600/800, 2D (2026-12-20)

Follow-up to section 19. Every 3D run was repeated from fully converged WFNs:
SCF with `EPS_SCF 1e-5` (FULL_ALL rung first, then the production profile OT DIIS
+ FULL_SINGLE_INVERSE; the polish converges in 1 step, residual < 1e-5), forces
from the final production-profile run, gap from the v31 deterministic pass. The
geometries are the same 3D nonce 8 (section 16); `box_padding` 4/5/6 A gives
cell, cell+2, cell+4 by the profile formula. 6 OMP; some runs shared the 6 cores,
so step times are approximate. dE and dgap in meV, dF in eV/A (max component / rms).

**A. Cell pad 4/5/6 at CUTOFF 400, fully converged WFNs** (dE to pad4):

| system | pad4 E (Ha), gap eV | pad5 E, gap | pad6 E, gap | dE(p5), dE(p6) | p4->p5 max/rms | p5->p6 max/rms |
|---|---|---|---|---|---|---|
| Fe3 | -370.2556808405, 0.311104 | -370.2549137653, 0.313284 | -370.2549375230, 0.311442 | +20.87, +20.23 | 0.720 / 0.368 | 0.244 / 0.115 |
| Al2O3 n=10 | -104.2078203236, 0.066818 | -104.2075960118, 0.066955 | -104.2076919285, 0.067071 | +6.10, +3.49 | 0.208 / 0.092 | 0.112 / 0.044 |
| Fe2O3 n=10 | -589.9231013322, 0.202888 | -589.9243224695, 0.200904 | -589.9243596438, 0.202124 | -33.23, -34.24 | 0.339 / 0.149 | 0.169 / 0.055 |

The fully converged forces confirm the section 19 picture (the pad5/pad6 numbers
there were preliminary): at CUTOFF 400, growing the cell by 2 A changes the
energy by 6-33 meV and forces by 0.21-0.72 eV/A (max) / 0.09-0.37 (rms).

**B. CUTOFF 400/600/800 at pad4** (dE to 400):

| system | 600 E (Ha), dE, gap | 800 E (Ha), dE, gap | 400->600 max/rms | 600->800 max/rms, dE |
|---|---|---|---|---|
| Fe3 | -370.2546861021, +27.07, 0.310293 | -370.2546701915, +27.50, 0.310430 | 0.473 / 0.308 | 0.050 / 0.031, -0.43 |
| Al2O3 n=10 | -104.2076076686, +5.79, 0.066487 | -104.2074779744, +9.32, 0.066910 | 0.270 / 0.098 | 0.105 / 0.036, -3.53 |
| Fe2O3 n=10 | -589.9228580984, +6.62, 0.201737 | -589.9226182119, +13.15, 0.201396 | 0.168 / 0.078 | 0.076 / 0.047, -6.53 |

At a fixed cell the 400 Ry grid alone changes the energy by 6-27 meV and forces
by 0.17-0.47 eV/A (max) / 0.08-0.31 (rms) - as large as the "vacuum" shift in A.
REL_CUTOFF 50 -> 100 at CUTOFF 400 changes nothing: dE < 0.01 meV, maxdF <=
0.001 eV/A, dgap <= 0.71 meV (all three systems).

**C. Cell pad 4/5/6 at CUTOFF 600** (dE from pad4):

| system | pad4 E, gap | pad5 E, gap, dE, max/rms | pad6 E, gap, dE, max/rms | p5->p6 max/rms, dE |
|---|---|---|---|---|
| Fe3 | -370.2546861021, 0.310293 | -370.2547452556, 0.310715, -1.61, 0.091 / 0.054 | -370.2546443703, 0.310551, +1.14, 0.069 / 0.036 | 0.093 / 0.052, +2.75 |
| Al2O3 n=10 | -104.2076076686, 0.066487 | -104.2075123046, 0.066672, -2.59, 0.109 / 0.045 | -104.2073965888, 0.066664, -5.74, 0.149 / 0.058 | 0.166 / 0.070, -3.15 |
| Fe2O3 n=10 | -589.9228580984, 0.201737 | -589.9226167443, 0.201233, +6.57, 0.122 / 0.070 | -589.9226668061, 0.201256, +5.21, 0.120 / 0.068 | 0.033 / 0.012, -1.36 |

Cross-check: cut600 pad5/pad6 vs cut800 pad4 - Fe3 0.029-0.039 rms (max
0.044-0.049), Al2O3 0.035-0.041 (0.083-0.100), Fe2O3 0.039-0.041 (0.061-0.066).
The remaining scatter at 600 is the 600 Ry grid floor.

**Conclusions.**
1. The main error of the v31 profile is the CUTOFF 400 grid, not the vacuum: at
   a fixed cell 400 -> 600 -> 800 gives 6-27 meV and up to 0.47 eV/A. Changing
   the grid spacing with the cell size is exactly what produced the "vacuum"
   shifts of sections 19-20; the conclusion "padding 4 A is not vacuum-converged
   for Fe3/Fe2O3" belongs to 400 Ry and is withdrawn.
2. At CUTOFF >= 600 the cell dependence drops to 1-6 meV and 0.03-0.07 eV/A rms
   (max 0.07-0.17). Fe2O3 pad5 vs pad6 is 1.4 meV / 0.012 rms - vacuum converged
   at pad 5; pad4 vs pad6 is 5.2 meV / 0.069 rms. cut600 pad5 and cut800 pad4
   agree within 0.03-0.04 rms.
3. The global gap is robust: <= 2.5 meV across all settings (Al2O3 0.0665-0.0671,
   Fe3 0.3103-0.3133, Fe2O3 0.2009-0.2029 eV); at CUTOFF >= 600 the spread is
   <= 0.5 meV. The Fe2O3 spin-resolved gap_alpha/beta move up to ~3 meV
   (0.474-0.476 / 0.428-0.431).
4. Cost (CP2K peak memory; grid points scale ~ cell^3 * cutoff^1.5): CUTOFF 600 =
   1.84x, 800 = 2.83x; pad5 = 1.54x volume (13 -> 15 A), pad6 = 2.24x. Peak
   memory: Fe2O3 n=10 - 3.7 GB (600, pad4), 5.8 GB (600, pad5), 8.2 GB (600,
   pad6), 5.7 GB (800, pad4); Al2O3 n=10 - 3.3 / 4.9 / 7.1 / 4.8 GB; Fe3 -
   3.3 / 4.9 / 7.1 / 5.1 GB. Fe3 pad4 step time (6 OMP, approximate, some runs
   shared cores): ~10-13 s (400), ~11.5 s (600), ~19 s (800).
5. 2D: the 2D geometries are v8 template draws (nonce 8, geom_version 8,
   dim=2; pad4 cells: Fe3 12.0, Al2O3 n=10 14.0, Fe2O3 n=10 14.5 A; all atoms
   in the z=0 plane). The 2D CP2K check was not finished: SCF from the atomic
   guess did not converge in the available time. Fe3 2D (near-equilateral
   triangle 2.64/2.65/2.69 A, mult 13): FULL_ALL 200 steps - residual 5.1e-5,
   E = -370.297455 Ha (energy still drifting ~0.3 meV/step); production
   profile 15 steps - 1.5e-4; a long run was stopped at ~step 78 (8e-5);
   smear_prepare (3000 K, DIRECT_P_MIXING 0.05, 20 steps) + OT 40 steps -
   1.1e-4. Al2O3 2D (cell 14, CUTOFF 600): FULL_ALL from atomic reached
   E = -104.1791 Ha and residual 2e-4 (OT switched to SD at step 34), then the
   residual grew to 2.4e-3 at step 41; the run was stopped by the SCF guard at
   1043 s. Fe2O3 2D (cell 14.5, CUTOFF 600): residual 2.4e-3 after 13 steps,
   E = -589.57 Ha (still descending). Conclusion: 2D clusters from the atomic
   guess converge poorly with the consensus OT (small gap of Al2O3 0.067 eV,
   near-symmetry of Fe3); the full production ladder (baseline 45% deadline ->
   FULL_ALL -> smear -> CG) must be run on 2D templates. This is a separate
   SCF robustness item; no 2D vacuum verdict yet.

**Decided (2026-12-20): v32 - CUTOFF 600, rel_cutoff 50, box_padding 5.0 and a
fresh genesis (`GENESIS_NONCE = 2083236895`, `GENESIS_TIME = 2026-12-20T00:00:00Z`,
`BLOCK_VERSION = 32`, `PROTOCOL_VERSION = "v32"`); the `profile_valid` floor
is now cutoff 600..800, box_padding 5..12. The block format and the v31 gap
pass are unchanged; archive the v31 chain when the nodes update. The options
below are the alternatives that were weighed:**
- **Balanced v32: CUTOFF 600, rel_cutoff 50, box_padding 5.0** (grid 2.83x vs
  v31; residual force scatter 0.03-0.07 rms, vacuum converged at pad 5). Fresh
  genesis, archive the old chain.
- **Max quality: CUTOFF 800 + box_padding 5.0** (4.35x).
- **Minimal: CUTOFF 600 + box_padding 4.0** (1.84x) - acceptable, but for
  Fe2O3 pad4 adds 5-7 meV / 0.07 rms vs pad5/6.
- Keeping CUTOFF 400 for MACE force labels is not acceptable: 0.07-0.37 eV/A rms
  of numerical noise.

**v32 (2026-12-20): implementation and the 2D ladder.**
- v32 profile: CUTOFF 600, rel_cutoff 50, box_padding 5.0; new genesis
  (`GENESIS_NONCE = 2083236895`, `GENESIS_TIME = 2026-12-20T00:00:00Z`,
  `BLOCK_VERSION = 32`, `PROTOCOL_VERSION = "v32"`); `profile_valid` floor -
  cutoff 600..800, box_padding 5..12. The block format and the v31 gap pass
  are unchanged; stale local profiles (400/4) are replaced by the release
  profile on update.
- `geometry_v8`: a homonuclear trimer (n=3, one element) whose sides differ by
  less than 3 % is redrawn (the v7 rule). Census over 120 nonces for Cu/Fe/Au
  2D/3D: before the rule 1-3 % near-equilateral (spread < 0.1 A) and ~20-27 %
  near-isosceles; after 0/720. `test_geometry_v8` is now 48 checks.
- 2D ladder (v32 profile, nonce-8 geom_v8 templates): Fe3 2D - the new scalene
  trimer 2.613/2.730/3.813 A, pad5 cell 14.5 A, mult 13. Solo 6 OMP run:
  baseline cancelled by the projection after 5 steps; `ot_diis_full` (FULL_ALL)
  ran 89 steps in 1622 s of the 2700 s deadline, residual plateaued at
  ~1.79e-4 and the energy (`-370.25888 Ha`) was still drifting (~1.8e-5 Ha/step);
  the run was stopped at 1622 s, no 1e-5 convergence. Al2O3 2D (cell 16.5 A,
  mult 1, 3 OMP alongside Fe3): baseline cancelled after 16 steps; FULL_ALL at
  step 27 (1664 s) had residual 6.45e-4 and was stopped. Conclusion: 2D
  clusters at 600 Ry/pad5 are harder than 3D - 42-45 s/step at 3 OMP (17 s for
  Fe3 at 6 OMP), the baseline rung is cancelled by the projection and FULL_ALL
  shows a long slow tail. v32 2D data are not confirmed yet; until the ladder
  is tuned (cap the patient rung to a share of the deadline so smear/CG get a
  turn; give 2D a larger budget or a better start) do not treat 2D labels as
  ready.

**Ladder and deadline tuning for v32 (2026-12-20).**
- The worker template deadline rose 2700 -> 5400 s (`src/worker.json`,
  `template_compute.DEADLINE_SEC`): the v32 profile (600 Ry, pad 5) is ~2.8x
  heavier in grid points than v31; the old Fe3 3D (~1500 s) and Fe2O3 n=10
  (~1650 s) closures at 400 Ry scale to ~4200-4700 s.
- Patient rungs got a `patient_until` cap: `ot_diis_full` up to 0.65 of the
  deadline (3510 s), `smear_finalize` up to 0.95; `smear_prepare` at 0.78 and
  `smear_finalize` runs OT DIIS with the FULL_ALL preconditioner (a local
  solver path; the final `consensus_polish` without overrides verifies the WFN
  with the consensus profile). Reason: the live 2D Fe3 (nonce 8 v32, mult 13,
  cell 14.5 A, 6 OMP) crawled with FULL_ALL at residual ~1.8e-4 (89 steps,
  energy still drifting -1.8e-5 Ha/step), while `smear_prepare` (3000 K,
  DIRECT_P 0.05, 20 steps) + OT DIIS FULL_ALL reached 1.2e-4 after 30 steps
  and 1.6e-5 by step 45 (energy -370.2680 Ha); the smeared-density path
  speeds the convergence markedly. `test_scf_ladder` is now 92 checks.

**2D Fe3 on v32 (2026-12-20): convergence and vacuum.**
- Nonce-8 template (geom v8, dim=2, scalene trimer 2.613/2.730/3.813 A, pad5
  cell 14.5 A, mult 13, 6 OMP). Direct OT DIIS FULL_ALL from the atomic guess
  crawled at residual ~1.8e-4 (89 steps, energy -370.2589 Ha, global gap
  0.161 eV) - a different SCF solution. `smear_prepare` (3000 K, DIRECT_P_MIXING
  0.05, 20 steps) + OT DIIS FULL_ALL (117 steps in 1968 s: 30 + 87) reached
  **E = -370.26809205 Ha, gap = 0.424174 eV**, residual 9.13e-6 (step 87); the
  consensus polish (FULL_SINGLE_INVERSE, eps 1e-5) converged in 4 steps
  (9.78e-6), and the local 3-step check passes on that WFN in 1 step (8.72e-6).
  The energy is 0.25 eV below the "direct" solution - the smeared density
  reaches the ground state; this is why the v32 ladder runs `smear_finalize`
  with OT DIIS + FULL_ALL and caps the patient rungs.
- 2D Fe3 vacuum: pad5 (14.5 A) vs pad6 (16.5 A): E -370.26809205 ->
  -370.26820807 Ha (dE = -3.16 meV), gap 0.424174 -> 0.424177 (dgap = 0.003
  meV), max|dF| = 0.074, rms = 0.031 eV/A; z-components ~0.0006 eV/A (planar).
- Still open: 2D Al2O3 n=10 and Fe2O3 n=10 on v32 (full ladder), the full
  12-case canary at the 5400 s deadline.

## 21. Audit 2026-12-20 (HEAD d595323): time-to-finality and reorg cost on the live v32 chain

Estimate per the auditor report section 5.9 (Info A-4, not a defect). Live chain
`results/Cu`: height 4, v32 genesis `13c66b58...`, `dft_status` verified 1-4.
- Verified work `sum n_atoms^3` above genesis: 4^3+2^3+4^3 = **136 atom^3**;
  above block 2: 72; above block 3: 64; from the head: 0.
- A local block is final for the wallet at once (`source=local`); a peer block
  becomes final after the lazy CP2K check (3 restart steps with the header
  profile) and a contiguous verified prefix from genesis (`chain/finality.py`).
  On the loaded container one Cu2 check step is ~97 s, the gap pass ~43 s; for
  n>=5 at 600 Ry it is minutes per block.
- Reorg cost: from block 2/3 - one honest CP2K block n=5 (125 > 72/64); from
  genesis - one n=6 (216 > 136) or two n=5. At the start of the chain (small n)
  a 1-3 block reorg costs one or two honest CP2K runs; it grows quickly with n^3.
- Boundary: `dft_finality=block` protects the wallet only for coins in locally
  verified blocks and is not a reorg protection.

## 22. Paper metrics (2026-12-21)

Measurements for a paper are written as NDJSON next to the chain, not parsed
out of log sentences: `dftnet/core/metrics.py` appends one line per event to
`<output_dir>/metrics.jsonl` (`results/<system>/metrics.jsonl` on a master).
The writer never fails a request and reads no config or environment; the
caller passes the directory.

Events:
- `verify.result` - worker result acceptance (`verification.py`): scope, ok,
  code, n_atoms, solver, elapsed_sec (whole check), cp2k_sec (the restart
  itself), scf_steps, scf_converged, state_bytes, nao, reason;
- `verify.peer` - block recomputation from a peer (`peer_blocks.py`): scope
  (peer/branch), seq, peer, ok, elapsed_sec, cp2k_sec, scf_steps, solver;
- `block` - every written block (`blocks.py`): seq, n_atoms, work = n^3,
  interval_sec from the neighbouring `created_at`, geom_version, template_hash;
- `submit` - every `/submit-template-result` outcome (`template_service.py`):
  status, code, n_atoms, elapsed_sec.

The worker already writes `results/scf_stats.jsonl` (`scf.attempt` /
`scf.result` rows; `solver` was added to both). `scripts/paper_metrics.py`
(stdlib only) aggregates all of it and the chain zips into a Markdown report:

```
python3 scripts/paper_metrics.py --results results --md paper/metrics_report.md
```

The report has the chain table (blocks, sizes, interval, blob size, work),
worker full-run times, verification restarts per solver, the per-size overhead
ratio (median restart / median full run) and submission outcomes. The restart
numbers start accumulating when a master with this code runs: a node that is
not restarted yet writes no `metrics.jsonl`. `test/test_metrics.py` covers the
sink, a `verify.result` refusal and the report aggregation.
## 23. Full v32 SCF canary at 5400 s and failure diagnostics (2026-12-21/22)

Environment: CP2K 2024.3, cp2k-mace-cpu-312 (6 CPU, OMP 6), consensus v32
profile CUTOFF 600 / rel_cutoff 50 / eps_scf 1e-5 / D3(BJ), the worker SCF
ladder (deadline 5400 s), production v8 geometry sampler with the canary's
fixed nonces; run sequentially. A host suspend during the NaCl case inflated
its wall log time (44621 s), not its SCF work.

| # | case | result | final rung / attempts | elapsed, s |
|---:|---|---|---|---:|
| 1 | Cu n=3 dim=3 mult=2 | PASS | baseline 36 steps | 561 |
| 2 | Cu n=4 dim=2 mult=1 | PASS | baseline 49 steps, 3-step check failed; eps=1e-6 retry 8 steps | 1609 |
| 3 | Fe n=3 dim=3 mult=13 | FAIL | 7 rungs; consensus_polish tail ~4.5e-5, projection 5431 s > 5400 | 4325 |
| 4 | Au n=3 dim=2 mult=2 | PASS | baseline 71 steps | 1624 |
| 5 | MgO n=2 dim=3 mult=1 | PASS | baseline 41 steps | 478 |
| 6 | Al2O3 n=5 dim=3 mult=1 | FAIL | baseline (eps=1e-6 retry 3699 s), FULL_ALL divergence, smear finalize divergence, ot_cg; deadline | 5328 |
| 7 | Fe2O3 n=5 dim=3 mult=11 | FAIL | baseline 200 steps (conv 1.2e-5), max_scf=400 retry cancelled by projection at 5123 s; FULL_ALL cancelled; deadline | 5401 |
| 8 | CuO n=2 dim=3 mult=2 | PASS | baseline 48 steps, 3-step check failed; eps=1e-6 retry 10 steps | 1009 |
| 9 | NaCl n=2 dim=2 mult=1 | PASS | baseline 41 steps | (host suspend) |
| 10 | H2O n=3 dim=3 mult=1 | PASS | baseline 19 steps | 358 |
| 11 | CO2 n=3 dim=3 mult=1 | PASS | baseline 39 steps | 1015 |
| 12 | CH4 n=5 dim=3 mult=1 | PASS | baseline 16 steps | 365 |

Result: 9/12. The two extra probes: Cu n=5 dim=3 (nonce 13, mult=2, cell
15 A) PASSED in 2051 s (baseline 85 steps to 9.6e-6, eps=1e-6 retry 11 steps,
E = -6537.912331 eV); Fe3 mult=1 (same template, geometry and profile) FAILED
at 5400 s and Fe2O3 n=5 mult=1 FAILED at 5400 s with the same baseline ->
retry -> FULL_ALL/CG/smear pattern. Lowering the multiplicity to 1 does not
make these seeds converge: the failure is not caused by the high-spin
multiplicity.

Observed failure mechanics (verified in the logs):
- baseline can need >200 SCF steps; `max_scf=200` cuts it near convergence
  (Fe2O3: conv 1.23e-5 at step 200, elapsed 4976 s);
- the max_scf=400 retry restarts CP2K from the WFN with residual ~1e-4 and
  the projection after 5 steps cancels it (Fe2O3: 6841 s > 5400 at 5123 s);
- in the eps=1e-6 retry the stall guard still compares against the template
  profile eps=1e-5 (`conv > 10*eps` = 1e-4), so the ~2e-6 plateau is not
  treated as a stall (Al2O3: 3699 s in baseline retry);
- the projection after 5 steps of a restart can cancel a rung that needs a
  few more steps (Al2O3/Fe3 smear_finalize);
- the divergence detector stops rungs that genuinely diverge (Fe3 FULL_ALL
  step 68, Al2O3 FULL_ALL/smear_finalize step 17, Fe2O3 mult=1 smear_prepare).
Diagnosing artifacts: `C:/papa/AI/scf_canary_v32_5400_full/`,
`C:/papa/AI/scf_diag_v32_5400/`.

## 24. CP2K 2026.2: smearing WFN, empty restart and live Fe (2026-12-23)

Both live servers (94.249.197.247, 5.175.217.57) run CP2K 2026.2 while the
test container `cp2k-mace-cpu-312` stayed on 2024.3. Live Fe workers
(Fe2 `tb506e7012e0a` n=2 mult=9; Fe4 `tf51e778548ac` n=4 dim=2 mult=17;
Fe4 `tf0390c1d452a` n=4) showed that the v32 smearing ladder does not work on
2026.2, although it was used by the canary in section 23 on 2024.3.

1. **ADDED_MOS too small for Fe4 smearing.** `_scf_solver_block` used
   `max(16, 4*n_atoms)` = 16. Fe4 has 104 basis functions (40 alpha + 24 beta
   occupied); CP2K printed `the last MO => Add more MOs for proper smearing`
   every step and the density oscillated: step 10 conv 0.0948, step 11
   0.0076, step 12 0.0026, step 13 0.0208, step 14 0.0633; the energy swung
   by +0.02 Ha and the 20-step WFN gave an OT starting residual ~1.4e-2.
   Fix: auto ADDED_MOS = -1 (all basis functions; checked on H2O and the Fe4
   input in 2024.3 and 2026.2).

2. **CP2K 2026.2 aborts an OT/diag restart WFN with extra MOs from
   smearing.** `Wrong ncol value` (qs_mo_methods.F:105, `make_basis_sm` from
   `calculate_first_density_matrix`). 2024.3 warns (qs_mo_io.F:793/806),
   truncates the extra columns and recalculates the occupations; 2026.2
   (qs_mo_io.F:818) prints only `number of MOs on restart unit is greater
   than allocated` and aborts. Reproduced on the Fe4 WFN (82 452 bytes):
   2024.3 runs, 2026.2 aborts in ~6 s; a copy under another file name aborts
   too (not a project/restart-name collision). So on 2026.2 after
   smear_prepare (20 min) `smear_finalize`, `ot_cg`, `ot_cg_full`,
   `consensus_polish` all abort rc=1 in ~12 s (Fe4 `tf51e`: failed at
   4849 s). Fix (`58319b4`): smearing rungs are skipped on CP2K >= 2026.2
   (`_smear_prep_supported`, cached `cp2k_version`); 2024.3 keeps the old
   ladder; the log says `SCF ladder: smearing rungs skipped on this CP2K`.

3. **Empty WFN and failure cache.** A killed CP2K can leave a 0-byte main
   `-RESTART.wfn` with the last good state in `.bak-1` (5.175 Fe4 `tf0390`:
   0 / 55 060 bytes); every following rung then failed rc=2 in 5 s
   (qs_mo_io.F line 727). `wfn_usable()` now accepts only non-empty files;
   resume and cancel/error fall back to `.bak-1`; a restart-read error is not
   written to `<project>.failed.json` (it used to poison the geometry for
   good); an unreadable main WFN is moved to `.bad` and the ladder continues
   from the restored state. Tests: `test_worker_resume` 60/60 (+9 checks),
   `test_scf_ladder` 120/120, `test_profile_v3` 49/49, `test_state_columns`
   20/20, `test_cp2k_grid` 7/7.

4. **Live Fe (2 CPU, 8 GB, 600 Ry).** Fe2 n=2 mult=9 baseline OT DIIS
   FULL_SINGLE_INVERSE: step 266, residual 1.09e-4, E = -246.8214 Ha,
   13 s/step (~58 min); the energy was still decreasing (-246.8177 Ha at
   step 164). Fe4 n=4 dim=2 mult=17: baseline cancelled by the projection
   after 5 steps (conv 8.7e-2 -> 8.4e-2, E = -491.4 Ha); `ot_diis_full`
   ran 85 steps / 3655 s to residual 1.54e-4 and was cancelled by the
   projection (5637 > 5400 s at 4022 s); `smear_prepare` with ADDED_MOS 16
   diverged; on 94.249 `smear_finalize` aborted rc=1 (4849 s). Cu7 n=7
   dim=3 on 94.249: cancelled by the deadline at 4622 s (2 CPU) — n=7 at
   600 Ry does not fit 5400 s on 2 CPU.

5. **Remaining canary cases on CP2K 2026.2** (6 OMP, v32, deadline 5400 s,
   code `58319b4`; smearing rungs skipped):
- **Fe3 n=3 dim=3 mult=13** (`t0b685514de32`, cell 13.5 A): **PASS** in
  4127 s. `baseline` cancelled by the projection (5 steps), `ot_diis_full`
  diverged at step 68, `ot_cg` cancelled by the projection, `ot_cg_full`
  (CG + FULL_ALL, 2PNT) converged; the local 3-step check at 1e-5 failed
  (2.1e-5), the `eps=1e-6` retry from the same WFN converged in 25 steps and
  the check passed. E = -370.30000996 Ha (-10076.376507 eV), MagMom 12.0 uB.
- **Al2O3 n=5 dim=3 mult=1** (`tc3a54e45af5b`): **PASS** in 2912 s.
  `baseline` converged in 110 steps (9.31e-6) but the 3-step check at 1e-5
  returned 1.77e-5; the `eps=1e-6` retry was cancelled by the projection;
  `ot_diis_full` converged in 1 step and the check passed.
  E = -51.95961234 Ha (-1413.893068 eV).
- **Al2O3 n=10 dim=2 mult=1** (nonce 8, `td18a1e5e208e`, cell 16.5 A):
  **PASS** in 4966 s. `baseline` plateaued at ~1.53e-4 and diverged at step
  103; `ot_diis_full` diverged at step 15; `ot_cg` was cancelled by the
  projection (5639 > 5400 s, 4444 s spent); `ot_cg_full` converged in 8 steps
  and the 3-step check passed. E = -104.21287373 Ha (-2835.776733 eV).
- **Fe2O3 n=10 dim=2 mult=21** (nonce 8, `td17c1849d552`): **FAIL** at the
  5400 s deadline. `baseline` reached 175 steps / 4663 s, residual 3.03e-5,
  E = -589.8459 Ha; the projection 5405 s > 5400 s cancelled the rung (missed
  by 5 s); `ot_diis_full` was cancelled by the projection (5805 s, 5033 s
  spent, residual 1.03e-4); `ot_cg` got 7 steps (residual 5.77e-4,
  E = -589.8494 Ha) before the deadline. So on 2026.2 without smearing,
  2D Fe2O3 n=10 does not fit 5400 s on 6 OMP (needs the smearing path or
  more cores / smaller n).
- 2D artefacts: `C:/papa/AI/scf_canary_2026_2d/` (state.json,
  scf_stats.jsonl, .out/.json). The 3D cases were completed before two
  host/Docker restarts on 2026-12-23 (13:26 and 14:55 UTC); their raw logs
  were not preserved, the numbers above are from the run logs.
- The host was shared with the live local node `cp2k-mace-cpu` (lazy
  verification `peer_*.inp`), so steps sometimes slowed from 25 to 70-110 s;
  this did not change the SCF trajectory but reduced the number of steps in
  5400 s.

