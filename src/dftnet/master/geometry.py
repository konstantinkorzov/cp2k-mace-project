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
