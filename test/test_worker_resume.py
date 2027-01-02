#!/usr/bin/env python3
"""Worker restart: the unfinished template job survives a stop (offline).

A template run can take tens of minutes; before this the template lived only
in memory and a restarted worker asked for a new draw, losing the CP2K work.
Now the offer and its physics are written atomically before CP2K, the restarted
worker asks the masters whether the saved template is still relevant, drops it
when stale, waits when nobody can confirm, and continues the same CP2K project
from its periodic -RESTART.wfn when relevant. The finished result is persisted
in the outbox before the network submission.

No CP2K, no network: compute/fetch/submit are fakes; run_task is exercised
with fake CP2K and verification functions.

Run: python3 test/test_worker_resume.py
"""

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.protocol import crypto, pq  # noqa: E402
from dftnet.protocol import geometry as draw  # noqa: E402
from dftnet.protocol import template as tpl  # noqa: E402
from dftnet.worker import cp2k_input as ci  # noqa: E402
from dftnet.worker import runner as worker_runner  # noqa: E402
from dftnet.worker.job_store import PendingJob  # noqa: E402
from dftnet.worker.template_client import Outbox, TemplateClient  # noqa: E402

TOTAL = 0
FAILED = 0
BASE = "ab" * 32


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def payable(seed_byte: int) -> str:
    seed = bytes([seed_byte]) * 32
    return crypto.address_v2_from_keys(
        crypto.public_key_from_seed(seed),
        pq.public_from_seed(pq.seed_from_ed25519(seed)))


WORKER = payable(0x22)


def make(nonce: int = 101) -> dict:
    return tpl.make_template(system="Cu", composition={"Cu": 1}, dim=3,
                             n_atoms=4, nonce=nonce, base_id=BASE,
                             worker_address=WORKER)


class Harness:
    """Fakes and counters for one client run."""

    def __init__(self, template: dict, state_path: str,
                 answer=None):
        self.template = template
        self.answer = answer or {"status": "queued"}
        self.state_path = state_path
        self.fetched = 0
        self.computed = []
        self.uploaded = []
        self.submitted = []
        self.cfg_seen = []

    def fetch(self, address):
        self.fetched += 1
        return {"status": "ok", "template": self.template,
                "cfg": {"element": "Cu", "charge": 0, "multiplicity": 1}}

    def compute(self, template, species, points):
        self.computed.append((template, species, points))
        return {"state_path": self.state_path, "energy_ev": -2.0,
                "forces_ev_ang": [[0.0, 0.0, 0.0]] * len(species)}

    def upload_state(self, path):
        self.uploaded.append(path)
        return "ab" * 32

    def submit(self, record):
        self.submitted.append(record)
        answer = self.answer
        if callable(answer):
            answer = answer(record)
        return answer

    def client(self, *, outbox=None, pending=None, relevance=None):
        return TemplateClient(
            worker_address=WORKER, fetch=self.fetch, compute=self.compute,
            upload_state=self.upload_state, submit=self.submit,
            outbox=outbox, pending=pending, check_relevance=relevance,
            set_cfg=self.cfg_seen.append)


class Logger:
    """Minimal logger for run_task."""

    def __init__(self):
        self.lines = []

    def set_phase(self, fraction):
        pass

    def set_patient(self, patient, until=None):
        pass

    def info(self, message, *args, **kwargs):
        self.lines.append(("info", str(message)))

    def warning(self, message, *args, **kwargs):
        self.lines.append(("warning", str(message)))

    def error(self, message, *args, **kwargs):
        self.lines.append(("error", str(message)))

    def exception(self, message, *args, **kwargs):
        self.lines.append(("exception", str(message)))

    def reset(self):
        pass


def job_store_tests(tmp):
    print("--- the unfinished job is persisted atomically ---")
    path = os.path.join(tmp, "job.json")
    template = make()
    cfg = {"element": "Cu", "charge": 0}
    store = PendingJob(path)
    check("an empty store has no job", store.get() is None)
    store.save(template=template, cfg=cfg, master="http://m1:8000",
               worker_address=WORKER)
    again = PendingJob(path)
    saved = again.get()
    check("a new process reads the saved offer and its physics",
          saved and saved["template"] == template and saved["cfg"] == cfg
          and saved["master"] == "http://m1:8000", saved)
    check("no temporary file is left after the atomic write",
          not os.path.exists(path + ".tmp"))
    again.update(attempts=2)
    check("update changes one field and keeps the offer",
          PendingJob(path).get().get("attempts") == 2
          and PendingJob(path).get()["template"] == template)
    again.clear()
    check("clear removes the file and the job",
          not os.path.exists(path) and PendingJob(path).get() is None)
    with open(path, "w", encoding="utf-8") as f:
        f.write("{not json")
    check("a broken job file starts empty, not a crash",
          PendingJob(path).get() is None)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"schema": 99, "template": template}, f)
    check("a job of another schema is ignored",
          PendingJob(path).get() is None)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"schema": 1, "template": {}}, f)
    check("a job without a template hash is ignored",
          PendingJob(path).get() is None)


def client_resume_tests(tmp):
    print("--- a stopped worker resumes the same template ---")
    state = os.path.join(tmp, "state.wfn")
    with open(state, "wb") as f:
        f.write(b"state-bytes")
    template = make(101)
    job_path = os.path.join(tmp, "job-restart.json")
    store = PendingJob(job_path)
    h = Harness(template, state)

    def crash(template, species, points):
        h.computed.append((template, species, points))
        raise RuntimeError("worker was stopped")

    h.compute = crash
    client = TemplateClient(worker_address=WORKER, fetch=h.fetch,
                            compute=h.compute,
                            upload_state=h.upload_state, submit=h.submit,
                            pending=store, set_cfg=h.cfg_seen.append)
    try:
        client.run_once()
        crashed = False
    except RuntimeError:
        crashed = True
    saved = PendingJob(job_path).get()
    check("a stop during CP2K keeps the offer and its physics",
          crashed and saved and saved["template"]["template_hash"]
          == template["template_hash"]
          and saved["cfg"]["element"] == "Cu", saved)

    # A new process: same job file, fresh client. The masters say relevant.
    h2 = Harness(make(999), state)
    relevance_calls = []

    def relevant(tpl_one):
        relevance_calls.append(tpl_one["template_hash"])
        return {"status": "relevant", "relevant": 1, "stale": 0, "checked": 1}

    box = Outbox(os.path.join(tmp, "outbox-resume.json"))
    resumed = TemplateClient(
        worker_address=WORKER, fetch=h2.fetch, compute=h2.compute,
        upload_state=h2.upload_state, submit=h2.submit, outbox=box,
        pending=PendingJob(job_path), check_relevance=relevant,
        set_cfg=h2.cfg_seen.append)
    out = resumed.run_once()
    check("the restarted worker resumes without asking for a new template",
          out.get("status") == "queued" and h2.fetched == 0, (out, h2.fetched))
    check("the masters were asked whether the saved job is still relevant",
          relevance_calls == [template["template_hash"]], relevance_calls)
    check("the resumed run computes the saved template",
          len(h2.computed) == 1
          and h2.computed[0][0]["template_hash"] == template["template_hash"],
          h2.computed)
    check("the geometry is still the draw of the saved template",
          h2.submitted
          and h2.submitted[0]["geometry"]
          == draw.expected_template_geometry(template)[1].tolist())
    check("the physics of the saved offer is restored before CP2K",
          h2.cfg_seen and h2.cfg_seen[-1].get("element") == "Cu",
          h2.cfg_seen)
    check("the finished job is cleared once the result is submitted",
          PendingJob(job_path).get() is None and len(box) == 0)

    print("--- a stale saved job is dropped, not computed ---")
    store = PendingJob(job_path)
    h = Harness(template, state)
    h.compute = crash
    client = TemplateClient(worker_address=WORKER, fetch=h.fetch,
                            compute=h.compute,
                            upload_state=h.upload_state, submit=h.submit,
                            pending=store, set_cfg=h.cfg_seen.append)
    try:
        client.run_once()
    except RuntimeError:
        pass
    fresh = make(555)
    h3 = Harness(fresh, state)
    stale = TemplateClient(
        worker_address=WORKER, fetch=h3.fetch, compute=h3.compute,
        upload_state=h3.upload_state, submit=h3.submit,
        pending=PendingJob(job_path),
        check_relevance=lambda t: {"status": "stale", "reason": "base left",
                                   "reason_code": 4031})
    out = stale.run_once()
    check("a saved job nobody calls relevant is dropped and new work is taken",
          out.get("status") == "queued" and h3.fetched == 1
          and len(h3.computed) == 1
          and h3.computed[0][0]["template_hash"] == fresh["template_hash"]
          and PendingJob(job_path).get() is None, (out, h3.computed))

    print("--- no reachable master: wait, do not compute on a guess ---")
    store = PendingJob(job_path)
    h = Harness(template, state)
    h.compute = crash
    client = TemplateClient(worker_address=WORKER, fetch=h.fetch,
                            compute=h.compute,
                            upload_state=h.upload_state, submit=h.submit,
                            pending=store, set_cfg=h.cfg_seen.append)
    try:
        client.run_once()
    except RuntimeError:
        pass
    verdict = {"status": "unknown"}

    def check_relevance(t):
        return verdict

    h4 = Harness(template, state)
    waiting = TemplateClient(
        worker_address=WORKER, fetch=h4.fetch, compute=h4.compute,
        upload_state=h4.upload_state, submit=h4.submit,
        pending=PendingJob(job_path), check_relevance=check_relevance)
    out = waiting.run_once()
    check("an unconfirmed saved job is kept and CP2K does not start",
          out.get("status") == "unreachable" and out.get("pending")
          and not h4.computed and PendingJob(job_path).get() is not None, out)
    verdict["status"] = "relevant"
    out = waiting.run_once()
    check("once a master confirms relevance the saved job resumes",
          out.get("status") == "queued" and len(h4.computed) == 1
          and h4.fetched == 0 and PendingJob(job_path).get() is None, out)

    print("--- the finished result is in the outbox before the network ---")
    template = make(777)
    h = Harness(template, state, answer={"status": "unreachable"})
    box = Outbox(os.path.join(tmp, "outbox-before.json"))
    job = PendingJob(job_path)
    client = TemplateClient(worker_address=WORKER, fetch=h.fetch,
                            compute=h.compute,
                            upload_state=h.upload_state, submit=h.submit,
                            outbox=box, pending=job)
    out = client.run_once()
    check("a failed submission still leaves the paid result in the outbox",
          len(box) == 1 and job.get() is None
          and out.get("status") == "unreachable" and out.get("kept"), out)
    h2 = Harness(make(778), state, answer={"status": "queued"})
    restarted = TemplateClient(worker_address=WORKER, fetch=h2.fetch,
                               compute=h2.compute,
                               upload_state=h2.upload_state, submit=h2.submit,
                               outbox=Outbox(box.path))
    out = restarted.run_once()
    check("the restarted worker delivers the kept result without CP2K",
          out.get("status") == "queued" and not h2.computed
          and h2.fetched == 0 and len(Outbox(box.path)) == 0,
          (out, h2.computed))

    print("--- the outbox is delivered before a saved job resumes ---")
    h = Harness(make(888), state, answer={"status": "queued"})
    box = Outbox(os.path.join(tmp, "outbox-first.json"))
    record = {"template": template, "geometry": [[0.0, 0.0, 0.0]],
              "species": ["Cu"], "state_path": state}
    box.add(record)
    job = PendingJob(job_path)
    job.save(template=template, cfg={"element": "Cu"},
             master="http://m1:8000", worker_address=WORKER)
    called = {"resume": 0}

    def would_resume(t):
        called["resume"] += 1
        return {"status": "relevant"}

    client = TemplateClient(
        worker_address=WORKER, fetch=h.fetch, compute=h.compute,
        upload_state=h.upload_state, submit=h.submit, outbox=box,
        pending=job, check_relevance=would_resume)
    out = client.run_once()
    check("a kept result is delivered before the saved job is touched",
          out.get("status") == "queued" and called["resume"] == 0
          and not h.computed, (out, called, h.computed))
    check("the saved job of a template already in the outbox is cleared",
          job.get() is None)


def run_task_resume_tests(tmp):
    print("--- run_task resumes from the killed run's -RESTART.wfn ---")
    coords = [[0.0, 0.0, 0.0], [2.5, 0.0, 0.0]]
    out_dir = os.path.join(tmp, "resume", "Cu")
    os.makedirs(out_dir, exist_ok=True)
    cfg = {"element": "Cu", "composition": {"Cu": 1},
           "potential": "GTH-PBE-q11", "charge": 0, "multiplicity": 1,
           "output_dir": out_dir, "hartree_to_ev": 27.211,
           "hartree_bohr_to_ev_ang": 51.422, "cp2k_timeout_sec": 60,
           "verbose_cp2k": False,
           "scf_stats_file": os.path.join(tmp, "resume", "stats.jsonl")}
    struct_id = "tresume"
    project = worker_runner.cp2k_runner.project_name(
        coords, 2, struct_id, cfg)
    state = os.path.join(out_dir, f"{project}-RESTART.wfn")
    with open(state, "wb") as f:
        f.write(b"partial-wavefunction")
    calls = []
    orig_run = worker_runner.cp2k_runner.run_dft_for_single_structure
    orig_verify = worker_runner.cp2k_verify.verify_state_from_wfn

    def fake_run(coords, n_atoms, dim, struct_id, cfg, **kw):
        calls.append(dict(kw))
        return {"energy_ev": -2.5, "energy_hartree": -0.09,
                "forces_ev_ang": [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]],
                "gap": 0.8, "mag": 0.0, "elapsed": 0.01, "hash": "h",
                "cell_size": 12.0, "cached": False,
                "scf_converged": True, "scf_steps": 7,
                "wfn_path": state}

    worker_runner.cp2k_runner.run_dft_for_single_structure = fake_run
    worker_runner.cp2k_verify.verify_state_from_wfn = (
        lambda coords, path, cfg, **kw: {"ok": True})
    try:
        task = {"struct_id": struct_id, "n_atoms": 2, "dim": 3,
                "geometry": coords, "species": ["Cu", "Cu"], "seed": None}
        logger = Logger()
        cancel = threading.Event()
        cancel.deadline_at = time.monotonic() + 100.0
        cancel.deadline_expired = False
        ok, data = worker_runner.run_task(task, cfg, logger, cancel=cancel)
        check("a partial state is found and used as the restart state",
              ok and calls and calls[0].get("restart_wfn") == state
              and calls[0].get("force_recompute") is True,
              (ok, calls[:1], data))
        check("the resume is announced in the log",
              any("resuming from the saved state" in msg
                  for kind, msg in logger.lines), logger.lines[:5])

        print("--- a complete cached result wins over the partial state ---")
        result_json = os.path.join(out_dir, f"{project}.json")
        with open(result_json, "w", encoding="utf-8") as f:
            json.dump({"props_version": worker_runner.cp2k_runner.PROPS_VERSION,
                       "wfn_path": state}, f)
        calls.clear()
        ok, data = worker_runner.run_task(task, cfg, Logger(), cancel=cancel)
        check("with a complete cache the run is not told to restart",
              ok and calls and calls[0].get("restart_wfn") is None,
              (ok, calls[:1]))
    finally:
        worker_runner.cp2k_runner.run_dft_for_single_structure = orig_run
        worker_runner.cp2k_verify.verify_state_from_wfn = orig_verify


def missing_element_dir_tests(tmp):
    print("--- a new element from another master gets its work directory ---")
    results_root = os.path.join(tmp, "other_master_results")
    task_cfg = {"element": "Fe", "potential": "GTH-PBE-q16",
                "species": ["Fe", "Fe"], "composition": {"Fe": 1},
                "charge": 0, "multiplicity": 1}
    local = worker_runner._local_cfg(task_cfg, tmp, results_root,
                                     worker_cfg={"cp2k": {}})
    fe_dir = os.path.join(results_root, "Fe")
    check("_local_cfg creates results/<element> for a new element",
          os.path.isdir(fe_dir) and local.get("output_dir") == fe_dir,
          (local.get("output_dir"), os.path.isdir(fe_dir)))
    deep_inp = os.path.join(tmp, "deep", "nested", "proj.inp")
    ci.write_cp2k_input(
        deep_inp, "proj", [[0.0, 0.0, 0.0], [2.5, 0.0, 0.0]],
        {"element": "Fe", "species": ["Fe", "Fe"],
         "output_dir": os.path.dirname(deep_inp), "hartree_to_ev": 27.211},
        max_scf=2)
    check("write_cp2k_input creates a missing directory itself",
          os.path.isfile(deep_inp))


def restart_print_tests(tmp):
    print("--- periodic wavefunction dumps ---")
    coords = [[0.0, 0.0, 0.0], [2.5, 0.0, 0.0]]
    base = {"element": "Cu", "species": ["Cu", "Cu"],
            "output_dir": tmp, "hartree_to_ev": 27.211}
    plain = ci.render_cp2k_input("p", coords, base, max_scf=10)
    check("without the option the input is unchanged (no &RESTART block)",
          "&RESTART" not in plain)
    tuned = ci.render_cp2k_input("p", coords,
                                 dict(base, restart_each_scf=7), max_scf=10)
    check("restart_each_scf adds a periodic &SCF/&PRINT/&RESTART dump",
          "&RESTART ON" in tuned and "QS_SCF 7" in tuned
          and tuned.index("&RESTART ON") < tuned.index("&END SCF")
          < tuned.index("&XC"), tuned)

    task_cfg = {"element": "Cu", "potential": "GTH-PBE-q11",
                "species": ["Cu", "Cu"], "composition": {"Cu": 1},
                "charge": 0, "multiplicity": 1}
    local = worker_runner._local_cfg(task_cfg, tmp, tmp)
    check("the worker dumps the state more often than CP2K's default",
          local.get("restart_each_scf")
          == worker_runner.LOCAL_RESTART_EACH_SCF
          and worker_runner.LOCAL_RESTART_EACH_SCF > 0, local)
    edited = worker_runner._local_cfg(
        task_cfg, tmp, tmp, worker_cfg={"cp2k": {"restart_each_scf": 4}})
    check("worker.json can change the dump interval",
          edited.get("restart_each_scf") == 4, edited)


def launcher_tests(tmp):
    print("--- worker launch mode and CPU threads ---")
    run = worker_runner.cp2k_runner
    from dftnet.worker import cp2k_run as cp2k_run_mod
    cores = max(1, cp2k_run_mod._cpu_count())
    base = {"cp2k_cmd": "cp2k", "mpi_ranks": 1, "omp_threads": 0,
            "launcher": "auto"}
    check("auto with one rank runs cp2k directly and uses all cores",
          run.cp2k_argv(dict(base)) == ["cp2k"]
          and run.cp2k_threads(dict(base)) == cores,
          (run.cp2k_argv(dict(base)), run.cp2k_threads(dict(base)), cores))
    four = dict(base, mpi_ranks=4)
    check("auto with 4 ranks wraps cp2k in mpirun -np 4",
          run.cp2k_argv(four) == ["mpirun", "-np", "4", "cp2k"],
          run.cp2k_argv(four))
    check("auto threads are available cores / ranks",
          run.cp2k_threads(four) == max(1, cores // 4),
          (cores, run.cp2k_threads(four)))
    srun = dict(base, mpi_ranks=4, omp_threads=2, launcher="srun")
    check("srun gets explicit ranks and cpus-per-task",
          run.cp2k_argv(srun)
          == ["srun", "-n", "4", "--cpus-per-task", "2", "cp2k"],
          run.cp2k_argv(srun))
    check("OMP_NUM_THREADS follows the explicit thread count",
          run.cp2k_env(srun).get("OMP_NUM_THREADS") == "2",
          run.cp2k_env(srun).get("OMP_NUM_THREADS"))
    mpi = dict(base, mpi_ranks=3, launcher="mpirun")
    check("the mpirun launcher uses -np ranks",
          run.cp2k_argv(mpi) == ["mpirun", "-np", "3", "cp2k"],
          run.cp2k_argv(mpi))
    legacy = dict(base, cp2k_cmd="srun -n 8 cp2k")
    check("a command that already has a launcher is not wrapped twice",
          run.cp2k_argv(legacy) == ["srun", "-n", "8", "cp2k"],
          run.cp2k_argv(legacy))
    try:
        run.cp2k_argv(dict(base, launcher="bogus"))
        bad_ok = False
    except ValueError:
        bad_ok = True
    check("an unknown launcher is refused", bad_ok)

    print("--- launcher and threads come from worker.json / env ---")
    task_cfg = {"element": "Cu", "potential": "GTH-PBE-q11",
                "species": ["Cu", "Cu"], "composition": {"Cu": 1},
                "charge": 0, "multiplicity": 1}
    local = worker_runner._local_cfg(
        task_cfg, tmp, tmp, worker_cfg={"cp2k": {"launcher": "srun",
                                                 "omp_threads": 3,
                                                 "mpi_ranks": 2}})
    check("worker.json execution fields reach the run config",
          local.get("launcher") == "srun" and local.get("omp_threads") == 3
          and local.get("mpi_ranks") == 2, local)
    saved = os.environ.get("WORKER_LAUNCHER")
    os.environ["WORKER_LAUNCHER"] = "mpirun"
    try:
        picked = worker_runner._local_cfg(
            task_cfg, tmp, tmp, worker_cfg={"cp2k": {"launcher": "srun"}})
    finally:
        if saved is None:
            os.environ.pop("WORKER_LAUNCHER", None)
        else:
            os.environ["WORKER_LAUNCHER"] = saved
    check("WORKER_LAUNCHER overrides worker.json",
          picked.get("launcher") == "mpirun", picked)


def background_refresh_tests():
    print("--- masters are refreshed in the background during a long run ---")
    from dftnet.worker import masters as worker_masters

    class Log:
        def __init__(self):
            self.warnings = []

        def warning(self, message, *args, **kwargs):
            self.warnings.append(str(message))

    log = Log()
    calls = []

    def refresh():
        calls.append(time.time())
        if len(calls) == 1:
            raise RuntimeError("gossip failed")

    job = worker_masters.BackgroundRefresh(refresh, 0.05, log)
    job.start()
    deadline = time.time() + 2.0
    while time.time() < deadline and job.runs < 2:
        time.sleep(0.02)
    job.close()
    runs_after = job.runs
    seen = len(calls)
    time.sleep(0.15)
    check("the background refresh runs during the long run",
          runs_after >= 2 and seen >= 2, (runs_after, seen))
    check("a refresh failure is logged, not fatal and retried",
          runs_after >= 2
          and any("Masters refresh during the run failed" in w
                  for w in log.warnings), log.warnings)
    check("close() stops the thread and makes no further calls",
          len(calls) == seen, (len(calls), seen))


def quarantine_tests():
    print("--- dead masters: exponential quarantine and removal ---")
    from dftnet.worker import masters as wm

    old_fails = wm.MASTER_QUARANTINE_FAILS
    old_sched = wm.MASTER_QUARANTINE_SCHEDULE
    old_allowed = wm.netpolicy.fetch_allowed
    wm._MASTER_STATE.clear()
    wm._REMOVED.clear()
    wm.MASTER_QUARANTINE_FAILS = 3
    wm.MASTER_QUARANTINE_SCHEDULE = (300, 600, 1200, 3600, 5200, 10400)
    wm.netpolicy.fetch_allowed = lambda url: True

    class Resp:
        def __init__(self, status):
            self.status_code = status

        def json(self):
            return {}

    class Http:
        def __init__(self):
            self.dead = {"http://dead:8000"}
            self.calls = []

        def get(self, url, params=None, timeout=None, allow_redirects=False,
                **kw):
            self.calls.append((url, timeout))
            if url.endswith("/chain/height"):
                if any(url.startswith(d) for d in self.dead):
                    raise OSError("connection timed out")
                return Resp(200)
            return Resp(404)

    class Log:
        def __init__(self):
            self.warnings = []
            self.infos = []

        def warning(self, message, *args, **kwargs):
            self.warnings.append(str(message))

        def info(self, message, *args, **kwargs):
            self.infos.append(str(message))

    masters = ["http://good:8000", "http://dead:8000"]
    http = Http()
    log = Log()
    try:
        for _ in range(3):
            wm.refresh_masters(masters, log, http)
        st = wm._MASTER_STATE["http://dead:8000"]
        check("3 failed pings quarantine for 300 s (level 1)",
              wm.is_quarantined("http://dead:8000")
              and not wm.is_quarantined("http://good:8000")
              and wm.usable_masters(masters) == ["http://good:8000"]
              and st.get("level") == 1
              and 0 < st["down_until"] - time.time() <= 300
              and any("quarantined for 300 s" in w for w in log.warnings),
              (st, log.warnings))
        http.calls.clear()
        wm.refresh_masters(masters, log, http)
        pings = [u for u, _t in http.calls if u.endswith("/chain/height")]
        check("a quarantined master is not pinged",
              not any("dead" in u for u in pings)
              and any("good" in u for u in pings), pings)
        check("no per-cycle 'Masters did not answer' line",
              not any("Masters did not answer" in m for m in log.infos),
              log.infos)

        schedule = (300, 600, 1200, 3600, 5200, 10400)
        for level, wait in enumerate(schedule[1:], start=2):
            st["down_until"] = time.time() - 1
            wm.refresh_masters(masters, log, http)
            st = wm._MASTER_STATE["http://dead:8000"]
            check(f"failed trial escalates to level {level}: {wait} s",
                  st.get("level") == level
                  and 0 < st["down_until"] - time.time() <= wait
                  and any(f"quarantined for {wait} s" in w
                          for w in log.warnings),
                  (level, st, log.warnings[-3:]))
        st["down_until"] = time.time() - 1
        wm.refresh_masters(masters, log, http)
        check("after the last round the master is removed from the list",
              "http://dead:8000" not in masters
              and "http://good:8000" in masters
              and "http://dead:8000" not in wm._MASTER_STATE
              and any("removed from the server list" in w
                      for w in log.warnings)
              and not wm.usable_masters(masters) == [],
              (masters, log.warnings[-2:]))
        check("a removed master is not re-added by gossip",
              "http://dead:8000" in wm._REMOVED)

        # A master that answers at its trial is cleared, not removed.
        masters2 = ["http://good:8000", "http://flaky:8000"]
        http.dead = {"http://flaky:8000"}
        for _ in range(3):
            wm.refresh_masters(masters2, log, http)
        st2 = wm._MASTER_STATE["http://flaky:8000"]
        check("a second dead master starts its own 300 s quarantine",
              wm.is_quarantined("http://flaky:8000")
              and st2.get("level") == 1, st2)
        http.dead.discard("http://flaky:8000")
        st2["down_until"] = time.time() - 1
        wm.refresh_masters(masters2, log, http)
        check("a recovered master clears its counter and level",
              not wm.is_quarantined("http://flaky:8000")
              and wm._MASTER_STATE["http://flaky:8000"]["fails"] == 0
              and wm._MASTER_STATE["http://flaky:8000"]["level"] == 0
              and wm.usable_masters(masters2) == masters2,
              wm._MASTER_STATE.get("http://flaky:8000"))

        # A failed registration (refused port, NewConnectionError - a dead
        # server or a host behind NAT) advances the same ladder as a ping.
        from dftnet.core import quarantine as q
        refused = (
            "_PinnedHTTPConnectionPool(host='213.189.219.243', port=8000): "
            "Max retries exceeded with url: /secure/hello (Caused by "
            "NewConnectionError(\"_PinnedHTTPConnection(host="
            "'213.189.219.243', port=8000): Failed to establish a new "
            "connection: [Errno 111] Connection refused\"))")
        check("a refused connection is recognised as no answer",
              q.is_no_response(refused)
              and q.short_reason(refused) == "connection refused",
              q.short_reason(refused))
        reg = ["http://213.189.219.243:8000", "http://good:8000"]
        log.warnings.clear()
        last = {}
        for _ in range(3):
            last = wm.note_failure(reg[0], log,
                                   reason=q.short_reason(refused))
        check("3 failed registrations quarantine a refused master for 300 s",
              last.get("quarantined") and last.get("level") == 1
              and last.get("wait") == 300
              and wm.is_quarantined(reg[0])
              and wm.usable_masters(reg) == [reg[1]]
              and any("connection refused" in w and "300 s" in w
                      for w in log.warnings),
              (last, log.warnings[-2:]))
        http.calls.clear()
        wm.dedupe_masters(list(reg), log, http)
        hello_urls = [u for u, _t in http.calls if u.endswith("/secure/hello")]
        check("a quarantined master is not probed with /secure/hello",
              not any("213.189" in u for u in hello_urls), hello_urls)
        pol = "http://private:8000"
        log.warnings.clear()
        pres = wm.note_policy_refusal(
            pol, log, reason="HTTP 403: Private worker policy")
        check("a private-worker 403 backs off for an hour and logs once",
              pres.get("quarantined") is True
              and pres.get("wait") == wm.POLICY_REFUSAL_SEC
              and wm.is_quarantined(pol)
              and wm.usable_masters(["http://good:8000", pol])
              == ["http://good:8000"]
              and sum("Private worker policy" in w
                      for w in log.warnings) == 1,
              (pres, log.warnings[-2:]))
        pres2 = wm.note_policy_refusal(
            pol, log, reason="HTTP 403: Private worker policy")
        check("a repeated policy refusal does not spam the log",
              pres2.get("changed") is False
              and sum("Private worker policy" in w
                      for w in log.warnings) == 1,
              log.warnings)
        wm.note_success(pol, log)
        check("a success clears a policy refusal cooldown",
              not wm.is_quarantined(pol)
              and wm.usable_masters([pol]) == [pol],
              wm._MASTER_STATE.get(pol))

        check("a registration success clears the quarantine",
              wm.note_success(reg[0], log)
              and not wm.is_quarantined(reg[0])
              and wm.usable_masters(reg) == reg,
              wm._MASTER_STATE.get(reg[0]))
    finally:
        wm.MASTER_QUARANTINE_FAILS = old_fails
        wm.MASTER_QUARANTINE_SCHEDULE = old_sched
        wm.netpolicy.fetch_allowed = old_allowed
        wm._MASTER_STATE.clear()
        wm._REMOVED.clear()

def fast_timeout_tests(tmp):
    print("--- state upload fails fast on an unreachable master ---")
    from dftnet.transport.client import (
        TICKET_TIMEOUT,
        SecureClient,
        SecureResponse,
    )

    sc = SecureClient(b"k" * 32, os.path.join(tmp, "trust-fast.json"))
    seen = {}

    class TicketResp:
        status_code = 200
        content = b'{"ticket":"t1"}'

        def json(self):
            return {"ticket": "t1"}

        def raise_for_status(self):
            pass

    def fake_request(method, url, params=None, json_body=None, body=None,
                     timeout=None):
        seen["timeout"] = timeout
        return TicketResp()

    sc.request = fake_request

    class PostHttp:
        def __init__(self):
            self.timeout = None

        def post(self, url, params=None, json=None, data=None, timeout=None,
                 headers=None, allow_redirects=None):
            self.timeout = timeout
            sha = "ab" * 32
            return SecureResponse(200, (
                '{"sha256":"' + sha + '"}').encode("utf-8"))

    sc._http = PostHttp()
    res = sc.upload_state(
        "http://127.0.0.1:8000",
        {"worker_id": "w1", "session": "s1", "struct_id": "t1"},
        io.BytesIO(b"state"), timeout=1800)
    check("the ticket request uses the short 5 s timeout",
          0 < float(seen.get("timeout") or 0) <= TICKET_TIMEOUT,
          seen)
    check("the state stream has a short connect timeout and a long read",
          isinstance(sc._http.timeout, tuple)
          and 0 < sc._http.timeout[0] <= TICKET_TIMEOUT
          and sc._http.timeout[1] == 1800,
          sc._http.timeout)
    check("the upload still returns the 200 answer", res.status_code == 200)


def restart_guard_tests(tmp):
    """A restart WFN that CP2K cannot read must not poison the ladder."""
    print("--- restart state guards ---")
    from dftnet.worker import cp2k as cp2k_mod
    from dftnet.worker import cp2k_input
    empty = os.path.join(tmp, "empty.wfn")
    with open(empty, "wb"):
        pass
    good = os.path.join(tmp, "good.wfn")
    with open(good, "wb") as f:
        f.write(b"wfn")
    check("a 0-byte WFN is not usable",
          cp2k_mod.wfn_usable(empty) is False)
    check("a missing WFN is not usable",
          cp2k_mod.wfn_usable(os.path.join(tmp, "no.wfn")) is False)
    check("a non-empty WFN is usable", cp2k_mod.wfn_usable(good) is True)
    bad_out = os.path.join(tmp, "bad.out")
    with open(bad_out, "w", encoding="utf-8") as f:
        f.write(" * [ABORT] * Wrong ncol value qs_mo_methods.F:105\n")
    ok_out = os.path.join(tmp, "ok.out")
    with open(ok_out, "w", encoding="utf-8") as f:
        f.write("SCF run converged in 26 steps\n")
    check("a restart-read abort is recognised",
          cp2k_mod._restart_read_failed(bad_out) is True)
    check("a normal failure is not a restart-read abort",
          cp2k_mod._restart_read_failed(ok_out) is False)
    cfg = {"scf_solver": "SMEAR", "smear_temperature": 3000.0,
           "mix_method": "DIRECT_P_MIXING", "mix_alpha": 0.05,
           "multiplicity": 17}
    block = cp2k_input._scf_solver_block(cfg, 4)
    check("auto ADDED_MOS uses all MOs for smearing (-1)",
          "ADDED_MOS -1" in block, block[:300])
    saved = worker_runner.cp2k_runner.cp2k_version
    try:
        worker_runner.cp2k_runner.cp2k_version = lambda cfg: "2026.2"
        check("the smearing ladder is off on CP2K 2026.2",
              worker_runner._smear_prep_supported({}) is False)
        worker_runner.cp2k_runner.cp2k_version = lambda cfg: "2024.3"
        check("the smearing ladder stays on for CP2K 2024.3",
              worker_runner._smear_prep_supported({}) is True)
        worker_runner.cp2k_runner.cp2k_version = lambda cfg: "unknown"
        check("an unknown version keeps the old ladder",
              worker_runner._smear_prep_supported({}) is True)
    finally:
        worker_runner.cp2k_runner.cp2k_version = saved


def main():
    tmp = tempfile.mkdtemp(prefix="worker_resume_")
    try:
        job_store_tests(tmp)
        client_resume_tests(tmp)
        run_task_resume_tests(tmp)
        missing_element_dir_tests(tmp)
        restart_print_tests(tmp)
        launcher_tests(tmp)
        background_refresh_tests()
        quarantine_tests()
        fast_timeout_tests(tmp)
        restart_guard_tests(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
