# src/worker - independent worker

Entry point: `python3 src/worker/worker.py --name worker1 --reward-address dft1...
--master http://HOST:8000` (several `--master` allowed). The worker needs only a
payable address: it opens no wallet and asks no password. The registration
proves its NODE key (the transport identity), not the address key - exactly like
a mining pool that pays the address it is given. The legacy `--wallet` path
(with `WORKER_PASSWORD`) still proves ownership of the address.

Worker-local settings live in `src/worker.json` (`--config` for another file):
CP2K command, MPI/OMP, print level, SCF limit, timeouts, data directory and
the results directory. The worker NEVER reads the master's `config.json`, and
the master never reads `worker.json`; env (`CP2K_CMD`, `WORKER_*`) wins over
the file.

- `worker.py` - polls masters in a circle, computes the issued geometry, submits
  the state and the result. It is the only side that distrusts the master: the
  numbers are recomputed by the master anyway.
- `worker_stub.py` - a stub that "submits a deliberately wrong result", used to
  test acceptance.

The worker neither creates nor changes the geometry: it comes in the task (the
`prev_id`/`nonce` pair), and `cp2k_runner` lives in the `src/` root and is
shared with the master - otherwise the numbers would not reproduce on
acceptance.

Before uploading, the worker repeats the master's 3-step stationarity check
locally (`cp2k_verify.verify_state_from_wfn`); on failure it continues the SCF
from the same state with `eps_scf/10` and `max_scf*2` (one retry), then submits
only a state that passes. A run that exhausts `max_scf` is continued from its
state with `max_scf*2`; a flat residual tail is not treated as divergence (only
a growing one is). A state that still fails is reported as an SCF failure, so
the master requeues the task instead of rejecting the upload.
