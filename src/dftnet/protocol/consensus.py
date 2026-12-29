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
# v17: created_at became consensus data (bounds against the previous block, the
# median-time-past and the local clock), and the atom count after block 170 is
# a function of measured block times, not of height. The header field set is
# v16's; the block_id domain is unchanged, but every id differs because the
# rules (and this number) do.
# v18: `chain_id` (32 bytes of the chain's own identity) is a header field, so it
# is part of block_id. Before it, two independent chains of one element were
# indistinguishable: block 1 of Cu on one machine and block 1 of Cu on another
# had the same txid for their coinbases, and a transfer signed on one chain was
# valid on the other (audit 6e0b05f, M-01). The field set changed, so the version
# did too.
# v19: the policy schema refuses `or` directly inside `or`. The witness carries
# one branch index per input, so `or{or{a,b},c}` had no valid witness: the wallet
# built a transaction that the same node refused, and money sent to such an
# output stayed locked (audit repro audit_nested_or.py). Such a policy is
# `or{a,b,c}` written the long way. No header field changed; the rules did.
# v20: a second `or` on ANY path is refused, not only a directly nested one.
# `or[a, timelock{n, or[b, c]}]` still reused the single branch index - the
# outer `or` chose the timelock, the inner one read the same number and sent
# b's witness into c (audit 2026-12-03, A-01: policy valid, block accepted,
# b's branch unreachable and spendable by c). The schema now tracks "an `or`
# was already seen on this path".
# v21: E_iso of an isolated atom is the NEUTRAL atom in its ground state
# (multiplicity from elements.ATOM_GROUND_MULTIPLICITY), not the parity guess.
# Block 1 carries that map, so the rule is protocol data: with multiplicity=0
# an even electron count got a closed shell (O: singlet) and did not converge
# (live Al2O3 probe). Al and Cu keep their values; C, N, O, S, P, Si and the
# 3d metals change theirs.
# v22: the vacuum cell is max(diameter + 8 A, 12 A) instead of a 20 A floor.
# Small clusters got a 20 A box that cost 4.6x more per SCF step with the same
# trajectory (live Al2O3 probe); 4 A of vacuum per side still lets the
# wavefunction decay, and the cell grows with the cluster.
# v24 (2026-12-04): the chain identity is the `block_id` of block 1, not a
# random field. Block 1 carries zeros in `chain_id` (it cannot know its own
# hash); every later block repeats the identity, every transaction body carries
# it (the forkid). Nothing is generated or configured: two independently
# started chains differ because their block 1 differs (nonce, time).
# v30 (2026-12-08): `utxo_root` is the root of a Patricia trie over the
# unspent set (an incremental commitment), not of a sorted-list Merkle tree.
# The value and the proof format change together, so the header and every
# block_id change again.
# v29 (2026-12-08): the header carries `utxo_root`, the Merkle root of the
# unspent-output set AFTER the block. It is a commitment, not a new block type:
# a snapshot can be checked against it, and a full check catches a wrong view.
# The field set changed, so block 1 and every block_id change again.
# v28 (2026-12-07): coinbase maturity is 30 blocks, not 1. A block reward is
# spendable only from height N+30; the numbers change, so the version does too.
# v27 (2026-12-06): `chain_id` is gone from the protocol. The header no
# longer repeats the identity of block 1 (a chain is already identified by
# the `block_id` of its first block, and every transaction carries it as the
# `forkid`); config.json has no pin either. The field set changed, so the
# version did too.
# v26 (2026-12-06): the network profile is PBE-D3(BJ), not plain PBE.
# Grimme D3 with Becke-Johnson damping is part of the consensus, so it is in
# cp2k_params and block_id: a node that forgot dftd3.dat or used D3(zero) must
# not compute "the same" block. The numbers change, so blocks of v25 are not
# valid under v26 (there is no migration: the project is still in development).
# v31 (2026-12-19): the HOMO-LUMO gap and the orbital spectrum are computed by
# a deterministic diagonalization pass, not by the random-start OT eigensolver
# for unoccupied orbitals; dft.json props_version = 2 carries the global
# open-shell gap. The new genesis and block version discard the old chain.
# v32 (2026-12-20): the grid floor rose from 400 Ry to 600 Ry and the vacuum
# padding from 4 A to 5 A. On fully converged WFNs the v31 profile (CUTOFF 400)
# changed force components by 0.17-0.47 eV/A (rms 0.08-0.31) at a fixed cell;
# at 600 Ry the pad 4/5/6 dependence is 0.03-0.07 eV/A rms and the global gap is
# stable to <= 0.5 meV (MEASUREMENTS section 21). New genesis, block version 32;
# the v31 chain is not supported (profile floor: cutoff >= 600, box_padding >= 5).
BLOCK_VERSION = 32
# The protocol as a whole: the v32 block format plus the template rules
# (mandatory template fields from block 2 on, the v30.1 sampler, geom_version 7).
# Shown by the panel and served by /chain/height so two nodes can compare.
PROTOCOL_VERSION = "v32"
# ---------- genesis ----------
# Block 1 is a special block, as in Bitcoin: one rule in code, not a block each
# node computes and not an artifact per element. A CP2K run is not
# bit-reproducible across builds/threads, and a random nonce/time/coinbase makes
# every master's block 1 different; a chain whose identity is "whatever block 1
# I happen to have" cannot be joined without trusting a peer.
#
# The rule below is the SAME for every system. The genesis has no DFT, no state
# and no coinbase (it violates the normal block rules, so acceptance has one
# special case). Its `nonce` and `created_at` are hard-coded constants; the
# system/composition/chemistry come from config, so Cu and Al2O3 get different
# block_ids under the same rule and the same protocol version. A different
# genesis (any of these fields changed) is another network.
GENESIS_NONCE = 2083236895       # fixed forever; the value is the anchor, not a search result
GENESIS_TIME = 1797724800        # 2026-12-20T00:00:00Z, fixed for every system (v32 fork)
GENESIS_CP2K_VERSION = "genesis"  # the block was not produced by a local CP2K
# The genesis is dated in the past, and a fresh network may build its first
# real block much later. The usual "+1 day after the previous block" bound
# therefore does not apply to the step from genesis to block 2.


def multiplicity_for(n_atoms: int, *, n_valence=None, formula_size=None,
                     charge=0, multiplicity=0, composition=None,
                     chemistry=None) -> int:
    """The consensus spin multiplicity 2S+1 of a cluster.

    With the system data (``composition`` and the header ``chemistry`` map)
    the deterministic open-shell rule of ``protocol/spin.py`` decides: a
    partially filled d shell gets the high-spin coupling of the ionic
    configurations (Fe3 13, Fe2O3 11, CuO 2), everything else the minimum
    spin from electron parity (Cu2 1, Cu3 2, H2O/CO2/Al2O3 1). The old
    electron-parity rule was wrong for magnetic d-metals and their oxides.

    ``multiplicity`` is accepted for callers of the legacy format but is NOT
    an override when the system data is present: a master cannot choose a
    convenient spin state. Without composition/chemistry the historical
    parity rule is used (legacy genesis/unit callers).

    Pure and shared by acceptance, the service, the genesis and the block
    validator: one function, so every node builds and checks the same spin.
    """
    if composition and chemistry:
        from . import spin
        got = spin.open_shell_multiplicity(composition, chemistry,
                                          n_atoms, charge)
        if got is not None:
            return int(got)
    mult = int(multiplicity or 0)
    if mult > 0:
        return mult
    unit = max(1, int(formula_size or 1))
    electrons = int(n_valence or 0) * int(n_atoms) // unit - int(charge or 0)
    return 1 if electrons % 2 == 0 else 2


# v4: clusters are grown (covalent-radii bonds, species-aware hosts), not
# scattered uniformly: random placement of different atoms gave unphysical
# structures (~28 Ha above a sensible Al2O3 cluster) and arbitrary
# coordination. Canonicalisation to 1e-3 A is unchanged from v3.
GEOM_VERSION = 5

# v30.1: the geometry is the draw of a job template, not of (prev_id, nonce):
# a block stores the template hash, so a result stays valid while its base
# block is fresh. The sampler is protocol/geometry_v301.py; the header field
# `geom_version` of a template block carries this number.
GEOM_VERSION_V301 = 7
# v30.1 compact sampler: atoms are drawn inside a bounded ball (3D) or ellipse
# (2D) instead of the huge scatter cube, so the CP2K cell stays ~12-14 A for
# n=2..5 while keeping stretched/compressed bonds and 2D/3D coverage.
# The dispatch to this generator is a protocol change: old blocks keep
# geom_version 7 and verify with geometry_v301.
GEOM_VERSION_V8 = 8
# v9: fragment-mode compact sampler (geometry_v9). For a multi-unit molecular
# composition ((H2O)2, (CO2)2, ...) it places independent v8 molecules at a
# van der Waals separation instead of forcing one covalent graph; a single
# formula unit, metals and ionic compounds draw exactly as v8. The block's
# geom_version (in the template hash) selects the generator: nodes that accept
# 9 must update together, an old v30.1.13 node accepts only 7 and 8.
GEOM_VERSION_V9 = 9

# Template blocks that a node accepts: 7 (v30.1 scatter, geometry_v301),
# 8 (compact bounded sampler, geometry_v8) and 9 (fragment-mode compact
# sampler, geometry_v9). A block's own `geom_version` and the template
# version select the generator, so an old v7 block verifies with
# geometry_v301, a v8 block with geometry_v8 and a v9 block with geometry_v9.
# Genesis/legacy blocks keep GEOM_VERSION = 5. Issuing v8/v9 templates is a
# node setting (`template_geometry_version` in config.json); the v30.2 fork
# default is 8 (owner decision 2026-12-17) and 7 stays accepted for v7 blocks.
TEMPLATE_GEOMETRY_VERSIONS = (GEOM_VERSION_V301, GEOM_VERSION_V8,
                              GEOM_VERSION_V9)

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
# Fallback for the wallet policy "coins are available after N blocks": the
# wallet and the master's balance view read `confirmations` from
# src/wallet.json, this value is used when the key is absent. NOT consensus - a
# block is valid whatever the number is (the consensus rule is COINBASE_MATURITY
# below), and the master's mempool/block building use consensus only.
DEFAULT_CONFIRMATIONS = 5
# Coinbase maturity is consensus: an output of block N is spent no earlier
# than N + 30. A reorg cannot make a just-paid reward spendable at once, and a
# reward has a long window to settle before it can move.
COINBASE_MATURITY = 30
# Upper bound for a SINGLE output value. Far above any imaginable emission, yet
# small enough that SQLite (INT64) and arithmetic never overflow: a block with
# 10^30 is rejected by consensus, not by an index exception (audit 7, I2).
MAX_OUTPUT_VALUE = 10 ** 15

# ---------- transactions v2-v4: policy outputs, chain identity ----------
# Transaction format version. The version field in the body is mandatory and
# part of txid: otherwise the old and the new format of one payment would give
# the same txid.
# v4: the body carries `chain_id` instead of the element name `chain` (v3). The
# name was not an identity - every chain of Cu has it - so a transfer signed for
# one chain was replayable on another one of the same element.
# v6: `chain_id` is the forkid - the `block_id` of block 1. It is derived from
# the chain's data, so no operator sets it; a transfer is valid only on the
# chain whose block 1 hashes to it (EIP-155-style). The genesis coinbase has no
# `chain_id`: block 1 cannot know its own hash.
TX_VERSION = 8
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
# Which subspace a v30.1 template is drawn from is a NODE setting, not
# consensus: "auto" alternates by the height the block takes (the DIM_CYCLE
# above) and falls back to 3D when a flat cluster does not fit the cell,
# "3d"/"2d" pin it (2D still falls back). Peers accept both dimensions: `dim`
# lives in the template and its hash, while quotas and novelty are global by
# size, so the policy never splits a chain.
DIM_POLICIES = ("auto", "3d", "2d")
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
    # v32 (2026-12-20): 600 Ry, not 400. On fully converged WFNs the 400 Ry grid
    # changed force components by 0.17-0.47 eV/A (rms 0.08-0.31) at a fixed
    # cell; at 600 Ry the cell dependence is 0.03-0.07 eV/A rms and the global
    # gap is stable to <= 0.5 meV (MEASUREMENTS section 21).
    "cutoff": 600,
    "rel_cutoff": 50,
    "eps_default": 1.0e-10,
    # v30.2 fork: the consensus convergence floor is 1e-5 (was 1e-6). The
    # 1e-6 floor was unreachable for an open-shell degenerate cluster (CuO
    # n=2 plateaus at ~4-9e-6); measured energy difference between 1e-6 and
    # 1e-5 residuals is sub-meV, far below the peer tolerance (0.02 eV). The
    # whole chain was forked from the genesis; old 1e-6 blocks are not
    # supported.
    "eps_scf": 1.0e-5,
    "max_scf": 200,
    # Vacuum: 5 A per side (v32; 4 A in v31), and a 12 A floor. At 600 Ry
    # Fe2O3 is vacuum-converged at pad 5 (pad5 vs pad6: 1.4 meV / 0.012 rms),
    # while pad 4 still differs by 5-7 meV / 0.07 rms (MEASUREMENTS section 21).
    # A 20 A floor cost 4.6x more per SCF step on a 5-atom cluster (v22).
    "box_padding": 5.0,
    "min_cell_size": 12.0,
    # Cell = cluster diameter + 2*padding, and padding is at least a fraction
    # of the diameter: the wavefunction at the edges must decay, not hit the
    # boundary. The static 100 A cap truncated large clusters (in 3D starting
    # at n~1100) and atoms ended up outside the cell (audit 19, H-04b).
    # cell_max_factor is not a physical limit but a guard against garbage: it
    # is several times larger than required, so an honest geometry is never
    # truncated.
    "cell_padding_frac": 0.2,
    "cell_max_factor": 4.0,
    # PBE is semilocal and has no long-range dispersion. D3(BJ) is part of
    # the method, not a local option: the same functional reference, the same
    # damping and the same pair cutoff must be on every node. `dftd3.dat`
    # comes with CP2K (CP2K_DATA_DIR).
    "dftd3": True,
    "dftd3_type": "DFTD3(BJ)",
    "dftd3_reference": "PBE",
    "dftd3_r_cutoff": 15.0,
    "ot_minimizer": "DIIS",
    "ot_preconditioner": "FULL_SINGLE_INVERSE",
}
PROFILE_KEYS = tuple(sorted(CP2K_PROFILE))
# Deterministic gap pass (v31): after the OT state is verified, a second
# ENERGY-only CP2K run diagonalizes the KS matrix from the same WFN. OT is a
# direct minimization of the occupied subspace; its virtual orbitals come from
# `ot_eigensolver` with a random start and can converge to a higher virtual
# state. A full diagonalization with ADDED_MOS gives the true lowest virtual
# levels on every node. MAX_SCF 1 evaluates the spectrum at the submitted
# density (CP2K warns that SCF is not converged; the eigenvalues and the
# total energy are still printed and are deterministic).
GAP_DIAG_ADDED_MOS = 8
GAP_DIAG_MAX_SCF = 1
# dft.json schema version of the physical observables (v31 gap pass; v32 keeps
# it): props_version = 2 - the global open-shell gap and spin-resolved gaps
# come from the deterministic diagonalization pass. Protocol data, defined
# here (audit 2026-12-20, A-5; worker.observables re-exports it).
PROPS_VERSION = 2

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


# Flexible profile v3: the quality floor and the allowed numeric envelope.
# The Hamiltonian stays fixed (PBE-D3(BJ), basis/potential from chemistry, the
# cell formula); the master may tune the numerical/solver profile inside these
# bounds. Anything cheaper is refused by every peer: this is the consensus
# protection against "easy" blocks.
PROFILE_FIXED = (
    "dftd3", "dftd3_type", "dftd3_reference", "dftd3_r_cutoff",
    "cell_padding_frac", "cell_max_factor",
)
PROFILE_CHOICES = {
    "ot_minimizer": ("DIIS", "CG", "SD", "BROYDEN"),
    "ot_preconditioner": ("FULL_SINGLE_INVERSE", "FULL_ALL",
                          "FULL_KINETIC", "NONE"),
    "ot_linesearch": ("", "2PNT", "3PNT", "GOLD"),
    # v30.2: the solver path is part of the consensus-validated profile.
    # SMEAR is a final solver only when its full parameter set is bound into
    # the template hash; the consensus verifies it exactly like OT.
    "scf_solver": ("OT", "SMEAR"),
    "mix_method": ("DIRECT_P_MIXING", "KERKER_MIXING",
                   "BROYDEN_MIXING", "PULAY_MIXING"),
}
# key -> (python type, low, high, low_inclusive)
PROFILE_RANGES = {
    "cutoff": (int, 600, 800, True),
    "rel_cutoff": (int, 50, 100, True),
    "eps_default": (float, 0.0, 1.0e-10, False),
    "eps_scf": (float, 0.0, 1.0e-5, False),
    "max_scf": (int, 1, 2000, True),
    "box_padding": (float, 5.0, 12.0, True),
    "min_cell_size": (float, 12.0, 24.0, True),
    "ot_energy_gap": (float, 0.0, 1.0, True),
    # SMEAR final solver (K): the renderer emits FIXED_MAGNETIC_MOMENT -1
    # (integer per-spin electron counts from MULTIPLICITY). CP2K's total
    # FORCE_EVAL energy for SMEAR includes the electronic entropic term -T*S
    # (verified on stretched H2 at 3000 K: -0.02616 Ha), so a SMEAR profile's
    # energy is the finite-temperature free energy at smear_temperature.
    # The cap is 300 K (owner decision 2026-12-17): kT*ln2 is ~18 meV per
    # half-filled orbital at 300 K versus ~60 meV at 1000 K.
    "smear_temperature": (float, 0.0, 300.0, False),
    "mix_alpha": (float, 0.0, 1.0, False),
    "mix_beta": (float, 0.0, 10.0, False),
    "mix_nbroyden": (int, 1, 64, True),
    "added_mos": (int, 1, 64, True),
}
PROFILE_REQUIRED = tuple(CP2K_PROFILE)
# Fields of the validated SMEAR solver profile (all inside the template hash).
SMEAR_PROFILE_KEYS = ("smear_temperature", "mix_method", "mix_alpha",
                      "mix_beta", "mix_nbroyden", "added_mos")
PROFILE_OPTIONAL = ("ot_energy_gap", "ot_linesearch", "scf_solver",
                    *SMEAR_PROFILE_KEYS)
PROFILE_ALLOWED = frozenset(PROFILE_REQUIRED) | frozenset(PROFILE_OPTIONAL)


def profile_valid(params) -> list[str]:
    """Why a CP2K profile is outside the consensus envelope ([] is valid).

    Every block in the v32 fork carries a complete CP2K profile in its
    template hash and header. The consensus fixes the Hamiltonian and the
    quality floor (cutoff >= 600, rel_cutoff >= 50, eps_default <= 1e-10,
    eps_scf <= 1e-5, box_padding >= 5 A, vacuum/cell formula, PBE-D3(BJ));
    the master may raise quality or change the solver path inside these
    bounds. Types are part of the canonical representation: ``600.0`` and
    ``600`` are different headers and different block ids.
    """
    if not isinstance(params, dict) or not params:
        return ["cp2k_params is not a non-empty object"]
    bad: list[str] = []
    extra = sorted(set(params) - PROFILE_ALLOWED)
    if extra:
        bad.append(f"unknown profile keys: {', '.join(extra)}")
    miss = [k for k in PROFILE_REQUIRED if k not in params]
    if miss:
        bad.append(f"missing profile keys: {', '.join(miss)}")
    for key in PROFILE_FIXED:
        want = CP2K_PROFILE[key]
        if key in params and (type(params[key]) is not type(want)
                              or params[key] != want):
            bad.append(f"{key}: {params[key]!r} != fixed {want!r}")
    for key, (kind, low, high, low_inc) in PROFILE_RANGES.items():
        if key not in params:
            if key in PROFILE_REQUIRED:
                continue
            continue
        val = params[key]
        want_type = kind
        if type(val) is not want_type or isinstance(val, bool):
            bad.append(f"{key}: {val!r} is not {kind.__name__}")
            continue
        # int fields are always finite; float(val) on a huge JSON integer
        # raised OverflowError instead of returning a verdict (audit
        # 2026-12-19, A-2).
        if kind is float:
            if not isinstance(val, float) or not math.isfinite(val):
                bad.append(f"{key}: not finite")
                continue
        if isinstance(val, (int, float)):
            too_low = val < low if low_inc else val <= low
            if too_low or val > high:
                lo = ">=" if low_inc else ">"
                bad.append(f"{key}: {val!r} outside {lo} {low} and <= {high}")
    for key, choices in PROFILE_CHOICES.items():
        if key not in params:
            continue
        val = params[key]
        if not isinstance(val, str) or val not in choices:
            bad.append(f"{key}: {val!r} is not one of {choices}")
    solver = params.get("scf_solver", "OT")
    if solver == "SMEAR":
        method = params.get("mix_method")
        required = ["smear_temperature", "mix_method", "mix_alpha",
                    "added_mos"]
        if isinstance(method, str) and method in (
                "KERKER_MIXING", "BROYDEN_MIXING", "PULAY_MIXING"):
            required.append("mix_beta")
        if isinstance(method, str) and method in (
                "BROYDEN_MIXING", "PULAY_MIXING"):
            required.append("mix_nbroyden")
        for key in required:
            if key not in params:
                bad.append(f"{key}: required for scf_solver SMEAR")
    elif solver == "OT":
        stale = [k for k in SMEAR_PROFILE_KEYS if k in params]
        if stale:
            bad.append("smear keys without scf_solver SMEAR: "
                       + ", ".join(stale))
    return bad


_FLOAT_PROFILE_KEYS = frozenset(
    key for key, spec in PROFILE_RANGES.items() if spec[0] is float
) | frozenset(
    key for key in PROFILE_FIXED
    if isinstance(CP2K_PROFILE.get(key), float))


def normalize_profile(params: dict) -> dict:
    """Copy of a node's profile with JSON integer spellings made canonical.

    The consensus compares profile values by exact type (they are hashed into
    the template/block id), so a hand-edited config.json that spells `4.0` as
    `4` fails profile_valid on every template the master issues. The master
    normalises its OWN configured profile before validation; the issued
    template then carries the canonical float. Unknown keys and truly invalid
    values are not repaired - profile_valid still refuses them.
    """
    out = dict(params or {})
    for key in _FLOAT_PROFILE_KEYS:
        if key in out and type(out[key]) is int:
            out[key] = float(out[key])
    return out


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


# ---------- v17 schedule: block time and adaptive atom count ----------
# Specified in doc/en|FORMAT.md ("Protocol v17") and wired into consensus since
# BLOCK_VERSION 17: block times are checked, and after the bootstrap the atom
# count follows measured block times (the staircase above is that bootstrap).
V17_TARGET_SEC = 600          # target block time (the main requirement)
# Implementation, NOT consensus: after a long idle the master writes
# created_at = max(prev + 1, min(now, prev + BLOCK_TIME_CATCH_UP_STEP_SEC))
# instead of jumping by days at once, then walks the chain time toward the
# wall clock. The consensus bounds (<= 1 day after the previous block,
# <= 2 h ahead of the clock, > median-time-past) are unchanged; the chain
# already allows lagging behind real time.
#
# Two separate numbers:
# - BLOCK_TIME_CATCH_UP_STEP_SEC is the write-side step: local writer policy.
#   Anything up to the 1-day consensus bound is valid for old nodes; 23 h
#   leaves an hour of margin and closes 3.4 days of lag in 4 blocks written by
#   an updated master. Old masters keep writing prev + 600 s from the NEW
#   prev, so their blocks do not roll a step back.
# - BLOCK_TIME_CATCH_UP_SEC (6 h) is the marker of the difficulty schedule:
#   a block with dt >= this is a catch-up step and is not measured as a slow
#   epoch (Schedule._is_catchup). It must stay 6 h even when the write step is
#   raised, or 23 h steps would be read as block times of a stuck chain.
BLOCK_TIME_CATCH_UP_STEP_SEC = 23 * 3600
BLOCK_TIME_CATCH_UP_SEC = 6 * 3600
V17_EPOCH_BLOCKS = 10         # retarget window
V17_BOOTSTRAP_STAGES = 4      # staircase n = start, start+unit, start+2u, start+3u
V17_MTP_WINDOW = 11           # median-time-past window
V17_DAY_SEC = 86400           # bound against the previous block
V17_FUTURE_SKEW_SEC = 7200    # clock-skew allowance
V17_INTERVAL_CAP_SEC = 1200   # one interval may not inflate the mean
V17_STEP_MARGIN = 0.15        # a neighbour must be 15 % closer in log terms
V17_MIN_MEASURED = 6          # fewer measurable blocks - hold the value
V17_MIN_ATOMS = 2             # floor
V17_MAX_ATOMS = 2000          # same cap as the task limit
# v30.1 draw: a bond length is a multiple of the pair's covalent-radii sum.
# 0.85 allows a compressed bond, 2.0 a stretched one; one pair rule works for
# compounds where a single atom diameter cannot (Al-O 1.87 A, Al-Al 2.86 A).
BOND_RANGE = (0.85, 2.0)


def median_time(values) -> int | None:
    """Median of block times (median-time-past); None for an empty window."""
    vals = sorted(int(v) for v in values)
    if not vals:
        return None
    return vals[len(vals) // 2]


def bootstrap_height(formula_size: int = 1) -> int:
    """First height after the v16 staircase (n = start .. start+3*unit)."""
    unit = max(1, int(formula_size or 1))
    start = max(int(ATOM_SCHEDULE["start_atoms"]), unit)
    last_n = start + (V17_BOOTSTRAP_STAGES - 1) * unit
    height = 0
    while int(stage_for_height(height, unit)["n_atoms"]) <= last_n:
        height += 1
    return height


def _closeness(n_atoms: int, base: int, mean_sec: float) -> float:
    """|ln(predicted time / target)|; cost is assumed to grow as n³."""
    predicted = float(mean_sec) * (n_atoms / base) ** 3
    return abs(math.log(predicted / V17_TARGET_SEC))


def decide_atoms(base: int, mean_sec: float | None,
                 prev_mean_sec: float | None, step: int = 1) -> int:
    """The atom count for the next epoch: at most one step from `base`.

    `step` is the formula size: n_atoms must stay a multiple of the formula
    (Al2O3 is 5 atoms), otherwise the generator refuses the size and the header
    is invalid (audit C-01).

    A neighbour is taken only when it is at least V17_STEP_MARGIN closer to the
    target in log terms. A decrease also needs the previous epoch to be slow:
    cheaper work is the profitable direction to fake (emission per block is
    fixed, so fewer atoms mean the same reward for less compute).

    Args:
        base: the atom count of the epoch just measured.
        mean_sec: its mean block time (None - too few measurable blocks).
        prev_mean_sec: the same for the epoch before it.
    """
    if mean_sec is None:
        return base
    step = max(1, int(step))
    low = max(V17_MIN_ATOMS, step)
    if low % step:
        low += step - low % step
    best, best_dist = base, _closeness(base, base, mean_sec)
    for m in (base - step, base + step):
        if not low <= m <= V17_MAX_ATOMS:
            continue
        dist = _closeness(m, base, mean_sec)
        if dist <= best_dist * (1.0 - V17_STEP_MARGIN):
            best, best_dist = m, dist
    if best < base:
        slow_before = (prev_mean_sec is not None
                       and _closeness(base - step, base, prev_mean_sec)
                       <= _closeness(base, base, prev_mean_sec) * (1.0 - V17_STEP_MARGIN))
        if not slow_before:
            return base
    return best


def block_time_problem(created_at_sec: int, *, prev_sec: int | None,
                       window, now_sec: int | None) -> str | None:
    """v17 bounds for a block time; None when valid.

    Args:
        created_at_sec: the block time, epoch seconds.
        prev_sec: the previous block's time (None for the first block).
        window: times of the previous (up to) 11 blocks.
        now_sec: the local clock (None skips the future bound).
    """
    t = int(created_at_sec)
    if prev_sec is not None:
        if t < int(prev_sec) - V17_DAY_SEC:
            return "more than a day before the previous block"
        # Genesis is a fixed past timestamp: the first real block may come
        # much later. Every later step keeps the usual one-day bound.
        if int(prev_sec) != GENESIS_TIME and t > int(prev_sec) + V17_DAY_SEC:
            return "more than a day after the previous block"
    mtp = median_time(window or [])
    if mtp is not None and t <= mtp:
        return "not later than the median-time-past"
    if now_sec is not None and t > int(now_sec) + V17_FUTURE_SKEW_SEC:
        return "more than two hours in the future"
    return None


class Schedule:
    """The v17 atom-count schedule: staircase, then epochs of ten blocks.

    Feed `record()` every accepted block in order (time + n); ask `n_at()` for
    the expected size of a height. Decisions are computed lazily from the
    recorded prefix, so a verifier and the master building the block reach the
    same number from the same chain.
    """

    def __init__(self, formula_size: int = 1) -> None:
        self.unit = max(1, int(formula_size or 1))
        self.bootstrap = bootstrap_height(self.unit)
        self._times: list[int] = []
        self._atoms: list[int] = []
        self._n: list[int] = []
        self._counts_cache: dict[int, dict[int, int]] = {}

    # -- input --
    def record(self, time_sec: int, n_atoms: int) -> None:
        """Append one accepted block (in height order)."""
        self._times.append(int(time_sec))
        self._atoms.append(int(n_atoms))

    # -- output --
    def n_at(self, height: int) -> int:
        """Expected n_atoms for `height` given the recorded prefix."""
        if height < self.bootstrap:
            return int(stage_for_height(height, self.unit)["n_atoms"])
        epoch = (height - self.bootstrap) // V17_EPOCH_BLOCKS
        self._ensure(epoch)
        return self._n[epoch]

    # -- internals --
    def _mtp(self, height: int) -> int | None:
        """Median-time-past of the block at `height` (the previous 11 times)."""
        return median_time(self._times[max(0, height - V17_MTP_WINDOW):height])

    def _is_catchup(self, height: int) -> bool:
        """Was the block at `height` written as a catch-up step?

        write_block clamps created_at to prev + BLOCK_TIME_CATCH_UP_SEC after a
        long idle; such a step is not a measured block time and must not be
        read as a slow epoch (it would drive n down after every downtime).
        """
        if height <= 0 or height >= len(self._times):
            return False
        prev = int(self._times[height - 1])
        return int(self._times[height]) - prev >= int(BLOCK_TIME_CATCH_UP_SEC)

    def _counts_before(self, height: int) -> dict[int, int]:
        """{n_atoms: blocks} of the prefix before `height` (cached)."""
        h = max(0, min(int(height), len(self._atoms)))
        cache = self._counts_cache
        lower = [k for k in cache if k <= h]
        base_h = max(lower) if lower else 0
        counts = dict(cache.get(base_h, {}))
        for i in range(base_h, h):
            n = int(self._atoms[i])
            counts[n] = counts.get(n, 0) + 1
        cache[h] = counts
        return counts

    def _base_at(self, start: int) -> int | None:
        """Effective floor at `start` (quota frontier above the schedule)."""
        if start < 0 or not self._atoms:
            return None
        counts = self._counts_before(start)
        return int(first_open_size(counts, start=self.n_at(start),
                                   step=self.unit))

    def _mean(self, start: int, base: int) -> float | None:
        """Mean block time of the regular blocks in [start, +10), at `base`.

        Regular means the size within the template band of its own height,
        [floor_h, floor_h + 2*unit] where floor_h is the quota frontier above
        the schedule. An arbitrary (for example, much larger) block outside
        the band is valid but does not enter the timing: it must not slow the
        epoch for the whole network. Every regular block contributes its own
        interval (MTP(h) - MTP(h-1), capped) normalised to `base` by the n^3
        cost law: T(base) = T(n) * (base/n)^3. A window that touches a
        catch-up step (or its MTP lookback) returns None: while the chain
        catches up after a long idle the size is held.
        """
        if start < 0:
            return None
        end = min(start + V17_EPOCH_BLOCKS, len(self._atoms))
        if end <= start:
            return None
        first = max(0, start - V17_MTP_WINDOW)
        for h in range(first, end):
            if self._is_catchup(h):
                return None
        # A copy: _counts_before returns the cached prefix map, and the
        # window loop below adds its blocks to the local counts. Mutating the
        # cached map inflated the quota counts (and the floor) of every later
        # epoch by the already-counted window blocks.
        counts = dict(self._counts_before(start))
        intervals: list[float] = []
        for h in range(start, end):
            floor_n = int(first_open_size(counts, start=self.n_at(h),
                                          step=self.unit))
            n = int(self._atoms[h])
            if floor_n <= n <= floor_n + 2 * self.unit and n > 0:
                mtp = self._mtp(h)
                prev = self._mtp(h - 1) if h > 0 else None
                if mtp is not None and prev is not None:
                    dt = max(1, min(mtp - prev, V17_INTERVAL_CAP_SEC))
                    intervals.append(
                        float(dt) * (float(base) / float(n)) ** 3)
            counts[n] = counts.get(n, 0) + 1
        if len(intervals) < V17_MIN_MEASURED:
            return None
        return sum(intervals) / len(intervals)

    def _ensure(self, epoch: int) -> None:
        while len(self._n) <= epoch:
            k = len(self._n)
            start = self.bootstrap - V17_EPOCH_BLOCKS + k * V17_EPOCH_BLOCKS
            base = self._base_at(start)
            if base is None:
                base = (int(stage_for_height(self.bootstrap - 1, self.unit)
                            ["n_atoms"]) if k == 0 else self._n[k - 1])
            self._n.append(decide_atoms(base, self._mean(start, base),
                                        self._mean(start - V17_EPOCH_BLOCKS, base),
                                        step=self.unit))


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
    pad = max(float(str(CP2K_PROFILE["box_padding"])),
              float(str(CP2K_PROFILE["cell_padding_frac"])) * diameter)
    return diameter + 2.0 * pad <= DIM2_MAX_CELL_ANG


def dim_for_height(height: int, atom_diameter: float | None = None,
                   formula_size: int = 1, n_atoms: int | None = None) -> int:
    """Block dimension is set by height: 3D, 2D, 3D, 2D...

    If a 2D cluster of this size does not fit the cell - 3D. The rule is
    deterministic (height + diameter + size), so two masters of one chain choose
    the same. `n_atoms` is the v17 schedule size for this height; without it the
    old staircase decides (tools and direct header checks).
    """
    dim = int(DIM_CYCLE[int(height) % len(DIM_CYCLE)])
    if dim == 2 and atom_diameter is not None:
        n = (int(n_atoms) if n_atoms is not None
             else expected_n_atoms(int(height), int(formula_size or 1)))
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


# ---------- v30.1 templates: size quotas ----------
# A result is accepted only while its template's base block is at most this
# many blocks behind the including block. The same number bounds how much
# history a reorg can rewrite by reusing old work (see doc/en/CONSENSUS.md).
# A result may be included while its base is an ancestor at most this many
# blocks behind. This is the REORG-REUSE BOUND, and it must stay small: an
# orphaned result may be re-included on the winning branch while its base is
# an ancestor within the window, which re-mints its reward. With a large
# window a reorg up to that depth preserves (and can replay) almost all old
# work, so the work a reorg destroys shrinks and a reorg becomes cheaper -
# exactly the property v30's seed binding gave for free. 10 blocks keeps the
# replay short. The same number bounds how long a computation may take; a run
# that outlives the window loses its result (the outbox retries it while it is
# fresh) - accepted, not widened.
TEMPLATE_WINDOW_BLOCKS = 10
# Two structures are one result when every interatomic distance (grouped
# by element pair) differs by at most this much; mirrors and permutations
# are the same structure on purpose (protocol/fingerprint.py).
NOVELTY_DELTA_ANG = 0.1
# Quotas come from the v30 stage sizes: blocks = round(10 * s^1.5).
# The quota grows monotonically with the size (10, 28, 52, 80, 112, 147,
# 185, 226, 270, ...): a larger cluster always has more slots than a smaller
# one, without a flat cap (the old cap of 80 closed every size >= 5 at the
# same count and stopped making room for larger n).
SIZE_SLOT_BASE_BLOCKS = 10
SIZE_SLOT_EXPONENT = 1.5


def size_slots(n_atoms: int, formula_size: int = 1) -> int:
    """How many distinct results of this size the chain will pay for.

    Sizes are counted in formula units: s = 1 is the smallest allowed cluster
    (n0 = max(V17_MIN_ATOMS, formula_size)), so a compound such as Al2O3 starts
    at 10 slots for its first 5 atoms, not at an arbitrary atom count.
    """
    step = max(1, int(formula_size or 1))
    first = max(int(V17_MIN_ATOMS), step)
    n_atoms = int(n_atoms)
    if n_atoms < first or (n_atoms - first) % step:
        return 0
    s = (n_atoms - first) // step + 1
    grown = int(round(SIZE_SLOT_BASE_BLOCKS * (s ** SIZE_SLOT_EXPONENT)))
    return int(max(SIZE_SLOT_BASE_BLOCKS, grown))


def first_open_size(counts: dict, *, start: int = 0, step: int = 1) -> int:
    """The smallest size at or above `start` whose quota is not filled.

    `counts` is {n_atoms: results on the chain}. A filled size never reopens,
    so this is also the hard lower bound of the floor: the difficulty may want
    a smaller size, but there is nothing left to compute there.
    """
    step = max(1, int(step or 1))
    n = max(int(V17_MIN_ATOMS), int(start or 0), step)
    if n % step:
        n += step - n % step
    while n <= int(V17_MAX_ATOMS) and int(counts.get(n, 0)) >= size_slots(n, step):
        n += step
    return int(min(n, int(V17_MAX_ATOMS)))
