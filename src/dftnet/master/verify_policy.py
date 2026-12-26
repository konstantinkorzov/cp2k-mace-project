"""Tolerances and rules version for block verification on this master.

Kept in one module (not in the entry point) so the verified-work cache and the
peer/branch verifier compute the same fingerprint: a cache entry is valid only
for the same tolerances and the same verification rules.
"""

# Bump when the comparison logic or any tolerance below changes.
RULES_VERSION = 1

PEER_TOL_ENERGY_EV = 0.02
# Recomputation uses the same density/CP2K (order tighter than energy).
PEER_TOL_GAP_EV = 0.01
PEER_TOL_MAG_UB = 0.05
PEER_TOL_DIPOLE_DEBYE = 0.01
# Forces go into the MACE dataset straight from block dft.json, so they are
# compared too: recomputation from the same wfn gives forces to ~1e-4 eV/Å,
# the 0.02 tolerance catches tinting and tolerates machine differences.
PEER_TOL_FORCE_EV_ANG = 0.02
# Recomputed observables (ip/ea, charges, energy decomposition, max_force)
# went into history unchecked before audit 14, H-03.
PEER_TOL_PROP = {
    "homo_lumo_gap_ev": (PEER_TOL_GAP_EV, "eV"),
    "gap_alpha_ev": (PEER_TOL_GAP_EV, "eV"),
    "gap_beta_ev": (PEER_TOL_GAP_EV, "eV"),
    "magnetic_moment": (PEER_TOL_MAG_UB, "μB"),
    "ip_koopmans_ev": (PEER_TOL_GAP_EV, "eV"),
    "ea_koopmans_ev": (PEER_TOL_GAP_EV, "eV"),
    "homo_ev": (PEER_TOL_GAP_EV, "eV"),
    "lumo_ev": (PEER_TOL_GAP_EV, "eV"),
    "s2": (PEER_TOL_MAG_UB, "S2"),
    "max_force_ev_ang": (PEER_TOL_FORCE_EV_ANG, "eV/Å"),
    "rms_force_ev_ang": (PEER_TOL_FORCE_EV_ANG, "eV/Å"),
    "dipole_total_debye": (PEER_TOL_DIPOLE_DEBYE, "D"),
    "dipole_debye": (PEER_TOL_DIPOLE_DEBYE, "D"),
    "mulliken_total_charge": (0.05, "e"),
    "mulliken_total_spin": (0.05, "μB"),
    "charges_mulliken": (0.05, "e"),
    "spins_mulliken": (0.05, "μB"),
    "energy_components_hartree": (0.001, "Ha"),
    "energy_components_residual_hartree": (0.001, "Ha"),
}
