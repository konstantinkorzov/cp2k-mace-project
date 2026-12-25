# src/worker - independent worker

Entry point: `python3 src/worker/template_worker.py --name worker1
--reward-address dft1... --master http://HOST:8000` (several `--master`
allowed). The worker needs only a payable address: it opens no wallet and asks
no password. The registration proves its NODE key (the transport identity), not
the address key. A wallet mode (`--wallet` with `WORKER_PASSWORD`) proves
ownership of the payout address.

Optional element filter: `--element-filter Cu` (or env
`WORKER_ELEMENT_FILTER`) makes the worker take only templates of that element.
The filter travels as the optional `only_element` field of `/get-template`; a
master of another element answers busy (the worker tries the next master) and
an old master that ignores the field is refused locally before CP2K. Omitted or
empty means any element - the old behaviour; old workers never send the field.
The panel's Worker tab has the same select at the top (default: the element
shown in the master panel).

Worker-local settings live in `src/worker.json` (`--config` for another file):
CP2K command, MPI/OMP, print level, SCF limit, timeouts, data directory and
the results directory. The worker NEVER reads the master's `config.json`, and
the master never reads `worker.json`; env (`CP2K_CMD`, `WORKER_*`) wins over
the file.

- `template_worker.py` - asks masters for a template, computes the draw, uploads
  the state and submits the result; a persistent outbox lets it deliver the same
  result to another master without recomputation. The master still recomputes
  the numbers from the state. Every `PEER_REFRESH_SEC` the worker pings its
  masters, learns new ones via `get_masters` (or `/peers` on older nodes), and
  includes the live addresses in the `masters` field of
  `/submit-template-result`; the master stores them as candidates and its
  gossip loop verifies each with a signed hello.
- `worker-cli.py` - the worker's TOFU book (`results/worker_trust.json`):
  `trust list`, `trust rekey --url URL [--confirm]`. A rebuilt master has a new
  node key; the operator sees the old/new pair and confirms the re-pin. The
  running worker reloads the file and drops a stale hello cache without a
  restart. The panel's Worker tab exposes the same list and re-pin button.

The worker neither creates nor changes the geometry: it is the draw of the
template seed, and the shared `cp2k`/`cp2k_verify` modules reproduce it on the
master.

Before uploading, the worker repeats the master's 3-step stationarity check
locally (`cp2k_verify.verify_state_from_wfn`); on failure it continues the SCF
from the same state with `eps_scf/10` and `max_scf*2` (one retry), then submits
only a state that passes. There is no SCF step limit: the template deadline
(projection) and the stall/divergence guards stop a run; after a WFN restart
the projection has a 15-step grace. A flat residual tail is not treated as divergence (only
a growing one is). A state that still fails is reported as an SCF failure, so
the master requeues the task instead of rejecting the upload.

Local stopping policy: `cp2k.template_deadline_sec` in `worker.json` (default
5400 s since v32 - the 600 Ry / pad 5 profile costs ~2.8x the v31 grid;
env `WORKER_TEMPLATE_DEADLINE` wins; editable in the panel Worker tab)
bounds one template run, including the local 3-step check. Every 5 SCF steps
(5, 10, 15, ...) the worker re-extrapolates the average log-decay of the
convergence measure from the first step to the current one to `eps_scf`; if the
projected finish (remaining SCF steps plus the 3 check steps) exceeds the
deadline, it cancels early (`reason=estimate`) instead of spending the
remaining time on a run that cannot be submitted. A non-falling average is left
to the stall/plateau guard, since the OT SD phase can wobble before DIIS
resumes.
