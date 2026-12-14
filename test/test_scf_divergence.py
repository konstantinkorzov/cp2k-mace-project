#!/usr/bin/env python3
"""The SCF divergence detector: a lone spike is not divergence.

Cu3 t00010 (2026-12-07) sat on a flat plateau at 8.41e-06, then the residual
jumped to 1.24e-04 in ONE step while the energy kept going down. The old rule
("any value of the last 10 is > 2x the value 11 steps back") killed CP2K and
threw the run away. The rule now needs the growth to hold for 3 steps.

No CP2K, no network. Run: python3 test/test_scf_divergence.py
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.worker.cp2k_run import (  # noqa: E402
    SCF_CONFIRM_STEPS,
    SCF_GROWTH_FACTOR,
    SCF_STALL_WINDOW,
    scf_diverged,
)

TOTAL = 0
FAILED = 0


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def main():
    flat = 8.41e-06
    plateau = [flat] * (SCF_STALL_WINDOW + 2)

    check("a flat tail is not divergence", scf_diverged(plateau) is False)
    check("a short history is not divergence",
          scf_diverged([1.0, 2.0, 3.0]) is False)
    check("base 0 is not divergence",
          scf_diverged([0.0] * SCF_STALL_WINDOW + [1e-4, 2e-4, 3e-4]) is False)

    # t00010: one spike on the last step, energy still improving.
    spike_once = plateau + [1.24e-04]
    check("a single spike on the last step is not divergence",
          scf_diverged(spike_once) is False)

    # A spike followed by a return to the plateau.
    spike_and_return = plateau + [1.24e-04, flat, flat]
    check("a spike followed by a return is not divergence",
          scf_diverged(spike_and_return) is False)

    # Two grown steps are not enough yet.
    two_steps = plateau + [3.0e-05, 4.0e-05]
    check("two grown steps are not divergence yet",
          scf_diverged(two_steps) is False)

    # Grown and kept grown -> divergence.
    sustained = plateau + [3.0e-05, 4.0e-05, 5.0e-05]
    check(f"{SCF_CONFIRM_STEPS} grown steps are divergence",
          scf_diverged(sustained) is True, str(sustained[-5:]))

    # Growing but below the factor is not divergence yet.
    slow = plateau + [flat * 1.5, flat * 1.6, flat * 1.7]
    check("growth below the factor is not divergence",
          scf_diverged(slow) is False)
    check("the factor is the documented one",
          SCF_GROWTH_FACTOR == 2.0 and SCF_STALL_WINDOW == 10 and SCF_CONFIRM_STEPS == 3)

    # Energy confirmation: growth with a falling energy is OT taking a step.
    grown = plateau + [3.0e-05, 4.0e-05, 5.0e-05]
    e_falling = [-144.0 - 1.0e-05 * i for i in range(len(grown))]
    e_worse = list(e_falling)
    e_worse[-1] = min(e_falling) + 1.0e-04
    check("growth with a falling energy is not divergence",
          scf_diverged(grown, e_falling) is False)
    check("growth with a worse energy is divergence",
          scf_diverged(grown, e_worse) is True)

    # A creep that doubles over 40 steps: the short window cannot see it, the
    # energy decides whether it is a runaway or a slow OT tail.
    creep = [1.0e-04] * 5 + [1.0e-04 + i * 3.0e-06 for i in range(41)]
    e_creep_better = [-144.0 - 1.0e-06 * i for i in range(len(creep))]
    e_creep_worse = list(e_creep_better)
    e_creep_worse[-1] = min(e_creep_better[-40:]) + 1.0e-04
    check("a creep with a falling energy is not divergence",
          scf_diverged(creep, e_creep_better) is False)
    check("a creep with a worse energy is divergence",
          scf_diverged(creep, e_creep_worse) is True)

    print()
    print(f"TOTAL: {TOTAL - FAILED}/{TOTAL} checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
