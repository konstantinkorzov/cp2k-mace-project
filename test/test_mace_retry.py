#!/usr/bin/env python3
"""MACE pipeline: pause/resume, crash resume from -RESTART.wfn, retry ladder.

No CP2K/MACE/torch: the control files, the solver ladder (with a fake
compute_final_dft), the SCF-not-converged rule and the retry state updates
are checked directly.

Run: python3 test/test_mace_retry.py
"""

import json
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PIPE = os.path.join(ROOT, "mace_pipeline")
sys.path[:0] = [PIPE, os.path.join(ROOT, "src"), ROOT]

import mace_control  # noqa: E402
import final_dft  # noqa: E402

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


def test_control():
    print("--- pause flag and retry queue ---")
    with tempfile.TemporaryDirectory() as tmp:
        path = mace_control.pause_path(tmp, "Fe/2")
        check("the pause flag name is file-name-safe",
              os.path.basename(path) == "mace_pause_Fe_2.flag",
              os.path.basename(path))
        check("not paused by default",
              not mace_control.is_paused_path(path)
              and mace_control.wait_if_paused(path, log=lambda _s: None) == 0.0)
        check("set_paused(True) creates the flag",
              mace_control.set_paused(tmp, "Fe/2", True) is True
              and os.path.isfile(path))
        check("wait_if_paused returns at once when not paused",
              mace_control.wait_if_paused(os.path.join(tmp, "none.flag"),
                                          log=lambda _s: None) == 0.0)
        # A resume in another thread must release the wait.
        def resume_later():
            time.sleep(0.3)
            mace_control.set_paused(tmp, "Fe/2", False)
        th = threading.Thread(target=resume_later)
        th.start()
        t0 = time.time()
        waited = mace_control.wait_if_paused(path, log=lambda _s: None, poll=0.05)
        th.join()
        check("wait_if_paused blocks until the flag is removed",
              waited >= 0.2 and time.time() - t0 >= 0.2 and not os.path.isfile(path),
              f"waited={waited}")
        check("set_paused(False) on a missing flag is harmless",
              mace_control.set_paused(tmp, "Fe/2", False) is False)

        rpath = mace_control.retry_path(tmp, "Fe/2")
        check("the retry request name is file-name-safe",
              os.path.basename(rpath) == "mace_retry_Fe_2.json",
              os.path.basename(rpath))
        check("the first request is stored",
              mace_control.request_retry(tmp, "Fe/2", [9]) == [9]
              and mace_control.pending_retry_sizes(rpath) == [9])
        check("a second request is merged and de-duplicated",
              mace_control.request_retry(tmp, "Fe/2", [13, 9]) == [9, 13]
              and mace_control.pending_retry_sizes(rpath) == [9, 13])
        check("take_retry_requests drains the queue once",
              mace_control.take_retry_requests(rpath) == [9, 13]
              and not os.path.exists(rpath)
              and mace_control.take_retry_requests(rpath) == [])
        with open(rpath, "w", encoding="utf-8") as f:
            f.write("{broken")
        check("a corrupt request file is ignored and removed",
              mace_control.take_retry_requests(rpath) == []
              and not os.path.exists(rpath))


class FakeCp2k:
    """Stand-in for dftnet.worker.cp2k.run_dft_for_single_structure."""

    def __init__(self, result):
        self.result = result
        self.calls = []

    def __call__(self, coords, n_atoms, dim, struct_id, cfg, **kw):
        self.calls.append({"cfg": dict(cfg), "kw": dict(kw)})
        return dict(self.result)


def test_nonconverged_is_failure():
    print("--- a non-converged SCF is not a final result ---")
    try:
        import dftnet.worker.cp2k as cp2k_worker
    except Exception as e:  # noqa: BLE001
        print(f"  SKIP dftnet not importable: {e}")
        return
    orig = cp2k_worker.run_dft_for_single_structure
    with tempfile.TemporaryDirectory() as tmp:
        try:
            cp2k_worker.run_dft_for_single_structure = FakeCp2k({
                "scf_converged": False, "scf_steps": 200, "rc": 0,
                "energy_ev": -10.0, "forces_ev_ang": [[0.0, 0.0, 0.0]],
                "wfn_path": None, "mag": 0.0,
            })
            data = final_dft.compute_final_dft(
                [[0.0, 0.0, 0.0]], ["Cu"], 2, "Cu", tmp, max_atoms=12)
            check("ok is False when the SCF did not converge",
                  isinstance(data, dict) and data.get("ok") is False
                  and data.get("scf_converged") is False,
                  str(data)[:200])
            check("the error names the missing convergence",
                  "did not converge" in str((data or {}).get("error")),
                  str((data or {}).get("error")))
            with open(os.path.join(tmp, "final_n1.json"), encoding="utf-8") as f:
                cached = json.load(f)
            check("the failure is cached with the rung label",
                  cached.get("ok") is False and cached.get("rung") == "consensus")

            cp2k_worker.run_dft_for_single_structure = FakeCp2k({
                "scf_converged": True, "scf_steps": 12, "rc": 0,
                "energy_ev": -10.0, "forces_ev_ang": [[0.0, 0.0, 0.0]],
                "wfn_path": None, "mag": 0.0,
            })
            ok = final_dft.compute_final_dft(
                [[0.0, 0.0, 0.0]], ["Cu"], 2, "Cu", tmp, max_atoms=12,
                force_recompute=True, rung="restart_full_all")
            check("a converged run is ok and carries scf_converged/rung",
                  isinstance(ok, dict) and ok.get("ok") is True
                  and ok.get("scf_converged") is True
                  and ok.get("rung") == "restart_full_all",
                  str(ok)[:200])
        finally:
            cp2k_worker.run_dft_for_single_structure = orig


def test_existing_wfn_resume():
    print("--- crash resume: the state left by the interrupted run ---")
    try:
        import dftnet.worker.cp2k as cp2k_worker
    except Exception as e:  # noqa: BLE001
        print(f"  SKIP dftnet not importable: {e}")
        return
    with tempfile.TemporaryDirectory() as tmp:
        coords = [[0.0, 0.0, 0.0], [2.3, 0.0, 0.0]]
        cfg = final_dft.worker_cfg("Cu", ["Cu", "Cu"], 1, tmp)
        project = cp2k_worker.project_name(coords, 2, "mace_n2", cfg)
        main = os.path.join(tmp, project + "-RESTART.wfn")
        bak = main + ".bak-1"
        check("no state file -> no resume path",
              final_dft.existing_wfn(coords, ["Cu", "Cu"], 1, "Cu", tmp, 2) is None)
        with open(bak, "w") as f:
            f.write("good state")
        check("a usable .bak-1 is taken",
              final_dft.existing_wfn(coords, ["Cu", "Cu"], 1, "Cu", tmp, 2) == bak)
        open(main, "w").close()  # killed CP2K: 0-byte main state
        check("an empty main file is skipped in favour of the backup",
              final_dft.existing_wfn(coords, ["Cu", "Cu"], 1, "Cu", tmp, 2) == bak)
        with open(main, "w") as f:
            f.write("state")
        check("the main state wins when usable",
              final_dft.existing_wfn(coords, ["Cu", "Cu"], 1, "Cu", tmp, 2) == main)


def test_retry_ladder():
    print("--- retry ladder: order, overrides and the written result ---")
    names = [s["name"] for s in final_dft.RETRY_LADDER]
    check("the ladder starts by continuing from the failed state",
          names[0] == "restart_full_all"
          and final_dft.RETRY_LADDER[0].get("restart") is True)
    check("the ladder contains CG, smearing preparation and finalize",
          "ot_cg_full_all" in names and "smear_prepare" in names
          and "smear_finalize" in names)
    check("every rung is bounded in steps and time",
          all(s.get("max_scf") and s.get("timeout_sec")
              for s in final_dft.RETRY_LADDER))
    check("FULL_ALL preconditioner is used by a rung",
          any((s.get("overrides") or {}).get("ot_preconditioner") == "FULL_ALL"
              for s in final_dft.RETRY_LADDER))
    check("the smearing rung is a preparation, not a result",
          next(s for s in final_dft.RETRY_LADDER
               if s["name"] == "smear_prepare").get("preparation") is True)
    check("finalize requires the smeared wavefunction",
          next(s for s in final_dft.RETRY_LADDER
               if s["name"] == "smear_finalize").get("requires_wfn") is True)

    orig_compute = final_dft.compute_final_dft
    orig_prep = final_dft._prepare_wfn
    orig_exist = final_dft.existing_wfn
    try:
        with tempfile.TemporaryDirectory() as tmp:
            coords = [[0.0, 0.0, 0.0], [2.3, 0.0, 0.0]]
            calls = []
            preps = []
            events = []

            def fake_compute(coords_, species_, mult_, element_, out_dir, **kw):
                rung = kw.get("rung")
                calls.append({"rung": rung, "kw": kw})
                wfn = os.path.join(out_dir, f"wfn_{rung}")
                with open(wfn, "w") as f:
                    f.write("state")
                if rung == "smear_finalize":
                    return {"ok": True, "n": 2, "rung": rung, "energy_ev": -9.0,
                            "formation_per_atom_ev": -1.5, "wfn_path": wfn,
                            "elapsed_sec": 2.5, "hash": "h"}
                return {"ok": False, "n": 2, "rung": rung,
                        "error": f"failed on {rung}", "wfn_path": wfn,
                        "elapsed_sec": 1.5, "hash": "h"}

            def fake_prep(coords_, species_, mult_, element_, out_dir, **kw):
                preps.append(kw)
                wfn = os.path.join(out_dir, "prep.wfn")
                with open(wfn, "w") as f:
                    f.write("state")
                return {"wfn_path": wfn, "elapsed_sec": 0.1}

            final_dft.compute_final_dft = fake_compute
            final_dft._prepare_wfn = fake_prep
            final_dft.existing_wfn = lambda *a, **k: None
            data = final_dft.retry_final_dft(
                coords, ["Cu", "Cu"], 2, "Cu", tmp, max_atoms=12,
                iso_map={"Cu": -1.0}, log=lambda _s: None,
                on_event=lambda kind, info: events.append((kind, info)))

            check("the retry stops at the first converged rung",
                  data.get("ok") is True and data.get("rung") == "smear_finalize",
                  str(data)[:150])
            check("rungs run in ladder order up to the success",
                  [c["rung"] for c in calls]
                  == ["restart_full_all", "ot_cg_full_all", "smear_finalize"],
                  str([c["rung"] for c in calls]))
            check("the smearing preparation ran once as a preparation",
                  len(preps) == 1
                  and preps[0]["overrides"].get("scf_solver") == "SMEAR"
                  and preps[0]["overrides"].get("smear_temperature") == 3000.0)
            check("CG rung overrides the minimizer and line search",
                  calls[1]["kw"]["overrides"].get("ot_minimizer") == "CG"
                  and calls[1]["kw"]["overrides"].get("ot_linesearch") == "2PNT")
            check("FULL_ALL rung overrides the preconditioner",
                  calls[0]["kw"]["overrides"].get("ot_preconditioner") == "FULL_ALL")
            check("smear_finalize restarts from a wavefunction",
                  bool(calls[2]["kw"].get("restart_wfn")),
                  str(calls[2]["kw"].get("restart_wfn")))
            check("every attempt is bounded by its rung step limit",
                  calls[0]["kw"]["overrides"].get("max_scf") == 120
                  and calls[0]["kw"]["timeout_sec"] == 1800)
            check("the successful rung carries the attempt history",
                  len(data.get("retry_history") or []) == 4
                  and [h["rung"] for h in data["retry_history"]]
                  == ["restart_full_all", "ot_cg_full_all", "smear_prepare",
                      "smear_finalize"],
                  str(data.get("retry_history")))
            check("rung_start/rung_end events are emitted for the panel",
                  [e[0] for e in events].count("rung_start") == 4
                  and [e[0] for e in events].count("rung_end") == 4)
            with open(os.path.join(tmp, "final_n2.json"), encoding="utf-8") as f:
                written = json.load(f)
            check("final_n2.json is written with the history",
                  written.get("ok") is True
                  and len(written.get("retry_history") or []) == 4)

        with tempfile.TemporaryDirectory() as tmp:
            coords = [[0.0, 0.0, 0.0], [2.3, 0.0, 0.0]]
            seen = []

            def always_fail(coords_, species_, mult_, element_, out_dir, **kw):
                rung = kw.get("rung")
                seen.append(rung)
                return {"ok": False, "n": 2, "rung": rung,
                        "error": f"failed on {rung}", "elapsed_sec": 0.2}

            final_dft.compute_final_dft = always_fail
            final_dft._prepare_wfn = lambda *a, **k: {"wfn_path": None,
                                                       "error": "prep failed"}
            final_dft.existing_wfn = lambda *a, **k: None
            data = final_dft.retry_final_dft(
                coords, ["Cu", "Cu"], 2, "Cu", tmp, max_atoms=12,
                log=lambda _s: None)
            check("when every rung fails the result is the failure",
                  data.get("ok") is False and data.get("error"))
            hist = data.get("retry_history") or []
            check("the skipped rung without a wavefunction is recorded",
                  any(h.get("rung") == "smear_finalize" and h.get("skipped")
                      for h in hist), str(hist))
            check("all runnable rungs were tried",
                  seen == ["restart_full_all", "ot_cg_full_all", "ot_cg_3pnt",
                           "consensus_again"], str(seen))
            with open(os.path.join(tmp, "final_n2.json"), encoding="utf-8") as f:
                written = json.load(f)
            check("final_n2.json keeps the failure and the history",
                  written.get("ok") is False
                  and len(written.get("retry_history") or []) == len(hist))
    finally:
        final_dft.compute_final_dft = orig_compute
        final_dft._prepare_wfn = orig_prep
        final_dft.existing_wfn = orig_exist


def test_legacy_convergence():
    print("--- legacy final records: MAX_SCF without convergence = failed ---")
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "Cu13_mace_n13_abc.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"scf_converged": False, "scf_steps": None}, f)
        with open(os.path.join(tmp, "Cu13_mace_n13_abc.out"), "w",
                  encoding="utf-8") as f:
            f.write("  199 OT SD       0.80E-01   20.0     3.0E-05   -625.0 -3.0E-06\n"
                    "  200 OT SD       0.80E-01   20.0     3.0E-05   -625.0 -3.0E-06\n"
                    " *** SCF run NOT converged ***\n")
        st = final_dft.legacy_scf_state(tmp, 13)
        check("the project JSON reports non-convergence",
              st.get("converged") is False and st.get("steps") == 200, str(st))
        results = {13: {"final": {"ok": True, "n": 13, "energy_ev": -1.0,
                                  "elapsed_sec": 3200.0, "scf_steps": 200},
                        "final_e_per_atom": -1.0}}
        changed = final_dft.reconcile_final_convergence(
            results, tmp, log=lambda _s: None)
        fin = results[13]["final"]
        check("the legacy ok=True is rewritten to failed",
              changed == 1 and fin.get("ok") is False
              and fin.get("scf_converged") is False, str(fin))
        check("the failure names the step limit",
              "SCF did not converge (200 steps)" in str(fin.get("error")),
              str(fin.get("error")))
        check("the formation energy per atom is dropped",
              "final_e_per_atom" not in results[13])
        check("a second pass changes nothing",
              final_dft.reconcile_final_convergence(
                  results, tmp, log=lambda _s: None) == 0)
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "Cu12_mace_n12_ok.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"scf_converged": True, "scf_steps": 90}, f)
        results = {12: {"final": {"ok": True, "n": 12, "elapsed_sec": 2000.0},
                        "final_e_per_atom": -1.2}}
        changed = final_dft.reconcile_final_convergence(
            results, tmp, log=lambda _s: None)
        fin = results[12]["final"]
        check("a converged legacy run stays done and is backfilled",
              changed == 1 and fin.get("ok") is True
              and fin.get("scf_converged") is True
              and fin.get("scf_steps") == 90, str(fin))
        check("its formation energy is kept",
              results[12].get("final_e_per_atom") == -1.2)
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "Cu14_mace_n14_x.out"), "w",
                  encoding="utf-8") as f:
            f.write("   64 OT DIIS     0.80E-01   20.0     1.0E-05   -10.0 -1.0E-06\n"
                    "   65 OT SD       0.80E-01   20.0     1.0E-05   -10.0 -1.0E-06\n"
                    " *** SCF run NOT converged ***\n")
        st = final_dft.legacy_scf_state(tmp, 14)
        check("the CP2K log is the fallback for non-convergence",
              st.get("converged") is False and st.get("steps") == 65, str(st))
        results = {14: {"final": {"ok": True, "n": 14},
                        "final_e_per_atom": -1.0}}
        changed = final_dft.reconcile_final_convergence(
            results, tmp, log=lambda _s: None)
        check("the log-only failure is rewritten to failed too",
              changed == 1 and results[14]["final"]["ok"] is False
              and "final_e_per_atom" not in results[14],
              str(results[14]["final"]))
    with tempfile.TemporaryDirectory() as tmp:
        st = final_dft.legacy_scf_state(tmp, 14)
        results = {14: {"final": {"ok": True, "n": 14}}}
        check("without project files convergence stays unknown and unchanged",
              st.get("converged") is None
              and final_dft.reconcile_final_convergence(
                  results, tmp, log=lambda _s: None) == 0
              and results[14]["final"]["ok"] is True)
    with tempfile.TemporaryDirectory() as tmp:
        results = {9: {"final": {"ok": True, "n": 9, "scf_converged": True}},
                   "10": {"final": {"ok": True, "n": 10, "scf_converged": False}}}
        changed = final_dft.reconcile_final_convergence(
            results, tmp, log=lambda _s: None)
        check("new records are respected: true stays done, false becomes failed",
              results[9]["final"]["ok"] is True
              and results["10"]["final"]["ok"] is False and changed == 1,
              str(results))


def test_cp2k_pause():
    print("--- pause: SIGSTOP/SIGCONT and the timeout clock ---")
    try:
        from dftnet.worker.cp2k_run import _run_cp2k_once
    except Exception as e:  # noqa: BLE001
        print(f"  SKIP dftnet.worker.cp2k_run not importable: {e}")
        return
    with tempfile.TemporaryDirectory() as tmp:
        fake = os.path.join(tmp, "fake_slow.py")
        with open(fake, "w", encoding="utf-8") as f:
            f.write(
                "import time\n"
                "print('  SCF WAVEFUNCTION OPTIMIZATION', flush=True)\n"
                "for step in range(1, 6):\n"
                "    time.sleep(0.4)\n"
                "    print(f'    {step} OT DIIS     0.15E+00    0.4     0.00000012     -26.09 -2.6E+00', flush=True)\n"
                "print('  *** SCF run converged in     5 steps ***', flush=True)\n")
        flag = os.path.join(tmp, "pause.flag")
        logs = []
        kill = {}
        cfg = {"cp2k_cmd": f"{sys.executable} {fake}", "mpi_ranks": 1,
               "omp_threads": 1, "progress": logs.append,
               "verbose_cp2k": False, "pause_file": flag}
        inp = os.path.join(tmp, "fake.inp")
        open(inp, "w").close()
        out = os.path.join(tmp, "fake.out")

        def pause_window():
            time.sleep(0.5)
            with open(flag, "w") as f:
                f.write("paused")
            time.sleep(2.5)
            os.remove(flag)

        th = threading.Thread(target=pause_window)
        th.start()
        t0 = time.time()
        # 2 s of active work with a 3 s timeout: a pause of 2.5 s would trip
        # the timeout unless its time is excluded from the clock.
        is_error, rc = _run_cp2k_once(inp, out, 3.0, tmp, cfg, kill_info=kill)
        wall = time.time() - t0
        th.join()
        check("the paused CP2K run finishes instead of timing out",
              rc == 0 and not is_error and not kill.get("timeout"),
              f"rc={rc} err={is_error} kill={kill} wall={wall:.1f}")
        check("the pause really stopped the child for the pause window",
              wall >= 3.5, f"wall={wall:.1f}")
        joined = "\n".join(logs)
        check("pause and resume are reported in the progress log",
              "paused: CP2K is stopped" in joined
              and "resumed: CP2K continues" in joined, joined[-300:])
        text = open(out, encoding="utf-8").read()
        check("the output was collected to the end",
              "SCF run converged" in text, text[-200:])
        cfg2 = final_dft.worker_cfg("Cu", ["Cu"], 1, tmp, pause_file="/x/p.flag")
        check("worker_cfg carries the pause flag to the CP2K run",
              cfg2.get("pause_file") == "/x/p.flag")


def test_run_mace_helpers():
    print("--- run_mace: retry sizes, progress entries, retry_one_final ---")
    try:
        import run_mace
    except Exception as e:  # noqa: BLE001 - ase missing outside the container
        print(f"  SKIP run_mace not importable: {e}")
        return
    check("retry sizes parse a list and a range",
          run_mace.parse_retry_sizes("9,13,11-12,9") == [9, 11, 12, 13]
          and run_mace.parse_retry_sizes("") == [])
    state = {}
    run_mace.final_progress_entry(state, 9, status="failed", error="boom")
    run_mace.final_progress_entry(state, "9", rung="restart_full_all")
    entry = state["final_progress"]["9"]
    check("a progress entry is updated, not replaced",
          entry.get("status") == "failed" and entry.get("error") == "boom"
          and entry.get("rung") == "restart_full_all", str(entry))

    orig = final_dft.retry_final_dft

    def fake_retry(coords, species, mult, element, out_dir, **kw):
        on_event = kw.get("on_event")
        if on_event:
            on_event("rung_start", {"n": 9, "rung": "restart_full_all"})
        seen_current.append(st.get("current"))
        row = {"rung": "restart_full_all", "ok": True, "elapsed_sec": 3.0}
        if on_event:
            on_event("rung_end", {"n": 9, "rung": "restart_full_all",
                                  "ok": True, "row": row})
        return {"ok": True, "n": 9, "rung": "restart_full_all",
                "energy_ev": -9.0, "formation_per_atom_ev": -1.0,
                "scf_converged": True, "elapsed_sec": 3.0,
                "retry_history": [row]}

    seen_current = []
    saved = []
    try:
        final_dft.retry_final_dft = fake_retry
        with tempfile.TemporaryDirectory() as tmp:
            results = {9: {"geometry": [[0.0, 0.0, 0.0]],
                           "species": ["Cu"],
                           "final": {"ok": False, "n": 9, "error": "old"}}}
            cfg = {"output_dir": tmp, "final_dft": {"timeout_sec": 10}}
            system_info = {"charge": 0, "formula_size": 1}
            st = {"final_progress": {"9": {"attempts": 1}}}
            data = run_mace.retry_one_final(
                9, results, [], "Cu", tmp, cfg, system_info, {"Cu": -1.0},
                12, st, lambda stage=None, **extra: saved.append(stage),
                log=lambda _s: None)
            check("retry_one_final stores the converged result",
                  data.get("ok") is True
                  and results[9]["final"]["ok"] is True
                  and results[9]["final_e_per_atom"] == -1.0)
            check("the live 'current' marker is set while a rung runs",
                  bool(seen_current) and isinstance(seen_current[0], dict)
                  and seen_current[0].get("n") == 9
                  and seen_current[0].get("retry") is True,
                  str(seen_current))
            check("the live 'current' marker is cleared afterwards",
                  "current" in st and st["current"] is None)
            prog = st["final_progress"]["9"]
            check("final_progress records done, attempts and the history",
                  prog.get("status") == "done" and prog.get("attempts") == 2
                  and prog.get("rung") == "restart_full_all"
                  and len(prog.get("attempts_log") or []) == 1, str(prog))
            check("the checkpoint is saved on rung start and on finish",
                  saved.count("final_dft") >= 2, str(saved))
            check("final CP2K timeout comes from the config",
                  run_mace._final_timeout({"final_dft": {"timeout_sec": 123}}) == 123
                  and run_mace._final_timeout({}) == 7200)
    finally:
        final_dft.retry_final_dft = orig


def main():
    test_control()
    test_nonconverged_is_failure()
    test_existing_wfn_resume()
    test_retry_ladder()
    test_legacy_convergence()
    test_cp2k_pause()
    test_run_mace_helpers()
    print(f"RESULT: {'PASS' if FAILED == 0 else 'FAIL'} ({TOTAL - FAILED}/{TOTAL})")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
