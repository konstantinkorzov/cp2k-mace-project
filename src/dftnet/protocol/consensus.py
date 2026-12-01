#!/usr/bin/env python3
"""
Consensus constants and size schedule - the single source of truth.

Everything here must match on every node of the network. If two masters
disagree about "which cluster size at height H", "how many coins per block"
or "which DFT profile to use", their blocks fail each other's checks and the
network splits. These numbers are therefore NOT read from config.json: they
change only together with the protocol version (a deliberate fork).
"""

import math
import re

# v9: the chemistry profile (basis, potential, valence per element) was added
# to the header. It used to come only from src/elements.json on each machine:
# two masters with different catalogues computed different chemistry while
# block_id stayed equal. Chemistry is now part of block_id, so "the same
# element with a different basis" is a different chain.
# v11: block_id/txid/dft_sha256 are computed with the strict binary canon
# (src/wire.py, doc/en/FORMAT.md), not from JSON text: key order and float noise
# no longer change the hash, and -0.0 is unified with 0.0. Integer and float
# values stay distinct: 400 and 400.0 carry different type tags (0x03/0x04).
BLOCK_VERSION = 16
GEOM_VERSION = 3

# 1 Ha in eV. Needed for the structural cross-check energy_hartree <-> energy_ev
# in dft.json (audit 14, H-03): substituting one without the other is forgery.
HARTREE_TO_EV = 27.211386
HARTREE_BOHR_TO_EV_ANG = 51.422067     # eV per (hartree/bohr): force units

# ---------- money ----------
# One unit = one coin, fractions do not exist at all (float in money is a hole,
# see AUDIT L3).
COINBASE_VALUE = 50_000_000      # subsidy at start_atoms
REWARD_VALUE = 25_000_000        # worker share at start_atoms
# Fees are NOT part of consensus: a transaction may pay any fee, including 0.
# Consensus only checks "inputs >= outputs" and that coinbase does not exceed
# subsidy + actual block fees. The value below is just the wallet default
# (src/chain.py::DEFAULT_FEE), not a network rule.
MAX_INPUTS_PER_TX = 512
MAX_OUTPUTS_PER_TX = 512
MAX_TXS_PER_BLOCK = 2_000
DEFAULT_CONFIRMATIONS = 1
# Coinbase maturity is consensus: an output of block N is spent no earlier
# than N + 1.
COINBASE_MATURITY = 1
# Upper bound for a SINGLE output value. Far above any imaginable emission, yet
# small enough that SQLite (INT64) and arithmetic never overflow: a block with
# 10^30 is rejected by consensus, not by an index exception (audit 7, I2).
MAX_OUTPUT_VALUE = 10 ** 15

# ---------- transactions v2/v3: policy outputs ----------
# Transaction format version. The version field in the body is mandatory and
# part of txid: otherwise the old and the new format of one payment would give
# the same txid.
TX_VERSION = 3
# m_of_n: maximum number of keys and maximum nesting depth for timelock.
POLICY_MAX_KEYS = 15
POLICY_MAX_DEPTH = 4
POLICY_MAX_NOT_BEFORE = 2 ** 31
# Serialized policy size cap (anti-bloat).
POLICY_MAX_BYTES = 4096
# or: number of alternative branches; hashlock: secret length (sha256 preimage).
POLICY_MAX_BRANCHES = 4
POLICY_PREIMAGE_BYTES = 32

# atom_diameter enters the header and block_id. In the header it is a STRING
# with exactly three digits after the point: "2.560". The number 2.56 cannot be
# written as "2.560" in JSON - the trailing zero is lost, and "2.56" / "2.560" /
# "2" would give different block_ids for the same block. The string removes the
# question: the field has exactly one spelling, and that spelling is consensus.
#
# Why 3 digits: the diameter is a metallic bond length, a quantity of order a
# few A. Precision finer than a thousandth of an angstrom is physically
# meaningless (at those scales the uncertainty principle dominates).
#
# Extra digits are TRUNCATED, not rounded: 2.5689 -> 2.568. Rounding (2.569)
# would silently change the distribution of geometries, i.e. master and worker
# would compute different clusters for formally the same "diameter".
DIAMETER_DECIMALS = 3
DIAMETER_UNITS = 10 ** DIAMETER_DECIMALS        # 1 A = 1000 milli-units
# Consensus: a diameter below 0.5 A is forbidden. min_dist = diameter, i.e.
# such a "diameter" puts atoms closer than the physical bond limit - that is no
# longer an atom but a point, and the geometry is meaningless.
MIN_DIAMETER_ANG = 0.5
MIN_DIAMETER_UNITS = int(MIN_DIAMETER_ANG * DIAMETER_UNITS)
# Canonical header spelling: "2.560", "12.000", no leading zeros.
DIAMETER_RE = re.compile(r"^(0|[1-9][0-9]*)\.[0-9]{%d}$" % DIAMETER_DECIMALS)


def diameter_milliunits(value) -> int:
    """Diameter in thousandths of an A, truncated (no rounding).

    Parsing goes through the decimal spelling of the number, not through float
    arithmetic: int(2.5689 * 1000) on binary fractions gives either 2568 or
    2569.
    """
    from decimal import Decimal

    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError("atom_diameter is not set")
    d = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    if not d.is_finite():
        raise ValueError(f"atom_diameter {value!r} is not a finite number")
    # int() on Decimal truncates toward zero: 2.5689 -> 2568, no rounding.
    units = int(d * DIAMETER_UNITS)
    if units < MIN_DIAMETER_UNITS:
        raise ValueError(
            f"atom_diameter {value} A is below the physical minimum "
            f"{MIN_DIAMETER_ANG} A (min_dist = diameter)")
    return units


def canonical_diameter(value) -> float:
    """Canonical number for computations: 3 digits, truncated."""
    return diameter_milliunits(value) / DIAMETER_UNITS


def canonical_diameter_text(value) -> str:
    """Canonical header spelling: exactly 3 digits after the point."""
    units = diameter_milliunits(value)
    return f"{units // DIAMETER_UNITS}.{units % DIAMETER_UNITS:03d}"


# ---------- size schedule ----------
ATOM_SCHEDULE = {
    "start_atoms": 2,     # first cluster size
    "base_blocks": 10,    # blocks in the first stage
    "exponent": 1.5,      # B(s) = base_blocks * s^exponent
    "max_atoms": 2_000,   # size cap (kept equal to MAX_TASK_ATOMS)
}

# Dimensions alternate by HEIGHT (protocol v6): block seq -> dim.
# Dimension used to depend on the master's local task counter, so two masters
# issued different dims at the same height - impossible to check by consensus.
# Now dim = DIM_CYCLE[(seq-1) % 2].
DIM_CYCLE = (3, 2)
# Practical limit for 2D: a flat cluster of the same size needs a cube with
# side ~sqrt(n)*d, i.e. grows as n^(1/2) versus n^(1/3) in 3D, and at large n
# that is notably more expensive for the CP2K grid. While the 2D cell fits this
# limit the schedule uses 2D, beyond it switches to 3D. This is a cost policy,
# not physics: the cell itself is computed from the geometry (see below).
DIM2_MAX_CELL_ANG = 120.0

# Parser limit: n_atoms from a header never exceeds this.
MAX_N_ATOMS = 10_000
# Task cap for acceptance (anti-DoS): n_atoms comes from the request.
MAX_TASK_ATOMS = 2_000
# Physical minimum between atoms (A). The diameter is the generator's min_dist,
# so the limit is the same as for the diameter (consensus, see
# MIN_DIAMETER_ANG).
MIN_ATOM_DISTANCE_ANG = MIN_DIAMETER_ANG


# ---------- computational profile (consensus) ----------
# Block numbers are reproducible only with identical arithmetic: one CP2K
# build, one rank count, the same grid/functional/solver. The profile is part
# of consensus: a block with a foreign profile belongs to someone else.
#
# The number of OMP threads is NOT here: that is a local performance setting.
# Ranks are here: the rank count changes the grid decomposition and the order
# of sums, i.e. the numbers themselves, while threads change only the order
# inside blocked operations.
CP2K_PROFILE = {
    "cutoff": 400,
    "rel_cutoff": 50,
    "eps_default": 1.0e-10,
    "eps_scf": 1.0e-6,
    "max_scf": 200,
    "box_padding": 6.0,
    "min_cell_size": 20.0,
    # Cell = cluster diameter + 2*padding, and padding is at least a fraction
    # of the diameter: the wavefunction at the edges must decay, not hit the
    # boundary. The static 100 A cap truncated large clusters (in 3D starting
    # at n~1100) and atoms ended up outside the cell (audit 19, H-04b).
    # cell_max_factor is not a physical limit but a guard against garbage: it
    # is several times larger than required, so an honest geometry is never
    # truncated.
    "cell_padding_frac": 0.2,
    "cell_max_factor": 4.0,
    "ot_minimizer": "DIIS",
    "ot_preconditioner": "FULL_SINGLE_INVERSE",
}
PROFILE_KEYS = tuple(sorted(CP2K_PROFILE))

# Execution, NOT physics: how many MPI ranks and OMP threads, which print_level.
# These numbers are neither in the profile nor in the block header (protocol
# v8): a different rank count changes the grid/FFT decomposition but not the
# model, and the spread of converged quantities (~1e-8 Ha) is orders of
# magnitude below the peer tolerance (0.02 eV) and eps_scf. mpi_ranks used to
# be consensus - because of that the chain could not be computed on a cluster
# (1 rank = hours per step).
EXECUTION_DEFAULTS = {
    "mpi_ranks": 1,
    "omp_threads": 0,          # 0 - auto (cores / ranks)
    "print_level": "LOW",
}


def profile_mismatch(params) -> list[str]:
    """
    Which profile keys differ from the network (empty - the block is ours).

    Both value AND type are compared: `400.0` instead of `400` is the same
    number but different JSON bytes, hence a different `block_id` for the same
    block. One profile - one canonical representation.
    """
    if not isinstance(params, dict):
        return ["cp2k_params is not an object"]
    bad = []
    extra = sorted(set(params) - set(PROFILE_KEYS))
    if extra:
        # The header must be canonical: otherwise arbitrary keys can be dragged
        # into block_id and produce "one computation - two block_ids"
        # (audit 7, L2).
        bad.append(f"extra profile keys: {', '.join(extra)}")
    for key in PROFILE_KEYS:
        want = CP2K_PROFILE[key]
        if key not in params:
            bad.append(f"{key}: missing")
        elif type(params[key]) is not type(want) or params[key] != want:
            bad.append(f"{key}: {params[key]!r} != {want!r}")
    return bad


# ---------- schedule and reward ----------
def stage_for_height(height: int, formula_size: int = 1) -> dict:
    """
    Schedule stage for `height` (how many blocks are already accepted).

    n_atoms = start + (s-1)*formula_size, blocks = base * s^exponent.
    `formula_size` is the sum of quantities in composition (Cu:1, Al2O3:5).
    """
    base = max(1, int(ATOM_SCHEDULE["base_blocks"]))
    power = float(ATOM_SCHEDULE["exponent"])
    unit = max(1, int(formula_size or 1))
    start = max(int(ATOM_SCHEDULE["start_atoms"]), unit)
    max_atoms = int(ATOM_SCHEDULE["max_atoms"] or 0)

    acc, s = 0, 1
    while True:
        blocks = max(1, int(round(base * (s ** power))))
        n_atoms = start + (s - 1) * unit
        if max_atoms and n_atoms > max_atoms:
            n_atoms = max_atoms
        if height < acc + blocks:
            return {"stage": s, "n_atoms": n_atoms, "blocks": blocks,
                    "done": height - acc, "height": height}
        acc += blocks
        s += 1


def expected_n_atoms(height: int, formula_size: int = 1) -> int:
    return int(stage_for_height(height, formula_size)["n_atoms"])


# Must equal structure_generator.DIM2_BOX_FACTOR; the parity is checked by
# test/test_imports.py. Protocol must not import the generator module.
DIM2_BOX_FACTOR = 1.6


def dim2_box_side(n_atoms: int, atom_diameter: float) -> float:
    """Side of the 2D generation square (A) - same formula as the generator."""
    n = max(1, int(n_atoms))
    return DIM2_BOX_FACTOR * float(atom_diameter) * math.sqrt(n)


def dim2_fits_cell(n_atoms: int, atom_diameter: float | None) -> bool:
    """Does a 2D cluster fit the CP2K cell.

    The cell is a cube sized by a SPHERE around the cluster: for a square with
    side L that is L*sqrt(2). A flat cluster of the same n occupies a cube with
    side ~sqrt(n)*d versus n^(1/3)*d in 3D, so at large n 2D is notably more
    expensive for the CP2K grid. While the 2D cell fits DIM2_MAX_CELL_ANG the
    schedule uses 2D, beyond it switches to 3D. This is a cost policy: the cell
    itself is always computed from the geometry and never truncated.
    """
    if not atom_diameter or float(atom_diameter) <= 0:
        return False
    side = dim2_box_side(n_atoms, atom_diameter)
    diameter = math.sqrt(2.0) * side
    pad = max(float(CP2K_PROFILE["box_padding"]),
              float(CP2K_PROFILE["cell_padding_frac"]) * diameter)
    return diameter + 2.0 * pad <= DIM2_MAX_CELL_ANG


def dim_for_height(height: int, atom_diameter: float | None = None,
                   formula_size: int = 1) -> int:
    """Block dimension is set by height: 3D, 2D, 3D, 2D...

    If a 2D cluster of this size does not fit the cell - 3D. The rule is
    deterministic (height + diameter + composition), so two masters of one
    chain choose the same.
    """
    dim = int(DIM_CYCLE[int(height) % len(DIM_CYCLE)])
    if dim == 2 and atom_diameter is not None:
        n = expected_n_atoms(int(height), int(formula_size or 1))
        if not dim2_fits_cell(n, atom_diameter):
            return 3
    return dim


# ---------- emission ----------
# Emission per block is fixed and independent of cluster size: COINBASE_VALUE
# per block, like the Bitcoin subsidy. Paying "per atom" looks fairer in terms
# of work, but it is inflation: the larger the cluster, the more coins the same
# block prints, and the money supply grows with the schedule. A premium for
# rare large blocks is the business of fees, not emission.


def subsidy_for(n_atoms: int) -> int:
    """Block subsidy (before fees). Independent of n - emission is fixed."""
    return int(COINBASE_VALUE)


def coinbase_split(n_atoms: int) -> tuple[int, int]:
    """
    How the subsidy is split in coinbase: (master, worker).

    25 000 000 to the one who computed (worker), 25 000 000 to the one who
    verified and assembled the block (master). The worker reward used to be a
    separate transfer from the master's coins: a block on a large cluster could
    not be paid for. Now the network pays - from the fixed emission of this
    block.
    """
    total = subsidy_for(n_atoms)
    worker = total // 2
    return total - worker, worker


# ---------- state (wfn) ----------
def max_state_bytes(n_atoms: int) -> int:
    """
    State file budget for a cluster of n atoms.

    The -RESTART.wfn file is a density matrix in the AO basis: size ~
    nao^2/2 * 4 B, nao ~ 32 per atom (Cu/MOLOPT). Volume therefore grows as
    n^2: 4096*n^2 bytes - 16 KiB at n=2 (eaten by the floor), 64 MiB floor,
    12 MB at n=55, 1.02 GB (0.95 GiB) at n=500, 4.10 GB (3.81 GiB) at n=1000,
    15.3 GiB at n=2000.

    We double the reserve for heavier basis sets and never fall below 64 MB:
    small clusters do not notice the limit, while a large request is rejected
    before it eats memory. The /submit-state quotas and the incoming directory
    cap are derived from the same function - fixed 2 GiB was already too small
    at n ~ 724 (audit 20, H-02).
    """
    n = max(1, int(n_atoms))
    estimate = 2 * 4 * (32 * n) ** 2 // 2
    return max(64 * 1024 * 1024, int(estimate))


# ---------- tolerances ----------
def peer_tol_energy_ev(n_atoms: int) -> float:
    """
    Energy tolerance when a peer recomputes a block.

    An absolute 0.02 eV is for the dimer; for a large cluster the same absolute
    value means an ever stricter match, so the tolerance grows linearly with
    atom count (0.1 meV per atom) but never below 0.02 eV. Forgery (foreign
    density / another geometry) is wrong by whole eV - such a tolerance does not
    let it through.
    """
    return max(0.02, 1e-4 * float(max(1, int(n_atoms))))
