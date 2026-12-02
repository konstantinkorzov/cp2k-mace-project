# Measurements and performance

> Back: [README](../../README.md) · [Whitepaper](WHITEPAPER.md) · [Publishing](PUBLISHING.md)

This page collects the numbers behind the project constants. Everything was measured on
a live CP2K 2024.3/2026.2 in the `cp2k-mace-cpu` container (6 cores, `mpi_ranks = 1`) on Cu2,
unless stated otherwise. Since v8 `mpi_ranks`/`omp_threads` are local node settings
(`config.json -> cluster.execution`) and are not part of a block or consensus.

---

## 1. CP2K parameters: why these values

The constants live in `src/dftnet/worker/cp2k.py -> CP2K_PARAMS`. They are deliberately absent
from `config.json`: these are "hardware" settings that must match on the master and the
worker, otherwise the certificate would compare different tasks.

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

The generation cube used to grow as `max_dist*sqrt(n)*4`: for 55 atoms that is ~118 A -
atoms flew apart into a cloud and the CP2K cell hit the 30 A limit. Now it is
`max_dist*n^(1/3)*1.5` - the cluster grows like the radius of a sphere.

| n (Cu) | cluster diameter | CP2K cell | generation time |
|---|---|---|---|
| 2 | 3.6 A | 20 A (minimum) | <0.01 s |
| 10 | 10.0 A | 22 A | <0.01 s |
| 30 | 19.4 A | 31.5 A | 0.01 s |
| **55** | **22.9 A** | **35 A** | **0.03 s** |
| 80 | 33.5 A | 46 A | 0.05 s |

The cell is dynamic: `diameter + 2*padding`, where `padding >= 0.2*diameter` (at least
`box_padding` = 6 A), and the upper bound is `cell_max_factor` = 4x the required size,
i.e. protection against garbage. The static 100 A ceiling clipped 3D clusters from
n~1100 - atoms ended up outside the cell.

---

## 6. Other numbers
- the size of `-RESTART.wfn` for Cu2: **9516 bytes**, `nao = 50`, `nspin = 2`,
  22 columns;
- `E_iso(Cu) = -1306.140389 eV` (cached; a repeated run takes 0 s);
- Cu2 at d = 3.986 A: `E = -2612.535538 eV`, gap `0.641375 eV`,
  `E_binding/atom = 0.127379 eV`;
- a block with the full observable set: `dft.json` ~2.2 KB, zip ~2.3 KB.
