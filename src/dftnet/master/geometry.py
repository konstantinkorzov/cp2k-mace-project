"""Task geometry bound to the chain head.

seed = H(prev_id || nonce), so any edit of the previous block changes the
geometry of this task and requires a new DFT: rewriting K blocks costs K runs.
The master builds the coordinates and species itself - the worker only computes
what it was given (audit 5).

The chain directory, the config and the retry count are passed on every call;
nothing here reads module-level state.
"""

import secrets

import numpy as np

from .. import chain
from ..protocol import geometry as generator

GEOMETRY_RETRIES = 5          # how many different seeds to try when generation fails
GEOMETRY_SHIFT = 7919         # seed shift when the same task is reissued
GEOMETRY_MATCH_TOL = 1e-6     # Å: tolerance for submitted vs issued geometry


def issue_geometry(task: dict, chain_dir: str, cfg: dict,
                   retries: int = GEOMETRY_RETRIES) -> dict:
    """Coordinates, species and the seed/nonce/prev_id they came from."""
    n_atoms = int(task["n_atoms"])
    dim = int(task["dim"])
    prev_id = chain.previous_hash(chain_dir, chain.next_seq(chain_dir))

    last_error = None
    nonce = 0
    fixed_nonce = task.get("nonce")
    for _ in range(int(retries)):
        nonce = int(fixed_nonce) if fixed_nonce is not None else secrets.randbits(64)
        seed = chain.geometry_seed(prev_id, nonce)
        try:
            coords = generator.generate_for_seed(seed, n_atoms, dim, cfg)
            species = generator.assign_species(n_atoms, cfg, seed=seed)
            return {
                "coords": np.asarray(coords, dtype=float).tolist(),
                "species": [str(x) for x in species],
                "seed": seed,
                "nonce": nonce,
                "prev_id": prev_id,
            }
        except Exception as e:  # noqa: BLE001
            last_error = e

    raise RuntimeError(f"could not build geometry n={n_atoms}, dim={dim}: {last_error}")


def check_coords(coords, n_atoms: int, min_distance: float) -> tuple[bool, str]:
    """Cheap geometry checks: shape, finiteness, no stuck atoms.

    Blockwise distance minimum: an N x N x 3 matrix for n=10^4 is gigabytes,
    while only the minimum is needed (memory O(block^2), time O(N^2)).
    """
    import numpy as np

    coords = np.asarray(coords, dtype=float)
    if coords.ndim != 2 or coords.shape[1] != 3:
        return False, f"geometry shape {coords.shape}"
    if coords.shape[0] != int(n_atoms):
        return False, f"atom count {coords.shape[0]} != {n_atoms}"
    if not np.isfinite(coords).all():
        return False, "non-finite coordinates"
    if int(n_atoms) >= 2:
        step = 512
        d_min = float("inf")
        for i0 in range(0, int(n_atoms), step):
            a = coords[i0:i0 + step]
            for j0 in range(i0, int(n_atoms), step):
                b = coords[j0:j0 + step]
                d = np.linalg.norm(a[:, None, :] - b[None, :, :], axis=-1)
                if i0 == j0:
                    np.fill_diagonal(d, np.inf)
                m = float(d.min()) if d.size else float("inf")
                if m < d_min:
                    d_min = m
        if d_min < float(min_distance):
            return False, (f"atoms too close: d_min={d_min:.4f} < "
                           f"{min_distance} Å")
    return True, ""
